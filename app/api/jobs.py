"""Jobs endpoints — listing, country breakdown, per-job actions, AI analysis."""
from __future__ import annotations

from collections import Counter
from datetime import UTC, datetime, timedelta
import logging
import re

from fastapi import APIRouter, HTTPException, Query, Request
from sqlalchemy import and_, asc, case, desc, func, literal_column, or_, select, text
from sqlalchemy.exc import SQLAlchemyError

from app.api._helpers import VALID_ACTIONS, get_user
from app.api._ratelimit import check_rate_limit
from app.api.stats import invalidate_stats_cache
from app.database import async_session
from app.models.application import Application
from app.models.job import URL_STATUS_SUPPRESSED, Job, JobScore
from app.scoring.matcher import analyze_single_job, resolve_user_language
from app.services.job_filters import (
    agency_sql_condition,
    aggregate_cities,
    city_sql_condition,
    is_agency_job,
    normalise_company_key,
)
from app.services.tracker_service import (
    check_auto_exclude_company,
    clear_job_status,
    get_company_application_history,
    mark_applied,
    mark_rejected,
    rejected_job_identity_visible,
    save_job,
)

logger = logging.getLogger(__name__)

router = APIRouter()


# Tokens that have meaning in to_tsquery syntax — must be stripped from
# user input before we splice it into a prefix query, otherwise a search
# for "C++" or "AT&T" or "(Senior)" would either raise a parse error in
# Postgres or, worse, become a different query than the user typed.
_TSQUERY_RESERVED = re.compile(r"[:&|!()<>*]")


def _build_prefix_tsquery(term: str) -> str:
    """Convert a user search string into a ``to_tsquery``-compatible
    AND-of-prefix-tokens expression.

    Example: ``"Heraeus Quarz"`` → ``"heraeus:* & quarz:*"``.

    Why not ``websearch_to_tsquery`` like before: that function matches
    whole tokens after the dictionary normalises them, so ``"Hera"`` does
    NOT match a vector built from ``"Heraeus Quarzglas GmbH"``. Users
    expect substring-style behaviour ("type a few letters of a company,
    see hits"). The standard idiom in PostgreSQL is appending ``:*`` to
    each token of a ``to_tsquery`` call — that does prefix matching
    against the lexeme tree, indexed by the same GIN as before.

    Returns ``""`` if the input has no usable tokens (whitespace,
    punctuation only) — caller should skip the filter.
    """
    if not term:
        return ""
    # Strip tsquery operators so "C++" doesn't become a syntax error.
    cleaned = _TSQUERY_RESERVED.sub(" ", term.lower())
    # \w in re.UNICODE captures cyrillic / umlaut letters too.
    tokens = re.findall(r"\w+", cleaned, flags=re.UNICODE)
    if not tokens:
        return ""
    # Cap token count — paranoid bound on top of the 200-char ?search= cap
    # so a "a b c d e ..." flood doesn't explode the query plan.
    return " & ".join(f"{t}:*" for t in tokens[:8])


@router.get("/api/countries")
async def get_countries(request: Request):
    """Return distinct countries present in the jobs table with job counts.

    Group by LOWER(country) so legacy mixed-case rows ("DE" + "de") collapse
    into a single row. The aggregator is supposed to normalise on write, but
    historical data and any source-side regression would otherwise produce
    duplicate dropdown entries on the frontend.
    """
    async with async_session() as session:
        user = await get_user(request, session)
        if not user:
            raise HTTPException(status_code=401, detail="Login required")
        code = func.lower(Job.country)
        result = await session.execute(
            select(code.label("code"), func.count(Job.id).label("cnt"))
            .where(Job.country.is_not(None), Job.country != "")
            .group_by(code)
            .order_by(func.count(Job.id).desc())
        )
        return [{"code": row[0], "count": row[1]} for row in result.all()]


_AFFINITY_STOPWORDS = frozenset({
    "director", "head", "manager", "senior", "lead", "leader", "chief",
    "officer", "vice", "president", "global", "regional", "group", "team",
    "junior", "associate", "specialist", "leiter", "leiterin", "leitung",
    "direktor", "gerente", "diretor", "with", "and", "und", "for", "fur",
    "für", "the", "von", "der", "die", "das", "mwd",
})


async def _applied_affinity_signals(
    user_id: int,
    session,
    *,
    is_postgres: bool,
) -> tuple[list[str], set[int]]:
    """Extract distinctive title tokens and vector-similar job IDs from user's 'applied' history."""
    rows = (
        await session.execute(
            select(Job.title)
            .join(Application, Application.job_id == Job.id)
            .where(Application.user_id == user_id, Application.status == "applied")
            .order_by(Application.updated_at.desc())
            .limit(40)
        )
    ).all()
    if not rows:
        return [], set()

    token_counts: Counter[str] = Counter()
    for (raw_title,) in rows:
        for tok in re.findall(r"[a-zA-ZäöüßÄÖÜ]{4,}", (raw_title or "").casefold()):
            if tok not in _AFFINITY_STOPWORDS:
                token_counts[tok] += 1
    top_tokens = [tok for tok, _ in token_counts.most_common(6)]

    similar_ids: set[int] = set()
    if is_postgres:
        try:
            vec_res = await session.execute(
                text(
                    """
                    WITH centroid AS (
                        SELECT AVG(j.embedding) AS emb
                        FROM jobs j
                        JOIN applications a ON a.job_id = j.id
                        WHERE a.user_id = :uid
                          AND a.status = 'applied'
                          AND j.embedding IS NOT NULL
                    )
                    SELECT j.id
                    FROM jobs j, centroid c
                    WHERE c.emb IS NOT NULL
                      AND j.embedding IS NOT NULL
                      AND (1 - (j.embedding <=> c.emb)) >= 0.72
                    ORDER BY j.embedding <=> c.emb
                    LIMIT 400
                    """
                ),
                {"uid": user_id},
            )
            similar_ids = {int(r[0]) for r in vec_res.fetchall()}
        except SQLAlchemyError:
            await session.rollback()
            similar_ids = set()

    return top_tokens, similar_ids


@router.get("/api/cities")
async def get_cities(
    request: Request,
    countries: str | None = Query(None, max_length=200),
    include_closed: int = Query(0, ge=0, le=1),
):
    """Return canonical cities with vacancy counts for the selected (or preferred) countries."""
    async with async_session() as session:
        user = await get_user(request, session)
        if not user:
            raise HTTPException(status_code=401, detail="Login required")

        selected_codes: list[str] = []
        if countries:
            selected_codes = [
                c.strip().lower()
                for c in countries.split(",")
                if re.fullmatch(r"[a-z]{2}", c.strip().lower())
            ]
        elif user.profile and user.profile.preferred_countries:
            selected_codes = [
                code.strip().lower()
                for code in user.profile.preferred_countries
                if isinstance(code, str) and re.fullmatch(r"[a-z]{2}", code.strip().lower())
            ]

        filters = [
            Job.location.is_not(None),
            Job.location != "",
            or_(Job.url_status.is_(None), Job.url_status != URL_STATUS_SUPPRESSED),
        ]
        if not include_closed:
            filters.append(or_(Job.url_status.is_(None), Job.url_status != "closed"))
        if selected_codes:
            filters.append(func.lower(Job.country).in_(selected_codes))

        result = await session.execute(select(Job.location).where(*filters))
        raw_locations = [row[0] for row in result.all()]
        return aggregate_cities(raw_locations, limit=80)


@router.get("/api/jobs")
async def get_jobs(
    request: Request,
    page: int = Query(1, ge=1),
    per_page: int = Query(50, ge=10, le=200),
    sort: str = Query("date"),
    order: str = Query("desc"),
    min_score: int = Query(0, ge=0, le=100),
    source: str | None = Query(None),
    # Cap length to defend against a 1 MB ``search=`` payload that would
    # otherwise force PostgreSQL into a full-table substring scan with a
    # giant pattern under a 30s statement_timeout — pinning a connection.
    search: str | None = Query(None, max_length=200),
    status: str | None = Query(None),
    region: str | None = Query(None),
    country: str | None = Query(None),
    countries: str | None = Query(None),  # comma-separated country codes, e.g. "de,pl,cz"
    cities: str | None = Query(None, max_length=300),  # comma-separated canonical city keys
    hide_agencies: int = Query(0, ge=0, le=1),  # hide recruitment / staffing agencies
    include_closed: int = Query(0, ge=0, le=1),  # show jobs with url_status='closed'
    semantic: int = Query(0, ge=0, le=1),  # use profile embedding to pre-rank jobs
):
    async with async_session() as session:
        user = await get_user(request, session)
        if not user:
            raise HTTPException(status_code=401, detail="Login required")
        user_id = user.id

        is_postgres = session.get_bind().dialect.name == "postgresql"
        if user_id:
            score_join = and_(JobScore.job_id == Job.id, JobScore.user_id == user_id)
            app_join = and_(Application.job_id == Job.id, Application.user_id == user_id)
        else:
            score_join = literal_column("1") == literal_column("0")
            app_join = literal_column("1") == literal_column("0")

        filters = []
        search_rank = None
        semantic_ids: list[int] = []
        if user_id and min_score > 0:
            filters.append(JobScore.score >= min_score)
        if source:
            filters.append(Job.source == source)
        if search:
            term = search.strip()
            if term:
                if is_postgres:
                    # Prefix-match per token so "Hera" finds "Heraeus" — the
                    # default websearch_to_tsquery only matched whole lexemes
                    # and gave zero hits on partial inputs.
                    tsq_str = _build_prefix_tsquery(term)
                    if tsq_str:
                        query = func.to_tsquery("simple", tsq_str)
                        search_vector = literal_column("jobs.search_vector")
                        filters.append(search_vector.op("@@")(query))
                        search_rank = func.ts_rank_cd(search_vector, query)
                else:
                    # SQLite/dev fallback — production uses tsvector + GIN.
                    escaped = term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                    pattern = f"%{escaped}%"
                    filters.append(
                        Job.title.ilike(pattern, escape="\\") | Job.company_name.ilike(pattern, escape="\\")
                    )
        is_default_feed = status in (None, "", "new")
        if status == "new":
            filters.append(Application.status.is_(None))
        elif status:
            filters.append(Application.status == status)
        else:
            # Default view (no status filter): hide rejected jobs. Otherwise a
            # reject click leaves the row in place after loadJobs() re-renders —
            # users read that as "rejected jobs keep coming back". Rejected
            # jobs remain reachable via the dedicated Rejected tab.
            filters.append(or_(Application.status.is_(None), Application.status != "rejected"))
        if user_id and is_default_feed:
            filters.append(rejected_job_identity_visible(user_id))

        if region == "saxony":
            filters.append(
                Job.location.ilike("%Leipzig%") | Job.location.ilike("%Dresden%") |
                Job.location.ilike("%Halle%") | Job.location.ilike("%Chemnitz%") |
                Job.location.ilike("%Sachsen%") | Job.location.ilike("%Saxony%")
            )
        elif region == "germany":
            filters.append(Job.country == "de")
        elif region == "dach":
            filters.append(Job.country.in_(["de", "at", "ch"]))
        elif region == "europe":
            filters.append(Job.country.in_(["de", "at", "ch", "nl", "be", "lu", "dk", "pl", "cz", "si", "sk", "ro", "hu"]))
        elif region == "cee":
            filters.append(Job.country.in_(["si", "sk", "ro", "hu"]))

        # Multi-country filter takes precedence over legacy single country.
        # An explicit country selection also acts as a temporary override for
        # the user's hidden-country defaults, so a hidden country is never
        # inaccessible.
        explicit_country_filter = region in {"saxony", "germany", "dach", "europe", "cee"}
        if countries:
            codes = [c.strip().lower() for c in countries.split(",") if c.strip()]
            if codes:
                filters.append(func.lower(Job.country).in_(codes))
                explicit_country_filter = True
        elif country:
            filters.append(Job.country.ilike(country))
            explicit_country_filter = True

        # Scope the default feed (All Jobs / Inbox) to the user's active
        # preferred_countries so historical scores from previously enabled
        # markets do not leak in. Explicit country filters and application
        # history tabs (Applied / Rejected / Saved) still show all countries.
        if (
            is_default_feed
            and not explicit_country_filter
            and user
            and user.profile
            and user.profile.preferred_countries
        ):
            preferred_countries = [
                code.strip().lower()
                for code in user.profile.preferred_countries
                if isinstance(code, str) and re.fullmatch(r"[a-z]{2}", code.strip().lower())
            ]
            if preferred_countries:
                filters.append(func.lower(Job.country).in_(preferred_countries))

        hidden_countries: list[str] = []
        if (
            is_default_feed
            and not explicit_country_filter
            and user
            and user.profile
            and user.profile.hidden_countries
        ):
            hidden_countries = [
                code.strip().lower()
                for code in user.profile.hidden_countries
                if isinstance(code, str) and re.fullmatch(r"[a-z]{2}", code.strip().lower())
            ]
            if hidden_countries:
                filters.append(
                    or_(
                        Job.country.is_(None),
                        func.lower(Job.country).notin_(hidden_countries),
                    )
                )

        # Hide jobs the daily HEAD-ping flagged as closed (404/410/redirect-to-listing).
        # NULL = never checked yet → treated as still open. ``unreachable`` is also
        # shown — that's "we genuinely couldn't tell", not a confirmed close.
        if not include_closed:
            filters.append(or_(Job.url_status.is_(None), Job.url_status != "closed"))
        # Suppressed re-posts / feed dumps are hidden even with include_closed.
        filters.append(or_(Job.url_status.is_(None), Job.url_status != URL_STATUS_SUPPRESSED))

        if isinstance(cities, str) and cities:
            city_keys = [c.strip().lower() for c in cities.split(",") if c.strip()][:20]
            city_cond = city_sql_condition(city_keys)
            if city_cond is not None:
                filters.append(city_cond)

        if isinstance(hide_agencies, int) and hide_agencies:
            filters.append(~agency_sql_condition())

        company_history = await get_company_application_history(user_id, session)

        if semantic and user:
            from app.services.embedding_service import semantic_job_ids_for_profile  # noqa: PLC0415

            semantic_ids = await semantic_job_ids_for_profile(
                session,
                user_id=user.id,
                include_closed=bool(include_closed),
            )
            filters.append(Job.id.in_(semantic_ids) if semantic_ids else Job.id == -1)

        count_stmt = (
            select(func.count(Job.id))
            .select_from(Job)
            .outerjoin(JobScore, score_join)
            .outerjoin(Application, app_join)
        )
        if filters:
            count_stmt = count_stmt.where(*filters)
        total = (await session.execute(count_stmt)).scalar() or 0

        sort_col = {
            "score": JobScore.score,
            "date": Job.posted_at,
            "salary": Job.salary_max,
            "title": Job.title,
            "company": Job.company_name,
        }.get(sort, JobScore.score)

        if semantic_ids:
            order_clauses = [case(
                {job_id: idx for idx, job_id in enumerate(semantic_ids)},
                value=Job.id,
                else_=len(semantic_ids),
            )]
        elif search_rank is not None and sort == "relevance":
            order_clauses = [desc(search_rank).nulls_last(), desc(Job.posted_at).nulls_last(), desc(Job.id)]
        elif sort == "priority":
            now_utc = datetime.now(UTC).replace(tzinfo=None)
            effective_date = func.coalesce(Job.posted_at, Job.scraped_at)
            base_score = case((JobScore.score.is_(None), -40), else_=JobScore.score)
            freshness_bonus = case(
                (effective_date >= now_utc - timedelta(days=2), 12),
                (effective_date >= now_utc - timedelta(days=5), 7),
                (effective_date >= now_utc - timedelta(days=14), 2),
                (effective_date < now_utc - timedelta(days=21), -10),
                else_=0,
            )
            watchlist_names = [
                normalise_company_key(c)
                for c in (getattr(user.profile, "target_companies", None) or [])
                if normalise_company_key(c)
            ] if user.profile else []
            watchlist_conds = [Job.source == "watchlist"]
            if watchlist_names:
                watchlist_conds.append(func.lower(func.trim(Job.company_name)).in_(watchlist_names))
            watchlist_bonus = case((or_(*watchlist_conds), 8), else_=0)
            quality_bonus = case(
                (func.length(func.coalesce(Job.description, "")) >= 300, 3),
                else_=0,
            )
            agency_penalty = case((agency_sql_condition(), -6), else_=0)

            applied_companies = [
                comp for comp, hist in company_history.items() if hist.get("applied", 0) > 0
            ][:200]
            repeat_company_nudge = (
                case((func.lower(func.trim(Job.company_name)).in_(applied_companies), -3), else_=0)
                if applied_companies
                else 0
            )

            affinity_tokens, affinity_vec_ids = await _applied_affinity_signals(
                user_id, session, is_postgres=is_postgres
            )
            title_affinity_bonus = (
                case(
                    (
                        or_(*[Job.title.ilike(f"%{tok}%") for tok in affinity_tokens]),
                        4,
                    ),
                    else_=0,
                )
                if affinity_tokens
                else 0
            )
            vec_affinity_bonus = (
                case((Job.id.in_(affinity_vec_ids), 5), else_=0)
                if affinity_vec_ids
                else 0
            )

            priority_expr = (
                base_score
                + freshness_bonus
                + watchlist_bonus
                + quality_bonus
                + agency_penalty
                + repeat_company_nudge
                + title_affinity_bonus
                + vec_affinity_bonus
            )
            direction = asc if order == "asc" else desc
            order_clauses = [
                direction(priority_expr),
                desc(Job.posted_at).nulls_last(),
                desc(Job.id),
            ]
        elif sort == "date":
            direction = asc if order == "asc" else desc
            # Publication date is the user-facing source of truth. Rows whose
            # source provides no publication date stay at the end, ordered by
            # collection time. Job.id makes pagination deterministic when
            # several boards publish the same day.
            order_clauses = [
                direction(Job.posted_at).nulls_last(),
                direction(Job.scraped_at).nulls_last(),
                direction(Job.id),
            ]
        else:
            order_clause = asc(sort_col).nulls_last() if order == "asc" else desc(sort_col).nulls_last()
            order_clauses = [order_clause, desc(Job.posted_at).nulls_last(), desc(Job.id)]

        stmt = (
            select(
                Job,
                JobScore.score.label("score"),
                JobScore.ai_analysis.label("analysis"),
                Application.status.label("app_status"),
            )
            .select_from(Job)
            .outerjoin(JobScore, score_join)
            .outerjoin(Application, app_join)
        )
        if filters:
            stmt = stmt.where(*filters)
        stmt = stmt.order_by(*order_clauses).offset((page - 1) * per_page).limit(per_page)

        rows = (await session.execute(stmt)).all()

        jobs = []
        for row in rows:
            job = row[0]
            raw_data = job.raw_data if isinstance(job.raw_data, dict) else {}
            comp_key = normalise_company_key(job.company_name)
            comp_hist = company_history.get(comp_key) or {"applied": 0, "saved": 0, "rejected": 0}
            jobs.append({
                "id": job.id,
                "title": job.title,
                "company": job.company_name or "N/A",
                "is_agency": is_agency_job(job.company_name, job.description),
                "company_history": comp_hist,
                "location": job.location or "N/A",
                "country": job.country or "?",
                "source": job.source,
                "merged_sources": raw_data.get("merged_sources"),
                "url": job.url,
                "salary_min": job.salary_min,
                "salary_max": job.salary_max,
                "salary_currency": job.salary_currency or "EUR",
                "is_remote": job.is_remote,
                "posted_at": job.posted_at.isoformat() if job.posted_at else None,
                "score": row[1],
                "analysis": row[2],
                "status": row[3],
                "url_status": job.url_status,
                "url_checked_at": job.url_checked_at.isoformat() if job.url_checked_at else None,
                "data_quality": "full" if len(job.description or "") >= 300 else "partial",
            })

        pages = (total + per_page - 1) // per_page
        return {
            "jobs": jobs,
            "total": total,
            "page": page,
            "pages": pages,
            "semantic": bool(semantic),
            "semantic_ready": bool(semantic_ids),
            "hidden_countries_applied": hidden_countries,
        }


@router.post("/api/jobs/{job_id}/action")
async def job_action(job_id: int, request: Request, action: str = Query(...)):
    if action not in VALID_ACTIONS:
        raise HTTPException(status_code=400, detail=f"Unknown action: {action}")

    async with async_session() as session:
        try:
            user = await get_user(request, session)
            if not user:
                raise HTTPException(status_code=401, detail="Login required")
            # Validate job exists before mutating Application — without this
            # an arbitrary job_id (deleted by cleanup, never existed,
            # enumeration probe) raises FK-constraint 500 from
            # tracker_service. 404 is the honest answer.
            if (await session.get(Job, job_id)) is None:
                raise HTTPException(status_code=404, detail="Job not found")
            auto_excluded: str | None = None
            if action == "save":
                await save_job(user.id, job_id, session)
            elif action == "applied":
                await mark_applied(user.id, job_id, session)
            elif action == "reject":
                await mark_rejected(user.id, job_id, session)
                auto_excluded = await check_auto_exclude_company(user.id, job_id, session)
            elif action == "clear":
                await clear_job_status(user.id, job_id, session)
            invalidate_stats_cache(user.id)
            return {"ok": True, "action": action, "auto_excluded": auto_excluded}
        except HTTPException:
            raise
        except Exception:
            await session.rollback()
            logger.exception("job_action failed: job_id=%s action=%s", job_id, action)
            raise HTTPException(status_code=500, detail="Action failed")


@router.get("/api/jobs/{job_id}/analyze")
async def analyze_job(job_id: int, request: Request):
    async with async_session() as session:
        user = await get_user(request, session)
        if not user or not user.profile:
            raise HTTPException(status_code=404, detail="No user/profile")
        # Each call burns one Gemini/Claude request — without a cap a logged-in
        # user could exhaust the daily AI quota with a click-spam loop.
        check_rate_limit(user_id=user.id, key="analyze", limit=30, window_s=3600)
        job = await session.get(Job, job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        try:
            analysis = await analyze_single_job(
                job,
                user.profile,
                language=resolve_user_language(user),
            )
        except Exception:
            logger.exception("analyze_single_job failed: job_id=%s", job_id)
            raise HTTPException(status_code=502, detail="Analysis service unavailable")
        return {"analysis": analysis}

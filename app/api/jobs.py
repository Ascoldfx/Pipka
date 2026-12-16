"""Jobs endpoints — listing, country breakdown, per-job actions, AI analysis."""
from __future__ import annotations

import logging
import re

from fastapi import APIRouter, HTTPException, Query, Request
from sqlalchemy import and_, asc, case, desc, func, literal_column, or_, select

from app.api._helpers import VALID_ACTIONS, get_user
from app.api._ratelimit import check_rate_limit
from app.api.stats import invalidate_stats_cache
from app.database import async_session
from app.models.application import Application
from app.models.job import URL_STATUS_SUPPRESSED, Job, JobScore
from app.scoring.matcher import analyze_single_job, resolve_user_language
from app.services.tracker_service import (
    check_auto_exclude_company,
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
            jobs.append({
                "id": job.id,
                "title": job.title,
                "company": job.company_name or "N/A",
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

from __future__ import annotations

import asyncio
import logging
import re
from datetime import datetime, timedelta

from sqlalchemy import func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.database import async_session
from app.markets import korea
from app.models.job import URL_STATUS_SUPPRESSED, Job
from app.sources.base import (
    JobSource,
    RawJob,
    SearchParams,
    fuzzy_title_key,
    is_aggregator_clickout,
    is_fuzzy_duplicate,
    normalise_posted_at,
)

logger = logging.getLogger(__name__)


def _fuzzy_deduplicate(jobs: list[RawJob]) -> tuple[list[RawJob], int]:
    """Merge fuzzy duplicates while comparing only equal-title candidates.

    ``is_fuzzy_duplicate`` requires exact equality of the normalized title, so
    comparing a job with every previously accepted title was wasted O(n²)
    work. Bucketing preserves order and merge semantics while reducing the
    normal case to near O(n).
    """
    deduped: list[RawJob] = []
    title_buckets: dict[str, list[int]] = {}
    comparisons = 0

    for job in jobs:
        title_key = fuzzy_title_key(job.title)
        merged = False
        for index in title_buckets.get(title_key, []):
            comparisons += 1
            seen = deduped[index]
            if not is_fuzzy_duplicate(job, seen):
                continue

            all_sources: list[str] = seen.raw_data.get("merged_sources", [seen.source])
            if job.source not in all_sources:
                all_sources.append(job.source)

            # A direct link beats an aggregator click-out (paywalled resellers,
            # feed dates); otherwise the richer description wins. The earliest
            # date survives either way, so a re-post never looks fresh.
            job_direct = not is_aggregator_clickout(job.url)
            seen_direct = not is_aggregator_clickout(seen.url)
            keep_new = (job_direct, len(job.description or "")) > (
                seen_direct, len(seen.description or "")
            )
            keeper, other = (job, seen) if keep_new else (seen, job)
            dates = [d for d in (normalise_posted_at(job.posted_at), normalise_posted_at(seen.posted_at)) if d]
            keeper.posted_at = min(dates) if dates else None
            keeper.raw_data["merged_sources"] = all_sources
            deduped[index] = keeper
            merged = True
            break

        if not merged:
            title_buckets.setdefault(title_key, []).append(len(deduped))
            deduped.append(job)

    return deduped, comparisons


REPOST_LOOKBACK_DAYS = 45


async def _suppress_reposts(session: AsyncSession, candidates: list[RawJob]) -> set[str]:
    """Dedup hashes of candidates that re-post a vacancy already stored.

    The exact dedup hash misses re-posts whose title spelling or location
    changed ("(m|w|d)" vs "(m w d)", "Heidenheim" vs "Deutschland"). Feed
    resellers re-submit the same vacancy daily, so without this check it
    re-enters the queue as a fresh job every day. The stored row keeps the
    earliest date and is upgraded from an Adzuna click-out to a direct link
    when another source carries the same vacancy.
    """
    countries = {_normalise_country(c.country) for c in candidates} - {None}
    if not countries:
        return set()
    keys = {fuzzy_title_key(c.title) for c in candidates}
    since = datetime.now() - timedelta(days=REPOST_LOOKBACK_DAYS)
    rows = (await session.execute(
        select(
            Job.id, Job.title, Job.company_name, Job.country, Job.location,
            Job.url, Job.posted_at, Job.source,
        ).where(
            Job.country.in_(countries),
            Job.scraped_at >= since,
            # A suppressed row must not block the genuine vacancy later.
            or_(Job.url_status.is_(None), Job.url_status != URL_STATUS_SUPPRESSED),
        )
    )).all()
    known: dict[str, list] = {}
    for row in rows:
        key = fuzzy_title_key(row.title)
        if key in keys:
            known.setdefault(key, []).append(row)

    skipped: set[str] = set()
    for candidate in candidates:
        for row in known.get(fuzzy_title_key(candidate.title), []):
            stored = RawJob(
                external_id="", source=row.source, title=row.title,
                company_name=row.company_name, country=row.country, location=row.location,
            )
            if not is_fuzzy_duplicate(candidate, stored):
                continue
            skipped.add(candidate.dedup_hash)
            changes: dict = {}
            if (
                is_aggregator_clickout(row.url)
                and candidate.url
                and not is_aggregator_clickout(candidate.url)
            ):
                changes.update(url=candidate.url, source=candidate.source,
                               external_id=candidate.external_id)
            candidate_date = normalise_posted_at(candidate.posted_at)
            if candidate_date and (row.posted_at is None or candidate_date < row.posted_at):
                changes["posted_at"] = candidate_date
            if changes:
                await session.execute(update(Job).where(Job.id == row.id).values(**changes))
            break
    if skipped:
        await session.commit()
    return skipped


# Normal Adzuna click-out traffic is <=6 per publication minute; a reseller
# feed dump (21.10.2026: 417 click-outs stamped 05:32-05:34) is far above.
BULK_FEED_MIN_PER_MINUTE = 20


async def _bulk_feed_hashes(session: AsyncSession, candidates: list[RawJob]) -> set[str]:
    """Dedup hashes of Adzuna click-outs that belong to a bulk feed dump.

    A dump spans several hourly scans, so stored click-outs with the same
    publication minute count towards the threshold too.
    """
    by_minute: dict[datetime, list[RawJob]] = {}
    for job in candidates:
        posted = normalise_posted_at(job.posted_at)
        if posted and is_aggregator_clickout(job.url):
            by_minute.setdefault(posted.replace(second=0, microsecond=0), []).append(job)
    if not by_minute:
        return set()
    minute = func.date_trunc("minute", Job.posted_at)
    stored = dict((await session.execute(
        select(minute, func.count())
        .where(Job.source == "adzuna", Job.url.like("%/land/ad/%"), minute.in_(list(by_minute)))
        .group_by(minute)
    )).all())
    return {
        job.dedup_hash
        for at, jobs in by_minute.items()
        if len(jobs) + stored.get(at, 0) >= BULK_FEED_MIN_PER_MINUTE
        for job in jobs
    }


def _normalise_posted_at(value: datetime | None) -> datetime | None:
    """Return a UTC-naive timestamp suitable for ``TIMESTAMP WITHOUT TIME ZONE``.

    Source APIs mix naive values with ISO timestamps carrying offsets. Keeping
    an aware value until the bulk insert makes asyncpg reject the entire scan.
    """
    return normalise_posted_at(value)

NEGATIVE_KEYWORDS = [
    "ausbildung", "student", "praktikum", "azubi", "trainee",
    "werkstudent", "junior", "duales studium",
    "specialist", "analyst", "coordinator", "assistant", "clerk",
    "sachbearbeiter", "referent", "mitarbeiter", "fachkraft",
    "dispatcher", "planner",
    "merchandiser", "account executive", "founding",
    # Brazilian Portuguese junior / operational titles
    "analista", "coordenador", "coordenadora", "assistente",
    "estagiário", "estagiario", "estágio", "estagio", "aprendiz",
    "auxiliar", "operador", "operadora", "recepcionista",
    "técnico", "tecnico", "supervisor", "júnior", " jr", "jr ",
    "comprador", "compradora", "planejador", "planejadora",
    # Brazilian Portuguese commercial / business-development titles
    "executivo de negócios", "executivo de negocios",
    "gerente comercial", "gerente de vendas", "key account",
]

INTERN_TITLE_PATTERN = re.compile(r"\bintern(?:ship)?s?\b", re.IGNORECASE)

# Foreign language requirements (not EN/DE) → reject
FOREIGN_LANG_REQUIRED = [
    "langue requise", "français courant", "francais courant",
    "courant français", "courant francais",
    "maîtrise du français", "french: native", "french required",
    "français - courant", "francais - courant",
    "español requerido", "spanish required",
    "italiano richiesto", "italian required",
    "polski wymagany", "polish required",
    # Portuguese content is allowed; only explicit advanced/native
    # requirements are rejected.
    "português fluente", "portugues fluente",
    "fluência em português", "fluencia em portugues",
    "português nativo", "portugues nativo",
    "português obrigatório", "portugues obrigatorio",
    "português avançado", "portugues avancado",
    "portuguese required", "native portuguese",
]

# Phrases in title or description that indicate restricted positions
EXCLUSION_PHRASES = [
    "schwerbehindert",
    "schwerbehinderung",
    "ausschließlich für schwerbehinderte",
    "ausschliesslich für schwerbehinderte",
    "exclusively for severely disabled",
    "тяжелыми формами инвалидности",
    "gleichgestellte",
    "nur für schwerbehinderte",
]

# German C1+ / native required — auto-reject (candidate has B1)
GERMAN_C1_REQUIRED = [
    # German level markers
    "deutsch c1", "deutsch c2", "german c1", "german c2",
    "deutschkenntnisse c1", "deutschkenntnisse c2",
    # Verhandlungssicher / fluent
    "verhandlungssicheres deutsch", "verhandlungssicher deutsch",
    "verhandlungssichere deutschkenntnisse",
    # Native
    "deutsch als muttersprache", "deutsch muttersprachlich",
    "muttersprachliche deutschkenntnisse", "muttersprachliches deutsch",
    "deutsch auf muttersprachniveau",
    # Fließend
    "fließende deutschkenntnisse", "fliessende deutschkenntnisse",
    "fließend deutsch", "fliessend deutsch",
    "fließendes deutsch", "fließend in deutsch",
    # Perfekt / sehr gut
    "perfekte deutschkenntnisse", "perfektes deutsch",
    "sehr gute deutschkenntnisse", "sehr guten deutschkenntnissen",
    "exzellente deutschkenntnisse",
    # English versions
    "german native", "native german", "native-level german",
    "fluent german", "fluent in german", "german fluency",
    "fluency in german", "proficient in german",
    "german & english fluency", "german and english fluency",
    "fluent in both german and english",
    "business fluent german", "business-fluent german",
    # Combined patterns
    "german (native", "german (fluent", "german (c1", "german (c2",
    "deutsch (verhandlungssicher", "deutsch (fließend",
    "deutsch (muttersprachlich", "deutsch (c1", "deutsch (c2",
    # Proficiency patterns
    "proficiency in written and spoken german",
    "proficiency in german and english",
    "proficient in german and english",
    "written and spoken german",
    "german and english required",
    "german language skills required",
    "strong german language",
    "excellent german",
    # German compound patterns (Deutsch- und Englischkenntnisse)
    "verhandlungssichere deutsch- und englischkenntnisse",
    "verhandlungssichere deutsch und englischkenntnisse",
    "deutsch- und englischkenntnisse in wort und schrift",
    "deutschkenntnisse in wort und schrift",
    "deutsch in wort und schrift",
    "mindestens c1 deutsch",
    # Additional patterns that slip through
    "sehr gute deutsch- und englischkenntnisse",
    "sehr gute deutsch und englischkenntnisse",
    "gute deutschkenntnisse",
    "gute deutsch- und englischkenntnisse",
    "sichere deutschkenntnisse",
    "german: business fluency",
    "german business fluency",
    "german language: fluent",
    "german language: business",
    "german language proficiency",
    "advanced german",
    "german is highly preferred",
    "german: business fluency is highly preferred",
]


class JobAggregator:
    def __init__(self, sources: list[JobSource]):
        self.sources = sources
        self.last_stats: dict = {}

    SOURCE_TIMEOUT = 120   # default timeout per source
    # JobSpy scrapes LinkedIn + Indeed sequentially; needs more time for many queries.
    # Adzuna: 40 combos × 2 pages with concurrency 4 + 0.4s pacing ≈ 20-40s, but
    # give headroom for slow API responses under load.
    SOURCE_TIMEOUT_OVERRIDES: dict[str, int] = {"jobspy": 240, "adzuna": 180}

    async def _search_source(self, source: JobSource, params: SearchParams):
        """Run one source with a hard timeout so a hung source can't block the scan."""
        timeout = self.SOURCE_TIMEOUT_OVERRIDES.get(source.source_name, self.SOURCE_TIMEOUT)
        try:
            return await asyncio.wait_for(source.search(params), timeout=timeout)
        except TimeoutError:
            raise TimeoutError(
                f"{source.source_name} timed out after {timeout}s"
            )

    async def search(self, params: SearchParams, session: AsyncSession) -> list[Job]:
        # Filter out admin-disabled sources (env DISABLED_SOURCES, comma-sep
        # source_name values). Lets us turn off e.g. arbeitsagentur without
        # touching the scheduler's source list.
        disabled = {s.strip().lower() for s in settings.disabled_sources.split(",") if s.strip()}
        active_sources = [s for s in self.sources if s.source_name.lower() not in disabled]
        if disabled:
            logger.info("Aggregator: %d source(s) disabled via config: %s", len(self.sources) - len(active_sources), ", ".join(sorted(disabled)))

        tasks = [self._search_source(source, params) for source in active_sources]
        all_results = await asyncio.gather(*tasks, return_exceptions=True)

        raw_jobs: list[RawJob] = []
        source_stats: list[dict] = []
        for i, result in enumerate(all_results):
            source_name = active_sources[i].source_name
            if isinstance(result, Exception):
                logger.error("Source %s failed: %s", source_name, result)
                source_stats.append(
                    {
                        "source": source_name,
                        "status": "error",
                        "raw_count": 0,
                        "error": str(result)[:200],
                    }
                )
                continue
            stat: dict = {
                "source": source_name,
                "status": "ok",
                "raw_count": len(result),
            }
            # Include API request count if the source tracked it (e.g. Jooble budget)
            src_obj = active_sources[i]
            if hasattr(src_obj, "_last_request_count"):
                stat["api_requests"] = src_obj._last_request_count
            source_stats.append(stat)
            raw_jobs.extend(result)

        logger.info("Aggregated %d raw jobs from %d sources", len(raw_jobs), len(active_sources))

        # Pass 1 — exact dedup by title + company + country + location.
        seen_hashes: set[str] = set()
        unique: list[RawJob] = []
        for job in raw_jobs:
            if job.dedup_hash not in seen_hashes:
                seen_hashes.add(job.dedup_hash)
                unique.append(job)

        logger.info("After exact dedup: %d unique jobs", len(unique))

        # Pass 2 — fuzzy dedup: same normalised title + company-name subset match
        # Handles "Heraeus" vs "Heraeus Quarzglas GmbH & Co. KG HRdirekt" and
        # the same job posted on Indeed + LinkedIn + Arbeitsagentur simultaneously.
        # Title equality is mandatory, so partition candidates by normalized
        # title instead of making millions of guaranteed-false comparisons.
        fuzzy_deduped, fuzzy_comparisons = _fuzzy_deduplicate(unique)

        removed = len(unique) - len(fuzzy_deduped)
        if removed:
            logger.info(
                "After fuzzy dedup: %d jobs (removed %d near-duplicates, %d candidate comparisons)",
                len(fuzzy_deduped),
                removed,
                fuzzy_comparisons,
            )
        unique = fuzzy_deduped

        # Filter with stats. Some sources leak tz-aware datetimes from upstream
        # ISO strings. Normalise the RawJob itself so both the comparison and
        # the later PostgreSQL bulk insert receive a UTC-naive value.
        cutoff = datetime.now() - timedelta(days=params.max_age_days)
        # Non-European regions the users explicitly opted into via profile
        # countries — activates their markers in the location filter.
        extra_countries = frozenset(
            c.lower() for c in params.countries if c.lower() in REGION_MARKERS
        )
        filtered: list[RawJob] = []
        rejected_negative = 0
        rejected_old = 0
        rejected_location = 0
        for job in unique:
            if _is_negative(job, params.queries):
                rejected_negative += 1
                continue
            job.posted_at = _normalise_posted_at(job.posted_at)
            posted = job.posted_at
            if posted is not None and posted < cutoff:
                rejected_old += 1
                continue
            if _is_wrong_location(job, extra_countries):
                rejected_location += 1
                continue
            filtered.append(job)
            # Log jobs that PASSED location filter for debugging
            if job.location and not any(m in (job.location or "").lower() for m in DACH_MARKERS):
                logger.debug("Location passed (no DACH marker): '%s' — %s @ %s", job.location, job.title, job.company_name)

        # Preserve freshness from the moment a provider response enters the
        # pipeline.  This ordering feeds the immediate AI scorer and avoids a
        # source returning an older page ahead of a newer posting.
        filtered.sort(key=lambda job: job.posted_at or datetime.min, reverse=True)

        logger.info(
            "After filter: %d jobs (rejected: %d negative/german, %d old, %d wrong location)",
            len(filtered), rejected_negative, rejected_old, rejected_location,
        )
        self.last_stats = {
            "raw_count": len(raw_jobs),
            "unique_count": len(unique),
            "fuzzy_removed": removed,
            "fuzzy_comparisons": fuzzy_comparisons,
            "filtered_count": len(filtered),
            "rejected_negative": rejected_negative,
            "rejected_old": rejected_old,
            "rejected_location": rejected_location,
            "sources": source_stats,
        }

        # Bulk upsert on a FRESH session. Why a new session: the caller's
        # session has been holding a checked-out connection unused since the
        # very first user-query (~3 minutes ago, while scrapers ran). asyncpg
        # in that idle window can be reaped by Postgres or by docker-network
        # TCP timeouts even with pool_pre_ping=True. Opening a new session
        # forces a fresh checkout — the pool re-validates and we never touch
        # the stale connection.
        #
        # Implementation: pass dedup hashes through Python, do all writes on
        # the new session, then re-attach to the caller's session via merge()
        # so callers continue to use ORM-tracked instances.
        UPSERT_CHUNK = 400

        async def _fetch_chunked(s, hashes: list[str]) -> dict[str, Job]:
            out: dict[str, Job] = {}
            for i in range(0, len(hashes), UPSERT_CHUNK):
                chunk = hashes[i : i + UPSERT_CHUNK]
                q = await s.execute(select(Job).where(Job.dedup_hash.in_(chunk)))
                for j in q.scalars().all():
                    out[j.dedup_hash] = j
            return out

        all_hashes = [r.dedup_hash for r in filtered]
        # Detached snapshots — keys we'll re-merge into the caller's session.
        upserted_hashes: list[str] = []

        async with async_session() as wsession:
            existing_by_hash = await _fetch_chunked(wsession, all_hashes) if all_hashes else {}
            reposts = await _suppress_reposts(
                wsession, [r for r in filtered if r.dedup_hash not in existing_by_hash]
            )
            if reposts:
                logger.info("Re-posts of known vacancies skipped: %d", len(reposts))
                filtered = [r for r in filtered if r.dedup_hash not in reposts]
            bulk_feed = await _bulk_feed_hashes(
                wsession, [r for r in filtered if r.dedup_hash not in existing_by_hash]
            )
            if bulk_feed:
                logger.warning("Bulk feed dump stored as suppressed: %d click-outs", len(bulk_feed))

            new_rows = [
                {
                    "external_id": r.external_id,
                    "source": r.source,
                    "title": r.title,
                    "company_name": r.company_name,
                    "location": r.location,
                    "country": _normalise_country(r.country),
                    "description": r.description,
                    "salary_min": r.salary_min,
                    "salary_max": r.salary_max,
                    "salary_currency": r.salary_currency,
                    "url": r.url,
                    "is_remote": r.is_remote,
                    "posted_at": r.posted_at,
                    "raw_data": r.raw_data,
                    "dedup_hash": r.dedup_hash,
                    "url_status": URL_STATUS_SUPPRESSED if r.dedup_hash in bulk_feed else None,
                }
                for r in filtered
                if r.dedup_hash not in existing_by_hash
            ]

            if new_rows:
                for i in range(0, len(new_rows), UPSERT_CHUNK):
                    chunk = new_rows[i : i + UPSERT_CHUNK]
                    stmt = pg_insert(Job).values(chunk).on_conflict_do_nothing(
                        index_elements=["dedup_hash"]
                    )
                    await wsession.execute(stmt)
                await wsession.commit()

            upserted_hashes = [r.dedup_hash for r in filtered]

        # Re-fetch via the caller's session so the returned ORM instances are
        # bound to it (matches old contract). NOTE: we do NOT probe/rollback
        # the caller's session here — that would expire all ORM state and
        # trigger sync lazy-loads on previously-loaded relationships
        # (e.g. user.profile in _background_scan), causing MissingGreenlet.
        # If the caller's connection died during the long scrape, the next
        # execute() will surface that and the caller can recover on its own.
        if upserted_hashes:
            existing_by_hash = await _fetch_chunked(session, upserted_hashes)
        else:
            existing_by_hash = {}

        # Preserve original ordering (caller relies on filtered[] order)
        db_jobs: list[Job] = [
            existing_by_hash[r.dedup_hash]
            for r in filtered
            if r.dedup_hash in existing_by_hash
            and existing_by_hash[r.dedup_hash].url_status != URL_STATUS_SUPPRESSED
        ]
        # Sort: newest first
        db_jobs.sort(
            key=lambda job: (job.posted_at or job.scraped_at or datetime.min, job.id or 0),
            reverse=True,
        )
        return db_jobs


US_STATE_ABBREVS = [
    ", al", ", ak", ", az", ", ar", ", ca", ", co", ", ct", ", de", ", fl",
    ", ga", ", hi", ", id", ", il", ", in", ", ia", ", ks", ", ky", ", la",
    ", me", ", md", ", ma", ", mi", ", mn", ", ms", ", mo", ", mt", ", ne",
    ", nv", ", nh", ", nj", ", nm", ", ny", ", nc", ", nd", ", oh", ", ok",
    ", or", ", pa", ", ri", ", sc", ", sd", ", tn", ", tx", ", ut", ", vt",
    ", va", ", wa", ", wv", ", wi", ", wy",
]

US_STATE_NAMES = [
    "alabama", "alaska", "arizona", "arkansas", "california", "colorado",
    "connecticut", "delaware", "florida", "georgia", "hawaii", "idaho",
    "illinois", "indiana", "iowa", "kansas", "kentucky", "louisiana",
    "maine", "maryland", "massachusetts", "michigan", "minnesota",
    "mississippi", "missouri", "montana", "nebraska", "nevada",
    "new hampshire", "new jersey", "new mexico", "new york", "north carolina",
    "north dakota", "ohio", "oklahoma", "oregon", "pennsylvania",
    "rhode island", "south carolina", "south dakota", "tennessee", "texas",
    "utah", "vermont", "virginia", "washington", "west virginia",
    "wisconsin", "wyoming",
]

US_KEYWORDS = [
    "united states", "usa", ", us",
    "greater chicago", "chicago metropolitan", "chicago area",
    "greater new york", "greater los angeles", "greater boston",
    "greater seattle", "greater denver", "san francisco bay",
    "silicon valley", "wall street", "bay area",
    "greater philadelphia", "greater atlanta", "greater dallas", "greater washington",
    "greater miami", "greater phoenix", "greater minneapolis", "greater st. louis",
    "greater detroit", "greater pittsburgh", "greater cleveland", "greater baltimore",
    "greater salt lake", "greater memphis", "greater richmond", "greater louisville",
    # Russian — LinkedIn returns locations in Russian
    "соединенные штаты", "соединённые штаты", "сша",
    "агломерация", # "Агломерация Нью-Йорка", "Агломерация Чикаго" etc.
]

# Russian city/country names from LinkedIn
NON_DACH_RUSSIAN = [
    # US cities in Russian
    "нью-йорк", "чикаго", "лос-анджелес", "сан-франциско", "бостон",
    "сиэтл", "денвер", "остин", "майами", "хьюстон", "даллас",
    "атланта", "финикс", "портленд", "филадельфия", "детройт",
    "миннеаполис", "сан-диего", "сан-хосе", "шарлотт", "нэшвилл",
    "колумбус", "индианаполис", "питтсбург", "цинциннати",
    "канзас-сити", "тампа", "орландо", "балтимор", "сакраменто",
    "кливленд", "новый орлеан",
    # Other global hubs (Asia/Americas/Oceania)
    "сингапур", "токио", "шанхай", "пекин", "сеул",
    "сидней", "мельбурн", "торонто", "ванкувер", "монреаль",
    "дубай",
]

NON_DACH_CITIES = [
    # US cities (extended)
    "new york", "san francisco", "los angeles", "chicago", "boston",
    "seattle", "denver", "austin", "miami", "houston", "dallas",
    "atlanta", "phoenix", "portland", "philadelphia", "detroit",
    "minneapolis", "san diego", "san jose", "charlotte", "nashville",
    "columbus", "indianapolis", "jacksonville", "raleigh", "pittsburgh",
    "cincinnati", "kansas city", "salt lake", "tampa", "orlando",
    "st. louis", "st louis", "baltimore", "sacramento", "milwaukee",
    "oklahoma", "richmond", "memphis", "louisville", "hartford",
    "tucson", "fresno", "mesa", "omaha", "tulsa", "arlington",
    "new orleans", "cleveland", "honolulu", "anchorage", "boise",
    "des moines", "little rock", "birmingham", "spokane", "rochester",
    "grand rapids", "knoxville", "chattanooga", "greensboro",
    # Canada cities & provinces
    "toronto", "vancouver", "montreal", "calgary", "edmonton",
    "ottawa", "winnipeg", "quebec city", "halifax", "victoria",
    "ontario", "british columbia", "alberta", "manitoba", "quebec",
    "nova scotia", "new brunswick", "saskatchewan",
    # UK — removed (now in ALLOWED_COUNTRIES + DACH_MARKERS)
    # "london", "manchester", etc. → user has UK in target countries
    # Asia
    "singapore", "tokyo", "shanghai", "beijing", "seoul",
    "mumbai", "bangalore", "dubai", "hong kong", "kuala lumpur", "taipei", "jakarta", "bangkok",
    "manila", "hanoi", "ho chi minh",
    # Other
    "sydney", "melbourne", "são paulo", "abu dhabi", "riyadh", "doha",
    "mexico city", "buenos aires", "bogota", "lima", "santiago",
    "cape town", "johannesburg", "nairobi", "lagos",
]

# European locations — if these appear in job text, job is considered valid
DACH_MARKERS = [
    # DACH
    "germany", "deutschland", "austria", "österreich", "oesterreich",
    "netherlands", "nederland", "schweiz", "switzerland",
    "berlin", "munich", "münchen", "muenchen",
    "hamburg", "frankfurt", "düsseldorf", "duesseldorf", "cologne", "köln", "koeln",
    "stuttgart", "leipzig", "dresden", "hannover", "nürnberg", "nuernberg",
    "dortmund", "essen", "bremen", "bonn", "mannheim", "karlsruhe",
    "augsburg", "wiesbaden", "braunschweig", "freiburg", "erfurt",
    "rostock", "kassel", "halle", "magdeburg", "chemnitz", "potsdam",
    "vienna", "wien", "graz", "salzburg", "linz", "innsbruck",
    "amsterdam", "rotterdam", "den haag", "utrecht", "eindhoven",
    # Belgium
    "belgium", "belgien", "bruxelles", "brussels", "brüssel", "antwerp",
    "antwerpen", "gent", "ghent", "leuven", "liège", "liege",
    # CEE (Slovenia, Slovakia, Romania, Hungary)
    "slovenia", "slowenien", "ljubljana", "maribor",
    "slovakia", "slowakei", "bratislava", "kosice", "košice",
    "romania", "rumänien", "bucharest", "cluj", "timisoara", "iasi", "constanta",
    "hungary", "ungarn", "budapest", "debrecen", "miskolc", "pecs",
    # Poland
    "poland", "polen", "warszawa", "warsaw", "krakow", "kraków", "wroclaw", "wrocław",
    "gdansk", "gdańsk", "poznan", "poznań", "lodz", "łódź", "katowice",
    "szczecin", "bydgoszcz", "lublin", "białystok", "gdynia", "silesia",
    # Czech Republic
    "czech", "tschechien", "czechia", "prague", "praha", "brno", "ostrava",
    "plzen", "plzeň", "olomouc", "liberec", "hradec kralove",
    # Western Europe (for user-expanded target countries)
    "france", "frankreich", "paris", "lyon", "marseille", "toulouse",
    "lille", "bordeaux", "nantes", "strasbourg", "nice",
    "spain", "spanien", "madrid", "barcelona", "valencia", "seville", "bilbao",
    "italy", "italien", "milan", "milano", "rome", "roma", "turin", "torino",
    "florence", "firenze", "naples", "napoli", "bologna", "genova",
    "portugal", "lissabon", "lisbon", "porto", "braga", "faro",
    "ireland", "irland", "dublin", "cork", "galway",
    "denmark", "dänemark", "copenhagen", "københavn", "aarhus",
    "sweden", "schweden", "stockholm", "gothenburg", "göteborg", "malmö",
    "norway", "norwegen", "oslo", "bergen", "trondheim",
    "finland", "finnland", "helsinki", "tampere", "turku",
    "uk", "united kingdom", "england", "scotland", "wales",
    "london", "manchester", "edinburgh", "glasgow", "leeds", "bristol",
    "liverpool", "cambridge", "oxford",
    "luxembourg", "luxemburg",
    # Russian DACH names (LinkedIn)
    "германия", "берлин", "мюнхен", "гамбург", "франкфурт",
    "штутгарт", "дюссельдорф", "кёльн", "лейпциг", "дрезден",
    "ганновер", "нюрнберг", "бремен", "бонн", "дортмунд",
    "австрия", "вена", "грац", "зальцбург",
    "нидерланды", "амстердам", "роттердам", "гаага", "утрехт",
    "словения", "любляна", "словакия", "братислава",
    "румыния", "бухарест", "венгрия", "будапешт",
    "польша", "варшава", "краков", "вроцлав", "гданьск",
    "чехия", "прага", "брно",
    "франция", "париж", "испания", "мадрид", "барселона",
    "италия", "милан", "рим", "португалия", "лиссабон",
    "швеция", "стокгольм", "норвегия", "осло", "дания", "копенгаген",
    "финляндия", "хельсинки", "ирландия", "дублин",
    "великобритания", "лондон", "манчестер",
]

def _normalise_country(value: str | None) -> str | None:
    """Coerce ``Job.country`` to a stable ISO-3166 alpha-2 lowercase code.

    Each source records country differently — Adzuna upper-cases ("DE"),
    Arbeitsagentur lower-cases ("de"), Remotive writes "Remote" (not a
    country at all), Jooble passes whatever the upstream API returned.
    Without a single normalisation point ``GROUP BY country`` produces
    duplicate dropdown rows on the frontend.

    Returns ``None`` for empty/garbage values so non-ISO labels don't leak
    into the country filter. Out-of-set codes (US/CA picked up via location
    rather than source tagging) are kept lowercase but not pinned to
    ALLOWED_COUNTRIES — the wrong-location filter will reject them downstream.
    """
    if not value:
        return None
    code = value.strip().lower()
    if len(code) != 2 or not code.isalpha():
        return None
    return code


# All European country codes we're willing to index jobs for
ALLOWED_COUNTRIES = {
    "de", "at", "nl", "ch", "be",           # DACH + NL + BE
    "si", "sk", "ro", "hu",                  # CEE (original)
    "pl", "cz",                              # Poland, Czech Republic
    "fr", "es", "it", "pt",                  # Southern/Western Europe
    "gb", "uk", "ie",                        # British Isles
    "dk", "se", "no", "fi",                  # Nordics
    "lu",                                    # Luxembourg
}

# Opt-in non-European regions (Gulf / Oceania / SEA). A country here is only
# active when it appears in a user's preferred_countries — then its markers
# work like DACH_MARKERS (location match → allow) and its cities are excused
# from the NON_DACH_CITIES blacklist. Europe-only users keep the old strict
# filter unchanged.
REGION_MARKERS: dict[str, list[str]] = {
    "ae": ["united arab emirates", "uae", "dubai", "abu dhabi", "sharjah", "emirates"],
    "sa": ["saudi arabia", "riyadh", "jeddah", "neom"],
    "qa": ["qatar", "doha"],
    "au": ["australia", "sydney", "melbourne", "brisbane", "perth", "adelaide", "canberra"],
    "nz": ["new zealand", "auckland", "wellington", "christchurch"],
    "id": ["indonesia", "jakarta", "surabaya", "bandung", "bali"],
    "sg": ["singapore"],
    "br": [
        "brazil", "brasil", "são paulo", "sao paulo", "campinas",
        "barueri", "rio de janeiro", "belo horizonte", "curitiba",
        "porto alegre", "joinville", "recife", "salvador", "manaus",
        "goiânia", "goiania",
    ],
    # Whitelist market: only listed employers pass (app/markets/korea.py).
    "kr": list(korea.LOCATION_MARKERS),
}


def _is_wrong_location(job: RawJob, extra_countries: frozenset[str] = frozenset()) -> bool:
    """Filter out jobs outside the target region (Europe + opted-in extras).

    Key insight: LinkedIn via JobSpy often returns location=None and country="DE"
    (search param, not actual country). So we MUST check description text and
    REQUIRE a region marker if location is empty.

    ``extra_countries`` — non-European codes from users' preferred_countries
    (subset of REGION_MARKERS keys). Their markers act like DACH_MARKERS and
    their cities are excluded from the blacklist for this run.
    """
    # If the source tagged the job with an allowed country code → allow immediately
    if job.country and job.country.lower() in ALLOWED_COUNTRIES | extra_countries:
        return False

    # Hard block: if the source explicitly tagged the job as US or CA country,
    # reject immediately — no location text analysis needed.
    if job.country and job.country.lower() in {"us", "ca"}:
        return True

    extra_markers = [m for c in extra_countries for m in REGION_MARKERS.get(c, [])]
    extra_marker_set = set(extra_markers)
    # Cities of opted-in regions must not count against the job.
    blocked_cities = [c for c in NON_DACH_CITIES if c not in extra_marker_set]

    location_lower = (job.location or "").lower()
    title_lower = job.title.lower()
    desc_lower = (job.description or "").lower()
    url_lower = (job.url or "").lower()
    all_text = f"{location_lower} {title_lower} {desc_lower} {url_lower}"

    has_region = any(m in all_text for m in DACH_MARKERS) or any(
        m in all_text for m in extra_markers
    )

    # If location explicitly mentions an allowed region → allow
    if location_lower and (
        any(m in location_lower for m in DACH_MARKERS)
        or any(m in location_lower for m in extra_markers)
    ):
        return False

    # --- Blacklist checks (location field) ---
    if location_lower:
        if any(us in location_lower for us in US_STATE_ABBREVS):
            return True
        if any(state in location_lower for state in US_STATE_NAMES):
            return True
        if any(kw in location_lower for kw in US_KEYWORDS):
            return True
        if any(city in location_lower for city in blocked_cities):
            return True
        if any(city in location_lower for city in NON_DACH_RUSSIAN):
            return True

    # --- Blacklist checks (description + title) ---
    if any(kw in all_text for kw in US_KEYWORDS):
        if not has_region:
            return True
    if any(state in desc_lower for state in US_STATE_NAMES):
        if not has_region:
            return True
    if any(city in desc_lower for city in blocked_cities):
        if not has_region:
            return True
    if any(city in all_text for city in NON_DACH_RUSSIAN):
        if not has_region:
            return True

    # Relaxed location check: if no location provided, we pass it to AI
    # US_KEYWORDS blacklist will catch the most obvious US spam.

    return False


def _is_negative(job: RawJob, queries: list[str] | tuple[str, ...] = ()) -> bool:
    title_lower = job.title.lower()
    desc_lower = (job.description or "").lower()
    text = f"{title_lower} {desc_lower}"
    queries_text_lower = " ".join(str(q).lower() for q in (queries or ()) if q)
    if INTERN_TITLE_PATTERN.search(title_lower) and not INTERN_TITLE_PATTERN.search(queries_text_lower):
        return True
    if any(kw in title_lower and kw not in queries_text_lower for kw in NEGATIVE_KEYWORDS):
        return True
    if any(phrase in text for phrase in EXCLUSION_PHRASES):
        return True
    if any(phrase in text for phrase in GERMAN_C1_REQUIRED):
        return True
    # Foreign language required (not EN/DE)
    if any(phrase in desc_lower for phrase in FOREIGN_LANG_REQUIRED):
        return True
    return False

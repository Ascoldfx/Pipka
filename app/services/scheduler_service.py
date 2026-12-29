from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timedelta

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from sqlalchemy import delete, func, or_, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.bot.formatters import format_job_card
from app.bot.keyboards import job_actions
from app.config import settings
from app.database import async_session
from app.models.application import Application
from app.models.job import Job, JobScore
from app.models.user import User, UserProfile
from app.scoring.profile_hash import compute_profile_hash, valid_score_model_versions
from app.scoring.rules import focus_rank, matches_explicit_target_title, pre_filter
from app.services.backup_service import run_backup, verify_latest_backup_restore
from app.services.billing_service import has_unlimited_credits
from app.services.ops_service import record_ops_event
from app.services.tracker_service import (
    get_hidden_dedup_hashes,
    get_hidden_job_identities,
    get_hidden_job_ids,
    matches_hidden_job_identity,
)
from app.services.user_scope_service import (
    build_user_search_plans,
    merge_user_search_plans,
    profile_target_countries,
    rotate_items,
)
from app.sources import (
    AdzunaSource,
    ArbeitnowSource,
    ArbeitsagenturSource,
    BerlinStartupJobsSource,
    BuiltInSource,
    GreenhouseSource,
    GupyFeedSource,
    JobSpySource,
    JoobleSource,
    RemotiveSource,
    WatchlistSource,
    WTTJSource,
    XingSource,
)
from app.sources.aggregator import JobAggregator
from app.sources.base import SearchParams

logger = logging.getLogger(__name__)
scheduler = AsyncIOScheduler()
_scan_lock = asyncio.Lock()
_search_round_robin_offset = 0
_backfill_round_robin_offset = 0

TOP_SCORE_THRESHOLD = 80  # Push to Telegram if score >= this


def is_scan_running() -> bool:
    return _scan_lock.locked()


def start_scheduler(bot_app):
    """Start background job scanner and cleanup tasks."""
    # The lock in _background_scan prevents overlap if one source is slow.
    scheduler.add_job(
        _background_scan,
        "interval",
        minutes=settings.scan_interval_minutes,
        args=[bot_app],
        id="background_scan",
        replace_existing=True,
    )
    # Run 30 seconds after startup (give time for everything to init)
    scheduler.add_job(
        _background_scan,
        "date",
        run_date=datetime.now() + timedelta(seconds=30),
        args=[bot_app],
        id="startup_scan",
        replace_existing=True,
    )
    # Daily cleanup at 03:00 UTC — delete jobs older than job_max_age_days
    scheduler.add_job(
        _cleanup_old_jobs,
        "cron",
        hour=3,
        minute=0,
        id="daily_cleanup",
        replace_existing=True,
    )
    # Daily DB backup at 02:30 UTC — pg_dump → gzip → local + optional B2
    scheduler.add_job(
        _daily_backup,
        "cron",
        hour=2,
        minute=30,
        id="daily_backup",
        replace_existing=True,
    )
    # Weekly proof that the newest dump can actually be restored. Runs after
    # Sunday's daily backup and always removes the disposable database.
    scheduler.add_job(
        _weekly_backup_restore_check,
        "cron",
        day_of_week="sun",
        hour=3,
        minute=30,
        id="weekly_backup_restore_check",
        replace_existing=True,
    )
    # Backfill scorer: every 2 hours — score existing unscored jobs for each user
    scheduler.add_job(
        _backfill_score,
        "interval",
        hours=2,
        id="backfill_score",
        replace_existing=True,
    )
    # Semantic indexer: fills missing job/profile embeddings in small batches.
    scheduler.add_job(
        _embed_index,
        "interval",
        hours=settings.embedding_index_interval_hours,
        id="embed_index",
        replace_existing=True,
    )
    scheduler.add_job(
        _embed_index,
        "date",
        run_date=datetime.now() + timedelta(seconds=90),
        id="embed_index_startup",
        replace_existing=True,
    )
    # NVIDIA has a separate embedding quota. When a meaningful backlog forms,
    # drain it every 30 minutes; once it is <=100, leave only the normal
    # two-hour job to pick up fresh vacancies and profile changes.
    if settings.embedding_provider.lower() == "nvidia":
        scheduler.add_job(
            _embed_index,
            "interval",
            minutes=settings.embedding_burst_interval_minutes,
            kwargs={"min_pending_jobs": settings.embedding_burst_queue_threshold},
            id="embed_index_burst",
            replace_existing=True,
        )
    # Optional NVIDIA idle rescorer. NVIDIA remains available as the automatic
    # backfill fallback even when this periodic refresh job is disabled.
    if settings.nvidia_idle_rescore_enabled:
        scheduler.add_job(
            _nvidia_idle_rescore,
            "interval",
            minutes=30,
            id="nvidia_idle_rescore",
            replace_existing=True,
        )
    # Watchlist scan: every 6 hours — search for jobs at target companies per user
    scheduler.add_job(
        _watchlist_scan,
        "interval",
        hours=6,
        args=[bot_app],
        id="watchlist_scan",
        replace_existing=True,
    )
    # URL liveness check: daily at 04:00 UTC — HEAD-ping job postings to flag
    # closed listings. See app/services/url_checker.py.
    scheduler.add_job(
        _check_job_urls,
        "cron",
        hour=4,
        minute=0,
        id="check_job_urls",
        replace_existing=True,
    )
    scheduler.start()
    logger.info(
        "Background scanner started (every %d minutes, first scan in 30s)",
        settings.scan_interval_minutes,
    )


async def _background_scan(bot_app, trigger: str = "scheduled"):
    """Scan all sources, score only NEW jobs, push top results to Telegram."""
    if _scan_lock.locked():
        # Normal — manual scan still running when scheduled one fires; just skip silently
        logger.info("Skipping %s scan — previous scan still in progress", trigger)
        return

    async with _scan_lock:
        logger.info("Background scan started (%s)", trigger)
        started_at = datetime.now()
        started_perf = time.perf_counter()

        aggregator = JobAggregator(
            [
                AdzunaSource(),
                JobSpySource(),
                ArbeitnowSource(),
                RemotiveSource(),
                ArbeitsagenturSource(),
                XingSource(),
                BerlinStartupJobsSource(),
                WTTJSource(),
                JoobleSource(),
                GupyFeedSource(),
                BuiltInSource(),
                GreenhouseSource(),
            ]
        )


        try:
            async with async_session() as session:
                global _search_round_robin_offset

                # 1. Build an explicit search plan for every configured user.
                # Plans are merged only at the provider boundary so shared API
                # quotas and global vacancy de-duplication remain efficient.
                users_result = await session.execute(
                    select(User)
                    .options(selectinload(User.profile))
                    .where(User.is_active.is_(True))
                    .order_by(User.id)
                )
                users = list(users_result.scalars())
                plans = build_user_search_plans(users)
                scan_start_offset = _search_round_robin_offset
                params = merge_user_search_plans(
                    plans, start_offset=scan_start_offset
                )
                if plans:
                    _search_round_robin_offset = (
                        _search_round_robin_offset + 1
                    ) % len(plans)
                users_by_id = {user.id: user for user in users}
                scoring_users = [
                    users_by_id[plan.user_id]
                    for plan in rotate_items(plans, scan_start_offset)
                ]

                await session.commit()

                # 2. Collect and store jobs (aggregator handles dedup + upsert)
                if params is None:
                    all_jobs = []
                    logger.info("Background scan: no complete active user search plans")
                else:
                    all_jobs = await aggregator.search(params, session)
                    logger.info(
                        "Background scan: %d jobs after %d user plans (%s / %s)",
                        len(all_jobs), len(plans), params.queries, params.countries,
                    )

                user_summaries = []
                for user in scoring_users:
                    try:
                        summary = await _score_and_notify(bot_app, user, all_jobs, session)
                        user_summaries.append(summary)
                    except Exception as e:
                        await session.rollback()
                        logger.error("Background scan failed for user %s: %s", user.telegram_id, e)
                        user_summaries.append(
                            {
                                "user_id": user.id,
                                "telegram_id": user.telegram_id,
                                "eligible_jobs": 0,
                                "scored_jobs": 0,
                                "top_results": 0,
                                "pushed": 0,
                                "error": str(e)[:200],
                            }
                        )

                duration_seconds = round(time.perf_counter() - started_perf, 2)
                await record_ops_event(
                    "scan",
                    "success",
                    source=trigger,
                    message=f"Scan finished in {duration_seconds}s",
                    payload={
                        "started_at": started_at.isoformat(),
                        "duration_seconds": duration_seconds,
                        "query_count": len(params.queries) if params else 0,
                        "country_count": len(params.countries) if params else 0,
                        "search_plans": [
                            {
                                "user_id": plan.user_id,
                                "query_count": len(plan.queries),
                                "countries": list(plan.countries),
                            }
                            for plan in plans
                        ],
                        "db_jobs_after_scan": len(all_jobs),
                        "aggregator": aggregator.last_stats,
                        "users": user_summaries,
                    },
                )
        except Exception as e:
            duration_seconds = round(time.perf_counter() - started_perf, 2)
            await record_ops_event(
                "scan",
                "error",
                source=trigger,
                message=f"Scan failed after {duration_seconds}s: {str(e)[:180]}",
                payload={
                    "started_at": started_at.isoformat(),
                    "duration_seconds": duration_seconds,
                },
            )
            raise

    logger.info("Background scan completed (%s)", trigger)


def _is_hidden_country(job: Job, profile) -> bool:
    """Whether a job is excluded from default feed-style delivery."""
    hidden_countries = {
        str(country).strip().casefold()
        for country in (getattr(profile, "hidden_countries", None) or [])
        if str(country).strip()
    }
    return bool(job.country) and job.country.casefold() in hidden_countries


async def _score_and_notify(bot_app, user: User, all_jobs: list[Job], session):
    """Score new jobs for user, push top ones to Telegram."""
    # Scope "already scored" to rows whose profile_hash exactly matches the
    # current profile and scoring rules. NULL/legacy hashes are stale.
    profile_hash = compute_profile_hash(user.profile)
    scored_result = await session.execute(
        select(JobScore.job_id).where(
            JobScore.user_id == user.id,
            JobScore.profile_hash == profile_hash,
            JobScore.model_version.in_(valid_score_model_versions()),
        )
    )
    already_scored_ids = {row[0] for row in scored_result.fetchall()}

    # Get hidden (applied + rejected)
    hidden_ids = await get_hidden_job_ids(user.id, session)
    hidden_hashes = await get_hidden_dedup_hashes(user.id, session)
    hidden_provider_ids, hidden_urls = await get_hidden_job_identities(user.id, session)

    # Filter to only NEW, unhidden jobs
    new_jobs = []
    for job in all_jobs:
        if job.id in already_scored_ids:
            continue
        if (
            job.id in hidden_ids
            or job.dedup_hash in hidden_hashes
            or matches_hidden_job_identity(job, hidden_provider_ids, hidden_urls)
        ):
            continue
        passed, bucket = pre_filter(job, user.profile)
        if passed and bucket in ("high", "medium"):
            new_jobs.append(job)

    if not new_jobs:
        logger.info("No new jobs to score for user %s", user.telegram_id)
        return {
            "user_id": user.id,
            "telegram_id": user.telegram_id,
            "eligible_jobs": 0,
            "scored_jobs": 0,
            "top_results": 0,
            "pushed": 0,
        }

    if user.credits <= 0 and not has_unlimited_credits(user):
        logger.warning("User %s has 0 credits remaining, skipping AI scoring", user.telegram_id)
        if bot_app and user.telegram_id:
            try:
                await bot_app.bot.send_message(
                    chat_id=user.telegram_id,
                    text=(
                        "⚠️ <b>Баланс кредитов исчерпан!</b>\n\n"
                        "У вас 0 кредитов. Пополните баланс через команду /buy или в дашборде pipka.net, "
                        "чтобы возобновить AI-анализ новых вакансий."
                    ),
                    parse_mode="HTML",
                )
            except Exception as exc:
                logger.debug("Failed to send credit alert to user %s: %s", user.telegram_id, exc)
        return {
            "user_id": user.id,
            "telegram_id": user.telegram_id,
            "eligible_jobs": len(new_jobs),
            "scored_jobs": 0,
            "top_results": 0,
            "pushed": 0,
            "error": "credits_exhausted",
        }

    # Freshness bucket first (today > last days > older), procurement leads
    # within a bucket, then newest first.
    new_jobs.sort(
        key=lambda job: (
            focus_rank(job, user.profile),
            -((job.posted_at or job.scraped_at).timestamp()
              if (job.posted_at or job.scraped_at) else 0.0),
            -(job.id or 0),
        ),
    )
    per_user_batch = settings.max_jobs_per_scoring_batch
    priority_window = new_jobs[:per_user_batch]

    logger.info("Scoring %d new jobs for user %s (credits: %d)", len(new_jobs), user.telegram_id, user.credits)

    # Similarity is a ranking hint, never a rejection. Explicit target-title
    # matches lead even when an embedding is misleading.
    prioritized_jobs, deprioritized = await _semantic_priority_filter(
        session, user, profile_hash, priority_window
    )
    if deprioritized:
        logger.info(
            "Real-time semantic-priority: %d jobs placed after stronger candidates "
            "(cosine < %.2f) for user %s",
            deprioritized, settings.semantic_skip_threshold, user.telegram_id,
        )

    # Low-similarity jobs stay eligible for a later run instead of being
    # permanently marked as scored.
    to_score = prioritized_jobs[:per_user_batch]

    score_fn = _backfill_score_fn()
    logger.info("Using %s for real-time scoring", score_fn.__name__)
    # Real-time scoring runs inside the scan lock: bound any NVIDIA fallback by
    # nvidia_realtime_max_seconds and fail over immediately in the same scan if
    # the Gemini pool returns empty / exhausts mid-run.
    realtime_deadline = time.monotonic() + settings.nvidia_realtime_max_seconds
    scores = await _score_backfill_batch(
        score_fn, to_score, user, session, deadline=realtime_deadline
    )

    if scores and not has_unlimited_credits(user):
        deducted = min(user.credits, len(scores))
        if deducted > 0:
            user.credits -= deducted
            await session.commit()
            logger.info("Deducted %d credits from user %s (remaining: %d)", deducted, user.id, user.credits)

    # Find top results to push. Hidden countries are still collected and
    # scored for an auditable pilot, but must not leak into automatic
    # Telegram delivery (the default web feed applies the same preference).
    top_results = []
    for s in scores:
        if s.score >= TOP_SCORE_THRESHOLD:
            job = next((j for j in to_score if j.id == s.job_id), None)
            if job and not _is_hidden_country(job, user.profile):
                top_results.append((job, s))

    if not top_results:
        logger.info("No top results for user %s (scored %d)", user.telegram_id, len(scores))
        return {
            "user_id": user.id,
            "telegram_id": user.telegram_id,
            "eligible_jobs": len(new_jobs),
            "scored_jobs": len(scores),
            "top_results": 0,
            "pushed": 0,
        }

    # Sort by score desc
    top_results.sort(key=lambda x: x[1].score, reverse=True)

    # Telegram notifications are strictly for the owner account (with telegram_id).
    # Web-only accounts (Google OAuth) receive all matches in the web dashboard.
    if not bot_app or not user.telegram_id:
        return {
            "user_id": user.id,
            "telegram_id": user.telegram_id,
            "eligible_jobs": len(new_jobs),
            "scored_jobs": len(scores),
            "top_results": len(top_results),
            "pushed": 0,
        }

    # Push to Telegram. ``Forbidden`` from python-telegram-bot means the
    # user blocked the bot or deleted the chat — there's no point retrying
    # for the next 6 weeks of scans. Detach by clearing telegram_id and
    # bail; the scoring rows we already wrote stay intact, the user can
    # re-link via /start later.
    from telegram.error import Forbidden  # noqa: PLC0415

    count = len(top_results)
    header = f"🔥 Найдено {count} {'новая топ-вакансия' if count == 1 else 'новых топ-вакансий'}!\n\nАвтоматический скан — только лучшие совпадения (score {TOP_SCORE_THRESHOLD}+)"
    pushed = 0
    try:
        await bot_app.bot.send_message(chat_id=user.telegram_id, text=header)
        for job, score_obj in top_results[:10]:  # Max 10 push notifications
            card = format_job_card(job, score=score_obj.score)
            if score_obj.ai_analysis:
                card += f"\n\n💬 {score_obj.ai_analysis}"
            await bot_app.bot.send_message(
                chat_id=user.telegram_id,
                text=card,
                reply_markup=job_actions(job.id),
            )
            pushed += 1
    except Forbidden:
        logger.warning(
            "Telegram Forbidden for user %s (id=%s) — clearing telegram_id",
            user.telegram_id, user.id,
        )
        user.telegram_id = None
        await session.commit()
        await record_ops_event(
            "telegram_forbidden", "warn",
            source="scheduler",
            message=f"user_id={user.id} cleared telegram_id (user blocked bot)",
        )
        return {
            "user_id": user.id, "telegram_id": None,
            "eligible_jobs": len(new_jobs), "scored_jobs": len(scores),
            "top_results": len(top_results), "pushed": pushed,
        }

    logger.info("Pushed %d top jobs to user %s", pushed, user.telegram_id)
    return {
        "user_id": user.id,
        "telegram_id": user.telegram_id,
        "eligible_jobs": len(new_jobs),
        "scored_jobs": len(scores),
        "top_results": len(top_results),
        "pushed": pushed,
    }


def _backfill_score_fn():
    """Return the appropriate scoring function for backfill.

    Gemini scoring pool (gemini-3.5-flash-lite first, 3.6/3.8/3-flash-preview
    as fallbacks) is preferred while at least one model is ready. Once the
    daily quota is spent (or Google reports quota exhaustion), NVIDIA is the
    automatic batch fallback. NVIDIA's own retry policy is bounded, so a
    provider failure cannot create an endless retry queue.
    """
    if settings.gemini_api_key:
        from app.scoring.gemini_matcher import (  # noqa: PLC0415
            is_gemini_available,
            score_jobs_gemini,
        )
        from app.scoring.profile_hash import gemini_scoring_pool  # noqa: PLC0415
        if is_gemini_available():
            logger.debug(
                "Backfill scorer: Gemini batch scoring (pool=%s)",
                ",".join(m for m, _ in gemini_scoring_pool()),
            )
            return score_jobs_gemini

    logger.debug("Backfill scorer: using NVIDIA (%s)", settings.nvidia_model)
    from app.scoring.nvidia_matcher import score_jobs_nvidia  # noqa: PLC0415
    return score_jobs_nvidia


def _backfill_budget(score_fn) -> tuple[int, bool]:
    """Return ``(jobs per user this run, nvidia_mode)`` for the active backend.

    Gemini batches are sized to its daily *request* quota (one request per
    batch). NVIDIA scores one job per request on a separate quota, so a
    Gemini-sized batch left it idle for most of the two-hour interval.
    """
    gemini_sized = min(settings.max_jobs_per_scoring_batch, settings.backfill_ai_jobs_per_run)
    name = getattr(score_fn, "__name__", "")
    if name == "score_jobs_nvidia":
        return settings.nvidia_backfill_jobs_per_run, True
    if name == "score_jobs_gemini" and settings.nvidia_api_key:
        from app.scoring.gemini_matcher import is_gemini_available  # noqa: PLC0415

        if not is_gemini_available():
            return settings.nvidia_backfill_jobs_per_run, True
    return gemini_sized, False


async def _score_backfill_chunks(
    score_fn, jobs: list[Job], user: User, session: AsyncSession, deadline: float | None
):
    """Score in batch-sized chunks; in NVIDIA mode stop at the run deadline.

    Each NVIDIA job is committed as it is scored, so stopping early only
    defers the remaining jobs to the next run.
    """
    if deadline is None:
        return await _score_backfill_batch(score_fn, jobs, user, session)
    step = max(1, settings.max_jobs_per_scoring_batch)
    for start in range(0, len(jobs), step):
        if time.monotonic() >= deadline:
            logger.info(
                "Backfill NVIDIA time budget reached after %d/%d jobs for user %s",
                start, len(jobs), user.id,
            )
            return
        await _score_backfill_batch(score_fn, jobs[start : start + step], user, session, deadline)


async def _score_backfill_batch(
    score_fn, jobs: list[Job], user: User, session: AsyncSession, deadline: float | None = None
):
    """Score one selected batch and fail over to NVIDIA after Gemini exhausts.

    The Gemini matcher opens its breaker immediately on a quota response.  A
    fallback in the same scheduler run keeps fresh vacancies moving instead of
    waiting for the next two-hour backfill tick (or the next quota reset).
    """
    if score_fn.__name__ == "score_jobs_nvidia":
        # NVIDIA checks the deadline before every single request.
        return await score_fn(jobs, user, session, deadline=deadline)
    if score_fn.__name__ != "score_jobs_gemini":
        return await score_fn(jobs, user, session)

    from app.scoring.gemini_matcher import is_gemini_available  # noqa: PLC0415
    from app.scoring.nvidia_matcher import score_jobs_nvidia  # noqa: PLC0415

    if not is_gemini_available() and settings.nvidia_api_key:
        await record_ops_event(
            "scoring_fallback",
            "success",
            source="nvidia",
            message=f"gemini_breaker_open batch={len(jobs)}",
        )
        return await score_jobs_nvidia(jobs, user, session, deadline=deadline)

    scores = await score_fn(jobs, user, session)
    if (not is_gemini_available() or (not scores and jobs)) and settings.nvidia_api_key:
        await record_ops_event(
            "scoring_fallback",
            "success",
            source="nvidia",
            message=f"gemini_exhausted batch={len(jobs)}",
        )
        return await score_jobs_nvidia(jobs, user, session, deadline=deadline)
    return scores


def _order_by_semantic_priority(
    candidates: list[Job],
    similarities: dict[int, float],
    threshold: float,
    profile: UserProfile | None,
) -> tuple[list[Job], int]:
    """Order candidates without removing any of them.

    Freshness bucket and primary function (``focus_rank``) come first, so
    similarity never lifts an older vacancy above today's. Within a bucket
    exact targets lead, then sufficiently similar jobs, jobs awaiting an
    embedding, and finally low-similarity jobs. Input order breaks ties.
    """
    decorated: list[tuple[tuple[int, int], int, float, int, Job]] = []
    low_count = 0
    for index, job in enumerate(candidates):
        similarity = similarities.get(job.id)
        if matches_explicit_target_title(job.title, profile):
            group = 0
        elif similarity is not None and similarity >= threshold:
            group = 1
        elif similarity is None:
            group = 2
        else:
            group = 3
            low_count += 1
        decorated.append((focus_rank(job, profile), group, -(similarity or 0.0), index, job))

    decorated.sort(key=lambda item: item[:4])
    return [item[4] for item in decorated], low_count


async def _semantic_priority_filter(
    session,
    user: User,
    profile_hash: str | None,
    candidates: list[Job],
) -> tuple[list[Job], int]:
    """Prioritise candidates by cosine similarity without rejecting any.

    Returns ``(ordered_jobs, low_similarity_count)``. Falls through when:
    * feature disabled (``semantic_skip_enabled=False``)
    * user profile has no embedding yet
    * not on PostgreSQL (no pgvector)
    * candidate list is empty

    On a database error it returns the input unchanged.
    """
    if not settings.semantic_skip_enabled or not candidates:
        return candidates, 0

    # Profile must have an embedding. Bail fast if not — embed_index will
    # populate it on its next tick.
    profile = user.profile
    if profile is None:
        return candidates, 0

    from app.services.embedding_service import ensure_pre_scoring_embeddings  # noqa: PLC0415

    await ensure_pre_scoring_embeddings(
        session,
        user,
        profile_hash,
        candidates,
        max_jobs=min(25, settings.embedding_jobs_per_run),
    )

    # The embedding must also be FRESH (built from the current profile).
    # A stale vector — e.g. countries changed but embed_index hasn't re-run —
    # would wrongly zero-out jobs from newly added regions. Better to send
    # everything to AI for one cycle than to skip on outdated similarity.
    has_profile_emb = await session.execute(
        text(
            "SELECT 1 FROM user_profiles"
            " WHERE id = :pid AND embedding IS NOT NULL"
            " AND embedding_profile_hash = :ph"
        ),
        {"pid": profile.id, "ph": profile_hash},
    )
    if has_profile_emb.scalar() is None:
        return candidates, 0

    job_ids = [j.id for j in candidates]
    threshold = settings.semantic_skip_threshold

    # pgvector cosine distance is 1 - cosine similarity.
    try:
        result = await session.execute(
            text(
                """
                SELECT j.id, 1 - (j.embedding <=> p.embedding) AS similarity
                FROM jobs j
                CROSS JOIN user_profiles p
                WHERE p.id = :pid
                  AND j.id = ANY(:ids)
                  AND j.embedding IS NOT NULL
                """
            ),
            {"pid": profile.id, "ids": job_ids},
        )
        sims = {row[0]: float(row[1]) for row in result.all()}
    except SQLAlchemyError as exc:
        logger.warning("semantic priority query failed for user %s: %s", user.id, exc)
        return candidates, 0

    return _order_by_semantic_priority(candidates, sims, threshold, profile)


async def _backfill_score():
    """Score existing DB jobs that haven't been scored yet for each user.

    Runs every 2 hours. Two-pass approach:
      1. Pre-filter rejects → immediately write JobScore(score=0) — no Claude call needed.
         This drains the "unscored" queue for irrelevant jobs without burning API credits.
      2. Pre-filter passes  → send only previously strong matches in the
         target market to the AI scorer. A profile edit must not enqueue the
         full archive or re-score weak old vacancies.
    """
    global _backfill_round_robin_offset

    _score_fn = _backfill_score_fn()
    backend = _score_fn.__name__.replace("score_jobs_", "").replace("score_jobs", "claude") or "claude"
    logger.info("Backfill scorer started (backend=%s)", backend)
    run_deadline = time.monotonic() + settings.nvidia_backfill_max_seconds

    async with async_session() as session:
        users_result = await session.execute(
            select(User).options(selectinload(User.profile)).where(User.is_active.is_(True))
        )
        users = [user for user in users_result.scalars() if user.profile]
        users = rotate_items(sorted(users, key=lambda item: item.id), _backfill_round_robin_offset)
        if users:
            _backfill_round_robin_offset = (
                _backfill_round_robin_offset + 1
            ) % len(users)

        for user in users:
            countries = profile_target_countries(user.profile)
            if not countries:
                logger.info("Backfill skipped user %s: no preferred countries", user.id)
                continue
            try:
                cutoff = datetime.now() - timedelta(days=settings.backfill_max_age_days)
                prior_strong_score = (
                    select(JobScore.id)
                    .where(
                        JobScore.user_id == user.id,
                        JobScore.job_id == Job.id,
                        JobScore.score >= settings.backfill_min_previous_score,
                    )
                    .exists()
                )
                has_no_score = (
                    ~select(JobScore.id)
                    .where(
                        JobScore.user_id == user.id,
                        JobScore.job_id == Job.id,
                    )
                    .exists()
                )
                all_jobs_result = await session.execute(
                    select(Job)
                    .where(
                        Job.country.in_(countries),
                        func.coalesce(Job.posted_at, Job.scraped_at) >= cutoff,
                        or_(Job.url_status.is_(None), Job.url_status == "active"),
                        or_(prior_strong_score, has_no_score),
                    )
                    .order_by(Job.posted_at.desc().nulls_last(), Job.scraped_at.desc(), Job.id.desc())
                )
                all_jobs = all_jobs_result.scalars().all()

                # "Already scored" requires the current profile/rules hash.
                # Mismatched and legacy NULL hashes return to the queue.
                profile_hash = compute_profile_hash(user.profile)
                scored_result = await session.execute(
                    select(JobScore.job_id).where(
                        JobScore.user_id == user.id,
                        JobScore.profile_hash == profile_hash,
                        JobScore.model_version.in_(valid_score_model_versions()),
                    )
                )
                already_scored_ids = {row[0] for row in scored_result.fetchall()}

                hidden_ids = await get_hidden_job_ids(user.id, session)
                hidden_hashes = await get_hidden_dedup_hashes(user.id, session)
                hidden_provider_ids, hidden_urls = await get_hidden_job_identities(
                    user.id,
                    session,
                )

                need_ai_t1: list[Job] = []   # director/head/VP + domain
                need_ai_t2: list[Job] = []   # plain manager + domain (lower priority)
                skip_rows: list[dict] = []

                for job in all_jobs:
                    if job.id in already_scored_ids:
                        continue
                    if (
                        job.id in hidden_ids
                        or job.dedup_hash in hidden_hashes
                        or matches_hidden_job_identity(job, hidden_provider_ids, hidden_urls)
                    ):
                        continue
                    passed, bucket = pre_filter(job, user.profile)
                    if passed and bucket in ("high", "medium"):
                        need_ai_t1.append(job)
                    elif not passed and bucket == "manager_tier2":
                        need_ai_t2.append(job)
                    else:
                        # Hard reject — mark score=0 so it never re-enters the queue.
                        # Profile rules are authoritative. A non-NULL analysis
                        # prevents the legacy Gemini "second opinion" pass from
                        # overriding explicit user exclusions.
                        skip_rows.append({
                            "job_id": job.id,
                            "user_id": user.id,
                            "score": 0,
                            "ai_analysis": "Filtered by current profile rules",
                            "profile_hash": profile_hash,
                            "model_version": "prefilter",
                        })

                # Bulk UPSERT hard rejects (no API calls) — cap at 2000 per run.
                # ON CONFLICT DO UPDATE handles both mismatched hashes and
                # legacy NULL hashes. Matching rows remain untouched.
                if skip_rows:
                    capped = skip_rows[:2000]
                    stmt = pg_insert(JobScore).values(capped)
                    stmt = stmt.on_conflict_do_update(
                        index_elements=["job_id", "user_id"],
                        set_={
                            "score": stmt.excluded.score,
                            "ai_analysis": stmt.excluded.ai_analysis,
                            "scored_at": func.now(),
                            "profile_hash": stmt.excluded.profile_hash,
                            "model_version": stmt.excluded.model_version,
                        },
                        where=or_(
                            JobScore.profile_hash.is_(None),
                            JobScore.profile_hash != stmt.excluded.profile_hash,
                            JobScore.model_version.is_(None),
                            JobScore.model_version != stmt.excluded.model_version,
                        ),
                    )
                    await session.execute(stmt)
                    await session.commit()
                    logger.info(
                        "Backfill: marked %d jobs as rejected (pre-filter) for user %s",
                        len(capped), user.telegram_id,
                    )

                # Keep the queue freshness-first. Semantic similarity may
                # reorder only a bounded window of the newest candidates, so
                # an older high-similarity job cannot starve today's arrivals.
                per_user_batch, nvidia_mode = _backfill_budget(_score_fn)
                if nvidia_mode and time.monotonic() >= run_deadline:
                    logger.info("Backfill NVIDIA time budget spent; user %s waits for next run", user.id)
                    continue
                # Stable sort keeps newest-first inside each freshness
                # bucket; procurement leads within the bucket.
                need_ai_t1.sort(key=lambda job: focus_rank(job, user.profile))
                need_ai_t2.sort(key=lambda job: focus_rank(job, user.profile))
                t1_total = len(need_ai_t1)
                priority_window = per_user_batch
                need_ai_t1 = need_ai_t1[:priority_window]
                need_ai_t2 = need_ai_t2[:priority_window]

                # Similarity only orders candidates; it cannot discard them.
                need_ai_t1, t1_deprioritized = await _semantic_priority_filter(
                    session, user, profile_hash, need_ai_t1
                )
                need_ai_t2, t2_deprioritized = await _semantic_priority_filter(
                    session, user, profile_hash, need_ai_t2
                )
                if t1_deprioritized + t2_deprioritized:
                    logger.info(
                        "Backfill semantic-priority [%s]: %d t1 + %d t2 jobs placed after "
                        "stronger candidates (cosine < %.2f) for user %s",
                        backend, t1_deprioritized, t2_deprioritized,
                        settings.semantic_skip_threshold, user.telegram_id,
                    )

                # Tier 1 first: director / head of / VP
                if need_ai_t1:
                    to_score = need_ai_t1[:per_user_batch]
                    logger.info(
                        "Backfill tier1 [%s]: AI-scoring %d director-level jobs for user %s",
                        backend, len(to_score), user.telegram_id,
                    )
                    deadline = run_deadline if nvidia_mode else None
                    await _score_backfill_chunks(_score_fn, to_score, user, session, deadline)
                    remaining = per_user_batch - len(to_score)
                    if not nvidia_mode or remaining <= 0 or t1_total > len(to_score) or not need_ai_t2:
                        continue  # come back next run for tier2
                    # NVIDIA has no daily batch quota: tier1 is cleared within
                    # this run, so the leftover budget goes to tier2 now.
                    to_score = need_ai_t2[:remaining]
                    logger.info(
                        "Backfill tier2 [%s]: AI-scoring %d manager-level jobs for user %s (leftover budget)",
                        backend, len(to_score), user.telegram_id,
                    )
                    await _score_backfill_chunks(_score_fn, to_score, user, session, deadline)
                    continue

                # Tier 2: manager-level, only when tier1 is fully cleared
                if need_ai_t2:
                    to_score = need_ai_t2[:per_user_batch]
                    logger.info(
                        "Backfill tier2 [%s]: AI-scoring %d manager-level jobs for user %s",
                        backend, len(to_score), user.telegram_id,
                    )
                    await _score_backfill_chunks(
                        _score_fn, to_score, user, session, run_deadline if nvidia_mode else None
                    )
                    continue  # recheck only after tier2 is also empty

                # Both queues empty → safety recheck of pre-filter rejects
                # Sends score=0/ai_analysis=NULL jobs to Gemini for a second opinion.
                # Catches anything the rule-based filter may have wrongly rejected.
                if settings.gemini_api_key:
                    from app.scoring.gemini_matcher import recheck_zero_scores  # noqa: PLC0415
                    checked, upgraded = await recheck_zero_scores(user, session, limit=500)
                    if checked:
                        logger.info(
                            "Backfill recheck: %d pre-filter rejects checked, %d upgraded for user %s",
                            checked, upgraded, user.telegram_id,
                        )

            except Exception as e:
                await session.rollback()
                logger.error("Backfill scorer failed for user %s: %s", user.telegram_id, e)

    logger.info("Backfill scorer completed")


async def _nvidia_idle_rescore():
    """Rescore user-market jobs via NVIDIA when the main queue is drained.

    Runs every 30 min but is a no-op unless:
      • `NVIDIA_API_KEY` is set in .env
      • the user has no unscored jobs in their preferred countries

    Two priorities per user:
      (a) recheck pre-filter rejects (score=0, ai_analysis IS NULL)
      (b) refresh stale successful scores (score > 0, scored_at older than N days)
    """
    if not settings.nvidia_idle_rescore_enabled or not settings.nvidia_api_key:
        return

    from app.scoring.nvidia_matcher import idle_rescore_for_user  # noqa: PLC0415

    cutoff = datetime.now() - timedelta(days=settings.job_max_age_days)

    async with async_session() as session:
        users_result = await session.execute(
            select(User).options(selectinload(User.profile)).where(User.is_active.is_(True))
        )
        users = users_result.scalars().all()

        for user in users:
            if not user.profile:
                continue
            countries = profile_target_countries(user.profile)
            if not countries:
                continue

            # Guard: only fire when the main queue is drained for this profile.
            unscored_count_result = await session.execute(
                select(func.count(Job.id)).where(
                    Job.country.in_(countries),
                    Job.scraped_at >= cutoff,
                    ~Job.id.in_(
                        select(JobScore.job_id).where(JobScore.user_id == user.id)
                    ),
                )
            )
            unscored = unscored_count_result.scalar() or 0
            if unscored > 0:
                logger.debug(
                    "NVIDIA rescore skipped for user %s: %d unscored in queue",
                    user.telegram_id, unscored,
                )
                continue

            try:
                checked, upgraded, refreshed = await idle_rescore_for_user(
                    user, session, countries=countries
                )
                if checked or refreshed:
                    await record_ops_event(
                        "nvidia_rescore", "success", source="nvidia",
                        message=f"user={user.telegram_id} checked={checked} upgraded={upgraded} refreshed={refreshed}",
                    )
            except Exception as exc:
                logger.error("NVIDIA idle rescore failed for user %s: %s", user.telegram_id, exc)
                await record_ops_event(
                    "nvidia_rescore", "error", source="nvidia",
                    message=f"user={user.telegram_id} {type(exc).__name__}: {exc}",
                )


async def _embed_index(*, min_pending_jobs: int | None = None):
    """Backfill pgvector embeddings, optionally only for a material backlog."""
    if not settings.embedding_enabled:
        return
    if min_pending_jobs is not None and settings.embedding_provider.lower() != "nvidia":
        return

    from app.services.embedding_service import index_missing_embeddings  # noqa: PLC0415

    async with async_session() as session:
        try:
            counts = await index_missing_embeddings(
                session,
                min_pending_jobs=min_pending_jobs,
                include_profiles=min_pending_jobs is None,
            )
        except Exception as exc:
            logger.exception("Embedding indexer failed: %s", exc)
            await record_ops_event(
                "embedding_index",
                "error",
                source=f"{settings.embedding_provider}_embedding",
                message=f"{type(exc).__name__}: {exc}",
            )
            return

    if counts.get("skipped"):
        return
    logger.info("Embedding indexer finished: %s", counts)
    err_cnt = int(counts.get("errors", 0) or 0)
    done_cnt = int(counts.get("jobs", 0) or 0) + int(counts.get("profiles", 0) or 0)
    if err_cnt > 0 and done_cnt == 0:
        ev_status = "error"
    elif err_cnt > 0:
        ev_status = "warn"
    else:
        ev_status = "success"
    msg = (
        f"jobs={counts['jobs']} profiles={counts['profiles']} "
        f"pending={counts.get('pending', -1)}"
    )
    if err_cnt:
        msg += f" errors={err_cnt} ({counts.get('last_error', '')[:100]})"
    await record_ops_event(
        "embedding_index",
        ev_status,
        source=f"{settings.embedding_provider}_embedding",
        message=msg,
        payload={**counts, "burst_threshold": min_pending_jobs},
    )


async def _check_job_urls():
    """Daily HEAD-ping liveness check on Job.url. Runs at 04:00 UTC.

    Drains the entire eligible queue: loops ``run_url_check_pass`` until either
    (a) no more jobs need checking, or (b) the wall-clock budget is exceeded.
    The budget guarantees we're done before the user's morning rush even if a
    sudden import added thousands of new jobs overnight.

    Each individual pass picks ``url_check_per_run`` (default 500) oldest-
    checked jobs, HEAD-pings them concurrently (cap ``url_check_concurrency``,
    per-host throttle ``url_check_per_host_delay``), and commits results in
    one transaction.
    """
    if not settings.url_check_enabled:
        logger.info("URL liveness check disabled (url_check_enabled=False)")
        return

    # Wall-clock cap. 04:00 UTC + ≤3h = 07:00 UTC = 09:00 Berlin worst case.
    # On steady-state queues each pass is short and we exit before then.
    DRAIN_BUDGET_SECONDS = 3 * 3600

    logger.info("URL liveness check started")
    started = time.perf_counter()
    from app.services.url_checker import run_url_check_pass  # noqa: PLC0415

    total = {"checked": 0, "active": 0, "closed": 0, "unreachable": 0, "skipped": 0, "soft_404": 0, "passes": 0}
    error_msg: str | None = None

    while True:
        if time.perf_counter() - started > DRAIN_BUDGET_SECONDS:
            logger.warning("URL drain time budget exceeded — stopping")
            break

        async with async_session() as session:
            try:
                counts = await run_url_check_pass(session)
            except Exception as exc:
                logger.exception("URL check pass failed")
                error_msg = f"{type(exc).__name__}: {exc}"
                break

        total["passes"] += 1
        for k in ("checked", "active", "closed", "unreachable", "skipped", "soft_404"):
            total[k] += counts.get(k, 0)

        if counts["checked"] == 0:
            # Queue drained — nothing left to look at.
            break

    elapsed = time.perf_counter() - started
    logger.info("URL liveness check finished in %.1fs: %s", elapsed, total)

    if error_msg:
        await record_ops_event(
            "url_check", "error",
            source="url_checker",
            message=f"after passes={total['passes']} checked={total['checked']}: {error_msg}",
            payload=total,
        )
    else:
        await record_ops_event(
            "url_check", "success",
            source="url_checker",
            message=(
                f"passes={total['passes']} checked={total['checked']} "
                f"active={total['active']} closed={total['closed']} "
                f"soft_404={total['soft_404']} "
                f"unreachable={total['unreachable']} elapsed={elapsed:.1f}s"
            ),
            payload=total,
        )


async def _watchlist_scan(bot_app):
    """For each user with target_companies, fetch jobs from those companies and notify."""
    logger.info("Watchlist scan started")

    from app.sources.aggregator import JobAggregator

    async with async_session() as session:
        users_result = await session.execute(
            select(User).options(selectinload(User.profile)).where(User.is_active.is_(True))
        )
        users = users_result.scalars().all()

        for user in users:
            if not user.profile:
                continue
            companies = getattr(user.profile, "target_companies", None) or []
            if not companies:
                continue
            if not user.telegram_id:
                continue

            try:
                countries = list(profile_target_countries(user.profile))
                if not countries:
                    continue
                params = SearchParams(
                    queries=companies,      # WatchlistSource treats queries as company names
                    countries=countries,
                    locations=[],
                )
                # Aggregator handles dedup, filtering, and DB upsert
                aggregator = JobAggregator([WatchlistSource()])
                stored_jobs = await aggregator.search(params, session)

                if not stored_jobs:
                    logger.info("Watchlist: no jobs found for user %s (%d companies)", user.telegram_id, len(companies))
                    continue

                logger.info("Watchlist: %d jobs found for user %s", len(stored_jobs), user.telegram_id)
                await _score_and_notify(bot_app, user, stored_jobs, session)

            except Exception as e:
                logger.error("Watchlist scan failed for user %s: %s", user.telegram_id, e)

    logger.info("Watchlist scan completed")


async def _daily_backup():
    """Daily DB backup at 02:30 UTC. Saves gzipped pg_dump to /app/data/backups/ (keeps last 7)."""
    from pathlib import Path  # noqa: PLC0415

    try:
        path = await run_backup()
        name = Path(path).name if path else "skipped"
        await record_ops_event("backup", "success", message=name)
        logger.info("Daily backup OK: %s", name)
    except Exception as e:
        logger.error("Daily backup failed: %s", e)
        await record_ops_event("backup", "error", message=str(e)[:250])


async def _weekly_backup_restore_check():
    """Restore the newest dump into a disposable DB and validate core tables."""
    from pathlib import Path  # noqa: PLC0415

    try:
        path = await verify_latest_backup_restore()
        name = Path(path).name
        await record_ops_event("backup_restore", "success", message=name)
        logger.info("Weekly backup restore check OK: %s", name)
    except Exception as e:
        logger.error("Weekly backup restore check failed: %s", e)
        await record_ops_event("backup_restore", "error", message=str(e)[:250])


async def _cleanup_old_jobs():
    """Delete jobs older than job_max_age_days that have no applied/saved applications.

    Logic:
    - Jobs with applied/interviewing/offer status are KEPT forever (user cares about them)
    - Jobs with only rejected/saved or no application are deleted after max_age_days
    - Cascade: JobScore rows deleted automatically via FK
    """
    cutoff = datetime.now() - timedelta(days=settings.job_max_age_days)
    logger.info("Running daily cleanup: deleting jobs scraped before %s", cutoff.date())

    async with async_session() as session:
        # Find job IDs that have an "active" application (applied/interviewing/offer)
        active_app_result = await session.execute(
            select(Application.job_id).where(
                Application.status.in_(["applied", "interviewing", "offer"])
            )
        )
        protected_ids = {row[0] for row in active_app_result.fetchall()}

        # Find old jobs NOT in protected list
        old_jobs_result = await session.execute(
            select(Job.id).where(Job.scraped_at < cutoff)
        )
        old_job_ids = [row[0] for row in old_jobs_result.fetchall() if row[0] not in protected_ids]

        if not old_job_ids:
            logger.info("Cleanup: nothing to delete")
            return

        # Delete in chunks to avoid huge IN clauses
        chunk_size = 500
        total_deleted = 0
        for i in range(0, len(old_job_ids), chunk_size):
            chunk = old_job_ids[i:i + chunk_size]
            # Delete scores first (no cascade set)
            await session.execute(delete(JobScore).where(JobScore.job_id.in_(chunk)))
            # Delete applications (rejected/saved only — protected ones excluded above)
            await session.execute(delete(Application).where(Application.job_id.in_(chunk)))
            # Delete jobs
            result = await session.execute(delete(Job).where(Job.id.in_(chunk)))
            total_deleted += result.rowcount

        await session.commit()
        logger.info("Cleanup: deleted %d old jobs (cutoff=%s, protected=%d)",
                    total_deleted, cutoff.date(), len(protected_ids))


_active_initial_scoring_users: set[int] = set()


async def trigger_initial_user_scoring(user_id: int) -> dict:
    """Immediately fetch & score the first batch of matching jobs after a user saves their profile.

    Ensures new users (or users updating their profile to a new profession/market)
    see scored jobs within ~20-40s instead of waiting 1-2 hours for the scheduler.
    """
    if user_id in _active_initial_scoring_users:
        return {"ok": True, "status": "already_running", "scored": 0}

    _active_initial_scoring_users.add(user_id)
    try:
        async with async_session() as session:
            result = await session.execute(
                select(User)
                .options(selectinload(User.profile))
                .where(User.id == user_id, User.is_active.is_(True))
            )
            user = result.scalar_one_or_none()
            if not user or not user.profile:
                return {"ok": False, "reason": "no_profile", "scored": 0}

            countries = profile_target_countries(user.profile)
            if not countries or not user.profile.target_titles:
                return {"ok": False, "reason": "incomplete_profile", "scored": 0}

            if user.credits <= 0 and not has_unlimited_credits(user):
                return {"ok": False, "reason": "no_credits", "scored": 0}

            profile_hash = compute_profile_hash(user.profile)
            scored_result = await session.execute(
                select(JobScore.job_id).where(
                    JobScore.user_id == user.id,
                    JobScore.profile_hash == profile_hash,
                    JobScore.model_version.in_(valid_score_model_versions()),
                )
            )
            already_scored_ids = {row[0] for row in scored_result.fetchall()}

            hidden_ids = await get_hidden_job_ids(user.id, session)
            hidden_hashes = await get_hidden_dedup_hashes(user.id, session)
            hidden_provider_ids, hidden_urls = await get_hidden_job_identities(user.id, session)

            cutoff = datetime.now() - timedelta(days=settings.backfill_max_age_days)
            all_jobs_result = await session.execute(
                select(Job)
                .where(
                    Job.country.in_(countries),
                    func.coalesce(Job.posted_at, Job.scraped_at) >= cutoff,
                    or_(Job.url_status.is_(None), Job.url_status == "active"),
                )
                .order_by(Job.posted_at.desc().nulls_last(), Job.scraped_at.desc(), Job.id.desc())
                .limit(600)
            )
            candidate_jobs = list(all_jobs_result.scalars().all())

            def _collect_eligible(jobs_list: list[Job]) -> tuple[list[Job], list[Job]]:
                t1: list[Job] = []
                t2: list[Job] = []
                for job in jobs_list:
                    if job.id in already_scored_ids:
                        continue
                    if (
                        job.id in hidden_ids
                        or job.dedup_hash in hidden_hashes
                        or matches_hidden_job_identity(job, hidden_provider_ids, hidden_urls)
                    ):
                        continue
                    passed, bucket = pre_filter(job, user.profile)
                    if passed and bucket in ("high", "medium"):
                        t1.append(job)
                    elif not passed and bucket == "manager_tier2":
                        t2.append(job)
                return t1, t2

            need_ai_t1, need_ai_t2 = _collect_eligible(candidate_jobs)

            # If the DB has fewer than 5 matching jobs for this user's profession
            # (e.g. a brand-new user in Software, Product, Marketing, Finance),
            # run a fast targeted mini-scrape across fast API sources first.
            if len(need_ai_t1) + len(need_ai_t2) < 5:
                plans = build_user_search_plans([user])
                params = merge_user_search_plans(plans)
                if params is not None:
                    params.queries = list(params.queries[:5])
                    params.countries = list(params.countries[:3])
                    fast_aggregator = JobAggregator(
                        [
                            AdzunaSource(),
                            ArbeitnowSource(),
                            RemotiveSource(),
                            WTTJSource(),
                            BerlinStartupJobsSource(),
                        ]
                    )
                    try:
                        fresh_jobs = await fast_aggregator.search(params, session)
                        existing_ids = {j.id for j in candidate_jobs}
                        for fj in fresh_jobs:
                            if fj.id not in existing_ids:
                                candidate_jobs.append(fj)
                        need_ai_t1, need_ai_t2 = _collect_eligible(candidate_jobs)
                    except Exception as scrape_exc:
                        logger.warning("Initial mini-scrape failed for user %s: %s", user.id, scrape_exc)

            need_ai_t1.sort(key=lambda job: focus_rank(job, user.profile))
            need_ai_t2.sort(key=lambda job: focus_rank(job, user.profile))
            combined = need_ai_t1 + need_ai_t2
            batch_limit = min(12, settings.max_jobs_per_scoring_batch)
            to_score = combined[:batch_limit]
            if not to_score:
                return {"ok": True, "scored": 0}

            score_fn = _backfill_score_fn()
            deadline = time.monotonic() + 75.0
            scores = await _score_backfill_batch(score_fn, to_score, user, session, deadline=deadline)
            scored_count = len(scores or [])
            if scored_count and not has_unlimited_credits(user):
                deducted = min(user.credits, scored_count)
                if deducted > 0:
                    user.credits -= deducted
                    await session.commit()

            from app.api.stats import invalidate_stats_cache  # noqa: PLC0415
            invalidate_stats_cache(user.id)
            logger.info("Initial profile scoring finished for user %s: scored %d jobs", user.id, scored_count)
            return {"ok": True, "scored": scored_count}
    except Exception as exc:
        logger.warning("Initial profile scoring failed for user %s: %s", user_id, exc)
        return {"ok": False, "error": str(exc)[:160], "scored": 0}
    finally:
        _active_initial_scoring_users.discard(user_id)

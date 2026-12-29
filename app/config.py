from pydantic_settings import BaseSettings


class Settings(BaseSettings):
    # Telegram
    telegram_bot_token: str

    # Adzuna
    adzuna_app_id: str
    adzuna_app_key: str

    # Google Gemini (optional).
    # Gemini 3.5 Flash Lite handles routine batch scoring because it has the
    # largest free-tier quota (15 RPM, ~500 RPD in AI Studio). Detailed
    # on-demand analysis stays on 3.6 Flash and is disabled by default so it
    # does not compete with fresh vacancy scoring.
    gemini_api_key: str = ""
    gemini_scoring_model: str = "gemini-3.5-flash-lite"
    gemini_analysis_model: str = "gemini-3.6-flash"
    gemini_scoring_max_output_tokens: int = 12000
    gemini_analysis_max_output_tokens: int = 4096
    # Free tier allows 5 requests per minute per model; 13 s keeps a single
    # busy model under that.
    gemini_batch_delay: float = 13.0
    gemini_daily_request_limit: int = 20
    # Scoring pool, "model:requests_per_day" in order of preference. Each model
    # has its own free-tier quota, so the pool multiplies the daily budget; a
    # model that is overloaded (503) or out of quota (429) is skipped for the
    # next one. Empty = single model (gemini_scoring_model, gemini_daily_request_limit).
    # Calibration check 07.11.2026 on 8 jobs scored by 3.6 (85…12): 3.8 Flash
    # and 3.5 Flash Lite keep the ranking but score 7-24 points lower at the
    # top; 2.5 Flash was erratic (58 -> 89, 82 -> 40) and 2.5 Flash Lite
    # compressed the scale to <=70, so the 2.5 family is excluded.
    # 30.12.2026: moved gemini-3.5-flash-lite first for routine batch scoring
    # (cap 450/day inside ~500 RPD free-tier pool) to stop exhausting the three
    # 20-RPD models (3.6 / 3.8 / 3-flash-preview), which remain as fallbacks.
    gemini_scoring_models: str = (
        "gemini-3.5-flash-lite:450,gemini-3.6-flash:20,gemini-3.8-flash:20,gemini-3-flash-preview:20"
    )
    gemini_detailed_analysis_enabled: bool = False

    # NVIDIA Build is the automatic fallback when Gemini is unavailable. The
    # optional idle rescorer is a separate, lower-priority maintenance job.
    nvidia_idle_rescore_enabled: bool = False
    nvidia_api_key: str = ""
    # Hosted catalog models are retired periodically. llama-3.3-70b-instruct
    # began returning HTTP 410 in production in September 2026. Laguna XS is
    # the currently verified hosted fallback for the full scoring prompt.
    nvidia_model: str = "poolside/laguna-xs-2.1"
    nvidia_base_url: str = "https://integrate.api.nvidia.com/v1"
    nvidia_batch_delay: float = 2.0      # seconds between batches (conservative)
    # The hosted endpoint accepts the full prompt reliably only one job at a
    # time. Keep attempts bounded so a degraded fallback cannot stall a pass.
    nvidia_scoring_batch_size: int = 1
    nvidia_scoring_timeout_seconds: float = 60.0
    nvidia_scoring_max_attempts: int = 2
    nvidia_scoring_max_tokens: int = 2048
    nvidia_scoring_reasoning_effort: str = "low"
    nvidia_max_per_run: int = 300        # hard cap per scheduler tick
    nvidia_country: str = "de"           # ISO country filter for idle rescore
    nvidia_rescore_stale_days: int = 7   # refresh successful scores older than N days

    # URL liveness checker (daily HEAD-ping to detect closed postings).
    url_check_enabled: bool = True
    url_check_per_run: int = 500             # how many jobs to check each tick
    url_check_concurrency: int = 10          # parallel HEAD requests in flight
    url_check_per_host_delay: float = 1.5    # min seconds between requests to the same host
    url_check_recheck_hours: int = 20        # don't recheck within this window (default ~1/day)
    url_check_timeout_seconds: float = 10.0  # per-request HTTP timeout
    url_check_max_failures: int = 3          # consecutive transient failures → mark unreachable

    # Semantic priority for backfill scoring. Legacy env names are retained,
    # but similarity now orders the AI queue only: it never writes score=0 or
    # permanently rejects a vacancy. Exact target roles always go first.
    semantic_skip_enabled: bool = True
    semantic_skip_threshold: float = 0.5     # 1.0 = identical, 0.0 = orthogonal, <0 = opposite

    # Source toggles (comma-separated, env-overridable).
    # disabled_sources — JobAggregator skips any source whose source_name is
    #   listed here. ``arbeitsagentur`` off by default: returns only
    #   German-language listings, which don't fit the English-first audience.
    # jobspy_sites — which JobSpy sub-sites to scrape. ``linkedin`` dropped by
    #   default because it ignores the country filter and floods US jobs.
    #   Re-enable with JOBSPY_SITES="indeed,linkedin".
    disabled_sources: str = "arbeitsagentur"
    jobspy_sites: str = "indeed"
    # One hour keeps the worst-case Adzuna crawl (80 combinations × 2 pages)
    # below the daily free-tier request budget while surfacing fresh jobs fast.
    scan_interval_minutes: int = 60
    # Freshness window requested from providers that support it (JobSpy
    # hours_old, Adzuna max_days_old). With hourly scans a few days gives a wide
    # safety margin while the provider's result quota goes to new postings
    # instead of re-returning weeks-old listings.
    fresh_search_days: int = 3

    # Search / semantic indexing. Nemotron is deliberately separate from the
    # Gemini scorer quota. Its 2048-dimensional vectors need migration 0010.
    embedding_enabled: bool = True
    embedding_provider: str = "nvidia"
    embedding_model: str = "nvidia/nemotron-3.5-embed-1b"
    embedding_dimension: int = 2048
    embedding_batch_delay: float = 0.8
    embedding_jobs_per_run: int = 70
    embedding_profiles_per_run: int = 20
    embedding_index_interval_hours: int = 2
    # Drain a material NVIDIA backlog faster, without polling an almost-empty
    # queue or using the Gemini embedding quota.
    embedding_burst_interval_minutes: int = 30
    embedding_burst_queue_threshold: int = 100
    # Do not spend embedding quota on the historical archive. The scheduler
    # indexes the union of active users' preferred countries. The country
    # value remains only as a backwards-compatible helper fallback.
    embedding_index_max_age_days: int = 31
    embedding_index_country: str = "de"
    embedding_index_min_score: int = 60
    semantic_search_limit: int = 500
    nvidia_embedding_timeout_seconds: float = 30.0

    # Database
    database_url: str = "sqlite+aiosqlite:///./pipka.db"

    # Arbeitsagentur
    arbeitsagentur_api_key: str = "jobboerse-jobsuche"

    # Jooble meta-aggregator (covers Stepstone, Monster, regional boards)
    jooble_api_key: str = ""

    # Gupy official job-board partner feed. Both stay empty until Gupy approves
    # the integration and issues a feed URL/token; no candidate-portal scraping.
    gupy_feed_url: str = ""
    gupy_feed_token: str = ""

    # Scoring
    max_jobs_per_scoring_batch: int = 15
    max_scored_per_search: int = 30
    # A profile edit must never resurrect the whole historical archive. The
    # re-score queue is restricted to previously strong matches in the active
    # target market. New jobs are scored by the real-time scan separately.
    backfill_max_age_days: int = 31
    backfill_ai_jobs_per_run: int = 30
    # When backfill runs on NVIDIA (Gemini key absent or breaker open) the
    # batch size is no longer tied to Gemini's daily request quota: NVIDIA
    # scores one job per request (~10-15s). A larger per-user budget, capped
    # by wall-clock time so a run always finishes before the next 2h tick.
    nvidia_backfill_jobs_per_run: int = 120
    nvidia_backfill_max_seconds: int = 2700
    # Wall-clock cap for NVIDIA real-time scoring inside the hourly scan.
    nvidia_realtime_max_seconds: int = 300
    # Legacy env compatibility only. Multi-user backfill uses each profile's
    # explicit preferred_countries and never reads this global value.
    backfill_country: str = "de"
    backfill_min_previous_score: int = 60
    score_cache_hours: int = 168  # 7 days

    # Google OAuth & Session cookies
    google_client_id: str = ""
    google_client_secret: str = ""
    session_secret: str  # signs session cookies — REQUIRED, must be set in .env
    session_cookie_secure: bool = True
    max_concurrent_resume_parsers: int = 2

    # Admin emails (comma-separated) — these Google accounts get admin role
    admin_emails: str = ""

    # Registration policy (public Google/Telegram registration enabled).
    allow_public_registration: bool = True
    allowed_user_emails: str = ""
    allowed_telegram_ids: str = ""

    # Per-user Telegram budgets. Telegram updates do not pass through the
    # FastAPI rate-limit middleware, so expensive bot actions need their own
    # caps to protect scraper and AI-provider quotas.
    telegram_search_limit_per_hour: int = 6
    telegram_analysis_limit_per_hour: int = 10

    # Billing & Monetization (Cryptomus / NOWPayments)
    cryptomus_merchant_id: str = ""
    cryptomus_payment_key: str = ""
    billing_starter_price_usd: float = 5.0
    billing_starter_credits: int = 200
    billing_pro_price_usd: float = 10.0
    billing_pro_credits: int = 1000
    default_user_trial_credits: int = 50
    # Development-only switch. It enables the sandbox checkout URL and test
    # fulfilment endpoint; production must leave this false.
    billing_test_mode: bool = False

    # Search
    default_results_limit: int = 50
    job_max_age_days: int = 45

    # Logging
    log_level: str = "INFO"
    api_docs_enabled: bool = False

    # Sentry — error tracking. Empty DSN disables Sentry entirely (no SDK init).
    sentry_dsn: str = ""
    sentry_environment: str = "production"
    sentry_traces_sample_rate: float = 0.05   # 5% performance traces
    sentry_profiles_sample_rate: float = 0.05  # 5% profiling samples

    # Backblaze B2 backups (optional — local backup always runs when DB is PostgreSQL)
    # Set all three to enable cloud upload; leave empty to use local-only backups
    b2_key_id: str = ""
    b2_app_key: str = ""
    b2_bucket: str = ""
    b2_endpoint: str = "https://s3.us-west-004.backblazeb2.com"

    # `extra="ignore"` lets us share .env with docker-compose interpolation vars
    # (e.g. POSTGRES_PASSWORD) without breaking Settings validation.
    model_config = {"env_file": ".env", "env_file_encoding": "utf-8", "extra": "ignore"}


settings = Settings()

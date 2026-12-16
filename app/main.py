import logging
import re
import secrets
import time
from contextlib import asynccontextmanager
from typing import ClassVar

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.middleware.sessions import SessionMiddleware
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.api._ratelimit import RateLimitMiddleware, start_bucket_cleanup_task
from app.api.admin import router as admin_router
from app.api.auth import router as auth_router
from app.api.billing import router as billing_router
from app.api.feedback import router as feedback_router
from app.api.health import router as health_router
from app.api.jobs import router as jobs_router
from app.api.ops import router as ops_router
from app.api.pages import router as pages_router
from app.api.profile import router as profile_router
from app.api.scan import router as scan_router
from app.api.stats import router as stats_router
from app.config import settings
from app.database import init_db
from app.security_headers import content_security_policy
from app.security_probes import is_known_security_probe
from app.services.ops_service import record_ops_event

_access_log = logging.getLogger("pipka.access")

# PII keys and secret-shaped values are scrubbed even when their casing differs
# from the exact spelling used by our code. ASGI/Sentry headers are commonly
# lower-case, so an exact ``Authorization``/``Cookie`` comparison is unsafe.
_SENTRY_PII_KEYS = frozenset(
    {
        "resume_text",
        "resume_preview",
        "target_companies",
        "excluded_keywords",
        "excluded_companies",
        "email",
        "user_email",
        "name",
        "user_name",
        "avatar_url",
        "user_avatar",
        "telegram_id",
        "google_sub",
        "csrf_token",
        "session_secret",
        "authorization",
        "cookie",
        "set_cookie",
        "database_url",
        "postgres_password",
        "telegram_bot_token",
        "anthropic_api_key",
        "gemini_api_key",
        "nvidia_api_key",
        "adzuna_app_key",
        "google_client_secret",
        "b2_app_key",
    }
)
_SENSITIVE_KEY_PARTS = ("password", "secret", "api_key", "access_token", "refresh_token")
_TELEGRAM_TOKEN_RE = re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{25,}\b")
_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/-]+=*\b")
_EMAIL_RE = re.compile(r"(?i)\b[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}\b")


def _sensitive_sentry_key(key: object) -> bool:
    if not isinstance(key, str):
        return False
    normalised = key.casefold().replace("-", "_")
    return normalised in _SENTRY_PII_KEYS or any(part in normalised for part in _SENSITIVE_KEY_PARTS)


def _scrub_string(value: str) -> str:
    value = _TELEGRAM_TOKEN_RE.sub("[redacted-token]", value)
    value = _BEARER_RE.sub("Bearer [redacted]", value)
    return _EMAIL_RE.sub("[redacted-email]", value)


def _scrub(obj):
    """Recursively replace PII values with ``[redacted]``."""
    return _scrub_inner(obj, 0)


def _scrub_inner(obj, depth: int):
    if depth > 6:
        return "[depth-limit]"
    if isinstance(obj, dict):
        return {
            k: ("[redacted]" if _sensitive_sentry_key(k) else _scrub_inner(v, depth + 1))
            for k, v in obj.items()
        }
    if isinstance(obj, (list, tuple)):
        return type(obj)(_scrub_inner(x, depth + 1) for x in obj)
    if isinstance(obj, str):
        return _scrub_string(obj)
    return obj


# Sentry — initialise BEFORE FastAPI() so the SDK can install its hooks on
# the ASGI app. Skipped entirely when SENTRY_DSN is empty.
if settings.sentry_dsn:
    import sentry_sdk
    from sentry_sdk.integrations.asyncio import AsyncioIntegration
    from sentry_sdk.integrations.sqlalchemy import SqlalchemyIntegration

    def _sentry_before_send(event, hint):
        """Strip PII from stack-frame locals, breadcrumb data, and request
        context before the event leaves the process."""
        # 1. Stack frame locals (this is where resume_text would leak)
        for exc in event.get("exception", {}).get("values", []) or []:
            for frame in exc.get("stacktrace", {}).get("frames", []) or []:
                if "vars" in frame:
                    frame["vars"] = _scrub(frame["vars"])
        # 2. Breadcrumbs — Sentry auto-collects log calls + HTTP requests
        for crumb in event.get("breadcrumbs", {}).get("values", []) or []:
            if "data" in crumb:
                crumb["data"] = _scrub(crumb["data"])
            if "message" in crumb:
                crumb["message"] = _scrub(crumb["message"])
        # 3. Request context (headers, query params)
        if "request" in event:
            req = event["request"]
            if "headers" in req:
                req["headers"] = _scrub(req["headers"])
            if "data" in req:
                req["data"] = _scrub(req["data"])
        # 4. Extra context
        if "extra" in event:
            event["extra"] = _scrub(event["extra"])
        return event

    sentry_sdk.init(
        dsn=settings.sentry_dsn,
        environment=settings.sentry_environment,
        traces_sample_rate=settings.sentry_traces_sample_rate,
        profiles_sample_rate=settings.sentry_profiles_sample_rate,
        # Attach context: which logger emitted the event, last 100 breadcrumbs.
        attach_stacktrace=True,
        send_default_pii=False,  # don't ship session cookies / IPs
        before_send=_sentry_before_send,
        integrations=[AsyncioIntegration(), SqlalchemyIntegration()],
        # FastAPI integration is auto-loaded by sentry-sdk[fastapi].
    )
    logging.getLogger("pipka").info("Sentry initialised (env=%s)", settings.sentry_environment)

# Methods that mutate server state and therefore require a CSRF token.
_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}

# Public read-only probes/assets do not need a session and must not create a
# fresh session/CSRF cookie on every monitoring request. OAuth endpoints are
# GET-only and still rely on Authlib's signed ``state`` validation.
_CSRF_SESSIONLESS_PATHS = frozenset({"/health", "/health/live", "/infographic", "/llms.txt", "/api/webhooks/crypto"})
_CSRF_SESSIONLESS_PREFIXES = ("/static/",)


class CSRFMiddleware(BaseHTTPMiddleware):
    """Double-submit CSRF protection.

    On every request we ensure ``request.session["csrf_token"]`` exists. A
    matching ``csrf_token`` cookie is set on the response (NOT HttpOnly so JS
    can read it). On unsafe methods we require an ``X-CSRF-Token`` header that
    equals the session token.

    Why double-submit and not signed-token: SessionMiddleware already signs the
    cookie payload (incl. our token) — an attacker can't forge a session, so
    matching a JS-readable cookie against the session value is sufficient.
    """

    async def dispatch(self, request: Request, call_next):
        path = request.url.path
        is_sessionless = path in _CSRF_SESSIONLESS_PATHS or any(
            path.startswith(prefix) for prefix in _CSRF_SESSIONLESS_PREFIXES
        )

        # Lazily mint a per-session token. SessionMiddleware must wrap this
        # middleware so ``scope["session"]`` already exists here. Starlette's
        # last-added middleware is outermost; the registration block below is
        # intentionally written from innermost to outermost.
        session = None
        if not is_sessionless:
            try:
                session = request.session
            except AssertionError:
                # No session middleware on this path (shouldn't happen post-mount)
                session = None

        token = None
        if session is not None:
            token = session.get("csrf_token")
            if not token:
                token = secrets.token_urlsafe(32)
                session["csrf_token"] = token

        if request.method in _UNSAFE_METHODS and session is not None:
            sent = request.headers.get("x-csrf-token", "")
            if not sent or not secrets.compare_digest(sent, token or ""):
                return JSONResponse(
                    {"detail": "CSRF token missing or invalid"},
                    status_code=403,
                )

        response: Response = await call_next(request)

        # Refresh the cookie on every response so the JS layer always has a
        # current value. Path=/, SameSite=Lax matches session cookie scope.
        if token:
            response.set_cookie(
                "csrf_token",
                token,
                max_age=30 * 24 * 3600,
                httponly=False,
                samesite="lax",
                secure=settings.session_cookie_secure,
                path="/",
            )

        return response


class MaxBodySizeMiddleware(BaseHTTPMiddleware):
    """Reject mutating requests whose declared body is bigger than we can
    safely buffer.

    Day-1 fixed the file-upload OOM by streaming, but that only covered
    the dedicated multipart endpoint. ``POST /api/profile`` accepts
    ``resume_text`` as a Form field — Starlette's form parser reads the
    whole body into memory before any application code runs, so a 500 MB
    POST blows the container regardless of our ``len(resume_text) >
    100_000`` check.

    This middleware reads ``Content-Length`` upfront. If it's missing
    (chunked transfer) we let it through, but uvicorn's
    ``--limit-request-line`` plus the per-bucket rate limiter blunt the
    practical exploit. The hard ceiling matches our largest legitimate
    upload (10 MB resume + headroom).
    """

    MAX_BYTES = 12 * 1024 * 1024  # 12 MB
    UNSAFE_METHODS: ClassVar[frozenset[str]] = frozenset({"POST", "PUT", "PATCH"})
    EXEMPT_PREFIXES: ClassVar[tuple[str, ...]] = ("/auth/google/",)

    async def dispatch(self, request: Request, call_next):
        if request.method in self.UNSAFE_METHODS and not any(
            request.url.path.startswith(p) for p in self.EXEMPT_PREFIXES
        ):
            cl = request.headers.get("content-length")
            if cl and cl.isdigit() and int(cl) > self.MAX_BYTES:
                return JSONResponse(
                    {"detail": f"Request body too large (>{self.MAX_BYTES // (1024 * 1024)} MB)"},
                    status_code=413,
                )
        return await call_next(request)


class SecurityHeadersMiddleware(BaseHTTPMiddleware):
    """Best-practice security headers on every response.

    Each header maps to a known attack class:

    * ``Strict-Transport-Security`` — locks the browser to HTTPS for 1 year
      (incl. subdomains, eligible for HSTS preload list submission).
    * ``Content-Security-Policy`` — neutralises XSS even if `innerHTML`
      escaping slips. Arbitrary inline scripts and event-handler attributes
      are blocked; HTML pages authorise only their own scripts with a nonce.
    * ``X-Frame-Options: DENY`` + ``frame-ancestors 'none'`` — clickjacking.
    * ``X-Content-Type-Options: nosniff`` — MIME sniffing.
    * ``Referrer-Policy: strict-origin-when-cross-origin`` — don't leak
      query strings (incl. search terms, IDs) to outbound clicks.
    * ``Permissions-Policy`` — drops the ambient permission to the camera,
      microphone, geolocation; we don't use them.
    """

    CSP: ClassVar[str] = content_security_policy()

    HEADERS: ClassVar[dict[str, str]] = {
        "Strict-Transport-Security": "max-age=31536000; includeSubDomains; preload",
        "X-Frame-Options": "DENY",
        "X-Content-Type-Options": "nosniff",
        "Referrer-Policy": "strict-origin-when-cross-origin",
        "Permissions-Policy": "camera=(), microphone=(), geolocation=(), interest-cohort=()",
        "Content-Security-Policy": CSP,
    }

    async def dispatch(self, request: Request, call_next):
        response: Response = await call_next(request)
        for k, v in self.HEADERS.items():
            response.headers.setdefault(k, v)
        return response


class NoCacheAPIMiddleware(BaseHTTPMiddleware):
    """Prevent browsers/CDNs from caching API responses. Also logs API/auth requests."""

    async def dispatch(self, request: Request, call_next):
        started = time.perf_counter()
        path = request.url.path
        try:
            response: Response = await call_next(request)
        except Exception as exc:
            if path.startswith("/api"):
                await record_ops_event(
                    "api_error",
                    "error",
                    source=path,
                    message=f"{request.method} {path} raised {exc.__class__.__name__}",
                    payload={
                        "method": request.method,
                        "path": path,
                        "status_code": 500,
                        "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                    },
                )
            raise

        if path == "/" or path.startswith(("/api/", "/auth/")):
            response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
            response.headers["Pragma"] = "no-cache"
            # Log to access log for 4xx/5xx and all mutating methods (debug aid)
            if response.status_code >= 400 or request.method in ("POST", "DELETE", "PATCH"):
                try:
                    user_id = request.session.get("user_id", "anon")
                except AssertionError:
                    user_id = "?"
                _access_log.warning(
                    "%s %s → %s (user=%s)",
                    request.method,
                    path,
                    response.status_code,
                    user_id,
                )
            # Record ops events ONLY for real errors (≥400), not successful POSTs
            if response.status_code >= 400 and path.startswith("/api"):
                # Skip GET 404 — scanner probes (/api/.env, /api/config…), not our errors
                is_probe = response.status_code == 404 and request.method == "GET"
                is_security_probe = is_known_security_probe(
                    path,
                    request.method,
                    response.status_code,
                )
                if not is_probe and not is_security_probe:
                    await record_ops_event(
                        "api_error",
                        "error" if response.status_code >= 500 else "warn",
                        source=path,
                        message=f"{request.method} {path} -> {response.status_code}",
                        payload={
                            "method": request.method,
                            "path": path,
                            "status_code": response.status_code,
                            "duration_ms": round((time.perf_counter() - started) * 1000, 1),
                        },
                    )
        return response


@asynccontextmanager
async def lifespan(app: FastAPI):
    await init_db()
    # Spawn the rate-limit bucket cleanup loop. Held in app.state so the
    # task object isn't GC'd while the loop is sleeping.
    app.state.ratelimit_cleanup_task = start_bucket_cleanup_task()
    try:
        yield
    finally:
        app.state.ratelimit_cleanup_task.cancel()
        from app.scoring.gemini_client import close_gemini_client
        from app.scoring.nvidia_embedding_client import close_nvidia_embedding_client

        await close_gemini_client()
        await close_nvidia_embedding_client()


app = FastAPI(
    title="Pipka API",
    version="0.1.0",
    lifespan=lifespan,
    docs_url="/docs" if settings.api_docs_enabled else None,
    redoc_url="/redoc" if settings.api_docs_enabled else None,
    openapi_url="/openapi.json" if settings.api_docs_enabled else None,
)

app.mount("/static", StaticFiles(directory="app/static"), name="static")

# Starlette's LAST-added middleware is outermost. Register from innermost to
# outermost so the actual incoming request order is:
# SecurityHeaders → TrustedHost → RateLimit → MaxBodySize → Session → NoCache
# → CSRF → routes.
#
# Session MUST wrap CSRF: SessionMiddleware creates ``request.session`` before
# CSRFMiddleware validates unsafe requests. The previous order put CSRF outside
# Session, so its defensive AssertionError branch silently disabled validation.
app.add_middleware(CSRFMiddleware)
app.add_middleware(NoCacheAPIMiddleware)
app.add_middleware(
    SessionMiddleware,
    secret_key=settings.session_secret,
    session_cookie="pipka_session",
    max_age=30 * 24 * 3600,
    same_site="lax",
    https_only=settings.session_cookie_secure,
)
# Body-size cap runs before the session and route layers parse request data.
app.add_middleware(MaxBodySizeMiddleware)
# Rate limiting runs before sessions/CSRF to reject abusive traffic cheaply.
app.add_middleware(RateLimitMiddleware)
# Reject forged Host headers before application/session processing.
app.add_middleware(
    TrustedHostMiddleware,
    allowed_hosts=["pipka.net", "*.pipka.net", "localhost", "127.0.0.1"],
)
# Outermost so headers are added even to responses generated by the security
# middleware above (403 CSRF, 413 body limit, 429 rate limit, 400 bad host).
app.add_middleware(SecurityHeadersMiddleware)

app.include_router(auth_router)
app.include_router(health_router, tags=["health"])
# Former monolithic dashboard router, now split by concern. Order matters
# only insofar as `pages_router` claims `/` — must be mounted before any
# router whose paths could otherwise be matched.
app.include_router(pages_router, tags=["pages"])
app.include_router(jobs_router, tags=["jobs"])
app.include_router(stats_router, tags=["stats"])
app.include_router(profile_router, tags=["profile"])
app.include_router(scan_router, tags=["scan"])
app.include_router(ops_router, tags=["ops"])
app.include_router(admin_router, tags=["admin"])
app.include_router(billing_router, tags=["billing"])
app.include_router(feedback_router, tags=["feedback"])

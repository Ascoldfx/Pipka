"""URL-liveness checker — daily HEAD-ping to flag closed job postings.

Why
---
``_cleanup_old_jobs`` evicts jobs by age (>45 days), but a posting filled in
its first week sits in the inbox for the rest of those 45 days. This service
runs an HTTP HEAD against each ``Job.url`` and classifies the response into:

* **active**       — 2xx OK and (if host has soft-404 markers) body doesn't
                     contain "no longer available"-style text.
* **closed**       — 404, 410, a 3xx redirect that lands on a generic
                     listing/search page, OR a 200 OK whose body contains a
                     known soft-404 marker (e.g. LinkedIn / Xing return 200
                     with "no longer accepting applications" in HTML).
* **unreachable**  — set after ``url_check_max_failures`` consecutive
                     transient errors (5xx, network errors, timeouts). Not
                     hidden in UI by default — reserved for "we genuinely
                     can't tell".

Status ``None`` means "never checked yet" — readers (dashboard) treat that as
active so freshly scraped jobs appear immediately.

Concurrency
-----------
* Process-wide ``Semaphore(N)`` caps in-flight requests.
* Per-host async lock + monotonic-time pacer enforces ``per_host_delay``
  between any two requests to the same host. Critical because LinkedIn /
  Indeed actively rate-limit and a 200-job burst against a single host would
  trigger captchas or IP blocks.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import socket
import time
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from urllib.parse import urljoin, urlparse

import httpx
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.job import URL_STATUS_SUPPRESSED, Job

logger = logging.getLogger(__name__)

# A polite, identifiable user-agent. Some sites are friendlier when they can
# tell you're a bot rather than a hijacked browser; this also makes the
# requests trivially blockable if any owner asks.
USER_AGENT = "Pipka-Liveness/1.0 (+https://pipka.net)"
MAX_URL_LENGTH = 4096
MAX_REDIRECTS = 5


def _utcnow_naive() -> datetime:
    """UTC timestamp matching the database's existing naive datetime columns."""
    return datetime.now(UTC).replace(tzinfo=None)


# Per-host throttling state — shared across the whole process so multiple
# scheduler ticks don't stomp each other (unlikely, but free correctness).
_host_locks: dict[str, asyncio.Lock] = defaultdict(asyncio.Lock)
_last_host_request: dict[str, float] = defaultdict(float)


# Soft-404 markers per registered domain (case-insensitive substring match
# against the first ~50 KB of body). Keys are eTLD+1 (or eTLD+2 for sites
# with locale subdomains like at.indeed.com → indeed.com).
#
# Add a host here ONLY if you've confirmed it returns HTTP 200 OK on a closed
# vacancy and the body reliably contains the marker text. Wrong markers will
# false-positive close active vacancies — much more painful than missing some.
SOFT_404_MARKERS: dict[str, list[str]] = {
    "linkedin.com": [
        "no longer accepting applications",
        "this job is no longer available",
        "diese stelle ist nicht mehr verfügbar",
    ],
    "indeed.com": [
        "this job has expired",
        "no longer available",
        "diese stellenanzeige ist abgelaufen",
    ],
    "glassdoor.com": [
        "this job has been removed",
        "no longer accepting applications",
    ],
    "xing.com": [
        "diese stelle wurde leider zurückgezogen",
        "stelle nicht mehr verfügbar",
        "stellenanzeige nicht gefunden",
    ],
    "stepstone.de": [
        "diese stelle ist nicht mehr verfügbar",
        "anzeige nicht mehr verfügbar",
    ],
    "welcometothejungle.com": [
        "this job offer is no longer available",
        "cette offre n'est plus disponible",
    ],
}


def _registered_domain(host: str) -> str:
    """Strip subdomain — ``at.indeed.com`` → ``indeed.com``.

    Naive eTLD+1 (no PSL parsing). Good enough for the markers dict — all
    entries are real ``example.tld`` two-label domains.
    """
    if not host:
        return ""
    parts = host.split(".")
    if len(parts) >= 2:
        return ".".join(parts[-2:]).lower()
    return host.lower()


class UnsafeURL(ValueError):
    """Raised when a liveness URL could reach a non-public network target."""


async def _resolve_host_addresses(host: str, port: int) -> set[ipaddress.IPv4Address | ipaddress.IPv6Address]:
    """Resolve every address for ``host`` without blocking the event loop."""
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        loop = asyncio.get_running_loop()
        try:
            infos = await loop.getaddrinfo(
                host,
                port,
                type=socket.SOCK_STREAM,
                proto=socket.IPPROTO_TCP,
            )
        except OSError as exc:
            raise UnsafeURL(f"DNS resolution failed for {host}") from exc
        addresses = {ipaddress.ip_address(info[4][0]) for info in infos}
        if not addresses:
            raise UnsafeURL(f"DNS returned no addresses for {host}")
        return addresses
    return {literal}


async def _validate_public_url(url: str) -> tuple[str, str]:
    """Validate scheme, credentials, port and all resolved target addresses.

    Returns ``(url, host)`` for a public HTTP(S) target. Validation is repeated
    for every redirect immediately before the request, preventing ordinary
    redirect-based SSRF and blocking loopback/private/link-local destinations.
    """
    if not isinstance(url, str) or not url or len(url) > MAX_URL_LENGTH:
        raise UnsafeURL("URL is empty or too long")

    try:
        parsed = urlparse(url)
        port = parsed.port
    except ValueError as exc:
        raise UnsafeURL("Malformed URL") from exc

    if parsed.scheme not in {"http", "https"} or not parsed.hostname:
        raise UnsafeURL("Only absolute HTTP(S) URLs are allowed")
    if parsed.username is not None or parsed.password is not None:
        raise UnsafeURL("Credentials in URLs are not allowed")

    effective_port = port or (443 if parsed.scheme == "https" else 80)
    if effective_port not in {80, 443}:
        raise UnsafeURL("Non-standard URL ports are not allowed")

    host = parsed.hostname.rstrip(".").lower()
    addresses = await _resolve_host_addresses(host, effective_port)
    if any(not address.is_global for address in addresses):
        raise UnsafeURL(f"Non-public address rejected for {host}")

    return url, host


async def _fetch_public_body(url: str, client: httpx.AsyncClient) -> tuple[int, bytes]:
    """GET at most 50 KB while validating every redirect destination."""
    current = url
    for redirect_count in range(MAX_REDIRECTS + 1):
        current, host = await _validate_public_url(current)
        await _pace_host(host)

        async with client.stream(
            "GET",
            current,
            follow_redirects=False,
            timeout=settings.url_check_timeout_seconds * 2,
        ) as resp:
            if 300 <= resp.status_code < 400:
                location = resp.headers.get("location")
                if not location or redirect_count == MAX_REDIRECTS:
                    return resp.status_code, b""
                current = urljoin(current, location)
                continue

            if resp.status_code != 200:
                return resp.status_code, b""

            body_bytes = bytearray()
            async for chunk in resp.aiter_bytes(chunk_size=4096):
                body_bytes.extend(chunk)
                if len(body_bytes) >= 50_000:
                    break
            return resp.status_code, bytes(body_bytes[:50_000])

    return 310, b""


def _classify_redirect(target: str | None) -> str:
    """Return ``'closed'`` if ``target`` looks like a job-board "vacancy gone"
    fallback (root, /jobs, /search, /careers without ID), else ``'active'``.

    Many job boards 302 a removed posting to a generic listing page. We
    detect this by scoring the path: short paths with no numeric/uuid token
    are treated as "swept under the rug".
    """
    if not target:
        return "closed"  # 3xx with no Location header == implementation bug, treat as gone

    parsed = urlparse(target)
    path = (parsed.path or "/").rstrip("/")

    # Bare root
    if path in ("", "/"):
        return "closed"

    # Generic listing endpoints — exact match (no job-id appended)
    GENERIC_LANDINGS = {
        "/jobs",
        "/careers",
        "/search",
        "/job-search",
        "/career",
        "/opportunities",
        "/positions",
        "/de/jobs",
        "/en/jobs",
        "/uk/jobs",
    }
    if path.lower() in GENERIC_LANDINGS:
        return "closed"

    # Heuristic: a "real" job URL almost always carries a numeric or
    # UUID-shaped token somewhere in the path. /search?q=... doesn't count.
    has_id_token = any(
        seg.isdigit() or len(seg) >= 8 and any(c.isdigit() for c in seg) for seg in path.split("/") if seg
    )
    return "active" if has_id_token else "closed"


async def _soft_404_body_check(url: str, host: str, client: httpx.AsyncClient) -> bool:
    """Stream first 50 KB of GET body, return True iff a known soft-404
    marker for ``host``'s registered domain matches.

    Costs an extra GET (~50 KB transfer) per HEAD-200 — only fires for hosts
    with markers configured. Re-paces against the same per-host lock so we
    don't burst against rate-limited boards.

    Failures (network, decode, marker mismatch) → return False = trust HEAD's
    "active". Better to miss a closure than to false-flag an active vacancy.
    """
    domain = _registered_domain(host)
    markers = SOFT_404_MARKERS.get(domain)
    if not markers:
        return False

    try:
        status, body_bytes = await _fetch_public_body(url, client)
        if status != 200:
            return False
        body = body_bytes.decode("utf-8", errors="ignore").lower()
    except UnsafeURL as exc:
        logger.warning("blocked unsafe soft-404 URL %s: %s", url, exc)
        return False
    except httpx.HTTPError as exc:
        logger.debug("soft-404 GET failed %s: %s", url, exc)
        return False

    return any(marker in body for marker in markers)


async def _pace_host(host: str) -> None:
    """Sleep until ``per_host_delay`` has passed since the last request to ``host``."""
    async with _host_locks[host]:
        elapsed = time.monotonic() - _last_host_request[host]
        if elapsed < settings.url_check_per_host_delay:
            await asyncio.sleep(settings.url_check_per_host_delay - elapsed)
        _last_host_request[host] = time.monotonic()


async def check_url(url: str, client: httpx.AsyncClient) -> tuple[str, bool, bool]:
    """Probe ``url`` and classify it.

    Returns ``(status, transient, via_soft_404)``:
        * ``status``       — ``'active' | 'closed' | 'unreachable'``.
        * ``transient``    — ``True`` if the failure was network-level (5xx,
                             timeout, conn error). Caller should bump the
                             consecutive-failures counter rather than treating
                             this as a definitive "gone".
        * ``via_soft_404`` — ``True`` iff a HEAD-200 was overridden to closed
                             by a body-marker match. For Ops counters only.
    """
    try:
        url, host = await _validate_public_url(url)
    except UnsafeURL as exc:
        logger.warning("blocked unsafe liveness URL %s: %s", url, exc)
        return "closed", False, False

    await _pace_host(host)

    try:
        # follow_redirects=False — we want to inspect the Location header
        # ourselves so we can detect "redirect to /jobs" patterns.
        resp = await client.head(url, follow_redirects=False)
    except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError) as exc:
        logger.debug("url-check transient failure %s: %s", url, type(exc).__name__)
        return "unreachable", True, False
    except httpx.RequestError as exc:
        # Things like InvalidURL, UnsupportedProtocol — definitively dead.
        logger.debug("url-check hard failure %s: %s", url, exc)
        return "closed", False, False

    status = resp.status_code

    if 200 <= status < 300:
        # Soft-404 detection: many job boards return HTTP 200 OK on a removed
        # vacancy with body "no longer accepting applications". Only fires
        # for hosts in SOFT_404_MARKERS — others stay free of GET overhead.
        if await _soft_404_body_check(url, host, client):
            return "closed", False, True
        return "active", False, False
    if status in (404, 410):
        return "closed", False, False
    if 300 <= status < 400:
        # Some sites refuse HEAD with 405 and respond with a 3xx to a login
        # page — distinguishing that from a real "removed" redirect needs
        # GET semantics. Cheap heuristic: classify by Location.
        return _classify_redirect(resp.headers.get("location")), False, False
    if status in (401, 403):
        # Auth-required page is *probably* still alive (the listing exists,
        # we just can't see it). Don't mark it closed.
        return "active", False, False
    if status == 405:
        # Method Not Allowed → fall back to streamed GET headers only so a
        # hostile server cannot stream gigabytes into RAM within the timeout.
        try:
            async with client.stream("GET", url, follow_redirects=False) as get_resp:
                get_status = get_resp.status_code
                get_location = get_resp.headers.get("location")
        except httpx.RequestError:
            return "unreachable", True, False
        if 200 <= get_status < 300:
            if await _soft_404_body_check(url, host, client):
                return "closed", False, True
            return "active", False, False
        if get_status in (404, 410):
            return "closed", False, False
        if 300 <= get_status < 400:
            return _classify_redirect(get_location), False, False
        if get_status >= 500:
            return "unreachable", True, False
        return "active", False, False
    if status >= 500:
        return "unreachable", True, False

    # Catch-all: don't false-positive close.
    return "active", False, False


async def run_url_check_pass(session: AsyncSession) -> dict[str, int]:
    """One scheduler tick: pick the oldest-checked ``url_check_per_run`` jobs,
    HEAD-ping them, and persist the result.

    Returns counters: ``{checked, active, closed, unreachable, skipped}``.
    """
    if not settings.url_check_enabled:
        return {"checked": 0, "active": 0, "closed": 0, "unreachable": 0, "skipped": 0}

    cutoff = _utcnow_naive() - timedelta(hours=settings.url_check_recheck_hours)

    # Picker:
    #   * Skip jobs without a URL (nothing to ping).
    #   * Skip jobs already checked within the recheck window.
    #   * NULLS FIRST — never-checked jobs go first.
    result = await session.execute(
        select(Job)
        .where(
            Job.url.isnot(None),
            Job.url != "",
            or_(Job.url_checked_at.is_(None), Job.url_checked_at < cutoff),
            # A suppressed duplicate must not be revived as 'active'.
            or_(Job.url_status.is_(None), Job.url_status != URL_STATUS_SUPPRESSED),
        )
        .order_by(Job.url_checked_at.asc().nullsfirst())
        .limit(settings.url_check_per_run)
    )
    jobs = result.scalars().all()
    if not jobs:
        return {"checked": 0, "active": 0, "closed": 0, "unreachable": 0, "skipped": 0, "soft_404": 0}

    semaphore = asyncio.Semaphore(settings.url_check_concurrency)
    counts = {"checked": 0, "active": 0, "closed": 0, "unreachable": 0, "skipped": 0, "soft_404": 0}

    timeout = httpx.Timeout(settings.url_check_timeout_seconds)
    headers = {"User-Agent": USER_AGENT, "Accept": "*/*"}

    async with httpx.AsyncClient(
        timeout=timeout,
        headers=headers,
        http2=False,
        trust_env=False,
    ) as client:

        async def _one(job: Job) -> None:
            async with semaphore:
                try:
                    new_status, transient, via_soft_404 = await check_url(job.url, client)
                except Exception:
                    logger.exception("url-check unexpected error for job %s", job.id)
                    counts["skipped"] += 1
                    return

                now = _utcnow_naive()
                if transient:
                    job.url_check_failures = (job.url_check_failures or 0) + 1
                    if job.url_check_failures >= settings.url_check_max_failures:
                        job.url_status = "unreachable"
                        counts["unreachable"] += 1
                    else:
                        # Don't update status yet — wait for confirmation.
                        counts["unreachable"] += 1
                else:
                    job.url_status = new_status
                    job.url_check_failures = 0
                    counts[new_status] = counts.get(new_status, 0) + 1
                    if via_soft_404:
                        counts["soft_404"] += 1

                job.url_checked_at = now
                counts["checked"] += 1

        await asyncio.gather(*(_one(j) for j in jobs))

    await session.commit()
    return counts

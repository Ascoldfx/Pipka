"""Profile fingerprinting for score-cache invalidation.

We tag every ``JobScore`` row with two pieces of provenance:

* ``profile_hash`` — sha256 of the user's scoring-relevant profile fields,
  serialised in a stable order. Changes when the user edits anything that
  could change a score (resume, target titles, languages, etc.).
* ``model_version`` — the AI backend identifier (``gemini-3.5-flash-lite``,
  ``claude-sonnet-4-20250514``, ``meta/llama-3.3-70b-instruct``). Changes when we
  swap models or rev a model version.

Application code reads these to decide whether a cached score is still
valid for a given (user, model) pair, and to selectively invalidate scores
on profile changes without a global re-score.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from app.config import settings
from app.models.user import UserProfile

# Increment whenever deterministic pre-filter semantics change. This makes
# existing JobScore rows stale even when the user did not edit their profile.
SCORING_RULES_VERSION = "2026-08-01.1"

# Backend identifiers — pulled from settings so an env-only model bump
# automatically invalidates downstream caches without code changes.
def gemini_scoring_pool() -> list[tuple[str, int]]:
    """Gemini scoring models with their daily request budgets, preferred first."""
    pool: list[tuple[str, int]] = []
    for part in (settings.gemini_scoring_models or "").split(","):
        name, _, limit = part.strip().partition(":")
        if name.strip():
            budget = int(limit) if limit.strip().isdigit() else settings.gemini_daily_request_limit
            pool.append((name.strip(), budget))
    return pool or [(settings.gemini_scoring_model, settings.gemini_daily_request_limit)]


def gemini_model_version(model: str) -> str:
    return f"gemini:{model}"


MODEL_GEMINI = lambda: gemini_model_version(gemini_scoring_pool()[0][0])   # noqa: E731
MODEL_NVIDIA = lambda: f"nvidia:{settings.nvidia_model}"           # noqa: E731


def current_primary_model_version() -> str:
    """Return the configured authoritative scorer for cache validation.

    A temporary NVIDIA fallback must not make current Gemini scores stale.
    Conversely, fallback scores return to the queue once Gemini recovers.
    """
    if settings.gemini_api_key:
        return MODEL_GEMINI()
    if settings.nvidia_api_key:
        return MODEL_NVIDIA()
    return "none"


def valid_score_model_versions() -> tuple[str, ...]:
    """Models that make a current-profile score cacheable."""
    versions = ["prefilter"]
    if settings.gemini_api_key:
        # Every pool model is authoritative: a batch scored by the fallback
        # model must not send the job back to the queue.
        for model in [m for m, _ in gemini_scoring_pool()] + [settings.gemini_scoring_model]:
            if gemini_model_version(model) not in versions:
                versions.append(gemini_model_version(model))
    if settings.nvidia_api_key:
        versions.append(MODEL_NVIDIA())
    return tuple(versions)

# The set of profile attributes that influence scoring. Order is fixed so
# the resulting JSON serialisation is deterministic across runs.
# languages / salary / experience_years removed (May 2026) — no longer
# part of the scoring prompt, so they must not affect the cache key either.
# (Changing this set re-hashes every profile once → a one-time gradual
# re-score via the Phase 2b backfill path, which is correct: the prompt
# genuinely changed.)
_PROFILE_FIELDS: tuple[str, ...] = (
    "resume_text",
    "target_titles",
    "work_mode",
    "preferred_countries",
    "excluded_keywords",
    "excluded_companies",
    "english_only",
    "target_companies",
)


def compute_profile_hash(profile: UserProfile | None) -> str | None:
    """Return a 64-char hex sha256 of the scoring-relevant profile fields,
    or ``None`` if the profile is missing.

    Lists/dicts are serialised with sorted keys; whitespace is stripped from
    string fields so trivial edits ("Sales Manager " → "Sales Manager") don't
    spuriously invalidate cached scores.
    """
    if profile is None:
        return None

    payload: dict[str, Any] = {"_rules_version": SCORING_RULES_VERSION}
    for field in _PROFILE_FIELDS:
        value = getattr(profile, field, None)
        if isinstance(value, str):
            value = value.strip()
        elif isinstance(value, list):
            # Normalise: strip + drop empties, sort for stability.
            value = sorted(
                (v.strip() if isinstance(v, str) else v for v in value if v not in (None, "")),
                key=lambda x: (str(type(x).__name__), str(x)),
            )
        # dicts (e.g. ``languages={"en":"C1","de":"B1"}``) serialise stably
        # via ``sort_keys=True`` below.
        payload[field] = value

    blob = json.dumps(payload, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(blob.encode("utf-8")).hexdigest()

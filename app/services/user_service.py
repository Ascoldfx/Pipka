from __future__ import annotations

import hashlib
import hmac
import re
import secrets

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.models.user import User, UserProfile


class UserAccessDenied(PermissionError):
    """The identity is inactive or is not allowed to register."""


_ACCESS_KEY_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"
_ACCESS_KEY_CLEAN_RE = re.compile(r"[^A-Z0-9]")


def generate_access_key() -> str:
    """Mint an 80-bit unambiguous Mullvad-style access key (PIPKA-XXXX-XXXX-XXXX-XXXX)."""
    groups = [
        "".join(secrets.choice(_ACCESS_KEY_ALPHABET) for _ in range(4))
        for _ in range(4)
    ]
    return "PIPKA-" + "-".join(groups)


def normalise_access_key(raw: str) -> str:
    """Validate and canonicalise a user-supplied access key."""
    cleaned = _ACCESS_KEY_CLEAN_RE.sub("", (raw or "").upper())
    if cleaned.startswith("PIPKA"):
        cleaned = cleaned[5:]
    if len(cleaned) != 16 or any(ch not in _ACCESS_KEY_ALPHABET for ch in cleaned):
        raise ValueError("Invalid access key format")
    groups = [cleaned[i : i + 4] for i in range(0, 16, 4)]
    return "PIPKA-" + "-".join(groups)


def hash_access_key(raw: str) -> str:
    """Compute keyed HMAC-SHA256 of a canonical access key."""
    from app.config import settings

    canonical = normalise_access_key(raw)
    return hmac.new(
        settings.session_secret.encode("utf-8"),
        f"pipka-access-key:{canonical}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


async def create_anonymous_key_user(
    session: AsyncSession,
    *,
    language: str = "en",
) -> tuple[User, str]:
    """Create a zero-PII account authenticated solely by a random access key."""
    from app.config import settings

    if not settings.allow_public_registration:
        raise UserAccessDenied("Registration is closed")

    for _ in range(5):
        raw_key = generate_access_key()
        digest = hash_access_key(raw_key)
        existing = (
            await session.execute(select(User.id).where(User.access_key_hash == digest))
        ).scalar_one_or_none()
        if existing is None:
            break
    else:
        raise RuntimeError("Could not allocate a unique access key")

    user = User(
        access_key_hash=digest,
        email=None,
        google_sub=None,
        telegram_id=None,
        name=None,
        avatar_url=None,
        role="user",
        language=language or "en",
        credits=settings.default_user_trial_credits,
    )
    session.add(user)
    await session.commit()
    await session.refresh(user)
    return user, raw_key


async def authenticate_access_key(raw_key: str, session: AsyncSession) -> User:
    """Resolve an active User from an anonymous access key."""
    try:
        digest = hash_access_key(raw_key)
    except ValueError as exc:
        raise UserAccessDenied("Invalid access key") from exc

    result = await session.execute(
        select(User).options(selectinload(User.profile)).where(User.access_key_hash == digest)
    )
    user = result.scalar_one_or_none()
    if user is None:
        raise UserAccessDenied("Invalid access key")
    if not user.is_active:
        raise UserAccessDenied("Account is inactive")
    return user


def _csv_values(raw: str) -> set[str]:
    return {value.strip().casefold() for value in raw.split(",") if value.strip()}


def _allowed_telegram_ids() -> set[int]:
    from app.config import settings

    result: set[int] = set()
    for value in settings.allowed_telegram_ids.split(","):
        value = value.strip()
        if value and value.lstrip("-").isdigit():
            result.add(int(value))
    return result


async def get_or_create_user(telegram_id: int, name: str | None, session: AsyncSession) -> User:
    result = await session.execute(
        select(User).options(selectinload(User.profile)).where(User.telegram_id == telegram_id)
    )
    user = result.scalar_one_or_none()
    if user is not None and not user.is_active:
        raise UserAccessDenied("Account is inactive")
    # Telegram bot is owner-only regardless of web ALLOW_PUBLIC_REGISTRATION.
    if telegram_id not in _allowed_telegram_ids():
        raise UserAccessDenied("Registration is closed")
    if user is None:
        user = User(telegram_id=telegram_id, name=name)
        session.add(user)
        await session.flush()
    return user


async def get_or_create_google_user(
    google_sub: str, email: str, name: str | None, avatar_url: str | None, session: AsyncSession
) -> User:
    """Find user by google_sub or email, or create a new one."""
    from app.config import settings

    clean_email = email.strip()
    normalised_email = clean_email.casefold()

    # 1) Try by google_sub
    result = await session.execute(
        select(User).options(selectinload(User.profile)).where(User.google_sub == google_sub)
    )
    user = result.scalar_one_or_none()

    # 2) Try by email case-insensitively (may exist from Telegram with same email)
    if user is None:
        result = await session.execute(
            select(User)
            .options(selectinload(User.profile))
            .where(func.lower(User.email) == normalised_email)
        )
        user = result.scalar_one_or_none()
        if user:
            user.google_sub = google_sub  # link Google identity

    if user is not None and not user.is_active:
        raise UserAccessDenied("Account is inactive")

    admin_emails = _csv_values(settings.admin_emails)

    # 3) Create new user only when registration policy permits it.
    if user is None:
        invited_emails = _csv_values(settings.allowed_user_emails)
        if (
            not settings.allow_public_registration
            and normalised_email not in admin_emails
            and normalised_email not in invited_emails
        ):
            raise UserAccessDenied("Registration is closed")
        role = "admin" if normalised_email in admin_emails else "user"
        user = User(
            google_sub=google_sub,
            email=clean_email,
            name=name,
            avatar_url=avatar_url,
            role=role,
        )
        session.add(user)
        await session.flush()

    # Update avatar/name if changed
    if avatar_url and user.avatar_url != avatar_url:
        user.avatar_url = avatar_url
    if name and not user.name:
        user.name = name

    await session.commit()
    return user


async def ensure_profile(user: User, session: AsyncSession) -> UserProfile:
    if user.profile:
        return user.profile
    profile = UserProfile(user_id=user.id)
    session.add(profile)
    await session.flush()
    user.profile = profile
    return profile


async def update_profile(user: User, session: AsyncSession, **kwargs) -> UserProfile:
    profile = await ensure_profile(user, session)
    for key, value in kwargs.items():
        if hasattr(profile, key):
            setattr(profile, key, value)
    await session.commit()
    return profile

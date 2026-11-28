"""Google OAuth2 authentication routes."""
from __future__ import annotations

import logging

from authlib.integrations.starlette_client import OAuth
from fastapi import APIRouter, Request
from fastapi.responses import RedirectResponse

from app.config import settings
from app.database import async_session
from app.scoring.matcher import normalise_ui_language, resolve_user_language
from app.services.user_service import UserAccessDenied, get_or_create_google_user

logger = logging.getLogger(__name__)

router = APIRouter(tags=["auth"])

oauth = OAuth()
oauth.register(
    name="google",
    client_id=settings.google_client_id,
    client_secret=settings.google_client_secret,
    server_metadata_url="https://accounts.google.com/.well-known/openid-configuration",
    client_kwargs={"scope": "openid email profile"},
)


def _verified_google_identity(userinfo) -> tuple[str, str] | None:
    """Return the immutable subject/email only for a verified Google email."""
    if not userinfo:
        return None
    google_sub = str(userinfo.get("sub", "")).strip()
    email = str(userinfo.get("email", "")).strip()
    if not google_sub or not email or userinfo.get("email_verified") is not True:
        return None
    return google_sub, email


@router.get("/auth/google/login")
async def google_login(request: Request):
    """Redirect user to Google OAuth consent screen."""
    redirect_uri = str(request.url_for("google_callback"))
    # Ensure HTTPS in production (behind Cloudflare)
    if "pipka.net" in redirect_uri:
        redirect_uri = redirect_uri.replace("http://", "https://")
    return await oauth.google.authorize_redirect(request, redirect_uri)


@router.get("/auth/google/callback")
async def google_callback(request: Request):
    """Handle Google OAuth callback, create/login user, set session."""
    try:
        token = await oauth.google.authorize_access_token(request)
    except Exception as e:
        logger.exception("OAuth callback failed: %s", e)
        return RedirectResponse(url="/?error=auth_failed")

    userinfo = token.get("userinfo")
    if not userinfo:
        return RedirectResponse(url="/?error=no_userinfo")

    identity = _verified_google_identity(userinfo)
    if identity is None:
        logger.warning("OAuth rejected an incomplete or unverified Google identity")
        return RedirectResponse(url="/?error=unverified_email")
    google_sub, email = identity
    name = userinfo.get("name", "")
    avatar = userinfo.get("picture", "")

    async with async_session() as session:
        try:
            user = await get_or_create_google_user(google_sub, email, name, avatar, session)
        except UserAccessDenied:
            request.session.clear()
            logger.warning("OAuth access denied by registration policy")
            return RedirectResponse(url="/?error=access_denied")

        # Persist guest language selection for new / non-onboarded regular users,
        # while leaving the owner's (admin) account language untouched.
        pref_lang = request.cookies.get("pipka_pref_lang")
        if pref_lang and user.role != "admin" and not user.onboarded:
            resolved_pref = normalise_ui_language(pref_lang, default="")
            if resolved_pref and user.language != resolved_pref:
                user.language = resolved_pref
                await session.commit()

        # Session-fixation defense: clear ANY pre-login state before writing
        # the authenticated identity. If an attacker pre-set ``pipka_session``
        # on the victim's browser (subdomain XSS, MITM on plain HTTP, etc.),
        # the cookie they planted now carries no privileges.
        request.session.clear()

        # Store user in session cookie. CSRF token is intentionally rotated
        # by clear() — CSRFMiddleware will mint a fresh one on the next
        # response.
        request.session["user_id"] = user.id
        request.session["user_email"] = user.email
        request.session["user_name"] = user.name or ""
        request.session["user_avatar"] = user.avatar_url or ""
        request.session["user_role"] = user.role
        logger.info("Successfully logged in user %s (id=%s, role=%s)", user.email, user.id, user.role)

    return RedirectResponse(url="/", status_code=302)


@router.post("/auth/logout")
async def logout(request: Request):
    """Clear session. POST + CSRF-protected — a GET logout was vulnerable
    to forced-logout via ``<img src="/auth/logout">`` embedded in any page
    a logged-in user happened to visit. Returns JSON; the SPA navigates
    on success.
    """
    request.session.clear()
    return {"ok": True}


@router.get("/api/me")
async def get_me(request: Request):
    user_id = request.session.get("user_id")
    csrf_token = request.session.get("csrf_token", "")
    logger.info("API /api/me called: user_id=%s session_keys=%s", user_id, list(request.session.keys()))
    if not user_id:
        guest_lang = normalise_ui_language(request.cookies.get("pipka_pref_lang"), default="en")
        return {
            "authenticated": False,
            "role": "guest",
            "language": guest_lang,
            "csrf_token": csrf_token,
        }

    # One short query for the live telegram_id — session has it from login,
    # but the scheduler's Forbidden handler updates the DB row only.
    telegram_linked = False
    onboarded = False
    credits_val = 50
    subscription_tier = "free"
    unlimited_credits = False
    has_resume = False
    has_titles = False
    has_countries = False
    user_language = "en"
    async with async_session() as session:
        from sqlalchemy import select  # noqa: PLC0415
        from sqlalchemy.orm import selectinload  # noqa: PLC0415
        from app.models.user import User  # noqa: PLC0415
        from app.services.billing_service import has_unlimited_credits  # noqa: PLC0415
        result = await session.execute(
            select(User).options(selectinload(User.profile)).where(User.id == user_id)
        )
        user_row = result.scalar_one_or_none()
        if user_row:
            telegram_linked = user_row.telegram_id is not None
            onboarded = user_row.onboarded
            credits_val = user_row.credits
            subscription_tier = user_row.subscription_tier or "free"
            unlimited_credits = has_unlimited_credits(user_row)
            user_language = resolve_user_language(user_row)
            p = user_row.profile
            if p:
                has_resume = bool((p.resume_text or "").strip())
                has_titles = bool(p.target_titles or [])
                has_countries = bool(p.preferred_countries or [])

    return {
        "authenticated": True,
        "user_id": user_id,
        "email": request.session.get("user_email", ""),
        "name": request.session.get("user_name", ""),
        "avatar": request.session.get("user_avatar", ""),
        "role": request.session.get("user_role", "user"),
        "language": user_language,
        "credits": credits_val,
        "subscription_tier": subscription_tier,
        "unlimited_credits": unlimited_credits,
        "onboarded": onboarded,
        "has_resume": has_resume,
        "has_titles": has_titles,
        "has_countries": has_countries,
        "profile_complete": bool(has_resume and has_titles and has_countries),
        "csrf_token": csrf_token,
        "telegram_linked": telegram_linked,
    }

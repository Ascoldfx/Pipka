"""Admin endpoints — user inspection, soft-delete, and promo/VIP tokens."""
from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import selectinload

from app.api._helpers import _drop_role_cache, require_admin_async
from app.database import async_session
from app.models.user import PromoToken, PromoTokenRedemption, User
from app.services.billing_service import PromoTokenError, create_promo_token
from app.services.ops_service import record_ops_event

logger = logging.getLogger(__name__)

router = APIRouter()


@router.get("/api/admin/user/{user_id}/profile")
async def admin_get_user_profile(request: Request, user_id: int):
    """Admin only: fetch bounded profile metadata for a specific user ID."""
    await require_admin_async(request)
    async with async_session() as session:
        result = await session.execute(
            select(User).options(selectinload(User.profile)).where(User.id == user_id)
        )
        user = result.scalar_one_or_none()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")

        p = user.profile
        resume_text = p.resume_text if p and p.resume_text else ""
        response = {
            "id": user.id,
            "email": user.email,
            "name": user.name,
            "role": user.role,
            "is_active": user.is_active,
            "joined": user.created_at.isoformat() if user.created_at else None,
            "profile": {
                # The admin UI only renders a short preview. Returning the
                # entire resume needlessly expands the impact of an admin
                # session leak or browser-extension compromise.
                "resume_preview": resume_text[:1500],
                "resume_truncated": len(resume_text) > 1500,
                "target_titles": p.target_titles if p else [],
                "work_mode": p.work_mode if p else "any",
                "preferred_countries": p.preferred_countries if p else [],
                "hidden_countries": p.hidden_countries if p else [],
                "excluded_keywords": p.excluded_keywords if p else [],
                "excluded_companies": p.excluded_companies if p else [],
                "english_only": p.english_only if p else False,
                "target_companies": p.target_companies if p else [],
            } if p else None,
        }
    await record_ops_event(
        "admin_action",
        "success",
        source="user_profile_view",
        message="Admin viewed user profile",
        payload={
            "actor_user_id": request.session.get("user_id"),
            "target_user_id": user_id,
        },
    )
    return response


@router.delete("/api/admin/user/{user_id}")
async def admin_delete_user(request: Request, user_id: int):
    """Admin only: soft-delete a user (sets ``is_active=False``)."""
    await require_admin_async(request)
    actor_user_id = request.session.get("user_id")
    if actor_user_id == user_id:
        await record_ops_event(
            "admin_action",
            "denied",
            source="user_deactivate",
            message="Administrator tried to deactivate own account",
            payload={"actor_user_id": actor_user_id, "target_user_id": user_id},
        )
        raise HTTPException(status_code=409, detail="Administrators cannot deactivate themselves")

    async with async_session() as session:
        result = await session.execute(select(User).where(User.id == user_id))
        user = result.scalar_one_or_none()
        if not user:
            raise HTTPException(status_code=404, detail="User not found")
        if user.role == "admin":
            await record_ops_event(
                "admin_action",
                "denied",
                source="user_deactivate",
                message="Administrator tried to deactivate another administrator",
                payload={"actor_user_id": actor_user_id, "target_user_id": user_id},
            )
            raise HTTPException(status_code=409, detail="Administrators cannot deactivate another admin")
        user.is_active = False
        await session.commit()
        # Drop the cached role for the deactivated user so a stale "admin"
        # entry doesn't survive in another worker's _ROLE_CACHE.
        _drop_role_cache(user_id)
    await record_ops_event(
        "admin_action",
        "success",
        source="user_deactivate",
        message="Admin deactivated user",
        payload={"actor_user_id": actor_user_id, "target_user_id": user_id},
    )
    return {"ok": True}


class CreatePromoTokenRequest(BaseModel):
    code: str | None = None
    token_type: str = "credits"  # "credits" or "vip"
    credits_amount: int = 0
    max_uses: int = 1
    target_email: str | None = None
    target_user_id: int | None = None
    note: str | None = None


def _serialize_promo_token(token: PromoToken, redemptions: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {
        "id": token.id,
        "code": token.code,
        "token_type": token.token_type,
        "grant_vip": token.token_type == "vip",
        "credits_amount": token.credits_amount,
        "max_uses": token.max_uses,
        "uses_count": token.uses_count,
        "target_email": token.target_email,
        "target_user_id": token.target_user_id,
        "note": token.note,
        "is_active": token.is_active,
        "expires_at": token.expires_at.isoformat() if token.expires_at else None,
        "created_at": token.created_at.isoformat() if token.created_at else None,
        "redemptions": redemptions or [],
    }


@router.get("/api/admin/tokens")
async def admin_list_tokens(request: Request):
    """Admin only: list promo / VIP tokens."""
    await require_admin_async(request)
    async with async_session() as session:
        result = await session.execute(
            select(PromoToken)
            .options(selectinload(PromoToken.redemptions).selectinload(PromoTokenRedemption.user))
            .order_by(PromoToken.created_at.desc(), PromoToken.id.desc())
            .limit(100)
        )
        tokens = result.scalars().all()
        items = []
        for t in tokens:
            reds = [
                {
                    "user_id": r.user_id,
                    "user_name": r.user.name if r.user else None,
                    "user_email": r.user.email if r.user else None,
                    "redeemed_at": r.redeemed_at.isoformat() if r.redeemed_at else None,
                }
                for r in (t.redemptions or [])
            ]
            items.append(_serialize_promo_token(t, reds))
        return {"tokens": items}


@router.post("/api/admin/tokens")
async def admin_create_token(request: Request, req: CreatePromoTokenRequest):
    """Admin only: create a promo or VIP token for selected or specific users."""
    await require_admin_async(request)
    actor_user_id = request.session.get("user_id")
    async with async_session() as session:
        try:
            token = await create_promo_token(
                session,
                code=req.code,
                token_type=req.token_type,
                credits_amount=req.credits_amount,
                max_uses=req.max_uses,
                target_email=req.target_email,
                target_user_id=req.target_user_id,
                note=req.note,
                created_by_user_id=actor_user_id,
            )
        except PromoTokenError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from None

        data = _serialize_promo_token(token)

    await record_ops_event(
        "admin_action",
        "success",
        source="promo_token_create",
        message=f"Admin created token {data['code']} ({data['token_type']})",
        payload={
            "actor_user_id": actor_user_id,
            "token_id": data["id"],
            "code": data["code"],
            "token_type": data["token_type"],
            "credits_amount": data["credits_amount"],
            "max_uses": data["max_uses"],
            "target_email": data["target_email"],
            "target_user_id": data["target_user_id"],
        },
    )
    return {"ok": True, "token": data}


@router.delete("/api/admin/tokens/{token_id}")
async def admin_deactivate_token(request: Request, token_id: int):
    """Admin only: deactivate a promo token."""
    await require_admin_async(request)
    actor_user_id = request.session.get("user_id")
    async with async_session() as session:
        result = await session.execute(select(PromoToken).where(PromoToken.id == token_id))
        token = result.scalar_one_or_none()
        if not token:
            raise HTTPException(status_code=404, detail="Token not found")
        token.is_active = False
        code = token.code
        await session.commit()

    await record_ops_event(
        "admin_action",
        "success",
        source="promo_token_revoke",
        message=f"Admin deactivated token {code}",
        payload={"actor_user_id": actor_user_id, "token_id": token_id, "code": code},
    )
    return {"ok": True}

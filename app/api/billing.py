from __future__ import annotations

import logging
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.api._helpers import get_current_user
from app.config import settings
from app.database import get_db
from app.models.user import PaymentTransaction, User
from app.services.billing_service import (
    BillingUnavailableError,
    PromoTokenError,
    create_checkout_invoice,
    fulfill_payment_transaction,
    has_unlimited_credits,
    live_billing_configured,
    redeem_promo_token,
    sandbox_billing_enabled,
    verify_cryptomus_signature,
)
from app.api._ratelimit import check_rate_limit
from app.services.ops_service import record_ops_event

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["billing"])


class CheckoutRequest(BaseModel):
    package_tier: str  # "starter" or "pro"


PROMO_REDEEM_KEY = "promo-redeem"
PROMO_REDEEM_LIMIT = 5
PROMO_REDEEM_WINDOW_S = 3600


class RedeemTokenRequest(BaseModel):
    code: str


@router.get("/billing/balance")
async def get_billing_balance(
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Get the current credit balance, purchase history, and active pricing plans."""
    res = await session.execute(
        select(PaymentTransaction)
        .where(PaymentTransaction.user_id == current_user.id)
        .order_by(PaymentTransaction.created_at.desc())
        .limit(20)
    )
    transactions = res.scalars().all()

    tx_history = [
        {
            "id": tx.id,
            "amount_usd": tx.amount_usd,
            "credits_added": tx.credits_added,
            "status": tx.status,
            "provider": tx.provider,
            "payment_url": tx.payment_url,
            "created_at": tx.created_at.isoformat() if tx.created_at else None,
        }
        for tx in transactions
    ]

    return {
        "credits": current_user.credits,
        "total_credits_purchased": current_user.total_credits_purchased,
        "subscription_tier": current_user.subscription_tier,
        "unlimited_credits": has_unlimited_credits(current_user),
        "plans": {
            "starter": {
                "name": "Starter",
                "price_usd": settings.billing_starter_price_usd,
                "credits": settings.billing_starter_credits,
            },
            "pro": {
                "name": "Pro",
                "price_usd": settings.billing_pro_price_usd,
                "credits": settings.billing_pro_credits,
            },
        },
        "test_mode": sandbox_billing_enabled(),
        "history": tx_history,
    }


@router.post("/billing/checkout")
async def checkout(
    req: CheckoutRequest,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Create a new payment transaction and return payment checkout URL."""
    tier = req.package_tier.lower()
    if tier not in ("starter", "pro"):
        raise HTTPException(status_code=400, detail="Invalid package tier. Must be 'starter' or 'pro'.")

    try:
        tx, payment_url = await create_checkout_invoice(current_user, tier, session)
    except BillingUnavailableError:
        logger.warning("Billing checkout unavailable for user_id=%s", current_user.id)
        raise HTTPException(status_code=503, detail="Payments are temporarily unavailable") from None

    return {
        "transaction_id": tx.id,
        "amount_usd": tx.amount_usd,
        "credits_added": tx.credits_added,
        "payment_url": payment_url,
        "status": tx.status,
    }


@router.post("/webhooks/crypto")
async def crypto_webhook(
    request: Request,
    session: AsyncSession = Depends(get_db),
) -> dict[str, str]:
    """Verified webhook listener for Cryptomus crypto payment notifications."""
    raw_body = await request.body()
    sign_header = request.headers.get("sign", "")

    # Fail closed. A missing secret must disable webhooks, never turn them
    # into an unauthenticated credit-issuing endpoint.
    if not live_billing_configured():
        raise HTTPException(status_code=503, detail="Payments are not configured")
    if not verify_cryptomus_signature(raw_body, sign_header):
        logger.warning("Crypto webhook signature verification failed")
        raise HTTPException(status_code=400, detail="Invalid signature")

    try:
        payload = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON payload")

    order_id = payload.get("order_id")
    payment_status = payload.get("status")
    provider_tx_id = payload.get("uuid")
    currency = payload.get("currency")
    raw_paid_amount = payload.get("payment_amount_usd")
    if raw_paid_amount in (None, ""):
        raw_paid_amount = payload.get("amount")

    if not order_id or not provider_tx_id:
        raise HTTPException(status_code=400, detail="Missing order_id or provider uuid")

    if payment_status in ("paid", "paid_over"):
        try:
            paid_amount_usd = float(raw_paid_amount)
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="Invalid payment amount") from None

        success = await fulfill_payment_transaction(
            order_id,
            str(provider_tx_id),
            session,
            paid_amount_usd=paid_amount_usd,
            paid_currency=str(currency) if currency is not None else "USD",
        )
        if success:
            return {"status": "ok", "message": "Transaction fulfilled"}
        raise HTTPException(status_code=400, detail="Transaction verification failed")

    return {"status": "ignored", "message": f"Payment status is {payment_status}"}


@router.post("/billing/test-fulfill/{tx_id}")
async def test_fulfill_checkout(
    tx_id: str,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Sandbox endpoint to complete a test transaction during development."""
    if not sandbox_billing_enabled():
        raise HTTPException(status_code=404, detail="Not found")
    res = await session.execute(
        select(PaymentTransaction).where(
            PaymentTransaction.id == tx_id,
            PaymentTransaction.user_id == current_user.id,
        )
    )
    tx = res.scalar_one_or_none()
    if not tx:
        raise HTTPException(status_code=404, detail="Transaction not found")

    success = await fulfill_payment_transaction(tx.id, "sandbox_test_tx", session)
    if not success:
        raise HTTPException(status_code=400, detail="Could not fulfill transaction")

    await session.refresh(current_user)
    return {
        "status": "paid",
        "credits": current_user.credits,
        "message": f"Successfully added {tx.credits_added} credits!",
    }


@router.post("/billing/redeem")
async def redeem_token_endpoint(
    req: RedeemTokenRequest,
    current_user: User = Depends(get_current_user),
    session: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Redeem a promo or VIP access token for the current user."""
    # Custom codes such as "VIP-ANTON" are guessable; the global per-IP API
    # limit alone would allow ~18k attempts per hour.
    check_rate_limit(user_id=current_user.id, key=PROMO_REDEEM_KEY,
                     limit=PROMO_REDEEM_LIMIT, window_s=PROMO_REDEEM_WINDOW_S)
    try:
        redemption = await redeem_promo_token(current_user, req.code, session)
    except PromoTokenError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from None

    parts = []
    if redemption.granted_vip:
        parts.append("VIP unlimited status activated")
    if redemption.credits_granted > 0:
        parts.append(f"+{redemption.credits_granted} credits added")
    msg = " · ".join(parts) if parts else "Token redeemed"

    await record_ops_event(
        "promo_redeem",
        "success",
        source="billing",
        message=f"User {current_user.id} redeemed token ({msg})",
        payload={
            "user_id": current_user.id,
            "token_id": redemption.token_id,
            "credits_granted": redemption.credits_granted,
            "granted_vip": redemption.granted_vip,
        },
    )

    return {
        "status": "ok",
        "credits_added": redemption.credits_granted,
        "granted_vip": redemption.granted_vip,
        "credits": current_user.credits,
        "subscription_tier": current_user.subscription_tier,
        "unlimited_credits": has_unlimited_credits(current_user),
        "message": msg,
    }

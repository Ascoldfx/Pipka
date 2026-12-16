from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import re
import secrets
import uuid
from datetime import datetime, timezone

import httpx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import settings
from app.models.user import PaymentTransaction, PromoToken, PromoTokenRedemption, User

logger = logging.getLogger(__name__)

CRYPTOMUS_API_URL = "https://api.cryptomus.com/v1/payment"


class BillingUnavailableError(RuntimeError):
    """Raised when checkout cannot safely be offered to a user."""


class PromoTokenError(ValueError):
    """Raised when a promo token cannot be created or redeemed."""


_PROMO_CODE_RE = re.compile(r"^[A-Z0-9][A-Z0-9_-]{2,63}$")
_PROMO_ALPHABET = "23456789ABCDEFGHJKLMNPQRSTUVWXYZ"


def has_unlimited_credits(user: User | None) -> bool:
    """Return True when the user is exempt from credit checks and deductions."""
    if user is None:
        return False
    return user.role == "admin" or getattr(user, "subscription_tier", "") == "vip"


def normalize_promo_code(raw: str) -> str:
    """Normalize and validate a promo token code."""
    code = (raw or "").strip().upper()
    if not _PROMO_CODE_RE.match(code):
        raise PromoTokenError("Token must be 3–64 characters (A–Z, 0–9, - or _)")
    return code


def generate_promo_code(prefix: str = "PIPKA") -> str:
    """Generate a human-friendly random promo token."""
    clean_prefix = re.sub(r"[^A-Z0-9]", "", (prefix or "PIPKA").upper())[:12] or "PIPKA"
    part1 = "".join(secrets.choice(_PROMO_ALPHABET) for _ in range(4))
    part2 = "".join(secrets.choice(_PROMO_ALPHABET) for _ in range(4))
    return f"{clean_prefix}-{part1}-{part2}"


def live_billing_configured() -> bool:
    """Return true only when Cryptomus can sign both invoices and webhooks."""
    return bool(settings.cryptomus_merchant_id and settings.cryptomus_payment_key)


def sandbox_billing_enabled() -> bool:
    """Allow development checkout only when no live payment credentials exist."""
    return bool(settings.billing_test_mode and not live_billing_configured())


def _generate_signature(data_json: str, payment_key: str) -> str:
    """Generate MD5 signature required by Cryptomus API."""
    encoded_json = base64.b64encode(data_json.encode("utf-8")).decode("utf-8")
    return hashlib.md5((encoded_json + payment_key).encode("utf-8")).hexdigest()


async def create_checkout_invoice(
    user: User, package_tier: str, session: AsyncSession
) -> tuple[PaymentTransaction, str]:
    """Create a new payment transaction and request payment URL from Cryptomus."""
    live_enabled = live_billing_configured()
    if not live_enabled and not sandbox_billing_enabled():
        raise BillingUnavailableError("Billing is not configured")

    if package_tier.lower() == "pro":
        amount_usd = settings.billing_pro_price_usd
        credits_added = settings.billing_pro_credits
    else: # starter
        amount_usd = settings.billing_starter_price_usd
        credits_added = settings.billing_starter_credits

    tx_id = str(uuid.uuid4())
    tx = PaymentTransaction(
        id=tx_id,
        user_id=user.id,
        amount_usd=amount_usd,
        credits_added=credits_added,
        status="pending",
        provider="cryptomus",
    )
    session.add(tx)
    await session.commit()
    await session.refresh(tx)

    payment_url = ""

    # Live Cryptomus Integration
    if live_enabled:
        payload_data = {
            "amount": f"{amount_usd:.2f}",
            "currency": "USD",
            "order_id": tx_id,
            "url_callback": "https://pipka.net/api/webhooks/crypto",
            "url_return": "https://pipka.net/?payment=success",
            "is_payment_multiple": False,
            "lifetime": 3600,
        }
        json_str = json.dumps(payload_data)
        signature = _generate_signature(json_str, settings.cryptomus_payment_key)
        headers = {
            "merchant": settings.cryptomus_merchant_id,
            "sign": signature,
            "Content-Type": "application/json",
        }

        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                resp = await client.post(CRYPTOMUS_API_URL, headers=headers, content=json_str)
                resp.raise_for_status()
                res_data = resp.json()
                payment_url = res_data.get("result", {}).get("url", "")
                provider_tx = res_data.get("result", {}).get("uuid", "")
                if provider_tx:
                    tx.provider_tx_id = provider_tx
        except Exception as exc:
            tx.status = "failed"
            await session.commit()
            logger.error("Cryptomus invoice creation error: %s", exc)
            raise BillingUnavailableError("Cryptomus invoice creation failed") from exc

    # Sandbox / test mode is deliberately opt-in and cannot be reached in
    # production simply because Cryptomus credentials are absent.
    if not payment_url:
        if not sandbox_billing_enabled():
            tx.status = "failed"
            await session.commit()
            raise BillingUnavailableError("Cryptomus did not return a payment URL")
        payment_url = f"https://pipka.net/?checkout_test_id={tx_id}"

    tx.payment_url = payment_url
    await session.commit()
    return tx, payment_url


def _md5_b64_signature(serialized: str, key: str) -> str:
    encoded = base64.b64encode(serialized.encode("utf-8")).decode("utf-8")
    return hashlib.md5((encoded + key).encode("utf-8")).hexdigest()


def verify_cryptomus_signature(raw_body: bytes, header_sign: str = "") -> bool:
    """Verify Cryptomus webhook MD5 signature (body ``sign`` field or header)."""
    if not settings.cryptomus_payment_key:
        return False
    try:
        parsed = json.loads(raw_body.decode("utf-8"))
        if not isinstance(parsed, dict):
            return False
        body_sign = parsed.get("sign")
        if isinstance(body_sign, str) and body_sign:
            unsigned = {k: v for k, v in parsed.items() if k != "sign"}
            compact = json.dumps(unsigned, separators=(",", ":"), ensure_ascii=False)
            # Cryptomus PHP json_encode(..., JSON_UNESCAPED_UNICODE) escapes "/".
            escaped_slashes = compact.replace("/", "\\/")
            expected_escaped = _md5_b64_signature(escaped_slashes, settings.cryptomus_payment_key)
            expected_plain = _md5_b64_signature(compact, settings.cryptomus_payment_key)
            return hmac.compare_digest(expected_escaped, body_sign) or hmac.compare_digest(
                expected_plain, body_sign
            )
        if header_sign:
            encoded = base64.b64encode(raw_body).decode("utf-8")
            computed_sign = hashlib.md5(
                (encoded + settings.cryptomus_payment_key).encode("utf-8")
            ).hexdigest()
            return hmac.compare_digest(computed_sign, header_sign)
        return False
    except Exception as e:
        logger.error("Signature verification error: %s", e)
        return False


async def fulfill_payment_transaction(
    tx_id: str,
    provider_tx_id: str | None,
    session: AsyncSession,
    *,
    paid_amount_usd: float | None = None,
    paid_currency: str | None = None,
) -> bool:
    """Fulfill a successful transaction by adding credits to the user account."""
    result = await session.execute(
        select(PaymentTransaction)
        .where(PaymentTransaction.id == tx_id)
        .with_for_update()
    )
    tx = result.scalar_one_or_none()
    if not tx:
        logger.warning("Payment transaction %s not found for fulfillment", tx_id)
        return False

    if tx.status == "paid":
        return True  # Already fulfilled (idempotent)

    if tx.provider_tx_id:
        if not provider_tx_id or not hmac.compare_digest(tx.provider_tx_id, provider_tx_id):
            logger.warning("Payment provider transaction mismatch for order %s", tx_id)
            return False

    if paid_currency is not None and paid_currency.strip().upper() != "USD":
        logger.warning(
            "Payment currency mismatch for order %s: got %r, expected USD",
            tx_id,
            paid_currency,
        )
        return False

    if paid_amount_usd is not None:
        import math

        expected_usd = float(tx.amount_usd or 0.0)
        if not math.isfinite(paid_amount_usd) or paid_amount_usd + 1e-6 < expected_usd:
            logger.warning(
                "Payment amount underpaid for order %s: paid=%r expected=%.2f",
                tx_id,
                paid_amount_usd,
                expected_usd,
            )
            return False

    tx.status = "paid"
    if provider_tx_id:
        tx.provider_tx_id = provider_tx_id

    # Fetch user and add credits
    user_res = await session.execute(select(User).where(User.id == tx.user_id))
    user = user_res.scalar_one_or_none()
    if user:
        user.credits += tx.credits_added
        user.total_credits_purchased += tx.credits_added
        logger.info(
            "Fulfilled transaction %s: added %d credits to user %s (new total: %d)",
            tx_id, tx.credits_added, user.id, user.credits,
        )

    await session.commit()
    return True


async def deduct_user_credits(user: User, count: int, session: AsyncSession) -> bool:
    """Deduct N credits from a user account if sufficient balance exists."""
    if count <= 0:
        raise ValueError("Credit deduction must be positive")

    from sqlalchemy import update

    result = await session.execute(
        update(User)
        .where(User.id == user.id, User.credits >= count)
        .values(credits=User.credits - count)
    )
    if not result.rowcount:
        logger.warning("User %s has insufficient credits for %d-credit deduction", user.id, count)
        await session.rollback()
        return False
    await session.commit()
    await session.refresh(user)
    return True


async def create_promo_token(
    session: AsyncSession,
    *,
    code: str | None = None,
    token_type: str = "credits",
    credits_amount: int = 0,
    max_uses: int = 1,
    target_email: str | None = None,
    target_user_id: int | None = None,
    note: str | None = None,
    expires_at: datetime | None = None,
    created_by_user_id: int | None = None,
) -> PromoToken:
    """Create a new promo token for credits or VIP unlimited access."""
    norm_type = (token_type or "credits").strip().lower()
    if norm_type not in ("credits", "vip"):
        raise PromoTokenError("Token type must be 'credits' or 'vip'")

    credits_val = int(credits_amount or 0)
    if credits_val < 0 or credits_val > 1_000_000:
        raise PromoTokenError("Credits amount must be between 0 and 1,000,000")
    if norm_type == "credits" and credits_val <= 0:
        raise PromoTokenError("Credits token must grant at least 1 credit")

    max_uses_val = int(max_uses or 1)
    if max_uses_val < 1 or max_uses_val > 10_000:
        raise PromoTokenError("max_uses must be between 1 and 10,000")

    if code and code.strip():
        final_code = normalize_promo_code(code)
        existing = (
            await session.execute(select(PromoToken).where(PromoToken.code == final_code))
        ).scalar_one_or_none()
        if existing is not None:
            raise PromoTokenError(f"Token '{final_code}' already exists")
    else:
        prefix = "VIP" if norm_type == "vip" else "PIPKA"
        for _ in range(10):
            candidate = generate_promo_code(prefix=prefix)
            existing = (
                await session.execute(select(PromoToken).where(PromoToken.code == candidate))
            ).scalar_one_or_none()
            if existing is None:
                final_code = candidate
                break
        else:
            raise PromoTokenError("Could not generate a unique token code")

    clean_email = (target_email or "").strip().lower() or None
    if clean_email and len(clean_email) > 320:
        raise PromoTokenError("Target email is too long")

    if target_user_id is not None:
        target_user = (
            await session.execute(select(User).where(User.id == target_user_id))
        ).scalar_one_or_none()
        if target_user is None:
            raise PromoTokenError(f"Target user #{target_user_id} not found")

    clean_note = (note or "").strip()[:255] or None

    token = PromoToken(
        code=final_code,
        token_type=norm_type,
        credits_amount=credits_val,
        max_uses=max_uses_val,
        uses_count=0,
        target_email=clean_email,
        target_user_id=target_user_id,
        note=clean_note,
        is_active=True,
        expires_at=expires_at,
        created_by_user_id=created_by_user_id,
    )
    session.add(token)
    await session.commit()
    await session.refresh(token)
    return token


async def redeem_promo_token(
    user: User, raw_code: str, session: AsyncSession
) -> PromoTokenRedemption:
    """Redeem a promo token for a specific user, granting credits and/or VIP status."""
    code = normalize_promo_code(raw_code)

    result = await session.execute(
        select(PromoToken).where(PromoToken.code == code).with_for_update()
    )
    token = result.scalar_one_or_none()
    if token is None or not token.is_active:
        raise PromoTokenError("Invalid or inactive token")

    now_utc = datetime.now(timezone.utc).replace(tzinfo=None)
    if token.expires_at is not None and token.expires_at < now_utc:
        raise PromoTokenError("This token has expired")

    if token.uses_count >= token.max_uses:
        raise PromoTokenError("This token has reached its maximum number of uses")

    if token.target_user_id is not None and token.target_user_id != user.id:
        raise PromoTokenError("This token is assigned to another user")

    if token.target_email:
        user_email = (user.email or "").strip().casefold()
        if not user_email or user_email != token.target_email.strip().casefold():
            raise PromoTokenError("This token is assigned to another email address")

    already = (
        await session.execute(
            select(PromoTokenRedemption).where(
                PromoTokenRedemption.token_id == token.id,
                PromoTokenRedemption.user_id == user.id,
            )
        )
    ).scalar_one_or_none()
    if already is not None:
        raise PromoTokenError("You have already redeemed this token")

    granted_vip = token.token_type == "vip"
    credits_granted = max(0, int(token.credits_amount or 0))

    if granted_vip:
        user.subscription_tier = "vip"
    if credits_granted > 0:
        user.credits += credits_granted
        user.total_credits_purchased += credits_granted

    token.uses_count += 1

    redemption = PromoTokenRedemption(
        token_id=token.id,
        user_id=user.id,
        credits_granted=credits_granted,
        granted_vip=granted_vip,
    )
    session.add(redemption)

    # Also log a transaction row so the user sees the redemption in Billing history
    tx = PaymentTransaction(
        id=str(uuid.uuid4()),
        user_id=user.id,
        amount_usd=0.0,
        credits_added=credits_granted,
        status="paid",
        provider="promo_token",
        provider_tx_id=f"TOKEN:{token.code}",
    )
    session.add(tx)

    await session.commit()
    await session.refresh(user)
    await session.refresh(redemption)
    return redemption

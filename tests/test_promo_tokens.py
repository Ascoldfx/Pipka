from pathlib import Path

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.models import Base
from app.models.user import User
from app.services.billing_service import (
    PromoTokenError,
    create_promo_token,
    has_unlimited_credits,
    redeem_promo_token,
)

ROOT = Path(__file__).resolve().parents[1]


@pytest_asyncio.fixture
async def db_session() -> AsyncSession:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with session_factory() as session:
        yield session
    await engine.dispose()


def test_new_user_default_language_is_english() -> None:
    user = User(name="Test User", email="test@example.com")
    assert user.language == "en" or User.__table__.columns["language"].default.arg == "en"

    dashboard = (ROOT / "app/static/dashboard.html").read_text()
    assert "return 'en';" in dashboard
    assert '<option value="en" selected>🇬🇧 EN</option>' in dashboard


def test_dark_mode_has_single_toggle_and_no_body_variable_shadowing() -> None:
    dashboard = (ROOT / "app/static/dashboard.html").read_text()
    assert ":root, html, body { --bg:#fff;" not in dashboard
    assert dashboard.count("function toggleTheme()") == 1
    assert dashboard.count("</head>") == 1


@pytest.mark.asyncio
async def test_promo_token_grants_credits(db_session: AsyncSession) -> None:
    user = User(name="Alice", email="alice@example.com", credits=10)
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)

    token = await create_promo_token(
        db_session,
        code="test-100",
        token_type="credits",
        credits_amount=100,
        max_uses=2,
    )
    assert token.code == "TEST-100"

    redemption = await redeem_promo_token(user, "test-100", db_session)
    assert redemption.credits_granted == 100
    assert redemption.granted_vip is False
    assert user.credits == 110
    assert not has_unlimited_credits(user)

    # Same user cannot redeem the same token twice
    with pytest.raises(PromoTokenError, match="already redeemed"):
        await redeem_promo_token(user, "TEST-100", db_session)


@pytest.mark.asyncio
async def test_promo_token_grants_vip_and_enforces_target_email(db_session: AsyncSession) -> None:
    vip_user = User(name="Selected User", email="vip@example.com", credits=0)
    other_user = User(name="Other User", email="other@example.com", credits=0)
    db_session.add_all([vip_user, other_user])
    await db_session.commit()
    await db_session.refresh(vip_user)
    await db_session.refresh(other_user)

    token = await create_promo_token(
        db_session,
        code="VIP-ONLY",
        token_type="vip",
        credits_amount=0,
        max_uses=1,
        target_email="vip@example.com",
    )

    # Wrong user is rejected
    with pytest.raises(PromoTokenError, match="another email"):
        await redeem_promo_token(other_user, token.code, db_session)

    # Target user succeeds and gets unlimited VIP status
    redemption = await redeem_promo_token(vip_user, "vip-only", db_session)
    assert redemption.granted_vip is True
    assert vip_user.subscription_tier == "vip"
    assert has_unlimited_credits(vip_user)


@pytest.mark.asyncio
async def test_redeem_endpoint_limits_guessing(db_session: AsyncSession) -> None:
    from fastapi import HTTPException

    from app.api import _ratelimit
    from app.api.billing import PROMO_REDEEM_LIMIT, RedeemTokenRequest, redeem_token_endpoint

    user = User(name="Guesser", email="guess@example.com", credits=0)
    db_session.add(user)
    await db_session.commit()
    await db_session.refresh(user)
    _ratelimit._buckets.clear()

    for attempt in range(PROMO_REDEEM_LIMIT):
        with pytest.raises(HTTPException) as wrong:
            await redeem_token_endpoint(RedeemTokenRequest(code=f"VIP-GUESS{attempt}"), user, db_session)
        assert wrong.value.status_code == 400

    with pytest.raises(HTTPException) as limited:
        await redeem_token_endpoint(RedeemTokenRequest(code="VIP-ANTON"), user, db_session)
    assert limited.value.status_code == 429
    _ratelimit._buckets.clear()

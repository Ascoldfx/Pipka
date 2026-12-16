from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import HTTPException
from starlette.requests import Request

from app.api.billing import crypto_webhook
from app.api.billing import test_fulfill_checkout as sandbox_fulfill_checkout
from app.config import settings
from app.models.user import User
from app.services.billing_service import sandbox_billing_enabled


def _request_with_body(body: bytes) -> Request:
    sent = False

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    return Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/api/webhooks/crypto",
            "headers": [],
        },
        receive=receive,
    )


def test_sandbox_is_disabled_when_live_credentials_are_present(monkeypatch):
    monkeypatch.setattr(settings, "billing_test_mode", True)
    monkeypatch.setattr(settings, "cryptomus_merchant_id", "merchant")
    monkeypatch.setattr(settings, "cryptomus_payment_key", "secret")

    assert sandbox_billing_enabled() is False


@pytest.mark.asyncio
async def test_unconfigured_webhook_fails_closed(monkeypatch):
    monkeypatch.setattr(settings, "cryptomus_merchant_id", "")
    monkeypatch.setattr(settings, "cryptomus_payment_key", "")

    with pytest.raises(HTTPException) as exc_info:
        await crypto_webhook(_request_with_body(b'{"status":"paid"}'), AsyncMock())

    assert exc_info.value.status_code == 503


@pytest.mark.asyncio
async def test_test_fulfilment_route_is_hidden_outside_sandbox(monkeypatch):
    monkeypatch.setattr(settings, "billing_test_mode", False)
    monkeypatch.setattr(settings, "cryptomus_merchant_id", "")
    monkeypatch.setattr(settings, "cryptomus_payment_key", "")

    with pytest.raises(HTTPException) as exc_info:
        await sandbox_fulfill_checkout("any-id", User(id=1), AsyncMock())

    assert exc_info.value.status_code == 404


@pytest.mark.asyncio
async def test_sandbox_fulfilment_is_scoped_to_current_user(monkeypatch):
    monkeypatch.setattr(settings, "billing_test_mode", True)
    monkeypatch.setattr(settings, "cryptomus_merchant_id", "")
    monkeypatch.setattr(settings, "cryptomus_payment_key", "")
    user = User(id=7)
    query_result = MagicMock()
    query_result.scalar_one_or_none.return_value = None
    session = AsyncMock()
    session.execute.return_value = query_result

    with pytest.raises(HTTPException) as exc_info:
        await sandbox_fulfill_checkout("another-users-id", user, session)

    assert exc_info.value.status_code == 404
    statement = session.execute.await_args.args[0]
    assert "payment_transactions.user_id" in str(statement)
    assert 7 in statement.compile().params.values()


@pytest.mark.asyncio
async def test_cryptomus_body_signature_and_underpayment_rejection(monkeypatch):
    import base64
    import hashlib
    import json

    from app.models.user import PaymentTransaction
    from app.services.billing_service import (
        fulfill_payment_transaction,
        verify_cryptomus_signature,
    )

    monkeypatch.setattr(settings, "cryptomus_merchant_id", "merchant-1")
    monkeypatch.setattr(settings, "cryptomus_payment_key", "webhook-secret")

    unsigned = {
        "order_id": "tx-100",
        "uuid": "provider-uuid-1",
        "status": "paid",
        "amount": "10.00",
        "payment_amount_usd": "10.00",
        "currency": "USD",
        "url_callback": "https://pipka.net/api/webhooks/crypto",
    }
    php_like = json.dumps(unsigned, separators=(",", ":")).replace("/", "\\/")
    sign = hashlib.md5(
        (base64.b64encode(php_like.encode()).decode() + "webhook-secret").encode()
    ).hexdigest()
    signed_body = json.dumps({**unsigned, "sign": sign}).encode()

    assert verify_cryptomus_signature(signed_body) is True
    assert verify_cryptomus_signature(json.dumps({**unsigned, "sign": "bad"}).encode()) is False

    tx = PaymentTransaction(
        id="tx-100",
        user_id=1,
        amount_usd=10.0,
        credits_added=1000,
        status="pending",
        provider="cryptomus",
        provider_tx_id="provider-uuid-1",
    )
    user = User(id=1, credits=50, total_credits_purchased=0)

    tx_result = MagicMock()
    tx_result.scalar_one_or_none.return_value = tx
    user_result = MagicMock()
    user_result.scalar_one_or_none.return_value = user
    session = AsyncMock()
    session.execute.side_effect = [tx_result, tx_result, tx_result, user_result]

    assert (
        await fulfill_payment_transaction(
            "tx-100", "provider-uuid-1", session, paid_amount_usd=5.0, paid_currency="USD"
        )
        is False
    )
    assert tx.status == "pending"

    assert (
        await fulfill_payment_transaction(
            "tx-100", "provider-uuid-1", session, paid_amount_usd=10.0, paid_currency="EUR"
        )
        is False
    )
    assert tx.status == "pending"

    assert (
        await fulfill_payment_transaction(
            "tx-100", "provider-uuid-1", session, paid_amount_usd=10.0, paid_currency="USD"
        )
        is True
    )
    assert tx.status == "paid"
    assert user.credits == 1050

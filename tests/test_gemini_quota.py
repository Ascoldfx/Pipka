from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from app.config import settings
from app.models import Base
from app.models.job import Job
from app.models.ops_event import OpsEvent
from app.models.user import UserProfile
from app.scoring import gemini_matcher
from app.scoring.matcher import analyze_single_job


@pytest.mark.asyncio
async def test_daily_gemini_budget_is_persistent_across_calls(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)

    monkeypatch.setattr(gemini_matcher, "async_session", factory)
    monkeypatch.setattr(settings, "gemini_daily_request_limit", 2)
    monkeypatch.setattr(settings, "gemini_scoring_model", "gemini-3.6-flash")

    assert await gemini_matcher._claim_daily_request_slot() is True
    assert await gemini_matcher._claim_daily_request_slot() is True
    assert await gemini_matcher._claim_daily_request_slot() is False

    async with factory() as session:
        attempts = (
            await session.execute(select(OpsEvent).where(OpsEvent.event_type == "gemini_request"))
        ).scalars().all()
    assert len(attempts) == 2
    assert {event.status for event in attempts} == {"attempt"}
    await engine.dispose()


@pytest.fixture
def pool(monkeypatch):
    """Two-model pool with clean parking/breaker state and no real I/O."""
    monkeypatch.setattr(settings, "gemini_scoring_models", "model-a:20,model-b:20")
    monkeypatch.setattr(gemini_matcher, "_model_parked_until", {})
    monkeypatch.setattr(gemini_matcher, "_gemini_disabled_until", None)
    monkeypatch.setattr(gemini_matcher, "_pace", AsyncMock())
    monkeypatch.setattr(gemini_matcher, "record_ops_event", AsyncMock())
    claimed: list[str] = []

    async def claim(model, limit):
        claimed.append(model)
        return True

    monkeypatch.setattr(gemini_matcher, "_claim_daily_request_slot", claim)
    return claimed


def _answer(score):
    class Response:
        parsed = [{"job_index": 0, "score": score, "verdict": "ok"}]
    return Response()


@pytest.mark.asyncio
async def test_overloaded_model_falls_through_to_next_without_retry(monkeypatch, pool):
    class ServerError(Exception):
        status_code = 503

    async def generate(prompt, *, model, **_kwargs):
        if model == "model-a":
            raise ServerError("high demand")
        return _answer(81)

    monkeypatch.setattr(gemini_matcher, "generate_gemini_content", generate)
    job = Job(id=1, title="Head of Procurement")

    output, model = await gemini_matcher._call_gemini_raw([job], "profile")

    assert [(j.id, score) for j, score, _ in output] == [(1, 81)]
    assert model == "model-b"
    # One quota slot per model: the overloaded model was not retried.
    assert pool == ["model-a", "model-b"]
    assert not gemini_matcher._model_ready("model-a")
    assert gemini_matcher.is_gemini_available()


@pytest.mark.asyncio
async def test_daily_quota_parks_model_until_reset_and_breaker_waits_for_earliest(monkeypatch, pool):
    class ResourceExhausted(Exception):
        status_code = 429

    async def generate(prompt, *, model, **_kwargs):
        if model == "model-a":
            raise ResourceExhausted("Quota exceeded for metric: requests per day")
        raise ResourceExhausted("Quota exceeded: requests per minute")

    monkeypatch.setattr(gemini_matcher, "generate_gemini_content", generate)

    output, model = await gemini_matcher._call_gemini_raw([Job(id=1, title="x")], "profile")

    assert (output, model) == ([], None)
    parked = gemini_matcher._model_parked_until
    assert parked["model-a"] == gemini_matcher._next_reset_time()
    assert parked["model-b"] < parked["model-a"]  # per-minute pause only
    # All parked: the breaker opens only until the earliest model returns.
    assert gemini_matcher._gemini_disabled_until == parked["model-b"]


@pytest.mark.asyncio
async def test_manual_analysis_does_not_consume_gemini_batch_budget(monkeypatch):
    monkeypatch.setattr(settings, "gemini_api_key", "test-key")
    monkeypatch.setattr(settings, "gemini_detailed_analysis_enabled", False)

    result = await analyze_single_job(Job(title="Director Supply Chain"), UserProfile())

    assert "недоступен" in result

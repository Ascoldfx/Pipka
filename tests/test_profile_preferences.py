from datetime import datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import Request

import app.scoring.profile_hash as profile_hash_module
from app.api import jobs as jobs_api
from app.api.profile import _parse_country_codes, _parse_exclusion_list
from app.models import Base
from app.models.application import Application
from app.models.job import Job, JobScore
from app.models.user import User, UserProfile
from app.scoring.profile_hash import compute_profile_hash, valid_score_model_versions


def test_country_codes_are_normalised_and_deduplicated():
    assert _parse_country_codes(" SG, de,sg, AT ", "hidden_countries") == ["sg", "de", "at"]


@pytest.mark.parametrize("value", ["singapore", "s1", "d", "de-de"])
def test_country_codes_reject_invalid_values(value):
    with pytest.raises(HTTPException) as exc_info:
        _parse_country_codes(value, "hidden_countries")
    assert exc_info.value.status_code == 400


def test_hidden_countries_do_not_invalidate_scoring_profile():
    visible = UserProfile(resume_text="Supply chain director", hidden_countries=[])
    hidden = UserProfile(resume_text="Supply chain director", hidden_countries=["sg"])
    assert compute_profile_hash(visible) == compute_profile_hash(hidden)


def test_target_countries_still_invalidate_scoring_profile():
    germany = UserProfile(resume_text="Supply chain director", preferred_countries=["de"])
    singapore = UserProfile(resume_text="Supply chain director", preferred_countries=["sg"])
    assert compute_profile_hash(germany) != compute_profile_hash(singapore)


def test_excluded_companies_invalidate_scoring_profile():
    open_profile = UserProfile(excluded_companies=[])
    blocked = UserProfile(excluded_companies=["Amazon"])
    assert compute_profile_hash(open_profile) != compute_profile_hash(blocked)


def test_scoring_rules_version_invalidates_profile_hash(monkeypatch):
    profile = UserProfile(resume_text="Supply chain director")
    previous_hash = compute_profile_hash(profile)

    monkeypatch.setattr(
        profile_hash_module,
        "SCORING_RULES_VERSION",
        "future-rules-version",
    )

    assert compute_profile_hash(profile) != previous_hash


def test_score_cache_tracks_the_configured_primary_model(monkeypatch):
    monkeypatch.setattr(profile_hash_module.settings, "gemini_api_key", "test-key")
    monkeypatch.setattr(profile_hash_module.settings, "gemini_scoring_model", "gemini-new")
    monkeypatch.setattr(profile_hash_module.settings, "gemini_scoring_models", "")
    monkeypatch.setattr(profile_hash_module.settings, "nvidia_api_key", "fallback-key")

    assert valid_score_model_versions() == (
        "prefilter",
        "gemini:gemini-new",
        "nvidia:poolside/laguna-xs-2.1",
    )

    # A pool makes every pool model authoritative (no re-scoring loop when a
    # batch was answered by the fallback model).
    monkeypatch.setattr(profile_hash_module.settings, "gemini_scoring_models", "g-a:20,g-b:5")
    assert valid_score_model_versions() == (
        "prefilter",
        "gemini:g-a",
        "gemini:g-b",
        "gemini:gemini-new",
        "nvidia:poolside/laguna-xs-2.1",
    )

    monkeypatch.setattr(profile_hash_module.settings, "gemini_api_key", "")
    monkeypatch.setattr(profile_hash_module.settings, "nvidia_model", "nvidia-new")
    assert valid_score_model_versions() == ("prefilter", "nvidia:nvidia-new")


def test_exclusion_parser_drops_placeholders_and_deduplicates():
    assert _parse_exclusion_list(
        " nan, Amazon, AMAZON, null, SAP ",
        "excluded_companies",
    ) == ["Amazon", "SAP"]


async def _get_jobs(request, **overrides):
    params = {
        "page": 1,
        "per_page": 50,
        "sort": "date",
        "order": "desc",
        "min_score": 0,
        "source": None,
        "search": None,
        "status": None,
        "region": None,
        "country": None,
        "countries": None,
        "include_closed": 0,
        "semantic": 0,
    }
    params.update(overrides)
    return await jobs_api.get_jobs(request=request, **params)


@pytest.mark.asyncio
async def test_hidden_country_affects_feed_but_not_explicit_filter_or_history(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)

    async with factory() as session:
        user = User(id=1, name="Test", profile=UserProfile(hidden_countries=["sg"]))
        germany = Job(
            external_id="de-1",
            source="test",
            title="Head of Logistics",
            country="de",
            dedup_hash="de-1",
        )
        singapore = Job(
            external_id="sg-1",
            source="test",
            title="Head of Logistics",
            country="sg",
            dedup_hash="sg-1",
        )
        session.add_all([user, germany, singapore])
        await session.flush()
        session.add(Application(user_id=user.id, job_id=singapore.id, status="applied"))
        await session.commit()

    monkeypatch.setattr(jobs_api, "async_session", factory)
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/jobs",
            "headers": [],
            "query_string": b"",
            "session": {"user_id": 1},
        }
    )

    default_feed = await _get_jobs(request)
    assert [job["country"] for job in default_feed["jobs"]] == ["de"]
    assert default_feed["hidden_countries_applied"] == ["sg"]

    explicit_singapore = await _get_jobs(request, country="sg")
    assert [job["country"] for job in explicit_singapore["jobs"]] == ["sg"]
    assert explicit_singapore["hidden_countries_applied"] == []

    applied_history = await _get_jobs(request, status="applied")
    assert [job["country"] for job in applied_history["jobs"]] == ["sg"]
    assert applied_history["hidden_countries_applied"] == []

    await engine.dispose()


@pytest.mark.asyncio
async def test_scored_feed_defaults_to_newest_publication_not_highest_score(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)

    now = datetime(2026, 7, 31, 12, 0, 0)
    async with factory() as session:
        user = User(id=1, name="Test", profile=UserProfile())
        older_high_score = Job(
            external_id="old-high",
            source="test",
            title="Older 99-point role",
            country="de",
            posted_at=now - timedelta(days=10),
            dedup_hash="old-high",
        )
        newer_lower_score = Job(
            external_id="new-lower",
            source="test",
            title="Newer 70-point role",
            country="de",
            posted_at=now - timedelta(days=1),
            dedup_hash="new-lower",
        )
        session.add_all([user, older_high_score, newer_lower_score])
        await session.flush()
        session.add_all([
            JobScore(user_id=user.id, job_id=older_high_score.id, score=99),
            JobScore(user_id=user.id, job_id=newer_lower_score.id, score=70),
        ])
        await session.commit()

    monkeypatch.setattr(jobs_api, "async_session", factory)
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/jobs",
            "headers": [],
            "query_string": b"",
            "session": {"user_id": 1},
        }
    )

    by_date = await _get_jobs(request, min_score=1)
    assert [job["id"] for job in by_date["jobs"]] == [newer_lower_score.id, older_high_score.id]

    by_score = await _get_jobs(request, min_score=1, sort="score")
    assert [job["id"] for job in by_score["jobs"]] == [older_high_score.id, newer_lower_score.id]

    await engine.dispose()


@pytest.mark.asyncio
async def test_preferred_countries_scope_default_feed_without_hiding_explicit_filters_or_history(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)

    async with factory() as session:
        user = User(id=1, name="Test", profile=UserProfile(preferred_countries=["de"]))
        germany = Job(external_id="de-1", source="test", title="Head of Procurement", country="de", dedup_hash="de-1")
        netherlands = Job(external_id="nl-1", source="test", title="Head of Procurement", country="nl", dedup_hash="nl-1")
        session.add_all([user, germany, netherlands])
        await session.flush()
        session.add_all([
            JobScore(user_id=user.id, job_id=germany.id, score=82),
            JobScore(user_id=user.id, job_id=netherlands.id, score=85),
            Application(user_id=user.id, job_id=netherlands.id, status="applied"),
        ])
        await session.commit()

    monkeypatch.setattr(jobs_api, "async_session", factory)
    request = Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/jobs",
            "headers": [],
            "query_string": b"",
            "session": {"user_id": 1},
        }
    )

    default_feed = await _get_jobs(request, min_score=70)
    assert [job["country"] for job in default_feed["jobs"]] == ["de"]

    explicit_nl = await _get_jobs(request, min_score=70, country="nl")
    assert [job["country"] for job in explicit_nl["jobs"]] == ["nl"]

    applied_tab = await _get_jobs(request, status="applied")
    assert [job["country"] for job in applied_tab["jobs"]] == ["nl"]

    await engine.dispose()


def test_wttj_and_watchlist_preserve_target_country_code():
    from app.sources.watchlist import WatchlistSource
    from app.sources.wttj import _location

    hit = {
        "offices": [
            {"city": "Lisbon", "country_code": "PT"},
            {"city": "Berlin", "country_code": "DE"},
        ]
    }
    assert _location(hit, {"de"}) == ("Berlin, DE", "de")

    raw = WatchlistSource()._parse_adzuna(
        {
            "id": "123",
            "title": "Head of Supply Chain",
            "company": {"display_name": "Siemens"},
            "location": {"display_name": "Munich", "area": ["Deutschland", "Bayern"]},
            "redirect_url": "https://example.com/job/123",
        },
        "Siemens",
        "de",
    )
    assert raw is not None
    assert raw.country == "DE"


@pytest.mark.asyncio
async def test_jooble_pauses_immediately_on_429_without_repeating_remaining_queries(monkeypatch):
    from app.config import settings
    from app.sources.base import SearchParams
    from app.sources.jooble import JoobleSource

    calls = 0

    class _Resp:
        status = 429

        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        async def text(self):
            return '{"statusCode":429,"message":"Daily request limit exceeded"}'

    class _Session:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_exc):
            return False

        def post(self, *_args, **_kwargs):
            nonlocal calls
            calls += 1
            return _Resp()

    monkeypatch.setattr(settings, "jooble_api_key", "test-jooble-key")
    monkeypatch.setattr(JoobleSource, "_auth_failed", False)
    monkeypatch.setattr(JoobleSource, "_quota_paused_until", None)
    monkeypatch.setattr("app.sources.jooble.aiohttp.ClientSession", lambda: _Session())

    source = JoobleSource()
    params = SearchParams(
        queries=["Director Supply Chain", "Head of Procurement", "Head of Operations"],
        countries=["de"],
        locations=[],
    )
    first_run = await source.search(params)
    second_run = await source.search(params)

    assert first_run == []
    assert second_run == []
    assert calls == 1
    assert JoobleSource._quota_paused_until is not None
    JoobleSource._quota_paused_until = None

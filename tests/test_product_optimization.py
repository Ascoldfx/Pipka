from datetime import UTC, datetime, timedelta

import pytest
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from starlette.requests import Request

from app.api import jobs as jobs_api
from app.api import profile as profile_api
from app.config import settings
from app.models import Base
from app.models.job import Job, JobScore
from app.models.user import User, UserProfile
from app.scoring.matcher import SCORING_PROMPT, build_profile_text
from app.scoring.profile_hash import compute_profile_hash
from app.services.job_filters import (
    aggregate_cities,
    extract_city_from_location,
    is_agency_job,
)
from app.services.tracker_service import (
    clear_job_status,
    get_company_application_history,
    mark_applied,
    mark_rejected,
    save_job,
)
from app.services.user_service import (
    UserAccessDenied,
    authenticate_access_key,
    create_anonymous_key_user,
    generate_access_key,
    hash_access_key,
    normalise_access_key,
)


def _jobs_request(user_id: int = 1) -> Request:
    return Request(
        {
            "type": "http",
            "method": "GET",
            "path": "/api/jobs",
            "headers": [],
            "query_string": b"",
            "session": {"user_id": user_id},
        }
    )


async def _call_get_jobs(request: Request, **overrides):
    defaults = {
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
        "cities": None,
        "hide_agencies": 0,
        "include_closed": 0,
        "semantic": 0,
    }
    defaults.update(overrides)
    return await jobs_api.get_jobs(request, **defaults)


def test_resume_is_ignored_in_profile_text_and_hash_and_prompt():
    with_legacy_cv = UserProfile(
        resume_text="Legacy confidential CV text that must never be sent",
        target_titles=["Head of Procurement", "Supply Chain Director"],
        preferred_countries=["de"],
    )
    clean_profile = UserProfile(
        resume_text=None,
        target_titles=["Head of Procurement", "Supply Chain Director"],
        preferred_countries=["de"],
    )

    text_out = build_profile_text(with_legacy_cv)
    assert "Legacy confidential CV" not in text_out
    assert "Head of Procurement" in text_out
    assert compute_profile_hash(with_legacy_cv) == compute_profile_hash(clean_profile)
    assert "No candidate resume is used" in SCORING_PROMPT
    assert "Ignore salary and years-of-experience numbers completely" in SCORING_PROMPT


@pytest.mark.asyncio
async def test_resume_upload_endpoint_is_retired_410():
    req = _jobs_request(1)
    with pytest.raises(HTTPException) as exc_info:
        await profile_api.upload_resume(req)
    assert exc_info.value.status_code == 410


@pytest.mark.asyncio
async def test_anonymous_mullvad_access_key_lifecycle(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    monkeypatch.setattr(settings, "allow_public_registration", True)

    raw_key = generate_access_key()
    assert raw_key.startswith("PIPKA-")
    compact = raw_key.replace("PIPKA-", "").replace("-", "").lower()
    assert normalise_access_key(compact) == raw_key
    assert hash_access_key(compact) == hash_access_key(raw_key)

    async with factory() as session:
        user, created_key = await create_anonymous_key_user(session, language="de")
        assert user.email is None
        assert user.name is None
        assert user.google_sub is None
        assert user.telegram_id is None
        assert user.access_key_hash != created_key
        assert user.language == "de"

    async with factory() as session:
        authed = await authenticate_access_key(
            created_key.lower().replace("-", " "), session
        )
        assert authed.id == user.id

        with pytest.raises(UserAccessDenied):
            await authenticate_access_key("PIPKA-2222-3333-4444-5555", session)

        authed.is_active = False
        await session.commit()

    async with factory() as session:
        with pytest.raises(UserAccessDenied, match="inactive"):
            await authenticate_access_key(created_key, session)

    await engine.dispose()


def test_agency_detection_and_city_extraction():
    assert is_agency_job("Hays AG", "Senior Procurement Manager") is True
    assert is_agency_job("Michael Page International", "") is True
    assert is_agency_job("Acme Personalberatung GmbH", "") is True
    assert is_agency_job("Confidential GmbH", "Wir suchen im Auftrag unseres Kunden einen Leiter Einkauf.") is True
    assert is_agency_job("Heraeus Quarzglas GmbH", "Direct in-house supply chain leadership role.") is False

    assert extract_city_from_location("04109 Leipzig, Sachsen, Germany") == ("leipzig", "Leipzig")
    assert extract_city_from_location("80331 München (Hybrid)") == ("munich", "Munich / München")
    assert extract_city_from_location("Munich, Bavaria, Germany") == ("munich", "Munich / München")
    assert extract_city_from_location("Remote, Germany") is None
    assert extract_city_from_location("Deutschland") is None

    cities = aggregate_cities([
        "Munich, Germany",
        "80331 München",
        "04109 Leipzig, Sachsen",
        "Remote, Germany",
    ])
    assert cities == [
        {"key": "munich", "label": "Munich / München", "count": 2},
        {"key": "leipzig", "label": "Leipzig", "count": 1},
    ]


@pytest.mark.asyncio
async def test_cities_agencies_company_history_in_review_and_priority_sort(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:")
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    now = datetime.now(UTC).replace(tzinfo=None)
    async with factory() as session:
        user = User(
            id=1,
            role="user",
            profile=UserProfile(
                target_titles=["Head of Procurement"],
                preferred_countries=["de"],
                target_companies=["Bayer"],
            ),
        )
        # Job 1: previously applied at Solomiya -> triggers company checkmark on Job 2
        solomiya_old = Job(
            external_id="sol-1",
            source="indeed",
            title="Head of Strategic Sourcing",
            company_name="Solomiya GmbH",
            location="Leipzig, Sachsen",
            country="de",
            description="x" * 350,
            posted_at=now - timedelta(days=10),
            dedup_hash="sol-1",
        )
        # Job 2: brand-new vacancy at Solomiya -> must show applied=1 in company_history
        solomiya_new = Job(
            external_id="sol-2",
            source="wttj",
            title="Director Procurement",
            company_name="solomiya gmbh",
            location="04109 Leipzig",
            country="de",
            description="x" * 350,
            posted_at=now - timedelta(hours=12),
            dedup_hash="sol-2",
        )
        # Job 3: staffing agency in Munich with same 80 score
        agency_munich = Job(
            external_id="ag-1",
            source="adzuna",
            title="Head of Procurement",
            company_name="Hays Personalberatung",
            location="80331 München",
            country="de",
            description="x" * 350,
            posted_at=now - timedelta(hours=6),
            dedup_hash="ag-1",
        )
        # Job 4: direct Watchlist employer in Munich (English spelling) with 80 score
        bayer_munich = Job(
            external_id="bay-1",
            source="indeed",
            title="Head of Strategic Procurement",
            company_name="Bayer",
            location="Munich, Germany",
            country="de",
            description="x" * 350,
            posted_at=now - timedelta(hours=20),
            dedup_hash="bay-1",
        )
        # Job 5: stale 30-day-old job with 86 score -> should rank below fresh Bayer 80 on priority
        stale_berlin = Job(
            external_id="stale-1",
            source="indeed",
            title="Procurement Director",
            company_name="OldCorp GmbH",
            location="Berlin",
            country="de",
            description="x" * 350,
            posted_at=now - timedelta(days=30),
            dedup_hash="stale-1",
        )
        session.add_all([user, solomiya_old, solomiya_new, agency_munich, bayer_munich, stale_berlin])
        await session.flush()

        session.add_all([
            JobScore(user_id=1, job_id=solomiya_old.id, score=78),
            JobScore(user_id=1, job_id=solomiya_new.id, score=80),
            JobScore(user_id=1, job_id=agency_munich.id, score=80),
            JobScore(user_id=1, job_id=bayer_munich.id, score=80),
            JobScore(user_id=1, job_id=stale_berlin.id, score=86),
        ])
        await session.commit()

        # Mark solomiya_old as applied, then test In Review ('saved') transition on stale_berlin
        await mark_applied(1, solomiya_old.id, session)
        await mark_rejected(1, stale_berlin.id, session)
        await save_job(1, stale_berlin.id, session)  # transition rejected -> saved (In Review)

        comp_hist = await get_company_application_history(1, session)
        assert comp_hist["solomiya gmbh"]["applied"] == 1
        assert comp_hist["oldcorp gmbh"]["saved"] == 1

    monkeypatch.setattr(jobs_api, "async_session", factory)
    req = _jobs_request(1)

    # 1. Cities endpoint aggregates bilingual Munich + Leipzig + Berlin
    cities = await jobs_api.get_cities(req, countries="de", include_closed=0)
    city_map = {c["key"]: c["count"] for c in cities}
    assert city_map["munich"] == 2
    assert city_map["leipzig"] == 2
    assert city_map["berlin"] == 1

    # 2. Secondary city filter 'munich' matches BOTH "Munich" and "München"
    munich_feed = await _call_get_jobs(req, cities="munich", sort="priority")
    assert [j["company"] for j in munich_feed["jobs"]] == ["Bayer", "Hays Personalberatung"]
    assert munich_feed["jobs"][0]["is_agency"] is False
    assert munich_feed["jobs"][1]["is_agency"] is True

    # 3. hide_agencies=1 removes staffing agency
    direct_only = await _call_get_jobs(req, cities="munich", hide_agencies=1, sort="priority")
    assert [j["company"] for j in direct_only["jobs"]] == ["Bayer"]

    # 4. Company history checkmark on new vacancy at Solomiya GmbH
    leipzig_feed = await _call_get_jobs(req, cities="leipzig", sort="priority")
    sol_new_item = next(j for j in leipzig_feed["jobs"] if j["id"] == solomiya_new.id)
    assert sol_new_item["company_history"] == {"applied": 1, "saved": 0, "rejected": 0}

    # 5. 'saved' (In Review) tab shows transitioned vacancy, and clear_job_status resets it
    in_review_feed = await _call_get_jobs(req, status="saved")
    assert [j["id"] for j in in_review_feed["jobs"]] == [stale_berlin.id]

    # 6. Priority sort ranks fresh Watchlist direct employer ahead of 30-day-old higher raw score
    all_priority = await _call_get_jobs(req, min_score=60, sort="priority")
    ids = [j["id"] for j in all_priority["jobs"]]
    assert ids.index(bayer_munich.id) < ids.index(stale_berlin.id)
    assert ids.index(bayer_munich.id) < ids.index(agency_munich.id)

    async with factory() as session:
        assert await clear_job_status(1, stale_berlin.id, session) is True

    in_review_after_clear = await _call_get_jobs(req, status="saved")
    assert in_review_after_clear["jobs"] == []

    await engine.dispose()

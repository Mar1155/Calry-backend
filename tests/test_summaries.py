import datetime as dt
from uuid import uuid4

import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.daily_summary import DailySummary
from app.models.user import User
from app.services.summary import SummaryService


@pytest.mark.asyncio
async def test_water_glasses_flow(client: AsyncClient) -> None:
    """Water counter: starts at zero, one tap adds one, never goes negative."""
    headers = {"Authorization": "Bearer mock_token_water_test"}
    await client.get("/api/v1/users/me", headers=headers)

    res = await client.get("/api/v1/summary/today", headers=headers)
    assert res.status_code == 200
    assert res.json()["water_glasses"] == 0

    res = await client.post("/api/v1/summary/water", json={"delta": 1}, headers=headers)
    assert res.status_code == 200
    assert res.json()["water_glasses"] == 1

    # Empty body defaults to one glass
    res = await client.post("/api/v1/summary/water", json={}, headers=headers)
    assert res.status_code == 200
    assert res.json()["water_glasses"] == 2

    # Undo past zero clamps at zero
    res = await client.post("/api/v1/summary/water", json={"delta": -5}, headers=headers)
    assert res.status_code == 200
    assert res.json()["water_glasses"] == 0

    # Oversized deltas rejected by validation
    res = await client.post("/api/v1/summary/water", json={"delta": 50}, headers=headers)
    assert res.status_code == 422


@pytest.mark.asyncio
async def test_summary_can_be_loaded_for_an_accessible_date(client: AsyncClient) -> None:
    headers = {"Authorization": "Bearer mock_token_summary_date"}
    await client.get("/api/v1/users/me", headers=headers)

    selected_date = dt.datetime.now(dt.UTC).date() - dt.timedelta(days=1)
    res = await client.get(f"/api/v1/summary/date/{selected_date.isoformat()}", headers=headers)

    assert res.status_code == 200
    assert res.json()["date"] == selected_date.isoformat()
    assert res.json()["consumed_calories"] == 0

    future_date = dt.datetime.now(dt.UTC).date() + dt.timedelta(days=1)
    future_res = await client.get(f"/api/v1/summary/date/{future_date.isoformat()}", headers=headers)
    assert future_res.status_code == 422


@pytest.mark.asyncio
async def test_sync_daily_summary_recovers_from_concurrent_insert(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    token = uuid4().hex
    user = User(
        firebase_uid=f"summary-race-{token}",
        email=f"summary-race-{token}@example.com",
        daily_calorie_goal=2000,
    )
    db_session.add(user)
    await db_session.flush()

    today = dt.datetime.now(dt.UTC).date()
    existing = DailySummary(
        user_id=user.id,
        date=today,
        consumed_calories=500,
        burned_calories=100,
        remaining_calories=1600,
    )
    db_session.add(existing)
    await db_session.flush()

    service = SummaryService(db_session)
    real_get_by_date = service.summary_repo.get_by_date
    first_call = True

    async def stale_first_get_by_date(uid: int, date_val: dt.date) -> DailySummary | None:
        nonlocal first_call
        if first_call:
            first_call = False
            return None
        return await real_get_by_date(uid, date_val)

    monkeypatch.setattr(service.summary_repo, "get_by_date", stale_first_get_by_date)

    synced = await service.sync_daily_summary(user.id, today)

    assert synced.id == existing.id
    assert synced.consumed_calories == 0
    assert synced.burned_calories == 0
    assert synced.remaining_calories == 2000

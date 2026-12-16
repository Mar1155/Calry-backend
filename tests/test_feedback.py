"""Settings → Send feedback, and the admin list that reads it."""

import datetime as dt

import pytest
from httpx import AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.app_feedback import AppFeedback

ADMIN = {"Authorization": "Bearer mock_token_admin_operator"}


async def _headers(client: AsyncClient, token: str) -> tuple[dict, int]:
    headers = {"Authorization": f"Bearer {token}"}
    response = await client.get("/api/v1/users/me", headers=headers)
    return headers, response.json()["id"]


@pytest.mark.asyncio
async def test_feedback_is_stored_with_context(client: AsyncClient, db_session: AsyncSession):
    headers, user_id = await _headers(client, "mock_token_feedback_store")
    response = await client.post(
        "/api/v1/feedback",
        json={
            "category": "idea",
            "message": "  A dark mode would be lovely.  ",
            "app_version": "1.4.0+42",
            "platform": "iOS",
            "locale": "it",
        },
        headers=headers,
    )
    assert response.status_code == 201, response.text
    row = await db_session.get(AppFeedback, response.json()["id"])
    assert row.user_id == user_id
    assert row.category == "idea"
    assert row.message == "A dark mode would be lovely."
    assert row.platform == "ios"
    assert row.app_version == "1.4.0+42"
    assert row.locale == "it"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "payload",
    [
        {"category": "idea", "message": "   "},
        {"category": "idea", "message": "x" * 2001},
        {"category": "complaint", "message": "hello"},
        {"category": "idea"},
    ],
)
async def test_feedback_validation(client: AsyncClient, payload: dict):
    headers, _ = await _headers(client, "mock_token_feedback_invalid")
    response = await client.post("/api/v1/feedback", json=payload, headers=headers)
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_feedback_accepts_exactly_max_length(client: AsyncClient):
    headers, _ = await _headers(client, "mock_token_feedback_max")
    response = await client.post("/api/v1/feedback", json={"category": "other", "message": "x" * 2000}, headers=headers)
    assert response.status_code == 201


@pytest.mark.asyncio
async def test_feedback_requires_auth(client: AsyncClient):
    response = await client.post("/api/v1/feedback", json={"category": "idea", "message": "hi"})
    assert response.status_code in (401, 403)


@pytest.mark.asyncio
async def test_feedback_daily_limit(client: AsyncClient, db_session: AsyncSession):
    headers, user_id = await _headers(client, "mock_token_feedback_limit")
    # Older notes fall outside the rolling window and do not count.
    db_session.add(
        AppFeedback(
            user_id=user_id,
            category="other",
            message="yesterday",
            created_at=dt.datetime.now(dt.UTC) - dt.timedelta(hours=25),
        )
    )
    await db_session.flush()
    for i in range(10):
        response = await client.post(
            "/api/v1/feedback", json={"category": "problem", "message": f"note {i}"}, headers=headers
        )
        assert response.status_code == 201, response.text
    blocked = await client.post(
        "/api/v1/feedback", json={"category": "problem", "message": "one more"}, headers=headers
    )
    assert blocked.status_code == 429
    assert blocked.json()["error_code"] == "FEEDBACK_RATE_LIMITED"
    count = len((await db_session.scalars(select(AppFeedback).where(AppFeedback.user_id == user_id))).all())
    assert count == 11


@pytest.mark.asyncio
async def test_admin_lists_feedback_newest_first(client: AsyncClient):
    headers, user_id = await _headers(client, "mock_token_feedback_admin_list")
    for message in ("first", "second"):
        assert (
            await client.post("/api/v1/feedback", json={"category": "problem", "message": message}, headers=headers)
        ).status_code == 201

    response = await client.get("/api/v1/admin/feedback?category=problem&limit=100", headers=ADMIN)
    assert response.status_code == 200, response.text
    body = response.json()
    mine = [item for item in body["results"] if item["user_id"] == user_id]
    assert [item["message"] for item in mine] == ["second", "first"]
    assert mine[0]["user_email"]
    assert body["limit"] == 100


@pytest.mark.asyncio
async def test_admin_feedback_rejects_non_admin(client: AsyncClient):
    response = await client.get("/api/v1/admin/feedback", headers={"Authorization": "Bearer mock_token_regular_user"})
    assert response.status_code == 403

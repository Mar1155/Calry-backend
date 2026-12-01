import pytest
from httpx import AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession


@pytest.mark.asyncio
async def test_get_current_user_profile_auto_registers(client: AsyncClient) -> None:
    """Verifies that accessing profile endpoint auto-registers new firebase users."""
    headers = {
        "Authorization": "Bearer mock_token_user_abc_123",
        "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
    }

    response = await client.get("/api/v1/users/me", headers=headers)
    assert response.status_code == 200

    data = response.json()
    assert data["firebase_uid"] == "user_abc_123"
    assert data["email"] == "user_abc_123@example.com"
    assert data["daily_calorie_goal"] == 2000
    assert data["goal_type"] == "maintain"
    assert data["locale"] == "it"
    assert "id" in data


@pytest.mark.asyncio
async def test_update_user_profile_and_daily_goals(client: AsyncClient) -> None:
    """Tests updating display name and daily calorie plans via PATCH /me."""
    headers = {"Authorization": "Bearer mock_token_user_abc_123"}

    # 1. Warm up registration
    await client.get("/api/v1/users/me", headers=headers)

    # 2. Submit partial updates
    payload = {
        "name": "Alex CalorieTracker",
        "daily_calorie_goal": 2200,
        "goal_type": "gain",
    }

    response = await client.patch("/api/v1/users/me", json=payload, headers=headers)
    assert response.status_code == 200

    data = response.json()
    assert data["name"] == "Alex CalorieTracker"
    assert data["daily_calorie_goal"] == 2200
    assert data["goal_type"] == "gain"


@pytest.mark.asyncio
async def test_update_user_locale(client: AsyncClient) -> None:
    headers = {"Authorization": "Bearer mock_token_locale_profile"}
    await client.get("/api/v1/users/me", headers=headers)

    response = await client.patch("/api/v1/users/me", json={"locale": "ja"}, headers=headers)
    assert response.status_code == 200
    assert response.json()["locale"] == "ja"


@pytest.mark.asyncio
async def test_existing_user_locale_syncs_from_accept_language(client: AsyncClient) -> None:
    token = "Bearer mock_token_locale_sync"

    initial = await client.get("/api/v1/users/me", headers={"Authorization": token})
    assert initial.status_code == 200
    assert initial.json()["locale"] == "en"

    italian = await client.get(
        "/api/v1/users/me",
        headers={"Authorization": token, "Accept-Language": "it-IT,it;q=0.9,en;q=0.8"},
    )
    assert italian.json()["locale"] == "it"

    secondary_supported = await client.get(
        "/api/v1/users/me",
        headers={"Authorization": token, "Accept-Language": "pt-BR,de;q=0.8"},
    )
    assert secondary_supported.json()["locale"] == "de"

    unsupported_fallback = await client.get(
        "/api/v1/users/me",
        headers={"Authorization": token, "Accept-Language": "pt-BR"},
    )
    assert unsupported_fallback.json()["locale"] == "en"

    french = await client.get(
        "/api/v1/users/me",
        headers={"Authorization": token, "Accept-Language": "fr"},
    )
    assert french.json()["locale"] == "fr"

    # Omitting Accept-Language must preserve the stored profile locale.
    without_header = await client.get("/api/v1/users/me", headers={"Authorization": token})
    assert without_header.json()["locale"] == "fr"


@pytest.mark.asyncio
async def test_patch_user_locale_overrides_accept_language(client: AsyncClient) -> None:
    token = "Bearer mock_token_locale_patch_override"
    await client.get("/api/v1/users/me", headers={"Authorization": token, "Accept-Language": "it"})

    response = await client.patch(
        "/api/v1/users/me",
        json={"locale": "ja"},
        headers={"Authorization": token, "Accept-Language": "it"},
    )
    assert response.status_code == 200
    assert response.json()["locale"] == "ja"

    persisted = await client.get("/api/v1/users/me", headers={"Authorization": token})
    assert persisted.json()["locale"] == "ja"


@pytest.mark.asyncio
async def test_target_weight_can_be_set_and_cleared(client: AsyncClient) -> None:
    headers = {"Authorization": "Bearer mock_token_target_weight"}
    profile = (await client.get("/api/v1/users/me", headers=headers)).json()
    assert profile["target_weight_kg"] is None
    goal_before = profile["daily_calorie_goal"]

    response = await client.patch("/api/v1/users/me", json={"target_weight_kg": 68.5}, headers=headers)
    assert response.status_code == 200
    assert response.json()["target_weight_kg"] == 68.5
    # A goal weight is a chart reference only; it never moves the target.
    assert response.json()["daily_calorie_goal"] == goal_before

    response = await client.patch("/api/v1/users/me", json={"target_weight_kg": None}, headers=headers)
    assert response.status_code == 200
    assert response.json()["target_weight_kg"] is None

    response = await client.patch("/api/v1/users/me", json={"target_weight_kg": 12}, headers=headers)
    assert response.status_code == 422


@pytest.mark.asyncio
async def test_get_current_user_profile_links_by_email(client: AsyncClient, db_session: AsyncSession) -> None:
    """Verifies that if a user already exists with the same email but different UID, they get linked."""
    from app.models.user import User
    from app.repositories.user import UserRepository

    user_repo = UserRepository(db_session)
    old_user = User(
        firebase_uid="old_uid_123",
        email="custom_user@example.com",
        name="Old User Name",
        daily_calorie_goal=1800,
        goal_type="lose",
    )
    await user_repo.create(old_user)
    await db_session.commit()

    # Request with a token that maps to email "custom_user@example.com" but UID "custom_user"
    headers = {"Authorization": "Bearer mock_token_custom_user"}
    response = await client.get("/api/v1/users/me", headers=headers)
    assert response.status_code == 200

    data = response.json()
    assert data["firebase_uid"] == "custom_user"
    assert data["email"] == "custom_user@example.com"
    # Goals and history should be preserved
    assert data["daily_calorie_goal"] == 1800
    assert data["goal_type"] == "lose"


@pytest.mark.asyncio
async def test_email_password_user_auto_registers_without_display_name(client: AsyncClient) -> None:
    """Email/password tokens have no name claim and may be unverified; both are fine for a new account."""
    headers = {"Authorization": "Bearer mock_token_password_unverified_new"}

    response = await client.get("/api/v1/users/me", headers=headers)
    assert response.status_code == 200

    data = response.json()
    assert data["firebase_uid"] == "password_unverified_new"
    assert data["email"] == "password_unverified_new@example.com"
    assert data["name"] is None


@pytest.mark.asyncio
async def test_unverified_email_does_not_link_existing_account(client: AsyncClient, db_session: AsyncSession) -> None:
    """An unverified email/password sign-up must never take over an account registered under that email."""
    from app.models.user import User
    from app.repositories.user import UserRepository

    await UserRepository(db_session).create(
        User(
            firebase_uid="original_owner_uid",
            email="password_unverified_taken@example.com",
            daily_calorie_goal=1800,
            goal_type="lose",
        )
    )
    await db_session.commit()

    response = await client.get(
        "/api/v1/users/me",
        headers={"Authorization": "Bearer mock_token_password_unverified_taken"},
    )
    assert response.status_code == 409
    assert response.json()["error_code"] == "EMAIL_ALREADY_REGISTERED"

    owner = await UserRepository(db_session).get_by_firebase_uid("original_owner_uid")
    assert owner is not None
    assert owner.email == "password_unverified_taken@example.com"


@pytest.mark.asyncio
async def test_verified_email_password_user_links_existing_account(
    client: AsyncClient, db_session: AsyncSession
) -> None:
    """Once Firebase has verified the address, email/password users link by email like other providers."""
    from app.models.user import User
    from app.repositories.user import UserRepository

    await UserRepository(db_session).create(
        User(
            firebase_uid="previous_uid",
            email="password_verified_owner@example.com",
            daily_calorie_goal=1700,
            goal_type="lose",
        )
    )
    await db_session.commit()

    response = await client.get(
        "/api/v1/users/me",
        headers={"Authorization": "Bearer mock_token_password_verified_owner"},
    )
    assert response.status_code == 200
    data = response.json()
    assert data["firebase_uid"] == "password_verified_owner"
    assert data["daily_calorie_goal"] == 1700

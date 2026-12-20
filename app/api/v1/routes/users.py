import datetime as dt
import logging
import uuid
from typing import Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.client_time import client_today
from app.core.experiments import supports_growth_features
from app.dependencies.auth import get_current_user
from app.dependencies.db import get_db
from app.insights.versioning import DomainEvent, InsightVersionService
from app.models.admin import UserDeletionJob
from app.models.meal import Meal
from app.models.user import User
from app.repositories.user import UserRepository
from app.schemas.user import UserResponse, UserUpdate
from app.services.admin_deletion import build_preview_snapshot, initial_steps, process_deletion_job
from app.services.calorie_target_service import CalorieTargetService
from app.services.consent_service import ConsentKind, record_consent
from app.services.summary import SummaryService
from app.services.weight_service import WeightService

logger = logging.getLogger("app.api.users")
router = APIRouter()


async def mark_growth_client(
    request: Request,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Remembers the first request from an app build with the growth features."""
    if current_user.growth_client_seen_at is None and supports_growth_features(request):
        current_user.growth_client_seen_at = dt.datetime.now(dt.UTC)
        await db.flush()


@router.get("/me", response_model=UserResponse)
async def read_current_user_profile(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
    _growth_client: None = Depends(mark_growth_client),
) -> dict:
    """Returns the authenticated user's profile details."""
    result = UserResponse.model_validate(current_user).model_dump()
    result["has_confirmed_meals"] = await db.scalar(
        select(Meal.id).where(Meal.user_id == current_user.id, Meal.confirmed_calories.is_not(None)).limit(1)
    ) is not None
    return result


@router.patch("/me", response_model=UserResponse)
async def update_user_profile(
    profile_update: UserUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Updates user metadata (e.g. daily calorie goals, target plans, display name).

    If the calorie target is modified, automatically synchronizes today's
    DailySummary to match the updated goal.
    """
    user_repo = UserRepository(db)
    explicit_target = profile_update.daily_calorie_goal is not None
    original_goal = current_user.daily_calorie_goal
    original_values = {
        field: getattr(current_user, field)
        for field in UserUpdate.model_fields if hasattr(current_user, field)
    }

    # Check if we should automatically estimate/update the calorie target
    sex = profile_update.sex if profile_update.sex is not None else current_user.sex
    age = profile_update.age if profile_update.age is not None else current_user.age
    height_cm = profile_update.height_cm if profile_update.height_cm is not None else current_user.height_cm
    weight_kg = profile_update.weight_kg if profile_update.weight_kg is not None else current_user.weight_kg
    goal_type = profile_update.goal_type if profile_update.goal_type is not None else current_user.goal_type

    nutritional_fields = {"sex", "age", "height_cm", "weight_kg", "goal_type"}
    nutrition_changed = any(
        field in profile_update.model_fields_set
        and getattr(profile_update, field) is not None
        and getattr(profile_update, field) != original_values[field]
        for field in nutritional_fields
    )
    if profile_update.daily_calorie_goal is None and nutrition_changed and current_user.calorie_target_source not in ("user_adjusted", "adaptive"):
        if sex and age is not None and height_cm is not None and weight_kg is not None and goal_type:
            bmr = CalorieTargetService.calculate_bmr(
                weight_kg=weight_kg,
                height_cm=height_cm,
                age=age,
                sex=sex,
            )
            maintenance = CalorieTargetService.calculate_maintenance_calories(bmr, current_user.activity_level or "light")
            estimated_goal = CalorieTargetService.calculate_daily_target(maintenance, goal_type, current_user.target_pace or "balanced")
            profile_update.daily_calorie_goal = estimated_goal

    if profile_update.daily_calorie_goal is not None:
        suggested = original_goal
        if sex and age is not None and height_cm is not None and weight_kg is not None:
            bmr = CalorieTargetService.calculate_bmr(weight_kg, height_cm, age, sex)
            maintenance = CalorieTargetService.calculate_maintenance_calories(bmr, current_user.activity_level or "light")
            suggested = CalorieTargetService.calculate_daily_target(maintenance, goal_type, current_user.target_pace or "balanced")
        if CalorieTargetService.requires_confirmation(profile_update.daily_calorie_goal, sex, suggested) and not profile_update.unsafe_target_confirmed:
            raise HTTPException(status_code=422, detail={"code": "TARGET_CONFIRMATION_REQUIRED"})
        if explicit_target:
            current_user.calorie_target_source = "user_adjusted"

    # Update profile in-place
    updated_user = await user_repo.update(current_user, profile_update)

    # A weight edited on the profile is today's weigh-in in the history.
    if "weight_kg" in profile_update.model_fields_set and profile_update.weight_kg is not None:
        if profile_update.weight_kg != original_values["weight_kg"]:
            await WeightService(db).upsert(updated_user, client_today(), profile_update.weight_kg, source="profile")

    # If the user adjusted their daily target calories, trigger today's summary sync
    if profile_update.daily_calorie_goal is not None and profile_update.daily_calorie_goal != original_goal:
        try:
            today = client_today()
            summary_service = SummaryService(db)
            await summary_service.sync_daily_summary(updated_user.id, today)
            logger.info(f"Recalculated summary for user_id={updated_user.id} following calorie goal update.")
        except Exception as e:
            logger.error(f"Failed to sync today's summary after user target modification: {e}")

    changed_fields = {
        field
        for field, old_value in original_values.items()
        if getattr(updated_user, field) != old_value
    }
    target_fields = {
        "daily_calorie_goal",
        "goal_type",
        "daily_protein_goal",
        "daily_carbs_goal",
        "daily_fat_goal",
    }
    events: list[DomainEvent] = []
    if changed_fields.intersection(target_fields):
        events.append(DomainEvent.TARGET_CHANGED)
    if "weight_kg" in changed_fields:
        events.append(DomainEvent.WEIGHT_UPDATED)
    if changed_fields - target_fields - {"weight_kg"}:
        events.append(DomainEvent.PROFILE_CHANGED)
    if events:
        await InsightVersionService(db).record(updated_user.id, *events, affected_date=client_today())

    return await read_current_user_profile(updated_user, db)


class ConsentUpdate(BaseModel):
    kind: ConsentKind
    granted: bool
    version: str = Field(..., min_length=1, max_length=32)
    locale: str | None = Field(default=None, max_length=35)


@router.post("/me/consents", status_code=status.HTTP_204_NO_CONTENT)
async def update_consent(
    payload: ConsentUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Records a consent given or withdrawn in the app."""
    await record_consent(
        db,
        current_user,
        kind=payload.kind,
        granted=payload.granted,
        version=payload.version,
        locale=payload.locale or current_user.locale,
    )


class FCMTokenUpdate(BaseModel):
    token: str = Field(..., min_length=10, max_length=512)
    platform: Literal["ios", "android"] | None = None


class FCMTokenRemoval(BaseModel):
    token: str = Field(..., min_length=10, max_length=512)


@router.post("/me/fcm-token", status_code=status.HTTP_204_NO_CONTENT)
async def update_fcm_token(
    payload: FCMTokenUpdate,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Registers this device for pushes and revives recent notifications."""
    from app.notifications.devices import PushDeviceService
    from app.notifications.dispatcher import build_dispatcher

    await PushDeviceService(db).register(current_user, payload.token, platform=payload.platform)
    await build_dispatcher(db).reschedule_suppressed(current_user, now=dt.datetime.now(dt.UTC))


@router.post("/me/fcm-token/unregister", status_code=status.HTTP_204_NO_CONTENT)
async def unregister_fcm_token(
    payload: FCMTokenRemoval,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Stops pushes to this device only; the account's other devices keep them."""
    from app.notifications.devices import PushDeviceService

    await PushDeviceService(db).unregister(current_user, payload.token)


@router.delete("/me/fcm-token", status_code=status.HTTP_204_NO_CONTENT)
async def delete_fcm_token(
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> None:
    """Legacy sign-out call from app builds that knew one device per account."""
    from app.notifications.devices import PushDeviceService

    await PushDeviceService(db).unregister_all(current_user)


@router.delete("/me", status_code=status.HTTP_202_ACCEPTED)
async def delete_current_account(
    background: BackgroundTasks,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> dict:
    """Permanently deletes the caller's account and all associated data.

    Reuses the retryable deletion saga (storage, database, RevenueCat,
    Firebase identity). The account is locked immediately; the client should
    sign out locally once this returns.
    """
    snapshot = await build_preview_snapshot(db, current_user)
    current_user.deletion_in_progress = True
    job = UserDeletionJob(
        target_user_id=current_user.id,
        target_email=current_user.email,
        target_firebase_uid=current_user.firebase_uid,
        target_revenuecat_app_user_id=current_user.revenuecat_app_user_id,
        requested_by_admin_uid=current_user.firebase_uid,
        requested_by_admin_email=None,
        reason="user_request",
        idempotency_key=uuid.uuid4().hex,
        preview_snapshot_json=snapshot,
        steps_json=initial_steps(),
    )
    db.add(job)
    await db.commit()
    background.add_task(process_deletion_job, job.id)
    return {"job_id": job.id, "status": job.status}

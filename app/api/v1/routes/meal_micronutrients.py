"""Micronutrients of a meal (CueBite Pro)."""

import logging

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import selectinload

from app.dependencies.auth import get_current_user
from app.dependencies.db import get_db
from app.dependencies.premium import ensure_pro_feature
from app.models.meal import Meal
from app.models.user import User
from app.schemas.micronutrients import MealMicronutrientsResponse
from app.services.consent_service import require_ai_consent
from app.services.micronutrients import MicronutrientService, response_nutrients

logger = logging.getLogger("app.api.meal_micronutrients")
router = APIRouter()

FEATURE = "micronutrients"


@router.get(
    "/{meal_id}/micronutrients",
    response_model=MealMicronutrientsResponse,
    dependencies=[Depends(require_ai_consent)],
)
async def get_meal_micronutrients(
    meal_id: int,
    current_user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
) -> MealMicronutrientsResponse:
    """Fiber, water, sugars, minerals and vitamins of the meal as it is now.
    The first request for a meal (or for an ingredient added later) looks
    them up; every later one reads what is stored."""
    meal = (
        await db.execute(select(Meal).where(Meal.id == meal_id).options(selectinload(Meal.items)))
    ).scalar_one_or_none()
    if meal is None or meal.user_id != current_user.id:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Meal not found")
    await ensure_pro_feature(current_user, db, FEATURE)
    if not meal.items:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail={"code": "MEAL_EMPTY", "message": "The meal has no ingredients."},
        )
    try:
        amounts, row = await MicronutrientService(db).for_meal(meal, current_user.id)
    except Exception as exc:  # noqa: BLE001 - any lookup failure is "try again later"
        logger.warning("micronutrients_unavailable meal_id=%s error=%s", meal_id, exc)
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail={"code": "MICRONUTRIENTS_UNAVAILABLE", "message": "Try again in a moment."},
        ) from exc
    return MealMicronutrientsResponse(
        meal_id=meal.id,
        nutrients=response_nutrients(amounts),
        model_name=row.model_name,
        prompt_version=row.prompt_version,
    )

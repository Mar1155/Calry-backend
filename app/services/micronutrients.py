"""A meal's micronutrients: per-100 g values of each ingredient, stored once
per meal, times the ingredient's current weight.

Ingredients are matched by name and energy density, so editing a weight or
splitting the meal changes the totals without another AI call, and only an
ingredient that is new (or renamed, or now in another state) is looked up.
"""

import json
import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.ai.providers.openrouter import OpenRouterProvider
from app.ai.schemas.micronutrients import (
    NUTRIENT_KEYS,
    NUTRIENTS,
    NUTRIENTS_BY_KEY,
    MicronutrientFood,
)
from app.ai.services.inference_logger import AIInferenceLogger
from app.core.config import settings
from app.core.text_normalization import canonicalize_food_name
from app.models.meal import Meal, MealItem
from app.models.meal_micronutrients import MealMicronutrients

logger = logging.getLogger("app.services.micronutrients")

MICRONUTRIENT_INPUT_TYPE = "micronutrients"
Per100g = dict[str, float | None]


def food_key(item: MealItem) -> str:
    """Same food, same state: "Pasta" at 360 kcal/100 g (dry) and at 150
    (cooked) are different foods."""
    density = int(round((item.calories_per_100g or 0) / 10) * 10)
    return f"{canonicalize_food_name(item.name) or item.name.strip().casefold()}@{density}"


def shown_nutrients() -> list[str]:
    wanted = {key.strip() for key in settings.MICRONUTRIENTS_SHOWN.split(",")}
    return [key for key in NUTRIENT_KEYS if key in wanted]


def sanitize(values: Per100g, item: MealItem) -> Per100g:
    """Drops values no food can have, and keeps sugars and fiber within the
    item's own carbohydrates when those are known."""
    clean: Per100g = {}
    carbs_100 = (
        item.carbs_g * 100 / item.weight_grams
        if item.carbs_g is not None and item.weight_grams
        else None
    )
    for key in NUTRIENT_KEYS:
        value = values.get(key)
        nutrient = NUTRIENTS_BY_KEY[key]
        if value is None or value < 0 or value > nutrient.max_per_100g:
            clean[key] = None
            continue
        if key == "sugars_g" and carbs_100 is not None:
            value = min(value, carbs_100 + 1)
        clean[key] = value
    return clean


def _food_for(index: int, item: MealItem) -> MicronutrientFood:
    def per_100(value: float | None) -> float | None:
        if value is None or not item.weight_grams:
            return None
        return value * 100 / item.weight_grams

    return MicronutrientFood(
        id=index,
        name=item.name,
        calories_per_100g=item.calories_per_100g,
        protein_per_100g=per_100(item.protein_g),
        carbs_per_100g=per_100(item.carbs_g),
        fat_per_100g=per_100(item.fat_g),
    )


def totals(items: list[MealItem], foods: dict[str, Per100g]) -> dict[str, float | None]:
    """Each nutrient summed over the meal's items; None when no item has it."""
    result: dict[str, float | None] = {}
    for key in NUTRIENT_KEYS:
        amount = 0.0
        known = False
        for item in items:
            value = (foods.get(food_key(item)) or {}).get(key)
            if value is None:
                continue
            known = True
            amount += value * item.weight_grams / 100
        result[key] = amount if known else None
    return result


def response_nutrients(amounts: dict[str, float | None]) -> list[dict]:
    shown = set(shown_nutrients())
    rows = []
    for nutrient in NUTRIENTS:
        if nutrient.key not in shown:
            continue
        amount = amounts.get(nutrient.key)
        if amount is None:
            continue
        rounded = round(amount, nutrient.decimals) if nutrient.decimals else float(round(amount))
        percent = (
            int(round(amount * 100 / nutrient.reference_intake))
            if nutrient.reference_intake
            else None
        )
        rows.append(
            {
                "key": nutrient.key,
                "amount": rounded,
                "unit": nutrient.unit,
                "reference_intake": nutrient.reference_intake,
                "percent_of_reference": percent,
            }
        )
    return rows


class MicronutrientService:
    def __init__(self, db: AsyncSession, provider: OpenRouterProvider | None = None):
        self.db = db
        self.provider = provider or OpenRouterProvider()

    async def for_meal(self, meal: Meal, user_id: int) -> tuple[dict[str, float | None], MealMicronutrients]:
        """The meal's totals, looking up only ingredients not stored yet.
        Raises when the lookup fails and nothing is stored for them."""
        row = await self.db.get(MealMicronutrients, meal.id)
        foods: dict[str, Per100g] = json.loads(row.foods_json) if row else {}
        missing: dict[str, MealItem] = {}
        for item in meal.items:
            key = food_key(item)
            if key not in foods and key not in missing:
                missing[key] = item

        if missing:
            keyed = list(missing.items())
            request = [_food_for(index, item) for index, (_, item) in enumerate(keyed)]
            logger_ = AIInferenceLogger(self.db)
            try:
                estimate = await self.provider.estimate_micronutrients(request)
            except Exception as exc:
                await logger_.log_call(
                    user_id=user_id,
                    provider=self.provider.provider_name,
                    model_name=settings.OPENROUTER_MICRONUTRIENT_MODEL,
                    prompt_version="micronutrients",
                    input_type=MICRONUTRIENT_INPUT_TYPE,
                    raw_input=json.dumps([f.model_dump() for f in request], ensure_ascii=False),
                    raw_output=None,
                    latency_ms=0,
                    success=False,
                    error_message=f"{type(exc).__name__}: {exc}"[:500],
                    meal_id=meal.id,
                )
                raise
            await logger_.log_call(
                user_id=user_id,
                provider=self.provider.provider_name,
                model_name=estimate.model_name,
                prompt_version=estimate.prompt_version,
                input_type=MICRONUTRIENT_INPUT_TYPE,
                raw_input=json.dumps([f.model_dump() for f in request], ensure_ascii=False),
                raw_output=estimate.raw_output,
                latency_ms=estimate.latency_ms or 0,
                success=True,
                token_usage=estimate.token_usage,
                meal_id=meal.id,
            )
            for index, (key, item) in enumerate(keyed):
                values = estimate.foods.get(index)
                if values is not None:
                    foods[key] = sanitize(values, item)

            # Keep only the meal's current ingredients.
            current = {food_key(item) for item in meal.items}
            foods = {key: value for key, value in foods.items() if key in current}
            if row is None:
                row = MealMicronutrients(meal_id=meal.id, foods_json="{}", model_name="", prompt_version="")
                self.db.add(row)
            row.foods_json = json.dumps(foods, ensure_ascii=False)
            row.model_name = estimate.model_name
            row.prompt_version = estimate.prompt_version
            await self.db.commit()

        return totals(list(meal.items), foods), row

import datetime as dt
from typing import Literal

from pydantic import BaseModel, ConfigDict


class FoodMemoryItemSnapshot(BaseModel):
    name: str
    estimated_calories: int
    quantity_estimate: str | None = None
    weight_grams: int | None = None
    protein_g: float | None = None
    carbs_g: float | None = None
    fat_g: float | None = None


class FoodMemoryResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    display_name: str
    learned_calories: int
    protein_g: float | None = None
    carbs_g: float | None = None
    fat_g: float | None = None
    use_count: int
    is_favorite: bool = False
    last_used_at: dt.datetime
    image_url: str | None = None


class UsualMealResponse(BaseModel):
    memory: FoodMemoryResponse
    reason: Literal["usual", "yesterday"]
    days: int


class MealHabitResponse(BaseModel):
    category: Literal["breakfast", "lunch", "dinner", "snack"]
    memory: FoodMemoryResponse
    days: int


class FoodProfileResponse(BaseModel):
    """What CueBite has learned from logging alone, for every account."""

    remembered_foods: int
    habits: list[MealHabitResponse]

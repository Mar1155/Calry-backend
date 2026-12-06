from typing import Literal

from pydantic import BaseModel, Field

from app.ai.schemas.meal_estimate import MealEstimateItem

MenuDishAngle = Literal["best_fit", "for_you", "mindful_pleasure"]


class MenuCategoryAIItem(BaseModel):
    id: str
    name: str
    dish_count: int | None = None
    sample_dishes: list[str] = Field(default_factory=list)


class MenuCategoriesAIRequest(BaseModel):
    image_urls: list[str] = Field(default_factory=list, max_length=3)
    menu_url: str | None = None
    menu_text: str | None = None
    menu_data_uris: list[str] = Field(default_factory=list)


class MenuCategoriesAIResult(BaseModel):
    is_menu: bool = True
    restaurant_name: str | None = None
    categories: list[MenuCategoryAIItem] = Field(default_factory=list)
    model_name: str
    prompt_version: str
    raw_output: dict | str | None = None
    latency_ms: int | None = None
    token_usage: dict | None = None


class MenuDishSuggestionItem(BaseModel):
    angle: MenuDishAngle
    dish_name: str
    original_menu_name: str | None = None
    description: str
    estimated_calories: int = Field(ge=0)
    protein_g: float = Field(default=0.0, ge=0.0)
    carbs_g: float = Field(default=0.0, ge=0.0)
    fat_g: float = Field(default=0.0, ge=0.0)
    why_for_you_today: str
    practical_tip: str | None = None
    meal_category: Literal["breakfast", "lunch", "dinner", "snack"] = "lunch"
    items: list[MealEstimateItem] = Field(default_factory=list)


class MenuScanAIResult(BaseModel):
    is_menu: bool = True
    suggestions: list[MenuDishSuggestionItem] = Field(default_factory=list)
    daily_context_summary: str = ""
    model_name: str
    prompt_version: str
    raw_output: dict | str | None = None
    latency_ms: int | None = None
    token_usage: dict | None = None


class MenuScanAIRequest(BaseModel):
    image_urls: list[str] = Field(default_factory=list, max_length=3)
    menu_url: str | None = None
    menu_text: str | None = None
    menu_data_uris: list[str] = Field(default_factory=list)
    selected_categories: list[str] = Field(default_factory=list)
    user_note: str | None = None
    requested_meal_type: Literal["breakfast", "lunch", "dinner", "snack"] | None = None
    remaining_calories: int
    meal_calorie_budget: int | None = None
    reserved_for_later_calories: int = 0
    upcoming_meals: list[str] = Field(default_factory=list)
    consumed_calories: int
    daily_goal: int
    consumed_protein_g: float
    consumed_carbs_g: float
    consumed_fat_g: float
    target_protein_g: float | None = None
    target_carbs_g: float | None = None
    target_fat_g: float | None = None
    meals_eaten_today: list[str] = Field(default_factory=list)
    favorite_and_regular_foods: list[str] = Field(default_factory=list)

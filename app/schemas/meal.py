import datetime as dt
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.ai.schemas.food_detection import DetectedRegion


class MealItemBase(BaseModel):
    name: str = Field(..., min_length=1, max_length=255)
    quantity_estimate: str | None = Field(default=None, max_length=100)
    weight_grams: int = Field(..., gt=0, le=2_147_483_647)
    calories_per_100g: float = Field(..., ge=0, le=900, allow_inf_nan=False)
    protein_g: float | None = Field(default=None)
    carbs_g: float | None = Field(default=None)
    fat_g: float | None = Field(default=None)
    image_url: str | None = Field(default=None, max_length=1024)

    @field_validator("name")
    @classmethod
    def validate_name(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Ingredient name cannot be blank.")
        return value


class MealItemCreate(MealItemBase):
    pass


class MealItemResponse(MealItemBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    meal_id: int
    estimated_calories: int = Field(..., ge=0)
    # Shared per-ingredient illustration (C29). Null until a background task
    # generates or reuses one; never blocks meal logging.
    image_url: str | None = None
    created_at: dt.datetime


# Input schemas for different meal logging channels.
# client_request_id (C13): optional idempotency key. A repeat with the same key
# returns the already-created meal instead of re-running the LLM.
class MealCreateText(BaseModel):
    text: str = Field(..., min_length=2, max_length=2000)
    meal_category: Literal["breakfast", "lunch", "dinner", "snack"] | None = None
    additional_context: str | None = Field(default=None, max_length=1000)
    client_request_id: str | None = Field(default=None, max_length=64)


class MealCreatePhoto(BaseModel):
    image_url: str = Field(..., min_length=5, max_length=1024)
    meal_category: Literal["breakfast", "lunch", "dinner", "snack"] | None = None
    text: str | None = Field(default=None, max_length=1000)
    additional_context: str | None = Field(default=None, max_length=1000)
    client_request_id: str | None = Field(default=None, max_length=64)


class MealPhotoAnalysisCreate(MealCreatePhoto):
    pass


class MealPhotoAnalysisStartResponse(BaseModel):
    id: str
    status: Literal["queued", "processing", "completed", "failed", "cancelled"]
    meal_id: int | None = None


class MealCreateVoice(BaseModel):
    audio_url: str = Field(..., min_length=5, max_length=1024)
    meal_category: Literal["breakfast", "lunch", "dinner", "snack"] | None = None
    # Optional pre-transcribed text if client performs on-device transcription
    text: str | None = Field(default=None, max_length=2000)
    additional_context: str | None = Field(default=None, max_length=1000)
    client_request_id: str | None = Field(default=None, max_length=64)


class BarcodeProductResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    code: str
    product_name: str
    brand: str | None = None
    image_url: str | None = None
    calories_per_100g: float = Field(..., ge=0, le=900)
    protein_per_100g: float = Field(default=0.0, ge=0)
    carbs_per_100g: float = Field(default=0.0, ge=0)
    fat_per_100g: float = Field(default=0.0, ge=0)
    serving_size_label: str | None = None
    serving_weight_grams: int | None = None
    package_weight_grams: int | None = None
    default_weight_grams: int = Field(default=100, gt=0)
    nutriscore_grade: str | None = None


class MealCreateBarcode(BaseModel):
    code: str = Field(..., min_length=8, max_length=32)
    weight_grams: int | None = Field(default=None, gt=0, le=5000)
    meal_category: Literal["breakfast", "lunch", "dinner", "snack"] | None = None
    client_request_id: str | None = Field(default=None, max_length=64)


class MealCreateMenuOrder(BaseModel):
    meal_name: str = Field(..., min_length=1, max_length=255)
    meal_category: Literal["breakfast", "lunch", "dinner", "snack"] | None = None
    estimation_reasoning: str | None = Field(default=None, max_length=2000)
    image_url: str | None = Field(default=None, max_length=1024)
    items: list[MealItemCreate] = Field(..., min_length=1)
    client_request_id: str | None = Field(default=None, max_length=64)


class MealRefineRequest(BaseModel):
    user_refinement: str = Field(..., min_length=2, max_length=2000)
    refinement_type: Literal["text", "voice"] = "text"


class MealPhotoDetailsRequest(BaseModel):
    """Details added after the shutter: typed, or a recorded note to transcribe."""

    details: str | None = Field(default=None, min_length=2, max_length=1000)
    audio_url: str | None = Field(default=None, min_length=5, max_length=1024)

    @model_validator(mode="after")
    def _one_source(self) -> "MealPhotoDetailsRequest":
        if (self.details is None) == (self.audio_url is None):
            raise ValueError("send either details or audio_url")
        return self


class MealUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    meal_category: Literal["breakfast", "lunch", "dinner", "snack"] | None = None
    is_confirmed: bool | None = None
    # Moves the meal onto another (past or current) day, keeping its time of
    # day — how a meal logged while viewing a past day lands on that day.
    logged_date: dt.date | None = None
    meal_name: str | None = Field(default=None, max_length=255)
    estimated_min_calories: int | None = Field(default=None, ge=0)
    estimated_max_calories: int | None = Field(default=None, ge=0)
    total_protein_g: float | None = Field(default=None, ge=0)
    total_carbs_g: float | None = Field(default=None, ge=0)
    total_fat_g: float | None = Field(default=None, ge=0)
    estimation_reasoning: str | None = Field(default=None)
    ai_confidence: Literal["low", "medium", "high"] | None = None
    confidence_score: float | None = Field(default=None, ge=0, le=1)
    needs_clarification: bool | None = None
    clarifying_question: str | None = Field(default=None)
    items: list[MealItemCreate] | None = Field(default=None, min_length=1)


class MealResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    source_type: Literal["text", "voice", "photo", "barcode", "menu"]
    original_input: str
    image_url: str | None = None
    audio_url: str | None = None
    meal_name: str | None = None
    meal_category: Literal["breakfast", "lunch", "dinner", "snack"] = "snack"
    meal_category_suggestion: Literal["breakfast", "lunch", "dinner", "snack"] | None = None
    meal_category_confidence: Literal["low", "medium", "high"] | None = None
    estimated_calories: int
    estimated_min_calories: int | None = None
    estimated_max_calories: int | None = None
    total_protein_g: float | None = None
    total_carbs_g: float | None = None
    total_fat_g: float | None = None
    estimation_reasoning: str | None = None
    confirmed_calories: int | None = None
    ai_confidence: Literal["low", "medium", "high"] | None = None
    confidence_score: float | None = None
    needs_clarification: bool = False
    clarifying_question: str | None = None
    created_at: dt.datetime
    # Diary day in the user's timezone at logging time; use it for per-day grouping.
    local_date: dt.date | None = None
    confirmed_at: dt.datetime | None = None
    items: list[MealItemResponse] = Field(..., min_length=1)
    detected_regions: list[DetectedRegion] | None = None
    ai_summary: str | None = None
    refinement_changes: list[str] = []

    @field_validator("ai_confidence", mode="before")
    @classmethod
    def validate_confidence(cls, v: Any) -> str | None:
        if v is None:
            return None
        if isinstance(v, (int, float)):
            if v < 0.5:
                return "low"
            elif v < 0.8:
                return "medium"
            else:
                return "high"
        if isinstance(v, str):
            try:
                val = float(v)
                if val < 0.5:
                    return "low"
                elif val < 0.8:
                    return "medium"
                else:
                    return "high"
            except ValueError:
                pass

            v_lower = v.lower()
            if v_lower in ("low", "medium", "high"):
                return v_lower
        return None


class MealPhotoAnalysisStatusResponse(BaseModel):
    id: str
    status: Literal["queued", "processing", "completed", "failed", "cancelled"]
    meal_id: int | None = None
    meal: MealResponse | None = None
    error_code: str | None = None
    error_message: str | None = None
    attempts: int = 0
    created_at: dt.datetime
    updated_at: dt.datetime
    completed_at: dt.datetime | None = None

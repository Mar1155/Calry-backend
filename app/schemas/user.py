import datetime as dt
from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field


class UserBase(BaseModel):
    email: EmailStr
    name: str | None = None
    daily_calorie_goal: int = Field(default=2000, ge=500, le=10000)
    goal_type: Literal["lose", "maintain", "gain"] = "maintain"
    sex: Literal["male", "female"] | None = None
    age: int | None = Field(default=None, ge=1, le=120)
    height_cm: float | None = Field(default=None, ge=50.0, le=250.0)
    weight_kg: float | None = Field(default=None, ge=10.0, le=300.0)


class UserCreate(UserBase):
    firebase_uid: str


class UserUpdate(BaseModel):
    unsafe_target_confirmed: bool = False
    name: str | None = None
    daily_calorie_goal: int | None = Field(default=None, ge=500, le=10000)
    goal_type: Literal["lose", "maintain", "gain"] | None = None
    sex: Literal["male", "female"] | None = None
    age: int | None = Field(default=None, ge=18, le=100)
    height_cm: float | None = Field(default=None, ge=120.0, le=230.0)
    weight_kg: float | None = Field(default=None, ge=30.0, le=300.0)
    # Send null to clear the goal weight.
    target_weight_kg: float | None = Field(default=None, ge=30.0, le=300.0)
    daily_protein_goal: int | None = None
    daily_carbs_goal: int | None = None
    daily_fat_goal: int | None = None
    locale: Literal["en", "it", "es", "zh", "ja", "ar", "de", "fr"] | None = None


class UserResponse(UserBase):
    model_config = ConfigDict(from_attributes=True)

    id: int
    firebase_uid: str
    locale: Literal["en", "it", "es", "zh", "ja", "ar", "de", "fr"] = "en"
    is_premium: bool
    premium_entitlement: str | None = None
    premium_expires_at: dt.datetime | None = None
    revenuecat_app_user_id: str | None = None
    daily_protein_goal: int | None = None
    daily_carbs_goal: int | None = None
    daily_fat_goal: int | None = None
    target_weight_kg: float | None = None
    created_at: dt.datetime
    updated_at: dt.datetime | None = None
    onboarding_status: str = "not_started"
    onboarding_step: str | None = None
    onboarding_version: int = 2
    onboarding_completed_at: dt.datetime | None = None
    preferred_unit_system: str = "metric"
    activity_level: str | None = None
    target_pace: str | None = None
    calorie_target_source: str = "calculated"
    onboarding_journey_id: str | None = None
    onboarding_offer_status: str = "handled"
    has_confirmed_meals: bool = False
    # Running A/B experiment variants, keyed by experiment; empty when none.
    experiments: dict[str, str] = Field(default_factory=dict)
    # End of the reverse-trial Pro grant, when one was given.
    reverse_trial_expires_at: dt.datetime | None = None
    # Null: the account has not answered yet.
    health_data_consent: bool | None = None
    ai_data_consent: bool | None = None

import datetime as dt
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class OnboardingEventInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    event_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    journey_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    event_name: Literal[
        "analysis_started",
        "analysis_completed",
        "analysis_failed",
        "analysis_cancelled",
        "analysis_retried",
        "meal_review_shown",
        "meal_save_requested",
        "meal_save_confirmed",
        "meal_save_failed",
        "meal_correction_requested",
        "meal_correction_completed",
        "daily_review_shown",
        "daily_review_completed",
        "step_viewed",
        "step_completed",
        "back_tapped",
        "demo_opened",
        "demo_adjusted",
        "validation_failed",
        "auth_viewed",
        "auth_requested",
        "auth_succeeded",
        "auth_cancelled",
        "auth_failed",
        "completion_requested",
        "completion_failed",
        "offer_viewed",
        "plans_requested",
        "offer_skipped",
        "offer_closed",
        "paywall_requested",
        "paywall_unavailable",
        "paywall_closed",
        "paywall_purchased",
        "paywall_restored",
        "paywall_not_presented",
        "app_first_frame",
        "welcome_ready",
        "first_input_submitted",
        "first_analysis_succeeded",
        "first_analysis_failed",
        "first_review_viewed",
        "first_correction_requested",
        "first_meal_save_failed",
        "quota_exhausted",
        "upsell_viewed",
        "upsell_dismissed",
        "free_taste_used",
        "ai_deck_opened",
        "diary_opened",
        "insight_viewed",
        "push_prompt_shown",
        "next_step_shown",
        "next_step_ideas_tapped",
        "next_step_review_tapped",
        "next_step_weekly_report_tapped",
        "usual_meal_dismissed",
        "usual_meal_logged_usual",
        "usual_meal_logged_yesterday",
        "launch_action_photo",
        "launch_action_voice",
        "launch_action_text",
        "save_reward_first_of_day",
        "save_reward_protein",
        "save_reward_meals_today",
        "save_reward_week_days",
        "save_reward_photo",
        "save_reward_plain",
    ]
    step: (
        Literal["welcome", "goal", "formula", "age", "height", "weight", "activity", "target", "account", "offer"]
        | None
    ) = None
    locale: Literal["en", "it", "es", "zh", "ja", "ar", "de", "fr"]
    platform: Literal["ios", "android", "macos", "windows", "linux", "fuchsia", "web"]
    session_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    onboarding_version: int | None = Field(default=None, ge=1, le=100)
    variant: str | None = Field(default=None, max_length=32)
    app_version: str | None = Field(default=None, max_length=32)
    duration_ms: int | None = Field(default=None, ge=0, le=600_000)
    # Feature or placement behind a monetization event, e.g. "ai_quota".
    source: str | None = Field(default=None, pattern=r"^[a-z0-9_]{1,32}$")
    occurred_at: dt.datetime


class OnboardingEventBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    events: list[OnboardingEventInput] = Field(min_length=1, max_length=20)

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

FEEDBACK_MESSAGE_MAX = 2000


class FeedbackCreate(BaseModel):
    model_config = ConfigDict(extra="ignore")

    category: Literal["idea", "problem", "other"] = "other"
    message: str = Field(..., max_length=FEEDBACK_MESSAGE_MAX * 2)
    app_version: str | None = Field(default=None, max_length=32)
    platform: str | None = Field(default=None, max_length=16)
    locale: str | None = Field(default=None, max_length=35)

    @field_validator("message")
    @classmethod
    def _message_length(cls, value: str) -> str:
        value = value.strip()
        if not value:
            raise ValueError("Message cannot be empty.")
        if len(value) > FEEDBACK_MESSAGE_MAX:
            raise ValueError(f"Message must be at most {FEEDBACK_MESSAGE_MAX} characters.")
        return value

    @field_validator("app_version", "platform", "locale")
    @classmethod
    def _blank_to_none(cls, value: str | None) -> str | None:
        if value is None:
            return None
        value = value.strip()
        return value or None

    @field_validator("platform")
    @classmethod
    def _platform_lower(cls, value: str | None) -> str | None:
        return value.lower() if value else value


class FeedbackCreatedResponse(BaseModel):
    id: int

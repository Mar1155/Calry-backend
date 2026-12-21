import datetime as dt
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class BurnedCaloriesCreate(BaseModel):
    activity_name: str | None = Field(default=None, max_length=255)
    calories: int = Field(..., ge=1, le=10000)
    # Day the activity belongs to; omitted means now. Any past day is allowed.
    date: dt.date | None = None


class BurnedCaloriesUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")

    activity_name: str | None = Field(default=None, max_length=255)
    calories: int | None = Field(default=None, ge=1, le=10000)


HealthSource = Literal["apple_health", "health_connect"]


class SyncedDay(BaseModel):
    date: dt.date
    # Active energy of that whole day in the health store; 0 removes the row.
    calories: int = Field(..., ge=0, le=10000)


class BurnedCaloriesSync(BaseModel):
    """A device's health store totals for recent days, replacing earlier syncs."""

    model_config = ConfigDict(extra="forbid")

    source: HealthSource
    days: list[SyncedDay] = Field(..., min_length=1, max_length=14)


class BurnedCaloriesResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    user_id: int
    activity_name: str | None = None
    calories: int
    source: str = "manual"
    created_at: dt.datetime
    # Diary day in the user's timezone; use it for per-day grouping.
    local_date: dt.date | None = None

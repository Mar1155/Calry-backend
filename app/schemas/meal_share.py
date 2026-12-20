import datetime as dt
from typing import Literal

from pydantic import BaseModel, Field, model_validator

from app.schemas.meal import MealResponse

ShareMode = Literal["even", "custom", "items", "copy"]


class MealShareItemSplit(BaseModel):
    item_id: int
    # The part of this ingredient the other person ate, 0 to 1.
    share: float = Field(..., ge=0, le=1)


class MealShareCreate(BaseModel):
    """How the meal was split.

    even: half each. custom: ``share`` is the other person's part of the whole
    meal. items: one ``share`` per ingredient. copy: both ate a full portion,
    so the owner keeps everything.
    """

    mode: ShareMode
    share: float | None = Field(default=None, ge=0.05, le=0.95)
    items: list[MealShareItemSplit] | None = Field(default=None, max_length=60)

    @model_validator(mode="after")
    def _fields_match_the_mode(self) -> "MealShareCreate":
        if self.mode == "custom" and self.share is None:
            raise ValueError("A custom split needs the other person's share.")
        if self.mode == "items":
            if not self.items:
                raise ValueError("A split by ingredient needs the ingredients.")
            if not any(item.share > 0 for item in self.items):
                raise ValueError("The other person must get part of at least one ingredient.")
        return self


class MealShareSecret(BaseModel):
    code: str = Field(..., min_length=6, max_length=32)
    secret: str = Field(..., min_length=10, max_length=64)


class MealShareClaim(MealShareSecret):
    client_request_id: str | None = Field(default=None, max_length=64)


class SharedPortionItem(BaseModel):
    name: str
    quantity_estimate: str | None = None
    weight_grams: int
    calories_per_100g: float
    protein_g: float | None = None
    carbs_g: float | None = None
    fat_g: float | None = None
    estimated_calories: int
    image_url: str | None = None


class SharedPortion(BaseModel):
    meal_name: str
    mode: ShareMode
    image_url: str | None = None
    estimated_calories: int
    total_protein_g: float | None = None
    total_carbs_g: float | None = None
    total_fat_g: float | None = None
    items: list[SharedPortionItem]
    expires_at: dt.datetime


class MealShareCreated(BaseModel):
    code: str
    secret: str
    # What the QR code holds: cuebite://share/<code>?k=<secret>
    link: str
    expires_at: dt.datetime
    portion: SharedPortion
    # What the owner's meal will become once the portion is taken.
    owner_calories: int


class MealShareStatus(BaseModel):
    code: str
    status: Literal["waiting", "claimed", "expired", "revoked"]
    claimed_at: dt.datetime | None = None
    # The owner's meal after the split, once claimed.
    meal: MealResponse | None = None

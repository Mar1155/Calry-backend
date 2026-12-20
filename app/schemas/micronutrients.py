from typing import Literal

from pydantic import BaseModel


class MicronutrientAmount(BaseModel):
    key: str
    amount: float
    unit: Literal["g", "mg", "ug"]
    # Adult reference intake (EU NRV / RI); null where none applies.
    reference_intake: float | None = None
    percent_of_reference: int | None = None


class MealMicronutrientsResponse(BaseModel):
    meal_id: int
    nutrients: list[MicronutrientAmount]
    model_name: str
    prompt_version: str

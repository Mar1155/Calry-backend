"""Micronutrients of a meal's ingredients (fiber, water, sugars, minerals,
vitamins), estimated per 100 g of each ingredient so the meal's totals follow
any later change of weight without another AI call."""

from dataclasses import dataclass

from pydantic import BaseModel, Field


@dataclass(frozen=True)
class Nutrient:
    key: str
    unit: str  # "g", "mg" or "ug"
    # Adult reference intake: EU Regulation 1169/2011 Annex XIII (NRV / RI;
    # sodium from the 6 g salt RI); fiber from the EFSA adequate intake.
    # None where no single reference applies (water).
    reference_intake: float | None
    # Above this per 100 g a value is a model error, not a food.
    max_per_100g: float
    decimals: int


NUTRIENTS: tuple[Nutrient, ...] = (
    Nutrient("fiber_g", "g", 25, 100, 1),
    Nutrient("sugars_g", "g", 90, 100, 1),
    Nutrient("water_g", "g", None, 100, 0),
    Nutrient("sodium_mg", "mg", 2400, 40000, 0),
    Nutrient("calcium_mg", "mg", 800, 3000, 0),
    Nutrient("iron_mg", "mg", 14, 100, 1),
    Nutrient("potassium_mg", "mg", 2000, 6000, 0),
    Nutrient("vitamin_a_ug", "ug", 800, 40000, 0),
    Nutrient("vitamin_c_mg", "mg", 80, 2500, 1),
    Nutrient("vitamin_d_ug", "ug", 5, 300, 1),
    Nutrient("vitamin_b12_ug", "ug", 2.5, 120, 1),
)
NUTRIENT_KEYS: tuple[str, ...] = tuple(n.key for n in NUTRIENTS)
NUTRIENTS_BY_KEY = {n.key: n for n in NUTRIENTS}


class MicronutrientFood(BaseModel):
    """One ingredient as the model sees it: its energy and macros per 100 g
    tell it which state the food is in (dry or cooked pasta)."""

    id: int
    name: str
    calories_per_100g: float
    protein_per_100g: float | None = None
    carbs_per_100g: float | None = None
    fat_per_100g: float | None = None


class MicronutrientEstimate(BaseModel):
    foods: dict[int, dict[str, float | None]] = Field(default_factory=dict)
    model_name: str
    prompt_version: str
    latency_ms: int | None = None
    token_usage: dict | None = None
    raw_output: str | None = None


_PER_100G_SCHEMA = {
    "type": "object",
    "additionalProperties": False,
    "properties": {key: {"type": ["number", "null"], "minimum": 0} for key in NUTRIENT_KEYS},
    "required": list(NUTRIENT_KEYS),
}

MICRONUTRIENT_RESPONSE_SCHEMA: dict = {
    "type": "object",
    "additionalProperties": False,
    "properties": {
        "foods": {
            "type": "array",
            "items": {
                "type": "object",
                "additionalProperties": False,
                "properties": {
                    "id": {"type": "integer", "description": "The id of the food as given."},
                    "per_100g": _PER_100G_SCHEMA,
                },
                "required": ["id", "per_100g"],
            },
        }
    },
    "required": ["foods"],
}

from typing import Any

from pydantic import BaseModel, ConfigDict, Field


class VerifiedPattern(BaseModel):
    """A machine-verified fact. Detectors must never put prose in this model."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    id: str = Field(min_length=1, max_length=80)
    category: str = Field(min_length=1, max_length=50)
    confidence: float = Field(ge=0, le=1)
    priority: int
    payload: dict[str, Any]

    # Ranking-only metadata. Excluded from the verified-pattern contract sent to
    # the LLM and from API responses.
    novelty: float = Field(default=0.5, ge=0, le=1, exclude=True)
    concept: str | None = Field(default=None, exclude=True)
    effect_size: float = Field(default=0.5, ge=0, le=1, exclude=True)
    user_relevance: float = Field(default=0.8, ge=0, le=1, exclude=True)
    actionability: float = Field(default=0.7, ge=0, le=1, exclude=True)
    freshness_weight: float = Field(default=1.0, ge=0, le=1, exclude=True)

    # Editorial scoring: does this teach the user something they could not
    # already see (information_gain), is it already obvious from the current
    # dashboard/data (obviousness), and does it draw on CueBite's memory/history
    # rather than a single snapshot (longitudinal_value)? A candidate should
    # have high information_gain and longitudinal_value, and low obviousness.
    information_gain: float = Field(default=0.6, ge=0, le=1, exclude=True)
    obviousness: float = Field(default=0.4, ge=0, le=1, exclude=True)
    longitudinal_value: float = Field(default=0.5, ge=0, le=1, exclude=True)

    def verified_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "category": self.category,
            "confidence": round(self.confidence, 4),
            "priority": self.priority,
            "payload": self.payload,
        }

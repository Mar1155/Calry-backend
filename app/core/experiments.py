"""Server-side A/B experiment assignment, and features launched for everyone.

Assignment is a pure function of the experiment key and the account id, so it
needs no storage: the app reads it from ``/users/me`` and the admin retention
report recomputes the same split from ``users``. Never edit the variants or
weights of a running experiment; that silently moves people between arms.
Stop it (``active=False``) and register a new key instead.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Protocol

from app.core.config import settings


class _HasHeaders(Protocol):
    @property
    def headers(self) -> Mapping[str, str]: ...


class ExperimentSubject(Protocol):
    id: int
    onboarding_completed_at: dt.datetime | None


@dataclass(frozen=True)
class Experiment:
    key: str
    # (variant, weight) pairs; the first variant is the control.
    variants: tuple[tuple[str, int], ...]
    # Enrollment cutoff (UTC). With ``new_users_only`` only accounts that
    # finish onboarding from this moment on take part; others get no variant.
    starts_at: dt.datetime
    new_users_only: bool = True
    active: bool = True
    # Enrollment stops here (exclusive); people already enrolled keep their arm.
    ends_at: dt.datetime | None = None

    def __post_init__(self) -> None:
        if not self.variants or any(weight <= 0 for _, weight in self.variants):
            raise ValueError(f"experiment {self.key} needs positive variant weights")
        if len({name for name, _ in self.variants}) != len(self.variants):
            raise ValueError(f"experiment {self.key} has duplicate variants")
        if self.starts_at.tzinfo is None:
            raise ValueError(f"experiment {self.key} starts_at must be timezone-aware")
        if self.ends_at is not None and self.ends_at.tzinfo is None:
            raise ValueError(f"experiment {self.key} ends_at must be timezone-aware")

    @property
    def variant_names(self) -> tuple[str, ...]:
        return tuple(name for name, _ in self.variants)


CONTROL = "control"
TREATMENT = "treatment"
_HALF = ((CONTROL, 1), (TREATMENT, 1))

REVERSE_TRIAL = "reverse_trial_v1"
"""Skipping the onboarding offer grants a few days of Pro without a card."""
FREE_INSIGHTS = "free_insights_v1"
"""Free accounts see one diary insight a week and their first weekly report."""
QUICK_PHOTO = "quick_photo_v1"
"""Photo logging analyses right after the shutter and saves with one tap."""

# Stable keys sent to the app: (variants, new_users_only). Dates come from
# ``settings.EXPERIMENT_SCHEDULE`` so launching or stopping needs no deploy.
KNOWN_EXPERIMENTS: dict[str, tuple[tuple[tuple[str, int], ...], bool]] = {
    REVERSE_TRIAL: (_HALF, True),
    FREE_INSIGHTS: (_HALF, False),
    QUICK_PHOTO: (_HALF, False),
}


def _parse_time(value: object, *, key: str) -> dt.datetime | None:
    if value is None:
        return None
    parsed = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError(f"experiment {key} times need a timezone")
    return parsed


def load_experiments(schedule: str) -> dict[str, Experiment]:
    """Builds the running registry from the JSON schedule; unknown keys fail fast."""
    raw = json.loads(schedule or "{}")
    if not isinstance(raw, dict):
        raise ValueError("EXPERIMENT_SCHEDULE must be a JSON object")
    registry: dict[str, Experiment] = {}
    for key, window in raw.items():
        if key not in KNOWN_EXPERIMENTS:
            raise ValueError(f"unknown experiment in EXPERIMENT_SCHEDULE: {key}")
        if not isinstance(window, dict) or "starts_at" not in window:
            raise ValueError(f"experiment {key} needs starts_at")
        variants, new_users_only = KNOWN_EXPERIMENTS[key]
        registry[key] = Experiment(
            key=key,
            variants=variants,
            starts_at=_parse_time(window["starts_at"], key=key),
            ends_at=_parse_time(window.get("ends_at"), key=key),
            new_users_only=new_users_only,
        )
    return registry


EXPERIMENTS: dict[str, Experiment] = load_experiments(settings.EXPERIMENT_SCHEDULE)


def load_launched(value: str) -> frozenset[str]:
    """Features on for everyone; unknown keys fail fast like the schedule."""
    keys = frozenset(part.strip() for part in (value or "").split(",") if part.strip())
    unknown = keys - KNOWN_EXPERIMENTS.keys()
    if unknown:
        raise ValueError(f"unknown feature in LAUNCHED_FEATURES: {sorted(unknown)}")
    return keys


LAUNCHED: frozenset[str] = load_launched(settings.LAUNCHED_FEATURES)


def is_launched(key: str) -> bool:
    return key in LAUNCHED


CLIENT_FEATURES_HEADER = "X-Client-Features"
GROWTH_CLIENT_FEATURE = "growth_v1"


def supports_growth_features(request: _HasHeaders) -> bool:
    """True for app builds that can show the growth features (locked insights,
    the reverse-trial tile, quick photo)."""
    value = request.headers.get(CLIENT_FEATURES_HEADER) or ""
    return GROWTH_CLIENT_FEATURE in {part.strip() for part in value.split(",")}


def bucket_variant(experiment: Experiment, user_id: int) -> str:
    """Deterministic weighted bucket for one account, independent of enrollment."""
    digest = hashlib.sha256(f"{experiment.key}:{user_id}".encode()).digest()
    total = sum(weight for _, weight in experiment.variants)
    point = int.from_bytes(digest[:8], "big") % total
    for name, weight in experiment.variants:
        if point < weight:
            return name
        point -= weight
    return experiment.variants[-1][0]  # unreachable; keeps type checkers calm


def is_enrolled(
    experiment: Experiment,
    subject: ExperimentSubject,
    *,
    now: dt.datetime | None = None,
) -> bool:
    """New-user experiments enroll by onboarding completion time; the others
    enroll everyone while the experiment window is open."""
    if experiment.new_users_only:
        moment = subject.onboarding_completed_at
        if moment is None:
            return False
        moment = moment.replace(tzinfo=dt.UTC) if moment.tzinfo is None else moment
    else:
        moment = now or dt.datetime.now(dt.UTC)
    if moment < experiment.starts_at:
        return False
    return experiment.ends_at is None or moment < experiment.ends_at


def is_treatment(subject: ExperimentSubject, key: str) -> bool:
    """True when ``key`` is launched for everyone, or ``subject`` is in the
    treatment arm of running experiment ``key``."""
    if is_launched(key):
        return True
    experiment = EXPERIMENTS.get(key)
    return experiment is not None and experiment.active and variant_for(experiment, subject) == TREATMENT


def variant_for(experiment: Experiment, subject: ExperimentSubject) -> str | None:
    if subject.id is None or not is_enrolled(experiment, subject):
        return None
    return bucket_variant(experiment, subject.id)


def active_assignments(
    subject: ExperimentSubject,
    experiments: dict[str, Experiment] | None = None,
) -> dict[str, str]:
    """Variants of every running experiment this account takes part in."""
    registry = EXPERIMENTS if experiments is None else experiments
    # A launched feature reads as "treatment" so the app turns it on.
    assignments: dict[str, str] = dict.fromkeys(sorted(LAUNCHED), TREATMENT) if experiments is None else {}
    for key, experiment in registry.items():
        if key in assignments or not experiment.active:
            continue
        variant = variant_for(experiment, subject)
        if variant is not None:
            assignments[key] = variant
    return assignments

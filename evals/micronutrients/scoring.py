"""Scoring for the micronutrient eval.

Relative error per nutrient and case: |predicted - reference| divided by the
larger of the reference and a floor of 5% of the adult reference intake (10 g
for water), so a food with almost none of a nutrient (vitamin C in rice) does
not turn a 0.1 mg miss into a 100% error.

Decision rule, fixed before the first run: a nutrient is shown when, on the
end-to-end text run, the median relative error is at most 30% and at least
60% of cases are within 35%, and on the items run (exact ingredients and
grams, so only the composition lookup is tested) the median error is at most
20%. The calorie eval's 20% tolerance for weighed foods is the model here.
"""

from __future__ import annotations

import statistics

from app.ai.schemas.micronutrients import NUTRIENTS

FLOOR_SHARE = 0.05
WATER_FLOOR_G = 10.0

TEXT_MEDIAN_MAX = 0.30
TEXT_WITHIN = 0.35
TEXT_WITHIN_SHARE_MIN = 0.60
ITEMS_MEDIAN_MAX = 0.20


def floor_for(key: str) -> float:
    nutrient = next(n for n in NUTRIENTS if n.key == key)
    return WATER_FLOOR_G if nutrient.reference_intake is None else FLOOR_SHARE * nutrient.reference_intake


def reference_totals(case: dict, reference: dict) -> dict[str, float]:
    totals: dict[str, float] = {}
    for food in case["foods"]:
        per_100g = reference["foods"][food["ndb"]]["per_100g"]
        for nutrient in NUTRIENTS:
            if nutrient.key in per_100g:
                totals[nutrient.key] = totals.get(nutrient.key, 0.0) + per_100g[nutrient.key] * food["grams"] / 100
    return totals


def case_errors(predicted: dict[str, float | None], expected: dict[str, float]) -> dict[str, dict]:
    errors = {}
    for key, ref in expected.items():
        pred = predicted.get(key)
        if pred is None:
            errors[key] = {"ref": ref, "pred": None, "rel": None, "signed": None}
            continue
        scale = max(ref, floor_for(key))
        errors[key] = {
            "ref": round(ref, 2),
            "pred": round(pred, 2),
            "rel": abs(pred - ref) / scale,
            "signed": (pred - ref) / scale,
        }
    return errors


def summarize(per_case: list[dict[str, dict]]) -> dict[str, dict]:
    summary = {}
    for nutrient in NUTRIENTS:
        rows = [case[nutrient.key] for case in per_case if nutrient.key in case]
        rel = [row["rel"] for row in rows if row["rel"] is not None]
        signed = [row["signed"] for row in rows if row["signed"] is not None]
        summary[nutrient.key] = {
            "cases": len(rows),
            "missing": len(rows) - len(rel),
            "median_error": round(statistics.median(rel), 3) if rel else None,
            "p75_error": round(statistics.quantiles(rel, n=4)[2], 3) if len(rel) >= 4 else None,
            "within_20": round(sum(r <= 0.20 for r in rel) / len(rel), 2) if rel else None,
            "within_35": round(sum(r <= TEXT_WITHIN for r in rel) / len(rel), 2) if rel else None,
            "median_bias": round(statistics.median(signed), 3) if signed else None,
        }
    return summary


def decide(text: dict[str, dict], items: dict[str, dict]) -> dict[str, bool]:
    decision = {}
    for nutrient in NUTRIENTS:
        t, i = text.get(nutrient.key) or {}, items.get(nutrient.key) or {}
        decision[nutrient.key] = bool(
            t.get("median_error") is not None
            and i.get("median_error") is not None
            and t["median_error"] <= TEXT_MEDIAN_MAX
            and t["within_35"] >= TEXT_WITHIN_SHARE_MIN
            and i["median_error"] <= ITEMS_MEDIAN_MAX
        )
    return decision

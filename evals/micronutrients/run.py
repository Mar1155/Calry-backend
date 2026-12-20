"""Run the micronutrient eval against the live model.

Two runs, scored per nutrient against USDA SR Legacy (reference_foods.json):
- items: the exact ingredients and grams go to the micronutrient lookup, so
  only its composition knowledge is tested;
- text: what a person would type goes through the production meal estimate
  (prompt, validation, stated-quantity lock) and then the lookup, as in the
  app, so portion errors count too.

No database: nothing is read from or written to any user data. Needs
OPENROUTER_API_KEY.

    python -m evals.micronutrients.run
    python -m evals.micronutrients.run --mode items --only banana,salmon
    python -m evals.micronutrients.run --model google/gemini-2.5-flash-lite --label lite
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import json
import time
from pathlib import Path

from evals.micronutrients.scoring import case_errors, decide, reference_totals, summarize

HERE = Path(__file__).parent
RESULTS = HERE.parent / "results"


def _item(name: str, grams: float, kcal: float, protein: float | None, carbs: float | None, fat: float | None):
    from app.models.meal import MealItem

    return MealItem(
        name=name,
        weight_grams=max(1, round(grams)),
        calories_per_100g=kcal,
        protein_g=protein,
        carbs_g=carbs,
        fat_g=fat,
    )


def _reference_items(case: dict, reference: dict) -> list:
    items = []
    for food in case["foods"]:
        per = reference["foods"][food["ndb"]]["per_100g"]
        share = food["grams"] / 100
        items.append(
            _item(
                food["name"],
                food["grams"],
                per.get("kcal", 0),
                per.get("protein_g", 0) * share,
                per.get("carbs_g", 0) * share,
                per.get("fat_g", 0) * share,
            )
        )
    return items


async def _lookup(items: list, model: str | None) -> dict[str, float | None]:
    from app.ai.providers.openrouter import OpenRouterProvider
    from app.services.micronutrients import _food_for, food_key, sanitize, totals

    keyed: dict[str, object] = {}
    for item in items:
        keyed.setdefault(food_key(item), item)
    request = [_food_for(index, item) for index, item in enumerate(keyed.values())]
    estimate = await OpenRouterProvider().estimate_micronutrients(request, model=model)
    foods = {
        key: sanitize(estimate.foods[index], item)
        for index, (key, item) in enumerate(keyed.items())
        if index in estimate.foods
    }
    return totals(items, foods)


async def _estimated_items(case: dict) -> tuple[list, list[str]]:
    from app.ai.providers.openrouter import OpenRouterProvider
    from app.ai.schemas.meal_estimate import UserContext
    from app.ai.services.stated_quantities import apply_stated_quantities
    from app.ai.services.validation_service import AIValidationService

    raw = await OpenRouterProvider().estimate_meal_from_text(
        case["input"], user_context=UserContext(locale=case["locale"])
    )
    result = AIValidationService.validate_and_normalize_estimate(raw)
    apply_stated_quantities(case["input"], result)
    items = [
        _item(i.name, i.weight_grams or 0, i.calories_per_100g or 0, i.protein_g, i.carbs_g, i.fat_g)
        for i in result.items
        if (i.weight_grams or 0) > 0
    ]
    return items, [f"{i.name} {i.weight_grams} g @{i.calories_per_100g:.0f}" for i in result.items]


async def _one(case: dict, reference: dict, mode: str, model: str | None) -> dict:
    started = time.perf_counter()
    expected = reference_totals(case, reference)
    try:
        if mode == "items":
            items, described = _reference_items(case, reference), [f["name"] for f in case["foods"]]
        else:
            items, described = await _estimated_items(case)
        predicted = await _lookup(items, model)
    except Exception as exc:  # noqa: BLE001 - a failed call is a scored outcome
        return {"id": case["id"], "error": f"{type(exc).__name__}: {exc}"[:300], "errors": {}}
    return {
        "id": case["id"],
        "items": described,
        "errors": case_errors(predicted, expected),
        "latency_ms": int((time.perf_counter() - started) * 1000),
    }


async def run(cases: list[dict], reference: dict, mode: str, model: str | None, concurrency: int) -> list[dict]:
    gate = asyncio.Semaphore(concurrency)

    async def guarded(case: dict) -> dict:
        async with gate:
            return await _one(case, reference, mode, model)

    return list(await asyncio.gather(*(guarded(case) for case in cases)))


def _print(mode: str, summary: dict) -> None:
    print(f"\n{mode.upper()}  median  p75   <=20%  <=35%  bias   missing")
    for key, row in summary.items():
        def pct(value):
            return "  n/a" if value is None else f"{100 * value:4.0f}%"

        print(
            f"{key:16} {pct(row['median_error'])} {pct(row['p75_error'])} {pct(row['within_20'])} "
            f"{pct(row['within_35'])} {pct(row['median_bias'])}  {row['missing']}/{row['cases']}"
        )


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--mode", choices=["items", "text", "both"], default="both")
    parser.add_argument("--model", default=None, help="micronutrient model (default: the configured one)")
    parser.add_argument("--only", default="", help="comma-separated case ids")
    parser.add_argument("--concurrency", type=int, default=4)
    parser.add_argument("--label", default="")
    args = parser.parse_args()

    from app.ai.prompts.micronutrients import MICRONUTRIENT_PROMPT_VERSION
    from app.core.config import settings

    reference = json.loads((HERE / "reference_foods.json").read_text())
    only = {c for c in args.only.split(",") if c}
    cases = [c for c in json.loads((HERE / "cases.json").read_text())["cases"] if not only or c["id"] in only]
    modes = ["items", "text"] if args.mode == "both" else [args.mode]

    payload: dict = {
        "ran_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "micronutrient_model": args.model or settings.OPENROUTER_MICRONUTRIENT_MODEL,
        "estimate_model": settings.OPENROUTER_TEXT_MODEL,
        "prompt_version": MICRONUTRIENT_PROMPT_VERSION,
        "cases": len(cases),
    }
    for mode in modes:
        results = asyncio.run(run(cases, reference, mode, args.model, args.concurrency))
        summary = summarize([r["errors"] for r in results if r["errors"]])
        payload[mode] = {"summary": summary, "results": results}
        failed = [r["id"] for r in results if "error" in r]
        _print(mode, summary)
        if failed:
            print(f"failed: {', '.join(failed)}")
    if len(modes) == 2:
        payload["shown"] = decide(payload["text"]["summary"], payload["items"]["summary"])
        print("\nSHOWN:", ",".join(key for key, ok in payload["shown"].items() if ok))
    RESULTS.mkdir(exist_ok=True)
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M")
    label = f"_{args.label}" if args.label else ""
    path = RESULTS / f"{stamp}_{MICRONUTRIENT_PROMPT_VERSION}{label}.json"
    path.write_text(json.dumps(payload, indent=1, ensure_ascii=False, default=float))
    print(f"\nsaved {path}")


if __name__ == "__main__":
    main()

"""Build reference_foods.json from the USDA SR Legacy CSV release.

    python -m evals.micronutrients.build_reference <dir with the unzipped CSVs>

Download FoodData_Central_sr_legacy_food_csv_2018-04.zip from
https://fdc.nal.usda.gov/download-datasets and unzip it. Only the foods the
cases use are kept, per 100 g, with their FDC id and description so every
value can be traced back to the source.
"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

HERE = Path(__file__).parent

# SR nutrient numbers -> our keys (energy and macros feed items mode).
NUTRIENT_NUMBERS = {
    "208": "kcal",
    "203": "protein_g",
    "204": "fat_g",
    "205": "carbs_g",
    "291": "fiber_g",
    "269": "sugars_g",
    "255": "water_g",
    "307": "sodium_mg",
    "301": "calcium_mg",
    "303": "iron_mg",
    "306": "potassium_mg",
    "320": "vitamin_a_ug",
    "401": "vitamin_c_mg",
    "328": "vitamin_d_ug",
    "418": "vitamin_b12_ug",
}


def _rows(path: Path):
    with path.open(newline="", encoding="utf-8") as handle:
        yield from csv.DictReader(handle)


def build(source: Path) -> dict:
    cases = json.loads((HERE / "cases.json").read_text())["cases"]
    wanted = {food["ndb"] for case in cases for food in case["foods"]}

    fdc_by_ndb = {row["NDB_number"].zfill(5): row["fdc_id"] for row in _rows(source / "sr_legacy_food.csv")}
    missing = sorted(wanted - fdc_by_ndb.keys())
    if missing:
        raise SystemExit(f"NDB numbers not in SR Legacy: {missing}")
    ndb_by_fdc = {fdc_by_ndb[ndb]: ndb for ndb in wanted}

    descriptions = {
        row["fdc_id"]: row["description"] for row in _rows(source / "food.csv") if row["fdc_id"] in ndb_by_fdc
    }
    key_by_nutrient_id = {
        row["id"]: NUTRIENT_NUMBERS[row["nutrient_nbr"]]
        for row in _rows(source / "nutrient.csv")
        if row.get("nutrient_nbr") in NUTRIENT_NUMBERS
    }

    foods: dict[str, dict] = {
        ndb: {"fdc_id": int(fdc), "description": descriptions[fdc], "per_100g": {}}
        for fdc, ndb in ndb_by_fdc.items()
    }
    for row in _rows(source / "food_nutrient.csv"):
        ndb = ndb_by_fdc.get(row["fdc_id"])
        key = key_by_nutrient_id.get(row["nutrient_id"])
        if ndb and key and row["amount"] != "":
            foods[ndb]["per_100g"][key] = float(row["amount"])
    return {
        "source": "USDA FoodData Central, SR Legacy (2018-04), https://fdc.nal.usda.gov",
        "foods": dict(sorted(foods.items())),
    }


def main() -> None:
    if len(sys.argv) != 2:
        raise SystemExit(__doc__)
    data = build(Path(sys.argv[1]))
    for ndb, food in data["foods"].items():
        absent = sorted(set(NUTRIENT_NUMBERS.values()) - food["per_100g"].keys())
        note = f"  (no {', '.join(absent)})" if absent else ""
        print(f"{ndb}  {food['description']}{note}")
    (HERE / "reference_foods.json").write_text(json.dumps(data, indent=1, ensure_ascii=False) + "\n")
    print(f"\nwrote {HERE / 'reference_foods.json'}")


if __name__ == "__main__":
    main()

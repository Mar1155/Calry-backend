"""The micronutrient eval's scoring, offline."""

from evals.micronutrients.scoring import case_errors, decide, reference_totals, summarize


def test_reference_totals_scale_by_grams() -> None:
    reference = {"foods": {"09040": {"per_100g": {"fiber_g": 2.6, "vitamin_c_mg": 8.7}}}}
    case = {"foods": [{"ndb": "09040", "grams": 120}, {"ndb": "09040", "grams": 30}]}
    totals = reference_totals(case, reference)
    assert round(totals["fiber_g"], 2) == 3.9
    assert round(totals["vitamin_c_mg"], 2) == 13.05


def test_tiny_references_are_scored_against_the_floor() -> None:
    # 0.1 mg of vitamin C predicted as 0.5: under the 4 mg floor (5% of 80 mg),
    # a 10% error rather than 400%.
    errors = case_errors({"vitamin_c_mg": 0.5, "fiber_g": None}, {"vitamin_c_mg": 0.1, "fiber_g": 3})
    assert round(errors["vitamin_c_mg"]["rel"], 2) == 0.1
    assert errors["fiber_g"]["rel"] is None


def test_decision_needs_both_runs() -> None:
    good = [case_errors({"fiber_g": 3.3}, {"fiber_g": 3.0}) for _ in range(5)]
    bad = [case_errors({"fiber_g": 6.0}, {"fiber_g": 3.0}) for _ in range(5)]
    assert decide(summarize(good), summarize(good))["fiber_g"] is True
    assert decide(summarize(bad), summarize(good))["fiber_g"] is False
    assert decide(summarize(good), summarize(bad))["fiber_g"] is False
    assert decide(summarize(good), summarize(good))["sodium_mg"] is False  # never measured

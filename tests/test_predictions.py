import pandas as pd
import pytest

from ml_models.predict import Predictor
from ml_models.sample_data import generate_sample
from ml_models.train_model import InsufficientData, check_acceptance, shelf_life_gate, train_classifier
from modules.data_preprocessing import run_pipeline
from modules.threshold_logic import policy_for_prediction


@pytest.fixture(scope="module")
def trained():
    df, rep = run_pipeline(generate_sample(900, seed=3))
    return train_classifier(df, is_synthetic=True, min_rows=200)


def test_three_class_output_and_separate_scores(trained):
    p = Predictor(trained["bundle"])
    good = p.predict(dict(food_category="Fish", temperature_c=0.5, humidity_pct=92, storage_hours=5,
                          hours_outside_temp_range=0, hours_outside_hum_range=0))
    bad = p.predict(dict(food_category="Fish", temperature_c=12, humidity_pct=50, storage_hours=70,
                         hours_outside_temp_range=60, hours_outside_hum_range=60))
    assert good["predicted_class"] in {"Fresh", "At Risk", "Spoiled"}
    assert good["predicted_class"] == "Fresh" and bad["predicted_class"] == "Spoiled"
    for r in (good, bad):                       # class, risk score, confidence are distinct fields
        assert {"predicted_class", "risk_score", "confidence"} <= set(r)
    assert good["risk_score"] < bad["risk_score"]
    assert abs(sum(bad["probabilities"].values()) - 1) < 1e-6


def test_unknown_category_and_missing_features_are_insufficient(trained):
    p = Predictor(trained["bundle"])
    base = dict(food_category="Fish", temperature_c=1, humidity_pct=90, storage_hours=5,
                hours_outside_temp_range=0, hours_outside_hum_range=0)
    r = p.predict({**base, "food_category": "Sushi"})
    assert r["status"] == "insufficient_data" and r["predicted_class"] is None and r["risk_score"] is None
    assert p.predict({**base, "temperature_c": None})["status"] == "insufficient_data"
    assert p.predict({**base, "humidity_pct": 250})["status"] == "insufficient_data"


def test_spoiled_policy_requires_high_risk_or_a_threshold_breach():
    features = {
        "temperature_c": 2.0,
        "humidity_pct": 85.0,
        "hours_outside_temp_range": 0.0,
        "hours_outside_hum_range": 0.0,
    }
    ranges = {
        "temp_min": 0.0,
        "temp_max": 4.0,
        "hum_min": 80.0,
        "hum_max": 90.0,
    }
    assert policy_for_prediction("Spoiled", 60.5, features, ranges) == "At Risk"
    assert policy_for_prediction("Spoiled", 70.0, features, ranges) == "Spoiled"
    breach = {**features, "hours_outside_temp_range": 1.0}
    assert policy_for_prediction("Spoiled", 60.5, breach, ranges) == "Spoiled"


def test_metrics_are_real_and_complete(trained):
    m = trained["metrics"]
    assert set(m["per_class"]) == {"Fresh", "At Risk", "Spoiled"}
    assert sum(sum(r) for r in m["confusion_matrix"]) == trained["n_test"]
    assert 0 <= m["accuracy"] <= 1 and "majority_class" in trained["baselines"]
    assert any("SYNTHETIC" in x for x in trained["limitations"])


def test_too_little_data_refuses_to_train():
    df, _ = run_pipeline(generate_sample(60, seed=1))
    with pytest.raises(InsufficientData):
        train_classifier(df, min_rows=200)


def test_one_class_missing_refuses_to_train():
    df, _ = run_pipeline(generate_sample(400, seed=1))
    df = df[df["label"] != "At Risk"]
    with pytest.raises(InsufficientData):
        train_classifier(df, min_rows=100)


def test_acceptance_blocks_weak_candidates():
    weak = {"accuracy": 0.5, "macro_f1": 0.4, "per_class": {c: {"support": 9} for c in ("Fresh", "At Risk", "Spoiled")}}
    acc = check_acceptance(weak, {"majority_class": {"macro_f1": 0.2}}, 0.7, 0.7)
    assert acc["passed"] is False


def test_shelf_life_disabled_without_labels_or_when_synthetic():
    df = generate_sample(300)
    ok, reason = shelf_life_gate(df, True, 300)
    assert not ok and "Not enough validated data" in reason
    df["remaining_shelf_life_days"] = 3.0
    ok, reason = shelf_life_gate(df, True, 300)
    assert not ok and "synthetic" in reason
    assert shelf_life_gate(df, False, 300)[0] is True


def test_preprocessing_audit():
    raw = generate_sample(300, seed=2)
    raw = pd.concat([raw, raw.iloc[:5]])                      # 5 exact duplicates
    raw.loc[raw.index[10], "temperature_c"] = None            # missing value
    raw.loc[raw.index[11], "food_category"] = "Sushi"         # unmapped category
    raw.loc[raw.index[12], "label"] = "yucky"                 # invalid label
    raw.loc[raw.index[13], "humidity_pct"] = 400              # impossible value
    raw.loc[raw.index[14], "food_category"] = "fruit"         # alias -> Fruits (relabelled, kept)
    raw.loc[raw.index[15], "temperature_c"] = 86.0            # Fahrenheit row ...
    raw.loc[raw.index[15], "temperature_unit"] = "F"
    df, rep = run_pipeline(raw)
    ex = rep["excluded_by_reason"]
    assert ex["duplicate_record"] == 5 and ex["missing_required_value"] >= 1
    assert ex["unknown_or_unmapped_category"] == 1 and ex["invalid_label"] == 1
    assert any(k.startswith("impossible_value") for k in ex)
    assert "Sushi" in rep["unmapped_categories"] and "yucky" in rep["invalid_labels"]
    assert rep["unit_conversions"]["F_to_C"] >= 1
    row = df[df["temperature_original"] == 86.0].iloc[0]
    assert abs(row["temperature_c"] - 30.0) < 1e-6 and row["temperature_unit_original"] == "F"
    assert "outlier_flag" in df.columns and len(df) == rep["rows_out"]
    assert df["timestamp"].is_monotonic_increasing


def test_preprocessing_missing_columns_reported():
    df, rep = run_pipeline(pd.DataFrame({"food_category": ["Fish"], "label": ["Fresh"]}))
    assert rep["errors"] and df.empty

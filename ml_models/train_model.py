"""Training, evaluation and acceptance logic. Pure sklearn/pandas, no Flask or DB.
Nothing here invents metrics: every number comes from a held-out evaluation or is
absent, and insufficient data returns an explicit reason instead of a model."""
from __future__ import annotations

from datetime import datetime

import joblib
import numpy as np
import pandas as pd
from sklearn.dummy import DummyClassifier
from sklearn.ensemble import RandomForestClassifier, RandomForestRegressor
from sklearn.calibration import CalibratedClassifierCV
from sklearn.linear_model import LogisticRegression
from sklearn.metrics import (accuracy_score, confusion_matrix, f1_score, mean_absolute_error,
                             precision_recall_fscore_support, r2_score)
from sklearn.model_selection import StratifiedKFold, TimeSeriesSplit, cross_val_score, train_test_split
from sklearn.pipeline import make_pipeline
from sklearn.preprocessing import StandardScaler

from ml_models.features import NUMERIC_FEATURES, PREPROCESSING_VERSION, FeatureEncoder
from modules.reference_data import CLASSES

MIN_PER_CLASS = 15


class InsufficientData(Exception):
    pass


def _check_sufficiency(df: pd.DataFrame, min_rows: int):
    if df is None or len(df) < min_rows:
        raise InsufficientData(f"Need at least {min_rows} clean labelled rows; have {0 if df is None else len(df)}.")
    counts = df["label"].value_counts()
    short = [c for c in CLASSES if counts.get(c, 0) < MIN_PER_CLASS]
    if short:
        raise InsufficientData(
            f"Each class needs at least {MIN_PER_CLASS} rows. Too few: "
            + ", ".join(f"{c} ({int(counts.get(c, 0))})" for c in short))


def split_data(df: pd.DataFrame, test_size: float = 0.25, seed: int = 42):
    """Time-aware split when timestamps exist (train on the past, test on the future);
    stratified random split otherwise."""
    if "timestamp" in df.columns and df["timestamp"].notna().all():
        d = df.sort_values("timestamp", kind="mergesort").reset_index(drop=True)
        cut = int(len(d) * (1 - test_size))
        return d.iloc[:cut], d.iloc[cut:], "time-ordered holdout (last %d%% of timeline)" % int(test_size * 100)
    tr, te = train_test_split(df, test_size=test_size, stratify=df["label"], random_state=seed)
    return tr, te, "stratified random holdout (%d%%)" % int(test_size * 100)


def _metrics(y_true, y_pred) -> dict:
    p, r, f, s = precision_recall_fscore_support(y_true, y_pred, labels=CLASSES, zero_division=0)
    return {
        "accuracy": float(accuracy_score(y_true, y_pred)),
        "macro_f1": float(f1_score(y_true, y_pred, labels=CLASSES, average="macro", zero_division=0)),
        "per_class": {c: {"precision": float(p[i]), "recall": float(r[i]), "f1": float(f[i]), "support": int(s[i])}
                      for i, c in enumerate(CLASSES)},
        "confusion_matrix": confusion_matrix(y_true, y_pred, labels=CLASSES).tolist(),
        "labels": CLASSES,
    }


def check_acceptance(metrics: dict, baselines: dict, min_macro_f1: float, min_accuracy: float) -> dict:
    """Configured acceptance criteria. A candidate must pass ALL to be promotable."""
    majority = baselines.get("majority_class", {"macro_f1": 0.0})["macro_f1"]
    min_support = min(v["support"] for v in metrics["per_class"].values())
    checks = [
        {"name": f"macro-F1 >= {min_macro_f1:.2f}", "passed": metrics["macro_f1"] >= min_macro_f1,
         "value": round(metrics["macro_f1"], 4)},
        {"name": f"accuracy >= {min_accuracy:.2f}", "passed": metrics["accuracy"] >= min_accuracy,
         "value": round(metrics["accuracy"], 4)},
        {"name": "beats the majority-class baseline on macro-F1", "passed": metrics["macro_f1"] > majority,
         "value": round(majority, 4)},
        {"name": "each class has >= 5 test rows", "passed": min_support >= 5, "value": int(min_support)},
    ]
    # Informational only (not gating): comparison with the other baselines
    info = {n: round(b["macro_f1"], 4) for n, b in baselines.items() if n != "majority_class"}
    return {"passed": all(c["passed"] for c in checks), "checks": checks, "other_baselines_macro_f1": info}


def train_classifier(df: pd.DataFrame, *, seed: int = 42, min_rows: int = 200, min_macro_f1: float = 0.70,
                     min_accuracy: float = 0.70, dataset_name: str = "", dataset_version: str = "",
                     is_synthetic: bool = False) -> dict:
    """Returns {bundle, metrics, baselines, acceptance, ...}; raises InsufficientData."""
    _check_sufficiency(df, min_rows)
    train, test, split_desc = split_data(df, seed=seed)
    enc = FeatureEncoder().fit(df["food_category"].unique())     # categories come from labelled data only
    Xtr, Xte = enc.transform_df(train), enc.transform_df(test)
    ytr, yte = train["label"].values, test["label"].values

    rf = RandomForestClassifier(n_estimators=250, min_samples_leaf=2, class_weight="balanced_subsample",
                                random_state=seed, n_jobs=1)
    rf.fit(Xtr, ytr)
    train_counts = pd.Series(ytr).value_counts()
    calibration_applied = (len(train) >= 3 * len(CLASSES)
                           and min(int(train_counts.get(c, 0)) for c in CLASSES) >= 3)
    if calibration_applied:
        calibrated = CalibratedClassifierCV(rf, method="sigmoid", cv=3)
        calibrated.fit(Xtr, ytr)
        classifier = calibrated
    else:
        classifier = rf
    rf_metrics = _metrics(yte, classifier.predict(Xte))

    # Baselines for comparison. Scaling lives INSIDE the pipeline -> fitted on training data only.
    base_models = {
        "majority_class": DummyClassifier(strategy="most_frequent"),
        "logistic_regression": make_pipeline(StandardScaler(),
                                             LogisticRegression(max_iter=1000, class_weight="balanced")),
    }
    baselines = {}
    for name, m in base_models.items():
        m.fit(Xtr, ytr)
        baselines[name] = _metrics(yte, m.predict(Xte))

    # Cross-validation on TRAINING data only (never touches the test split)
    cv = {"available": False}
    try:
        if "timestamp" in df.columns and df["timestamp"].notna().all():
            splitter = TimeSeriesSplit(n_splits=4)
        else:
            splitter = StratifiedKFold(n_splits=5, shuffle=True, random_state=seed)
        scores = cross_val_score(
            RandomForestClassifier(n_estimators=120, min_samples_leaf=2, class_weight="balanced_subsample",
                                   random_state=seed, n_jobs=1), Xtr, ytr, cv=splitter, scoring="f1_macro")
        cv = {"available": True, "folds": int(len(scores)), "macro_f1_mean": float(scores.mean()),
              "macro_f1_std": float(scores.std()), "scheme": type(splitter).__name__}
    except ValueError as exc:
        cv = {"available": False, "reason": str(exc)}

    # Reference profile per category from FRESH training rows (used for explanations only)
    fresh = train[train["label"] == "Fresh"]
    profiles = {}
    for cat in enc.categories:
        sub = fresh[fresh["food_category"] == cat]
        profiles[cat] = {"temperature_c": float(sub["temperature_c"].median()) if len(sub) else None,
                         "humidity_pct": float(sub["humidity_pct"].median()) if len(sub) else None,
                         "n_fresh_rows": int(len(sub))}

    acceptance = check_acceptance(rf_metrics, baselines, min_macro_f1, min_accuracy)
    dist = df["label"].value_counts().reindex(CLASSES, fill_value=0)
    bundle = {
        "kind": "classifier",
        "algorithm": "CalibratedRandomForestClassifier" if calibration_applied else "RandomForestClassifier",
        "model": classifier, "encoder": enc,
        "feature_order": enc.feature_order, "categories": enc.categories, "class_labels": list(rf.classes_),
        "category_profiles": profiles, "preprocessing_version": PREPROCESSING_VERSION,
        "risk_formula": "risk_score = 100 * (0.5 * P(At Risk) + 1.0 * P(Spoiled))",
        "confidence_definition": ("max class probability from sigmoid-calibrated Random Forest"
                                  if calibration_applied else "max class probability from the Random Forest (uncalibrated)"),
        "trained_at": datetime.utcnow().isoformat(timespec="seconds"), "seed": seed,
        "dataset_name": dataset_name, "dataset_version": dataset_version, "is_synthetic": bool(is_synthetic),
    }
    return {
        "bundle": bundle, "metrics": rf_metrics, "baselines": baselines, "cross_validation": cv,
        "acceptance": acceptance, "split": split_desc,
        "n_train": int(len(train)), "n_test": int(len(test)),
        "class_distribution": {k: int(v) for k, v in dist.items()},
        "feature_importances": {f: float(i) for f, i in zip(enc.feature_order, rf.feature_importances_)},
        "limitations": (["Trained on SYNTHETIC rule-generated data; metrics only show recovery of that rule, "
                         "not real-world spoilage prediction."] if is_synthetic else [])
                       + ["A prediction is an estimate, not a food-safety certification."],
    }


def shelf_life_gate(df: pd.DataFrame | None, is_synthetic: bool, min_rows: int) -> tuple[bool, str]:
    if df is None or "remaining_shelf_life_days" not in df.columns:
        return False, "Not enough validated data to estimate: the dataset has no remaining_shelf_life_days labels."
    n = int(pd.to_numeric(df["remaining_shelf_life_days"], errors="coerce").notna().sum())
    if n < min_rows:
        return False, f"Not enough validated data to estimate: only {n} labelled shelf-life rows (need {min_rows})."
    if is_synthetic:
        return False, "Not enough validated data to estimate: shelf-life labels in a synthetic dataset are not trusted."
    return True, "ok"


def train_shelf_life(df: pd.DataFrame, *, is_synthetic: bool, min_rows: int, seed: int = 42) -> dict:
    ok, reason = shelf_life_gate(df, is_synthetic, min_rows)
    if not ok:
        return {"enabled": False, "reason": reason}
    d = df.copy()
    d["remaining_shelf_life_days"] = pd.to_numeric(d["remaining_shelf_life_days"], errors="coerce")
    d = d.dropna(subset=["remaining_shelf_life_days"])
    tr, te, split_desc = split_data(d.assign(label=d["label"]), seed=seed)
    enc = FeatureEncoder().fit(d["food_category"].unique())
    rf = RandomForestRegressor(n_estimators=250, min_samples_leaf=2, random_state=seed, n_jobs=1)
    rf.fit(enc.transform_df(tr), tr["remaining_shelf_life_days"])
    pred = rf.predict(enc.transform_df(te))
    base = np.full(len(te), tr["remaining_shelf_life_days"].mean())
    y = te["remaining_shelf_life_days"].values
    metrics = {"mae_days": float(mean_absolute_error(y, pred)), "r2": float(r2_score(y, pred)),
               "baseline_mean_mae_days": float(mean_absolute_error(y, base)), "n_test": int(len(te))}
    return {"enabled": True, "metrics": metrics, "split": split_desc,
            "bundle": {"kind": "shelf_life", "algorithm": "RandomForestRegressor", "model": rf, "encoder": enc,
                       "feature_order": enc.feature_order, "categories": enc.categories,
                       "preprocessing_version": PREPROCESSING_VERSION,
                       "trained_at": datetime.utcnow().isoformat(timespec="seconds")}}


def save_bundle(bundle: dict, directory, tag: str) -> str:
    from pathlib import Path
    d = Path(directory)
    d.mkdir(parents=True, exist_ok=True)
    safe = "".join(ch for ch in tag if ch.isalnum() or ch in "-_.")
    path = d / f"{bundle['kind']}_{safe}.joblib"
    joblib.dump(bundle, path)
    return str(path)


def load_bundle(path: str) -> dict:
    return joblib.load(path)

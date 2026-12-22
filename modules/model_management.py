"""Dataset import, candidate training, promotion, rollback and cached inference."""
from __future__ import annotations

import uuid
from pathlib import Path

import pandas as pd
from flask import current_app

from database.models import Dataset, ModelVersion, PreprocessingRun, utcnow
from extensions import db
from ml_models.features import PREPROCESSING_VERSION
from ml_models.predict import Predictor
from ml_models.sample_data import SAMPLE_NAME, SAMPLE_VERSION
from ml_models.train_model import (InsufficientData, load_bundle, save_bundle, shelf_life_gate, train_classifier,
                                   train_shelf_life)
from modules.authentication import audit
from modules.data_preprocessing import run_pipeline

_CACHE: dict[int, tuple[int, Predictor]] = {}     # owner_id -> (model_version_id, Predictor)
MAX_ROWS = 200_000


def import_dataframe(owner_id: int, raw: pd.DataFrame, name: str, version: str, provenance: str,
                     is_synthetic: bool, raw_path: str | None = None, config: dict | None = None):
    """Run the preprocessing pipeline, persist processed CSV + Dataset + PreprocessingRun rows."""
    if len(raw) > MAX_ROWS:
        raise ValueError(f"Dataset too large ({len(raw)} rows, max {MAX_ROWS}).")
    clean, report = run_pipeline(raw, config)
    ds = Dataset(owner_id=owner_id, name=name[:120], version=version[:30], source_type="imported",
                 is_synthetic=is_synthetic, provenance=provenance[:2000], raw_path=raw_path,
                 rows_raw=int(len(raw)), rows_clean=int(len(clean)),
                 has_shelf_life_labels="remaining_shelf_life_days" in clean.columns)
    db.session.add(ds)
    db.session.flush()
    pdir = Path(current_app.config["PROCESSED_DIR"])
    pdir.mkdir(parents=True, exist_ok=True)
    if len(clean):
        path = pdir / f"dataset_{ds.id}_{uuid.uuid4().hex[:8]}.csv"
        clean.to_csv(path, index=False)
        ds.processed_path = str(path)
    run = PreprocessingRun(owner_id=owner_id, dataset_id=ds.id, pipeline_version=PREPROCESSING_VERSION,
                           config_json=ds.dumps(report.get("config", {})), report_json=ds.dumps(report),
                           status="failed" if report["errors"] else "completed")
    db.session.add(run)
    return ds, run, report


def load_sample_dataset(owner_id: int):
    from ml_models.sample_data import generate_sample
    raw = generate_sample()
    return import_dataframe(owner_id, raw, SAMPLE_NAME, SAMPLE_VERSION,
                            "Generated locally by ml_models/sample_data.py from a documented rule plus label noise. "
                            "Synthetic: NOT real spoilage observations.", True)


def read_processed(ds: Dataset) -> pd.DataFrame:
    if not ds.processed_path or not Path(ds.processed_path).exists():
        raise InsufficientData("This dataset has no processed rows (preprocessing failed or file missing).")
    df = pd.read_csv(ds.processed_path)
    if "timestamp" in df.columns:
        df["timestamp"] = pd.to_datetime(df["timestamp"], errors="coerce")
    return df


def _next_tag(owner_id: int, kind: str) -> str:
    n = ModelVersion.query.filter_by(owner_id=owner_id, kind=kind).count() + 1
    return f"{'clf' if kind == 'classifier' else 'sl'}-v{n}"


def train_candidate(owner_id: int, ds: Dataset, user, seed: int = 42) -> ModelVersion:
    cfg = current_app.config
    df = read_processed(ds)
    res = train_classifier(df, seed=seed, min_rows=cfg["MIN_TRAIN_ROWS"], min_macro_f1=cfg["MIN_ACCEPT_MACRO_F1"],
                           min_accuracy=cfg["MIN_ACCEPT_ACCURACY"], dataset_name=ds.name,
                           dataset_version=ds.version, is_synthetic=ds.is_synthetic)
    tag = _next_tag(owner_id, "classifier")
    path = save_bundle(res["bundle"], cfg["MODEL_DIR"] / f"user_{owner_id}", tag)
    mv = ModelVersion(owner_id=owner_id, version_tag=tag, kind="classifier", algorithm="RandomForestClassifier",
                      artifact_path=path, preprocessing_path=path, preprocessing_version=PREPROCESSING_VERSION,
                      features_json=ds.dumps(res["bundle"]["feature_order"]), dataset_id=ds.id,
                      metrics_json=ds.dumps({k: res[k] for k in ("metrics", "cross_validation", "split", "n_train",
                                                                "n_test", "class_distribution",
                                                                "feature_importances", "limitations")}),
                      baseline_json=ds.dumps(res["baselines"]), acceptance_json=ds.dumps(res["acceptance"]),
                      status="candidate" if res["acceptance"]["passed"] else "rejected",
                      notes="Trained on SYNTHETIC data" if ds.is_synthetic else "")
    db.session.add(mv)
    db.session.flush()
    audit("model_train", "ModelVersion", mv.id, f"{tag} on dataset #{ds.id}: {mv.status}", user=user)
    sl = train_shelf_life(df, is_synthetic=ds.is_synthetic, min_rows=cfg["MIN_SHELF_LIFE_ROWS"], seed=seed)
    if sl.get("enabled"):
        stag = _next_tag(owner_id, "shelf_life")
        spath = save_bundle(sl["bundle"], cfg["MODEL_DIR"] / f"user_{owner_id}", stag)
        db.session.add(ModelVersion(owner_id=owner_id, version_tag=stag, kind="shelf_life",
                                    algorithm="RandomForestRegressor", artifact_path=spath,
                                    preprocessing_version=PREPROCESSING_VERSION, dataset_id=ds.id,
                                    features_json=ds.dumps(sl["bundle"]["feature_order"]),
                                    metrics_json=ds.dumps(sl["metrics"]), status="candidate"))
    return mv


def promote(mv: ModelVersion, user) -> None:
    acc = mv.loads(mv.acceptance_json)
    if mv.kind == "classifier" and not acc.get("passed"):
        raise ValueError("Candidate failed the acceptance criteria and cannot be promoted.")
    if mv.status not in ("candidate", "archived"):
        raise ValueError(f"A {mv.status} model cannot be promoted.")
    for cur in ModelVersion.query.filter_by(owner_id=mv.owner_id, kind=mv.kind, status="production"):
        cur.status = "archived"
    mv.status, mv.promoted_at = "production", utcnow()
    _CACHE.pop(mv.owner_id, None)
    audit("model_promote", "ModelVersion", mv.id, f"{mv.version_tag} promoted to production", user=user)


def rollback(owner_id: int, kind: str, user) -> ModelVersion:
    cur = ModelVersion.query.filter_by(owner_id=owner_id, kind=kind, status="production").first()
    prev = (ModelVersion.query.filter_by(owner_id=owner_id, kind=kind, status="archived")
            .filter(ModelVersion.promoted_at.isnot(None)).order_by(ModelVersion.promoted_at.desc()).first())
    if prev is None:
        raise ValueError("No earlier production model is available to roll back to.")
    if cur is not None:
        cur.status = "archived"
        cur.notes = (cur.notes or "") + " | rolled back"
    prev.status, prev.promoted_at = "production", utcnow()
    _CACHE.pop(owner_id, None)
    audit("model_rollback", "ModelVersion", prev.id,
          f"rolled back to {prev.version_tag}" + (f" from {cur.version_tag}" if cur else ""), user=user)
    return prev


def production_model(owner_id: int, kind: str = "classifier"):
    return ModelVersion.query.filter_by(owner_id=owner_id, kind=kind, status="production").first()


def get_predictor(owner_id: int) -> Predictor | None:
    mv = production_model(owner_id)
    if mv is None:
        _CACHE.pop(owner_id, None)
        return None
    cached = _CACHE.get(owner_id)
    if cached and cached[0] == mv.id:
        return cached[1]
    if not mv.artifact_path or not Path(mv.artifact_path).exists():
        return None
    try:
        pred = Predictor(load_bundle(mv.artifact_path), version_id=mv.id)
    except Exception:
        from flask import current_app
        current_app.logger.exception("Could not load production model id=%s for owner id=%s",
                                     mv.id, owner_id)
        return None
    _CACHE[owner_id] = (mv.id, pred)
    return pred


def shelf_life_status(owner_id: int) -> dict:
    mv = production_model(owner_id, "shelf_life")
    if mv:
        return {"enabled": True, "model": mv}
    ds = Dataset.query.filter_by(owner_id=owner_id).order_by(Dataset.id.desc()).first()
    if ds is None:
        return {"enabled": False, "reason": "Not enough validated data to estimate: no dataset has been imported."}
    try:
        df = read_processed(ds)
    except InsufficientData as e:
        return {"enabled": False, "reason": f"Not enough validated data to estimate: {e}"}
    ok, reason = shelf_life_gate(df, ds.is_synthetic, current_app.config["MIN_SHELF_LIFE_ROWS"])
    if ok:
        return {"enabled": False, "reason": "Suitable labelled data exists in the latest dataset: train a candidate, "
                                            "then promote the shelf-life model in Model Management."}
    return {"enabled": False, "reason": reason}


def outcome_evaluation(owner_id: int) -> dict:
    """Compare verified inspection outcomes with the latest prediction made BEFORE each inspection.
    Reports only what the data supports; flags possible deterioration for human review."""
    from database.models import SpoilagePrediction, VerifiedOutcome
    from modules.reference_data import CLASSES
    pairs = []
    for o in VerifiedOutcome.query.filter_by(owner_id=owner_id).order_by(VerifiedOutcome.inspected_at):
        p = (SpoilagePrediction.query.filter(SpoilagePrediction.batch_id == o.batch_id,
                                             SpoilagePrediction.status == "ok",
                                             SpoilagePrediction.predicted_at <= o.inspected_at)
             .order_by(SpoilagePrediction.predicted_at.desc()).first())
        if p:
            pairs.append((o, p))
    n = len(pairs)
    res = {"n_verified": VerifiedOutcome.query.filter_by(owner_id=owner_id).count(), "n_matched": n,
           "accuracy": None, "confusion": None, "flags": [], "labels": CLASSES}
    if n:
        correct = sum(1 for o, p in pairs if o.outcome_class == p.predicted_class)
        res["accuracy"] = correct / n
        idx = {c: i for i, c in enumerate(CLASSES)}
        cm = [[0] * 3 for _ in range(3)]
        for o, p in pairs:
            cm[idx[o.outcome_class]][idx[p.predicted_class]] += 1
        res["confusion"] = cm                      # rows = verified outcome, cols = predicted
    mv = production_model(owner_id)
    if mv and n >= 10:
        test_acc = mv.loads(mv.metrics_json).get("metrics", {}).get("accuracy")
        if test_acc is not None and res["accuracy"] < test_acc - 0.15:
            res["flags"].append(f"Accuracy on verified outcomes ({res['accuracy']:.0%}) is more than 15 points below "
                                f"the held-out test accuracy ({test_acc:.0%}). Possible drift - review the model.")
    if n < 10:
        res["flags"].append(f"Only {n} matched verified outcome(s): too few for a reliable performance estimate "
                            "(need at least 10).")
    # prediction distribution vs training distribution
    if mv:
        train_dist = mv.loads(mv.metrics_json).get("class_distribution", {})
        total_t = sum(train_dist.values()) or 0
        preds = (SpoilagePrediction.query.filter_by(owner_id=owner_id, status="ok", model_version_id=mv.id).all())
        if total_t and len(preds) >= 30:
            for c in CLASSES:
                share_p = sum(1 for p in preds if p.predicted_class == c) / len(preds)
                share_t = train_dist.get(c, 0) / total_t
                if abs(share_p - share_t) > 0.30:
                    res["flags"].append(f"Predicted share of '{c}' ({share_p:.0%}) differs from its training share "
                                        f"({share_t:.0%}) by more than 30 points - possible input drift.")
    return res

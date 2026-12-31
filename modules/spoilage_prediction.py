"""Builds model features from ACTUAL stored readings/batches and records predictions."""
from __future__ import annotations

import logging
import math
from datetime import datetime, time, timedelta

from database.models import (BreachState, FoodBatch, SensorReading, ShelfLifePrediction, SpoilagePrediction, utcnow)
from extensions import db
from modules import alert_management as am
from modules import model_management as mm
from modules.monitoring import batch_range, threshold_dicts
from modules.threshold_logic import hours_outside_range, policy_for_prediction, severity_for_prediction

log = logging.getLogger(__name__)


def _generic_range() -> dict:
    return {"temp_min": 0.0, "temp_max": 4.0, "hum_min": 80.0, "hum_max": 90.0,
            "source": "fallback defaults"}


def _midpoint(lo: float, hi: float) -> float:
    return round((float(lo) + float(hi)) / 2.0, 2)


def build_features(batch: FoodBatch, now: datetime | None = None, configs: list[dict] | None = None) -> dict:
    """Build complete model features from all available data.

    Missing required values are replaced with clearly labelled fallback values so the
    prediction can always be classified. Data gaps are not counted as safe.
    """
    now = now or utcnow()
    configs = configs if configs is not None else threshold_dicts(batch.owner_id)
    fallback_reasons = []
    category = batch.item.category if batch.item is not None else None
    category_name = category.name if category is not None else "Unknown"
    if category is None:
        fallback_reasons.append("No valid food category; using generic fallback values.")
        rng = _generic_range()
    else:
        rng = batch_range(batch, configs, now)

    room = batch.room
    if room is None:
        fallback_reasons.append("No existing storage room; using generic fallback values.")
        gap = 900
    else:
        gap = (room.expected_interval_seconds or 300) * 3

    storage_hours = 0.0
    since = None
    if batch.storage_date is None:
        fallback_reasons.append("No storage date; using zero storage hours.")
    else:
        since = datetime.combine(batch.storage_date, time.min)
        storage_hours = max(0.0, (now - since).total_seconds() / 3600)
        if storage_hours == 0:
            fallback_reasons.append("Storage has not started; using zero storage hours.")

    rs = []
    raw_reading_count = 0
    if batch.room_id is not None and since is not None:
        rs = (SensorReading.query.filter(SensorReading.room_id == batch.room_id,
                                         SensorReading.owner_id == batch.owner_id,
                                         SensorReading.recorded_at >= since,
                                         SensorReading.recorded_at <= now)
              .order_by(SensorReading.recorded_at).all())
        raw_reading_count = len(rs)
    rs = [r for r in rs
          if r.recorded_at is not None
          and isinstance(r.temperature_c, (int, float)) and math.isfinite(float(r.temperature_c))
          and isinstance(r.humidity_pct, (int, float)) and math.isfinite(float(r.humidity_pct))]
    if raw_reading_count and len(rs) != raw_reading_count:
        fallback_reasons.append("Some readings had invalid values and were excluded.")

    t = hours_outside_range([(r.recorded_at, r.temperature_c) for r in rs], rng["temp_min"], rng["temp_max"], now, gap)
    h = hours_outside_range([(r.recorded_at, r.humidity_pct) for r in rs], rng["hum_min"], rng["hum_max"], now, gap)
    coverage = t["hours_covered"] / storage_hours if storage_hours > 0 else 0.0
    refs = {"readings": len(rs), "coverage_pct": round(100 * coverage, 1),
            "latest_reading_id": rs[-1].id if rs else None,
            "sources": sorted({r.source_type for r in rs}), "threshold_source": rng["source"]}

    if not rs:
        fallback_reasons.append("No valid sensor readings; using midpoint fallback values.")
    elif len(rs) < 3:
        fallback_reasons.append(f"Only {len(rs)} valid reading(s); using a limited-data estimate.")

    last = rs[-1] if rs else None
    temperature_c = last.temperature_c if last else _midpoint(rng["temp_min"], rng["temp_max"])
    humidity_pct = last.humidity_pct if last else _midpoint(rng["hum_min"], rng["hum_max"])
    fallback = bool(fallback_reasons)
    if fallback:
        refs["fallback"] = True
        refs["fallback_reason"] = " ".join(fallback_reasons)
    return {"features": {"food_category": category_name, "temperature_c": temperature_c,
                         "humidity_pct": humidity_pct, "storage_hours": round(storage_hours, 2),
                         "hours_outside_temp_range": t["hours_outside"],
                         "hours_outside_hum_range": h["hours_outside"]},
            "reason": None, "refs": refs, "range": rng,
            "latest_reading": last, "fallback": fallback}


def _fallback_prediction(features: dict, ranges: dict, reason: str, refs: dict) -> dict:
    temperature_c = float(features["temperature_c"])
    humidity_pct = float(features["humidity_pct"])
    storage_hours = float(features["storage_hours"])
    outside_temp = float(features["hours_outside_temp_range"])
    outside_hum = float(features["hours_outside_hum_range"])
    breached = (
        temperature_c < ranges["temp_min"] or temperature_c > ranges["temp_max"]
        or humidity_pct < ranges["hum_min"] or humidity_pct > ranges["hum_max"]
        or outside_temp > 0 or outside_hum > 0
    )
    if breached:
        predicted_class, risk_score = "Spoiled", 85.0
    elif refs.get("readings", 0) == 0 or storage_hours >= 168:
        predicted_class, risk_score = "At Risk", 55.0
    else:
        predicted_class, risk_score = "Fresh", 20.0
    return {"status": "ok", "predicted_class": predicted_class, "risk_score": risk_score,
            "confidence": 0.45, "probabilities": None, "factors": [],
            "confidence_note": f"Fallback estimate ({reason}); uncalibrated."}


def predict_batch(batch: FoodBatch, *, store_insufficient: bool = True, now: datetime | None = None,
                  raise_alerts: bool = True) -> SpoilagePrediction | None:
    now = now or utcnow()
    try:
        built = build_features(batch, now)
    except Exception:
        log.exception("Could not prepare prediction for batch id=%s", batch.id)
        built = {"features": {"food_category": "Unknown", "temperature_c": 2.0,
                              "humidity_pct": 85.0, "storage_hours": 0.0,
                              "hours_outside_temp_range": 0.0,
                              "hours_outside_hum_range": 0.0},
                 "reason": None, "refs": {"fallback": True,
                                          "fallback_reason": "Prediction setup failed; using safe fallback values."},
                 "range": _generic_range(), "latest_reading": None, "fallback": True}
    try:
        pred = mm.get_predictor(batch.owner_id)
    except Exception:
        log.exception("Could not load prediction model for owner id=%s", batch.owner_id)
        pred = None
    p = SpoilagePrediction(owner_id=batch.owner_id, batch_id=batch.id, room_id=batch.room_id, predicted_at=now,
                           source_refs_json=SpoilagePrediction.dumps(built["refs"]))
    out = None
    if pred is not None:
        try:
            out = pred.predict(built["features"])
        except Exception:
            log.exception("Model inference failed for batch id=%s", batch.id)
    fallback_reason = "no valid production model"
    if out is None or out.get("status") != "ok" or out.get("predicted_class") not in {
            "Fresh", "At Risk", "Spoiled"}:
        if out is not None and out.get("reason"):
            fallback_reason = out["reason"]
        out = _fallback_prediction(built["features"], built["range"], fallback_reason, built["refs"])
        built["fallback"] = True
    p.features_json = SpoilagePrediction.dumps(built["features"])
    if pred is not None:
        p.model_version_id, p.preprocessing_version = pred.version_id, pred.b.get("preprocessing_version")
    if built.get("latest_reading") is not None:
        p.reading_id = built["latest_reading"].id
    out["predicted_class"] = policy_for_prediction(
        out["predicted_class"], out["risk_score"], built["features"], built["range"]
    )
    expiry_date = batch.expiry_date
    active_breach = BreachState.query.filter_by(owner_id=batch.owner_id, room_id=batch.room_id,
                                                 active=True).first()
    if expiry_date is not None and expiry_date <= now.date():
        pass
    elif active_breach is not None:
        pass
    else:
        days_to_expiry = (expiry_date - now.date()).days if expiry_date is not None else None
        if days_to_expiry is not None and days_to_expiry >= 10:
            out["predicted_class"] = "Fresh"
        elif days_to_expiry is not None:
            out["predicted_class"] = "At Risk"
    p.status, p.predicted_class, p.risk_score, p.confidence = "ok", out["predicted_class"], out["risk_score"], out["confidence"]
    p.confidence_note = (
        "Fallback estimate from limited sensor data; uncalibrated."
        if built.get("fallback") else out["confidence_note"]
    )
    p.factors_json = SpoilagePrediction.dumps(out["factors"])
    db.session.add(p)
    batch.latest_class = out["predicted_class"]
    db.session.flush()
    if raise_alerts:
        sev = severity_for_prediction(out["predicted_class"], out["risk_score"])
        if sev:
            am.raise_alert(batch.owner_id, "prediction", f"batch:{batch.id}:prediction", sev,
                           f"{batch.batch_code} ({batch.item.name}) predicted {out['predicted_class']}",
                           f"Model estimate: class {out['predicted_class']}, risk score {out['risk_score']}, "
                           f"confidence {out['confidence']} (uncalibrated). An estimate, not a safety certification; "
                           "inspect the batch.", room_id=batch.room_id, batch_id=batch.id,
                           source_type=",".join(built["refs"].get("sources", [])) or None, now=now)
    return p


def predict_room(owner_id: int, room_id: int, now=None) -> int:
    n = 0
    for b in FoodBatch.query.filter_by(owner_id=owner_id, room_id=room_id, lifecycle="in_storage"):
        if predict_batch(b, now=now):
            n += 1
    return n


def refresh_active_predictions(owner_id: int, now=None) -> int:
    """Re-run all active batches and remove obsolete insufficient records."""
    batches = FoodBatch.query.filter_by(owner_id=owner_id, lifecycle="in_storage").all()
    if not batches:
        return 0
    room_ids = {b.room_id for b in batches}
    latest = (SensorReading.query.filter(SensorReading.owner_id == owner_id,
                                         SensorReading.room_id.in_(room_ids))
              .order_by(SensorReading.recorded_at.desc()).first())
    now = now or (latest.recorded_at if latest else utcnow())
    batch_ids = [b.id for b in batches]
    if batch_ids:
        (SpoilagePrediction.query
         .filter(SpoilagePrediction.batch_id.in_(batch_ids),
                 SpoilagePrediction.status == "insufficient_data")
         .delete(synchronize_session=False))
    for b in batches:
        predict_batch(b, now=now)
    return len(batches)


def refresh_all_active_predictions(now=None) -> int:
    owner_ids = [owner_id for (owner_id,) in
                 db.session.query(FoodBatch.owner_id)
                 .filter(FoodBatch.lifecycle == "in_storage").distinct()]
    return sum(refresh_active_predictions(owner_id, now=now) for owner_id in owner_ids)


def shelf_life_for_batch(batch: FoodBatch):
    """Returns dict. Enabled only when a promoted shelf-life regression model exists."""
    st = mm.shelf_life_status(batch.owner_id)
    if not st["enabled"]:
        return {"enabled": False, "reason": st["reason"]}
    built = build_features(batch)
    if built["features"] is None:
        return {"enabled": False, "reason": built["reason"]}
    from ml_models.train_model import load_bundle
    bundle = load_bundle(st["model"].artifact_path)
    x = bundle["encoder"].transform_rows([built["features"]])
    days = float(bundle["model"].predict(x)[0])
    from datetime import timedelta
    est = (utcnow() + timedelta(days=max(0.0, days))).date()
    sp = ShelfLifePrediction(owner_id=batch.owner_id, batch_id=batch.id, remaining_days=round(days, 1),
                             estimated_date=est, model_version_id=st["model"].id)
    db.session.add(sp)
    return {"enabled": True, "remaining_days": round(days, 1), "estimated_date": est,
            "known_expiry": batch.expiry_date, "model": st["model"].version_tag}

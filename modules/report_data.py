"""Assemble report rows from ACTUAL database records for one user, honouring filters."""
from __future__ import annotations

from datetime import date, datetime, timedelta

from database.models import (Alert, FoodBatch, FoodCategory, FoodItem, SensorReading, SpoilagePrediction,
                             StorageRoom, utcnow)
from modules.analytics import category_comparison, room_comparison
from modules.waste_logic import recommendations

REPORTS = {
    "inventory": "Inventory report",
    "rooms": "Room-wise storage report",
    "readings": "Temperature / humidity history",
    "predictions": "Spoilage prediction report",
    "expiry": "Expiry tracking report",
    "alerts": "Alert history",
    "waste": "Food-waste analysis",
}
LIMIT = 20000


def _d(s, end=False):
    try:
        d = datetime.strptime(s, "%Y-%m-%d")
        return d + timedelta(days=1) if end else d
    except (TypeError, ValueError):
        return None


def build(owner_id: int, kind: str, f: dict):
    """Returns (title, columns, rows, summary). f keys: date_from, date_to, room_id, category_id, batch, source."""
    if kind not in REPORTS:
        raise ValueError("Unknown report type")
    start, end = _d(f.get("date_from")), _d(f.get("date_to"), True)
    room_id = int(f["room_id"]) if str(f.get("room_id") or "").isdigit() else None
    cat_id = int(f["category_id"]) if str(f.get("category_id") or "").isdigit() else None
    code = (f.get("batch") or "").strip()
    source = f.get("source") if f.get("source") in ("manual", "simulated", "imported") else None
    title = REPORTS[kind]
    rows, summary = [], {}

    def batch_q():
        q = FoodBatch.query.join(FoodItem).filter(FoodBatch.owner_id == owner_id)
        if room_id:
            q = q.filter(FoodBatch.room_id == room_id)
        if cat_id:
            q = q.filter(FoodItem.category_id == cat_id)
        if code:
            q = q.filter(FoodBatch.batch_code.contains(code))
        return q

    if kind in ("inventory", "expiry"):
        today = utcnow().date()
        q = batch_q()
        if start:
            q = q.filter(FoodBatch.storage_date >= start.date())
        if end:
            q = q.filter(FoodBatch.storage_date < end.date())
        for b in q.order_by(FoodBatch.expiry_date.is_(None), FoodBatch.expiry_date).limit(LIMIT):
            dl = (b.expiry_date - today).days if b.expiry_date else None
            if kind == "inventory":
                rows.append({"batch_code": b.batch_code, "food": b.item.name, "category": b.item.category.name,
                             "room": b.room.name, "quantity": b.quantity, "unit": b.unit,
                             "storage_date": b.storage_date, "known_expiry_date": b.expiry_date,
                             "lifecycle": b.lifecycle, "latest_predicted_class": b.latest_class or "No prediction"})
            else:
                if b.lifecycle != "in_storage":
                    continue
                rows.append({"batch_code": b.batch_code, "food": b.item.name, "category": b.item.category.name,
                             "room": b.room.name, "known_expiry_date": b.expiry_date,
                             "days_to_expiry": dl if dl is not None else "no expiry date",
                             "expiry_status": "Expired" if dl is not None and dl < 0 else
                             "Expires within 3 days" if dl is not None and dl <= 3 else
                             "OK" if dl is not None else "Unknown",
                             "latest_predicted_class": b.latest_class or "No prediction"})
        key = "lifecycle" if kind == "inventory" else "expiry_status"
        for r in rows:
            summary[r[key]] = summary.get(r[key], 0) + 1
        cols = list(rows[0]) if rows else (["batch_code", "food", "category", "room", "quantity", "unit",
                                            "storage_date", "known_expiry_date", "lifecycle", "latest_predicted_class"]
                                           if kind == "inventory" else
                                           ["batch_code", "food", "category", "room", "known_expiry_date",
                                            "days_to_expiry", "expiry_status", "latest_predicted_class"])
        return title, cols, rows, summary

    if kind == "readings":
        q = SensorReading.query.filter_by(owner_id=owner_id)
        if room_id:
            q = q.filter_by(room_id=room_id)
        if source:
            q = q.filter_by(source_type=source)
        if start:
            q = q.filter(SensorReading.recorded_at >= start)
        if end:
            q = q.filter(SensorReading.recorded_at < end)
        for r in q.order_by(SensorReading.recorded_at.desc()).limit(LIMIT):
            rows.append({"recorded_at": r.recorded_at, "room": r.room.name, "temperature_c": r.temperature_c,
                         "humidity_pct": r.humidity_pct, "source_type": r.source_type,
                         "scenario": r.scenario or "", "quality_flag": r.quality_flag or "", "notes": r.notes or ""})
        for r in rows:
            summary[r["source_type"]] = summary.get(r["source_type"], 0) + 1
        return title, ["recorded_at", "room", "temperature_c", "humidity_pct", "source_type", "scenario",
                       "quality_flag", "notes"], rows, summary

    if kind == "predictions":
        q = (SpoilagePrediction.query.filter_by(owner_id=owner_id)
             .join(FoodBatch, SpoilagePrediction.batch_id == FoodBatch.id).join(FoodItem))
        if room_id:
            q = q.filter(SpoilagePrediction.room_id == room_id)
        if cat_id:
            q = q.filter(FoodItem.category_id == cat_id)
        if code:
            q = q.filter(FoodBatch.batch_code.contains(code))
        if start:
            q = q.filter(SpoilagePrediction.predicted_at >= start)
        if end:
            q = q.filter(SpoilagePrediction.predicted_at < end)
        for p in q.order_by(SpoilagePrediction.predicted_at.desc()).limit(LIMIT):
            rows.append({"predicted_at": p.predicted_at, "batch_code": p.batch.batch_code, "food": p.batch.item.name,
                         "room": p.room.name if p.room else "", "status": p.status,
                         "predicted_class": p.predicted_class or "Insufficient data",
                         "risk_score": p.risk_score, "confidence_uncalibrated": p.confidence,
                         "model": p.model_version.version_tag if p.model_version else "",
                         "note": p.insufficient_reason or ""})
        for r in rows:
            summary[r["predicted_class"]] = summary.get(r["predicted_class"], 0) + 1
        return title, ["predicted_at", "batch_code", "food", "room", "status", "predicted_class", "risk_score",
                       "confidence_uncalibrated", "model", "note"], rows, summary

    if kind == "alerts":
        q = Alert.query.filter_by(owner_id=owner_id)
        if room_id:
            q = q.filter_by(room_id=room_id)
        if source:
            q = q.filter_by(source_type=source)
        if start:
            q = q.filter(Alert.first_seen >= start)
        if end:
            q = q.filter(Alert.first_seen < end)
        for a in q.order_by(Alert.first_seen.desc()).limit(LIMIT):
            rows.append({"first_seen": a.first_seen, "last_seen": a.last_seen, "severity": a.severity,
                         "type": a.alert_type, "state": a.state, "title": a.title,
                         "room": a.room.name if a.room else "", "batch": a.batch.batch_code if a.batch else "",
                         "deviation": a.deviation, "duration_min": a.duration_minutes,
                         "occurrences": a.occurrence_count, "acknowledged_at": a.acknowledged_at,
                         "resolved_at": a.resolved_at})
        for r in rows:
            summary[r["severity"]] = summary.get(r["severity"], 0) + 1
        return title, ["first_seen", "last_seen", "severity", "type", "state", "title", "room", "batch", "deviation",
                       "duration_min", "occurrences", "acknowledged_at", "resolved_at"], rows, summary

    if kind == "rooms":
        s = start or (utcnow() - timedelta(days=30))
        for r in room_comparison(owner_id, s, end or utcnow() + timedelta(minutes=1), source):
            if room_id and r["code"] != db_code(room_id):
                continue
            rows.append({"room_code": r["code"], "room": r["room"], "readings": r["n"], "avg_temp_c": r["avg_temp"],
                         "min_temp_c": r["min_temp"], "max_temp_c": r["max_temp"], "avg_humidity_pct": r["avg_hum"],
                         "pct_readings_outside_room_range": r["pct_outside_room_range"], "alerts": r["alerts"],
                         "batches_in_storage": r["batches_in_storage"]})
            summary[r["room"]] = r["alerts"]
        return title, ["room_code", "room", "readings", "avg_temp_c", "min_temp_c", "max_temp_c",
                       "avg_humidity_pct", "pct_readings_outside_room_range", "alerts", "batches_in_storage"], rows, summary

    # waste
    for c in category_comparison(owner_id):
        rows.append({"category": c["category"], "total_batches": c["total_batches"], "in_storage": c["in_storage"],
                     "discarded": c["discarded"], "waste_rate_pct": c["waste_rate_pct"], "fresh": c["Fresh"],
                     "at_risk": c["At Risk"], "spoiled": c["Spoiled"], "unknown": c["Unknown"]})
        summary[c["category"]] = c["discarded"]
    return title, ["category", "total_batches", "in_storage", "discarded", "waste_rate_pct", "fresh", "at_risk",
                   "spoiled", "unknown"], rows, summary


def db_code(room_id):
    r = StorageRoom.query.get(room_id)
    return r.code if r else None

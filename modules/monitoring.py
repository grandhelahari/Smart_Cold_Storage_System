"""Reading ingestion, threshold evaluation, monitoring health and the event timeline."""
from __future__ import annotations

from datetime import datetime, timedelta

from flask import current_app

from database.models import (BreachState, FoodBatch, MonitoringEvent, MonitoringHeartbeat, SensorReading,
                             StorageRoom, ThresholdConfig, utcnow)
from extensions import db
from modules import alert_management as am
from modules.threshold_logic import (breach_duration_minutes, check_range, reading_health, resolve_range,
                                     severity_for_breach, severity_for_expiry, update_breach)

METRICS = (("temperature", "temp_min", "temp_max", "temperature_c", "°C"),
           ("humidity", "hum_min", "hum_max", "humidity_pct", "%"))


def threshold_dicts(owner_id: int) -> list[dict]:
    configs = []
    for t in ThresholdConfig.query.filter_by(owner_id=owner_id, is_active=True):
        values = (t.temp_min, t.temp_max, t.hum_min, t.hum_max)
        if any(v is None or not isinstance(v, (int, float)) for v in values):
            continue
        configs.append({"category_id": t.category_id, "room_id": t.room_id, "is_active": t.is_active,
                        "effective_from": t.effective_from, "temp_min": t.temp_min, "temp_max": t.temp_max,
                        "hum_min": t.hum_min, "hum_max": t.hum_max})
    return configs


def batch_range(batch: FoodBatch, configs: list[dict], now: datetime) -> dict:
    cat = batch.item.category
    return resolve_range({"id": cat.id,
                          "temp_min": cat.temp_min if cat.temp_min is not None else -40.0,
                          "temp_max": cat.temp_max if cat.temp_max is not None else 60.0,
                          "hum_min": cat.hum_min if cat.hum_min is not None else 0.0,
                          "hum_max": cat.hum_max if cat.hum_max is not None else 100.0},
                         configs, batch.room_id, now)


def ingest_reading(owner_id: int, room: StorageRoom, temperature_c: float, humidity_pct: float,
                   recorded_at: datetime, source_type: str, *, simulator_run_id=None, scenario=None,
                   quality_flag=None, original_value=None, original_unit=None, entered_by=None,
                   notes="", evaluate=True) -> SensorReading:
    if source_type not in ("manual", "simulated", "imported"):
        raise ValueError("Invalid source_type")
    if room.owner_id != owner_id:
        raise PermissionError("Room does not belong to this user")
    if not (-40 <= temperature_c <= 60):
        raise ValueError("Temperature must be between -40 and 60 °C.")
    if not (0 <= humidity_pct <= 100):
        raise ValueError("Humidity must be between 0 and 100 %.")
    r = SensorReading(owner_id=owner_id, room_id=room.id, recorded_at=recorded_at, temperature_c=temperature_c,
                      humidity_pct=humidity_pct, source_type=source_type, simulator_run_id=simulator_run_id,
                      scenario=scenario, quality_flag=quality_flag, original_value=original_value,
                      original_unit=original_unit, entered_by=entered_by, notes=notes[:240])
    db.session.add(r)
    db.session.flush()
    hb = MonitoringHeartbeat.query.filter_by(room_id=room.id).first()
    if hb is None:
        hb = MonitoringHeartbeat(owner_id=owner_id, room_id=room.id)
        db.session.add(hb)
    if hb.last_reading_at is None or recorded_at >= hb.last_reading_at:
        hb.last_reading_at, hb.last_source = recorded_at, source_type
    hb.missing_count = 0
    hb.updated_at = utcnow()
    if evaluate:
        evaluate_reading(owner_id, room, r)
    return r


def _breach_row(owner_id, room_id, metric, scope):
    return (BreachState.query.filter_by(owner_id=owner_id, room_id=room_id, metric=metric, scope=scope,
                                        active=True).first())


def _apply(owner_id, room, reading, metric, scope, lo, hi, value, unit, label, batches):
    now = reading.recorded_at
    chk = check_range(value, lo, hi)
    in_range = chk["state"] == "in_range"
    row = _breach_row(owner_id, room.id, metric, scope)
    state = None if row is None else {"active": True, "started_at": row.started_at,
                                      "last_breach_at": row.last_breach_at, "peak_deviation": row.peak_deviation,
                                      "direction": row.direction, "in_range_streak": row.in_range_streak}
    new, event = update_breach(state, in_range, chk["deviation"], chk["state"] if not in_range else None, now,
                               current_app.config["RECOVERY_CONFIRM_READINGS"])
    if event == "started":
        row = BreachState(owner_id=owner_id, room_id=room.id, metric=metric, scope=scope,
                          direction=new["direction"], started_at=now, last_breach_at=now,
                          peak_deviation=new["peak_deviation"], in_range_streak=0)
        db.session.add(row)
        db.session.add(MonitoringEvent(owner_id=owner_id, room_id=room.id, event_type="threshold_breach",
                                       severity="warning", source_type=reading.source_type, at=now,
                                       message=f"{room.name} {metric} {value}{unit} is {chk['state']} range "
                                               f"{lo}–{hi}{unit} by {chk['deviation']}{unit} ({label})"))
    elif row is not None and new is not None:
        row.last_breach_at, row.in_range_streak = new["last_breach_at"], new["in_range_streak"]
        row.peak_deviation, row.direction = new["peak_deviation"], new["direction"]
        if event == "ended":
            row.active, row.ended_at = False, now
            db.session.add(MonitoringEvent(owner_id=owner_id, room_id=room.id, event_type="breach_recovered",
                                           severity="info", source_type=reading.source_type, at=now,
                                           message=f"{room.name} {metric} back in range after "
                                                   f"{breach_duration_minutes({'started_at': row.started_at}, now)} min "
                                                   f"(confirmed by {current_app.config['RECOVERY_CONFIRM_READINGS']} readings)"))
            prefix = f"room:{room.id}:{metric}" if scope == "room" else None
            if prefix:
                am.note_recovery(owner_id, prefix, now, "Condition recovered (hysteresis-confirmed).")
            for b in batches:
                am.note_recovery(owner_id, f"batch:{b.id}:{metric}", now, "Condition recovered (hysteresis-confirmed).")
    if event in ("started", "continuing") and row is not None:
        dur = breach_duration_minutes({"started_at": row.started_at}, now)
        if dur < current_app.config["BREACH_MIN_DURATION_MINUTES"]:
            return
        sev = severity_for_breach(row.peak_deviation or chk["deviation"], hi - lo, dur)
        msg = (f"{metric.capitalize()} {value}{unit} is {chk['state']} the safe range {lo}–{hi}{unit} by "
               f"{chk['deviation']}{unit} (peak {row.peak_deviation}{unit}) for {dur} min. Data source: "
               f"{reading.source_type}. Scope: {label}.")
        if scope == "room":
            am.raise_alert(owner_id, metric, f"room:{room.id}:{metric}", sev,
                           f"{room.name}: {metric} out of range", msg, room_id=room.id, deviation=row.peak_deviation,
                           duration_minutes=dur, source_type=reading.source_type, now=now)
            if dur >= 120:
                am.raise_alert(owner_id, "prolonged", f"room:{room.id}:{metric}:prolonged",
                               "Critical" if dur >= 360 else "High", f"{room.name}: prolonged {metric} breach",
                               msg, room_id=room.id, deviation=row.peak_deviation, duration_minutes=dur,
                               source_type=reading.source_type, now=now)
        else:
            for b in batches:
                am.raise_alert(owner_id, metric, f"batch:{b.id}:{metric}", sev,
                               f"{b.batch_code} ({b.item.name}): {metric} out of range", msg, room_id=room.id,
                               batch_id=b.id, deviation=row.peak_deviation, duration_minutes=dur,
                               source_type=reading.source_type, now=now)
                if dur >= 120:
                    am.raise_alert(owner_id, "prolonged", f"batch:{b.id}:{metric}:prolonged",
                                   "Critical" if dur >= 360 else "High",
                                   f"{b.batch_code}: prolonged {metric} breach", msg, room_id=room.id,
                                   batch_id=b.id, deviation=row.peak_deviation, duration_minutes=dur,
                                   source_type=reading.source_type, now=now)


def evaluate_reading(owner_id: int, room: StorageRoom, reading: SensorReading) -> None:
    """Room-level range (if configured) + one food-wise range per category stored in the room."""
    configs = threshold_dicts(owner_id)
    now = reading.recorded_at
    for metric, kmin, kmax, col, unit in METRICS:
        value = getattr(reading, col)
        lo, hi = getattr(room, kmin), getattr(room, kmax)
        if lo is not None and hi is not None:
            _apply(owner_id, room, reading, metric, "room", lo, hi, value, unit, "room safe range", [])
    batches = FoodBatch.query.filter_by(owner_id=owner_id, room_id=room.id, lifecycle="in_storage").all()
    by_cat: dict[int, list[FoodBatch]] = {}
    for b in batches:
        by_cat.setdefault(b.item.category_id, []).append(b)
    for cat_id, bs in by_cat.items():
        rng = batch_range(bs[0], configs, now)
        for metric, kmin, kmax, col, unit in METRICS:
            _apply(owner_id, room, reading, metric, f"cat:{cat_id}", rng[kmin], rng[kmax], getattr(reading, col),
                   unit, f"{bs[0].item.category.name} ({rng['source']})", bs)


def check_expiry_alerts(owner_id: int, today=None) -> int:
    today = today or utcnow().date()
    n = 0
    for b in FoodBatch.query.filter_by(owner_id=owner_id, lifecycle="in_storage").filter(
            FoodBatch.expiry_date.isnot(None)):
        days = (b.expiry_date - today).days
        sev = severity_for_expiry(days)
        if sev:
            txt = f"expired {-days} day(s) ago" if days < 0 else f"expires in {days} day(s)"
            a = am.raise_alert(owner_id, "expiry", f"batch:{b.id}:expiry", sev,
                               f"{b.batch_code} ({b.item.name}) {txt}",
                               f"Labelled expiry date {b.expiry_date}. This is the known date, not a model estimate.",
                               room_id=b.room_id, batch_id=b.id, source_type="manual")
            n += 1 if a else 0
    return n


def room_health(owner_id: int, now: datetime | None = None) -> list[dict]:
    """Per-room health. Missing/stale data is its own state and is never presented as 'safe'."""
    from database.models import SimulatorRun
    now = now or utcnow()
    running = {r.id: r for r in SimulatorRun.query.filter_by(owner_id=owner_id).filter(
        SimulatorRun.status.in_(("running", "paused")))}
    sim_rooms = {}
    for run in running.values():
        for rid in run.loads(run.room_ids_json, []):
            sim_rooms[rid] = run.status
    out = []
    for room in StorageRoom.query.filter_by(owner_id=owner_id, is_active=True).order_by(StorageRoom.code):
        hb = MonitoringHeartbeat.query.filter_by(room_id=room.id).first()
        h = reading_health(hb.last_reading_at if hb else None, now, room.expected_interval_seconds or 300,
                           current_app.config["STALE_FACTOR"], sim_rooms.get(room.id), room.is_active)
        active_breach = BreachState.query.filter_by(room_id=room.id, active=True).count()
        out.append({"room": room, "health": h, "last_reading_at": hb.last_reading_at if hb else None,
                    "last_source": hb.last_source if hb else None, "sim_state": sim_rooms.get(room.id),
                    "active_breaches": active_breach})
    return out


def check_stale_alerts(owner_id: int, now: datetime | None = None) -> int:
    now = now or utcnow()
    n = 0
    for item in room_health(owner_id, now):
        room, h = item["room"], item["health"]
        has_stock = FoodBatch.query.filter_by(room_id=room.id, lifecycle="in_storage").count() > 0
        if h["state"] in ("stale", "no_data") and room.is_active and has_stock:
            a = am.raise_alert(owner_id, "stale_data", f"room:{room.id}:stale", "Medium",
                               f"{room.name}: {h['label'].lower()}",
                               "No fresh readings while stock is stored here. Missing data is NOT a safe condition.",
                               room_id=room.id, now=now)
            n += 1 if a else 0
    return n


def timeline(owner_id: int, room_id=None, batch_id=None, since: datetime | None = None, limit=300) -> list[dict]:
    """Combined timeline: readings, breaches/recoveries, alerts + their events, transfers, predictions."""
    from database.models import Alert, AlertEvent, BatchTransfer, SpoilagePrediction
    ev = []
    since = since or (utcnow() - timedelta(days=7))
    q = MonitoringEvent.query.filter(MonitoringEvent.owner_id == owner_id, MonitoringEvent.at >= since)
    if room_id:
        q = q.filter_by(room_id=room_id)
    if batch_id:
        q = q.filter_by(batch_id=batch_id)
    for e in q.order_by(MonitoringEvent.at.desc()).limit(limit):
        ev.append({"at": e.at, "kind": e.event_type, "severity": e.severity, "text": e.message,
                   "source": e.source_type})
    aq = Alert.query.filter(Alert.owner_id == owner_id, Alert.first_seen >= since)
    if room_id:
        aq = aq.filter_by(room_id=room_id)
    if batch_id:
        aq = aq.filter_by(batch_id=batch_id)
    for a in aq.order_by(Alert.first_seen.desc()).limit(limit):
        ev.append({"at": a.first_seen, "kind": "alert", "severity": a.severity.lower(),
                   "text": f"Alert [{a.severity}] {a.title}", "source": a.source_type})
        for x in a.events:
            if x.event_type in ("state_change", "assigned", "escalated", "note", "action", "recovered"):
                ev.append({"at": x.at, "kind": "alert_" + x.event_type, "severity": "info",
                           "text": f"{a.title}: {x.event_type.replace('_', ' ')} "
                                   f"{(x.old_state + ' → ' + x.new_state) if x.old_state else ''} {x.note or ''}".strip(),
                           "source": None})
    pq = SpoilagePrediction.query.filter(SpoilagePrediction.owner_id == owner_id,
                                         SpoilagePrediction.batch_id.isnot(None),
                                         SpoilagePrediction.predicted_at >= since)
    if room_id:
        pq = pq.filter_by(room_id=room_id)
    if batch_id:
        pq = pq.filter_by(batch_id=batch_id)
    for p in pq.order_by(SpoilagePrediction.predicted_at.desc()).limit(limit):
        txt = (f"Prediction: {p.predicted_class} (risk {p.risk_score}, confidence {p.confidence})"
               if p.status == "ok" else f"Prediction not possible: {p.insufficient_reason}")
        ev.append({"at": p.predicted_at, "kind": "prediction", "severity": "info", "text": txt, "source": None})
    tq = BatchTransfer.query.join(FoodBatch).filter(FoodBatch.owner_id == owner_id, BatchTransfer.at >= since)
    if batch_id:
        tq = tq.filter(BatchTransfer.batch_id == batch_id)
    for t in tq.limit(limit):
        if room_id and room_id not in (t.from_room_id, t.to_room_id):
            continue
        ev.append({"at": t.at, "kind": "transfer", "severity": "info", "source": None,
                   "text": f"Batch {t.batch.batch_code} moved {t.from_room.name if t.from_room else '—'} → {t.to_room.name}"})
    rq = SensorReading.query.filter(SensorReading.owner_id == owner_id, SensorReading.recorded_at >= since)
    if room_id:
        rq = rq.filter_by(room_id=room_id)
    for r in rq.order_by(SensorReading.recorded_at.desc()).limit(80):
        ev.append({"at": r.recorded_at, "kind": "reading", "severity": "info", "source": r.source_type,
                   "text": f"{r.room.name}: {r.temperature_c} °C, {r.humidity_pct} % RH"
                           + (f" [{r.quality_flag}]" if r.quality_flag else "")})
    ev.sort(key=lambda e: e["at"], reverse=True)
    return ev[:limit]

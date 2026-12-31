"""Shared DB helpers: default reference data, demo-workspace seeding, schema export."""
from __future__ import annotations

import json
from datetime import datetime, timedelta

from database.models import (Alert, AlertEvent, BreachState, FoodBatch, FoodCategory, FoodItem,
                             SensorReading, ShelfLifePrediction, SimulatorRun, SpoilagePrediction,
                             StorageRoom, ThresholdHistory, utcnow)
from extensions import db
from modules.reference_data import DEFAULT_CATEGORY_PROFILES


def ensure_default_categories(owner_id: int) -> int:
    """Give a new workspace the editable starting categories (reference values, not standards)."""
    n = 0
    for name, (tmin, tmax, hmin, hmax, shelf) in DEFAULT_CATEGORY_PROFILES.items():
        if not FoodCategory.query.filter_by(owner_id=owner_id, name=name).first():
            db.session.add(FoodCategory(owner_id=owner_id, name=name, temp_min=tmin, temp_max=tmax,
                                        hum_min=hmin, hum_max=hmax, reference_shelf_life_days=shelf,
                                        notes="Starting reference values - review and edit for your operation."))
            n += 1
    return n


def next_batch_code(owner_id: int, prefix: str = "B") -> str:
    from datetime import datetime
    stamp = datetime.utcnow().strftime("%y%m%d")
    n = FoodBatch.query.filter_by(owner_id=owner_id).count() + 1
    while True:
        code = f"{prefix}-{stamp}-{owner_id}-{n:04d}"
        if not FoodBatch.query.filter_by(batch_code=code).first():
            return code
        n += 1


def seed_demo_workspace(user) -> dict:
    """Demo workspace. Every reading created here is SIMULATED (labelled) and the model is trained
    on the bundled SYNTHETIC dataset - it demonstrates the software, not real food data."""
    from modules import model_management as mm
    from modules.monitoring import ingest_reading
    from modules.simulation import backfill_run
    from modules.spoilage_prediction import predict_batch
    uid = user.id
    ensure_default_categories(uid)
    db.session.flush()
    cats = {c.name: c for c in FoodCategory.query.filter_by(owner_id=uid)}
    demo_rooms = StorageRoom.query.filter_by(owner_id=uid).filter(StorageRoom.code.like("DEMO-%")).all()
    if demo_rooms:
        room_ids = [room.id for room in demo_rooms]
        demo_batches = FoodBatch.query.filter(FoodBatch.owner_id == uid,
                                              FoodBatch.room_id.in_(room_ids)).all()
        batch_ids = [batch.id for batch in demo_batches]
        item_ids = {batch.item_id for batch in demo_batches}
        if batch_ids:
            ShelfLifePrediction.query.filter(ShelfLifePrediction.batch_id.in_(batch_ids)).delete(
                synchronize_session=False)
            SpoilagePrediction.query.filter(SpoilagePrediction.batch_id.in_(batch_ids)).delete(
                synchronize_session=False)
            for batch in demo_batches:
                db.session.delete(batch)
        if item_ids:
            for item in FoodItem.query.filter(FoodItem.id.in_(item_ids)).all():
                db.session.delete(item)
        SensorReading.query.filter(SensorReading.owner_id == uid,
                                   SensorReading.room_id.in_(room_ids)).delete(synchronize_session=False)
        SimulatorRun.query.filter(SimulatorRun.owner_id == uid,
                                  SimulatorRun.name.like("DEMO history%")).delete(synchronize_session=False)
        BreachState.query.filter(BreachState.owner_id == uid,
                                 BreachState.room_id.in_(room_ids)).delete(synchronize_session=False)
        for room in demo_rooms:
            db.session.delete(room)
        db.session.flush()
    rooms = [StorageRoom(owner_id=uid, code="DEMO-01", name="Dairy & Produce Chiller", description="Demo room",
                         temp_min=1, temp_max=6, hum_min=70, hum_max=92, expected_interval_seconds=1800),
             StorageRoom(owner_id=uid, code="DEMO-02", name="Meat & Fish Cold Room", description="Demo room",
                         temp_min=-2, temp_max=2, hum_min=80, hum_max=95, expected_interval_seconds=1800),
             StorageRoom(owner_id=uid, code="DEMO-03", name="Bakery Cooler", description="Demo room",
                         temp_min=2, temp_max=6, hum_min=50, hum_max=70, expected_interval_seconds=1800)]
    db.session.add_all(rooms)
    db.session.flush()
    review_now = datetime(2027, 1, 2, 12, 0, 0)
    today = review_now.date()
    plan = [
        ("Whole Milk", "Dairy", rooms[0], 80, "L", today - timedelta(days=1), today + timedelta(days=10)),
        ("Cheddar", "Dairy", rooms[0], 25, "kg", today - timedelta(days=5), today + timedelta(days=8)),
        ("Apples", "Fruits", rooms[0], 120, "kg", today - timedelta(days=2), today + timedelta(days=12)),
        ("Spinach", "Vegetables", rooms[0], 40, "kg", today - timedelta(days=3), today + timedelta(days=7)),
        ("Croissants", "Bakery", rooms[2], 200, "pcs", today - timedelta(days=5), today + timedelta(days=9)),
        ("Greek Yogurt", "Dairy", rooms[0], 36, "pcs", today - timedelta(days=2), today + timedelta(days=5)),
        ("Buttermilk", "Dairy", rooms[0], 18, "L", today - timedelta(days=8), today + timedelta(days=2)),
        ("Fresh Pears", "Fruits", rooms[0], 90, "kg", today - timedelta(days=2), today + timedelta(days=4)),
        ("Chicken Breast", "Meat", rooms[1], 60, "kg", today - timedelta(days=6), today - timedelta(days=2)),
        ("Salmon", "Fish", rooms[1], 30, "kg", today - timedelta(days=5), today - timedelta(days=1)),
        ("Ground Beef", "Meat", rooms[1], 45, "kg", today - timedelta(days=7), today - timedelta(days=3)),
    ]
    batches = []
    for name, cat, room, qty, unit, storage_date, expiry_date in plan:
        item = FoodItem(owner_id=uid, name=name, category_id=cats[cat].id)
        db.session.add(item)
        db.session.flush()
        b = FoodBatch(owner_id=uid, batch_code=next_batch_code(uid, "DEMO"), item_id=item.id, room_id=room.id,
                      quantity=qty, unit=unit, storage_date=storage_date, expiry_date=expiry_date)
        db.session.add(b)
        db.session.flush()
        batches.append(b)

    # Seven-day streams vary slightly by room: room ranges remain distinct and room 1 has a clear breach.
    backfill_run(uid, [rooms[0].id], "Stable Storage", seed=101, ticks=336, interval=1800, user=user,
                 end=review_now, name="DEMO history - Healthy room (SIMULATED)")
    backfill_run(uid, [rooms[1].id], "Prolonged Unsafe Conditions", seed=102, ticks=336, interval=1800, user=user,
                 end=review_now, name="DEMO history - Active breach (SIMULATED)")
    backfill_run(uid, [rooms[2].id], "Stable Storage", seed=103, ticks=336, interval=1800, user=user,
                 end=review_now, name="DEMO history - Stale room (SIMULATED)")

    # Two rooms remain recent. Each has both Manual and CSV Imported demo readings.
    ingest_reading(uid, rooms[0], 3.8, 82.0, review_now - timedelta(minutes=15), "manual",
                   entered_by=user.id, notes="Manual live-review demo reading (SIMULATED)")
    ingest_reading(uid, rooms[0], 4.1, 84.0, review_now - timedelta(hours=2), "imported",
                   entered_by=user.id, notes="CSV imported live-review demo reading (SIMULATED)")
    ingest_reading(uid, rooms[1], 7.2, 96.0, review_now - timedelta(minutes=10), "manual",
                   entered_by=user.id, notes="Manual active-breach demo reading (SIMULATED)")
    ingest_reading(uid, rooms[1], 6.8, 94.0, review_now - timedelta(hours=2), "imported",
                   entered_by=user.id, notes="CSV imported active-breach demo reading (SIMULATED)")
    ingest_reading(uid, rooms[2], 4.0, 60.0, review_now - timedelta(days=4), "imported",
                   entered_by=user.id, notes="Stale CSV imported demo reading (SIMULATED)")

    ds, _, _ = mm.load_sample_dataset(uid)
    db.session.flush()
    mv = mm.train_candidate(uid, ds, user)
    promoted = False
    if mv.status == "candidate":
        mm.promote(mv, user)
        promoted = True
    db.session.flush()
    predicted = 0
    batch_statuses = []
    for breach in BreachState.query.filter_by(owner_id=uid).all():
        breach.active = breach.room_id == rooms[1].id
    db.session.flush()
    for b in batches:
        pred = predict_batch(b, now=review_now)
        if pred:
            predicted += 1
            features = json.loads(pred.features_json)
            batch_statuses.append({
                "name": b.item.name,
                "storage_date": b.storage_date.isoformat(),
                "expiry_date": b.expiry_date.isoformat() if b.expiry_date else None,
                "temperature_c": features["temperature_c"],
                "humidity_pct": features["humidity_pct"],
                "storage_hours": features["storage_hours"],
                "hours_outside_temp": features["hours_outside_temp_range"],
                "hours_outside_humidity": features["hours_outside_hum_range"],
                "predicted_status": pred.predicted_class,
                "risk_score": pred.risk_score,
            })

    # Keep demo alert backlog small and avoid stale historical breach/expiry noise.
    alert_ids = [row.id for row in Alert.query.filter_by(owner_id=uid).all()]
    if alert_ids:
        AlertEvent.query.filter(AlertEvent.alert_id.in_(alert_ids)).delete(synchronize_session=False)
        Alert.query.filter(Alert.id.in_(alert_ids)).delete(synchronize_session=False)
    db.session.commit()
    return {"rooms": len(rooms), "batches": len(batches), "model_promoted": promoted,
            "predictions": predicted, "batch_statuses": batch_statuses,
            "note": "All readings are SIMULATED; model trained on SYNTHETIC sample data."}


def export_schema(path: str) -> str:
    from sqlalchemy.schema import CreateIndex, CreateTable
    from sqlalchemy.dialects import sqlite
    out = ["-- Generated from SQLAlchemy models (SQLite dialect). Re-generate with: flask --app app export-schema"]
    for table in db.metadata.sorted_tables:
        out.append(str(CreateTable(table).compile(dialect=sqlite.dialect())).strip() + ";")
        for idx in table.indexes:
            out.append(str(CreateIndex(idx).compile(dialect=sqlite.dialect())).strip() + ";")
    text = "\n\n".join(out) + "\n"
    with open(path, "w", encoding="utf-8") as fh:
        fh.write(text)
    return path

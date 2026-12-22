"""Shared DB helpers: default reference data, demo-workspace seeding, schema export."""
from __future__ import annotations

from datetime import timedelta

from database.models import (FoodBatch, FoodCategory, FoodItem, StorageRoom, ThresholdHistory, utcnow)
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
    from modules.simulation import backfill_run
    from modules.spoilage_prediction import predict_batch
    uid = user.id
    ensure_default_categories(uid)
    db.session.flush()
    cats = {c.name: c for c in FoodCategory.query.filter_by(owner_id=uid)}
    if StorageRoom.query.filter_by(owner_id=uid, code="DEMO-01").first():
        return {"skipped": "Demo workspace already exists"}
    rooms = [StorageRoom(owner_id=uid, code="DEMO-01", name="Dairy & Produce Chiller", description="Demo room",
                         temp_min=1, temp_max=6, hum_min=70, hum_max=92, expected_interval_seconds=1800),
             StorageRoom(owner_id=uid, code="DEMO-02", name="Meat & Fish Cold Room", description="Demo room",
                         temp_min=-2, temp_max=2, hum_min=80, hum_max=95, expected_interval_seconds=1800),
             StorageRoom(owner_id=uid, code="DEMO-03", name="Bakery Cooler", description="Demo room",
                         temp_min=2, temp_max=6, hum_min=50, hum_max=70, expected_interval_seconds=1800)]
    db.session.add_all(rooms)
    db.session.flush()
    today = utcnow().date()
    plan = [("Whole Milk", "Dairy", rooms[0], 80, "L", 3, 11), ("Cheddar", "Dairy", rooms[0], 25, "kg", 4, 30),
            ("Apples", "Fruits", rooms[0], 120, "kg", 6, 20), ("Spinach", "Vegetables", rooms[0], 40, "kg", 2, 4),
            ("Chicken Breast", "Meat", rooms[1], 60, "kg", 3, 5), ("Salmon", "Fish", rooms[1], 30, "kg", 2, 3),
            ("Croissants", "Bakery", rooms[2], 200, "pcs", 1, 3)]
    batches = []
    for name, cat, room, qty, unit, age_days, shelf in plan:
        item = FoodItem(owner_id=uid, name=name, category_id=cats[cat].id)
        db.session.add(item)
        db.session.flush()
        b = FoodBatch(owner_id=uid, batch_code=next_batch_code(uid, "DEMO"), item_id=item.id, room_id=room.id,
                      quantity=qty, unit=unit, storage_date=today - timedelta(days=age_days),
                      expiry_date=today - timedelta(days=age_days) + timedelta(days=shelf))
        db.session.add(b)
        db.session.flush()
        batches.append(b)
    scenarios = {rooms[0].id: "Stable Storage", rooms[1].id: "Door-Open-like Disturbance",
                 rooms[2].id: "Gradual Temperature Rise"}
    for r in rooms:
        backfill_run(uid, [r.id], scenarios[r.id], seed=100 + r.id, ticks=240, interval=3600, user=user,
                     name=f"DEMO history - {scenarios[r.id]}")
    ds, _, _ = mm.load_sample_dataset(uid)
    db.session.flush()
    mv = mm.train_candidate(uid, ds, user)
    promoted = False
    if mv.status == "candidate":
        mm.promote(mv, user)
        promoted = True
    db.session.flush()
    predicted = 0
    for b in batches:
        if predict_batch(b):
            predicted += 1
    db.session.commit()
    return {"rooms": len(rooms), "batches": len(batches), "model_promoted": promoted,
            "predictions": predicted, "note": "All readings are SIMULATED; model trained on SYNTHETIC sample data."}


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

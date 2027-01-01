"""Database-backed analytics (trends, comparisons, summaries). Never returns hardcoded values;
empty data gives empty series so the UI can show an empty state."""
from __future__ import annotations

from datetime import datetime, timedelta

import pandas as pd

from database.models import (Alert, FoodBatch, FoodCategory, FoodItem, SensorReading, SpoilagePrediction,
                             StorageRoom, utcnow)
from extensions import db
from modules.data_preprocessing import aggregate_readings

BUCKETS = {"hour": "h", "day": "D", "week": "W-MON", "month": "MS"}
MAX_ROWS = 150_000


def parse_range(days: int | None = None, start: str | None = None, end: str | None = None):
    now = utcnow()
    try:
        e = datetime.strptime(end, "%Y-%m-%d") + timedelta(days=1) if end else now + timedelta(minutes=1)
        s = datetime.strptime(start, "%Y-%m-%d") if start else e - timedelta(days=days or 7)
        if not start and not end:
            period = days or 7
            if period == 1:
                s = now - timedelta(days=1)
                e = now
            else:
                e = datetime.combine(now.date(), datetime.min.time()) + timedelta(days=1)
                s = e - timedelta(days=period)
    except ValueError:
        e, s = now + timedelta(minutes=1), now - timedelta(days=days or 7)
    if s >= e:
        s = e - timedelta(days=1)
    return s, e


def _label(ts, bucket):
    return ts.strftime("%Y-%m-%d") if bucket != "month" else ts.strftime("%Y-%m")


def readings_frame(owner_id, start, end, room_id=None, source=None, category_id=None, batch_id=None):
    q = SensorReading.query.filter(SensorReading.owner_id == owner_id, SensorReading.recorded_at >= start,
                                   SensorReading.recorded_at < end)
    if room_id:
        q = q.filter(SensorReading.room_id == room_id)
    if source in ("manual", "simulated", "imported"):
        q = q.filter(SensorReading.source_type == source)
    if batch_id:
        b = db.session.get(FoodBatch, batch_id)
        if b and b.owner_id == owner_id:
            q = q.filter(SensorReading.room_id == b.room_id)
    elif category_id:
        rooms = [r for (r,) in db.session.query(FoodBatch.room_id).join(FoodItem).filter(
            FoodBatch.owner_id == owner_id, FoodItem.category_id == category_id).distinct()]
        q = q.filter(SensorReading.room_id.in_(rooms or [-1]))
    rows = q.order_by(SensorReading.recorded_at).limit(MAX_ROWS).all()
    return pd.DataFrame([{"ts": r.recorded_at, "room_id": r.room_id, "room": r.room.name,
                          "temperature_c": r.temperature_c, "humidity_pct": r.humidity_pct,
                          "source_type": r.source_type} for r in rows])


def climate_trend(owner_id, start, end, bucket="day", room_id=None, source=None, category_id=None, batch_id=None):
    df = readings_frame(owner_id, start, end, room_id, source, category_id, batch_id)
    if df.empty:
        return {"labels": [], "rooms": {}, "n_readings": 0, "sources": []}
    # short ranges: hourly buckets are more useful than one daily point
    freq = BUCKETS.get(bucket, "D")
    if bucket == "day" and (end - start) <= timedelta(days=3):
        freq = "h"
    agg = aggregate_readings(
        df.rename(columns={"ts": "timestamp"}),
        freq=freq,
    )
    if agg.empty:
        return {"labels": [], "rooms": {}, "n_readings": 0, "sources": []}
    agg["timestamp"] = pd.to_datetime(agg["timestamp"])
    if "room_id" in agg.columns:
        out = {}
        for room_id, group in agg.groupby("room_id"):
            room = db.session.get(StorageRoom, int(room_id))
            name = room.name if room else str(room_id)
            out[name] = group.set_index("timestamp")
    else:
        out = {"All rooms": agg.set_index("timestamp")}
    idx = sorted(set().union(*[set(v.index) for v in out.values()]))
    if freq == "D":
        range_start = start.normalize() if hasattr(start, "normalize") else pd.Timestamp(start).normalize()
        range_end = end.normalize() if hasattr(end, "normalize") else pd.Timestamp(end).normalize()
        if range_end > range_start:
            range_end = range_end - pd.Timedelta(days=1)
        idx = list(pd.date_range(range_start, range_end, freq="D"))
    fmt = (lambda t: t.strftime("%m-%d %H:00")) if freq == "h" else (lambda t: _label(t, bucket))
    labels = [fmt(t) for t in idx]
    rooms = {}
    for room, r in out.items():
        r = r.reindex(idx)
        rooms[room] = {"temperature": [None if pd.isna(v) else round(float(v), 2) for v in r["temperature_c_mean"]],
                       "humidity": [None if pd.isna(v) else round(float(v), 1) for v in r["humidity_pct_mean"]]}
    return {"labels": labels, "rooms": rooms, "n_readings": int(len(df)),
            "sources": sorted(df["source_type"].unique().tolist())}


def spoilage_trend(owner_id, start, end, bucket="day", room_id=None, category_id=None, batch_id=None):
    q = (SpoilagePrediction.query.filter(SpoilagePrediction.owner_id == owner_id,
                                         SpoilagePrediction.batch_id.isnot(None),
                                         SpoilagePrediction.status == "ok",
                                         SpoilagePrediction.predicted_at >= start, SpoilagePrediction.predicted_at < end))
    if room_id:
        q = q.filter(SpoilagePrediction.room_id == room_id)
    if batch_id:
        q = q.filter(SpoilagePrediction.batch_id == batch_id)
    if category_id:
        q = q.join(FoodBatch, SpoilagePrediction.batch_id == FoodBatch.id).join(FoodItem).filter(
            FoodItem.category_id == category_id)
    rows = q.limit(MAX_ROWS).all()
    if not rows:
        return {"labels": [], "series": {}}
    df = pd.DataFrame([{"ts": r.predicted_at, "cls": r.predicted_class} for r in rows]).set_index("ts")
    piv = (df.assign(n=1).groupby([pd.Grouper(freq=BUCKETS.get(bucket, "D")), "cls"])["n"].sum()
           .unstack(fill_value=0))
    for c in ("Fresh", "At Risk", "Spoiled"):
        if c not in piv:
            piv[c] = 0
    return {"labels": [_label(t, bucket) for t in piv.index],
            "series": {c: [int(v) for v in piv[c]] for c in ("Fresh", "At Risk", "Spoiled")}}


def alert_trend(owner_id, start, end, bucket="day", room_id=None):
    q = Alert.query.filter(Alert.owner_id == owner_id, Alert.first_seen >= start, Alert.first_seen < end)
    if room_id:
        q = q.filter(Alert.room_id == room_id)
    rows = q.limit(MAX_ROWS).all()
    if not rows:
        return {"labels": [], "series": {}}
    df = pd.DataFrame([{"ts": a.first_seen, "sev": a.severity} for a in rows]).set_index("ts")
    piv = df.assign(n=1).groupby([pd.Grouper(freq=BUCKETS.get(bucket, "D")), "sev"])["n"].sum().unstack(fill_value=0)
    return {"labels": [_label(t, bucket) for t in piv.index],
            "series": {c: [int(v) for v in piv[c]] for c in piv.columns}}


def inventory_trend(owner_id, start, end, bucket="day", room_id=None, category_id=None):
    q = FoodBatch.query.join(FoodItem).filter(FoodBatch.owner_id == owner_id, FoodBatch.created_at >= start,
                                              FoodBatch.created_at < end)
    if room_id:
        q = q.filter(FoodBatch.room_id == room_id)
    if category_id:
        q = q.filter(FoodItem.category_id == category_id)
    rows = q.all()
    if not rows:
        return {"labels": [], "values": []}
    df = pd.DataFrame([{"ts": b.created_at, "q": b.quantity} for b in rows]).set_index("ts")
    g = df.groupby(pd.Grouper(freq=BUCKETS.get(bucket, "D")))["q"].count()
    return {"labels": [_label(t, bucket) for t in g.index], "values": [int(v) for v in g]}


def room_comparison(owner_id, start, end, source=None):
    out = []
    for room in StorageRoom.query.filter_by(owner_id=owner_id).order_by(StorageRoom.code):
        df = readings_frame(owner_id, start, end, room.id, source)
        row = {"room": room.name, "code": room.code, "n": int(len(df)), "avg_temp": None, "min_temp": None,
               "max_temp": None, "avg_hum": None, "pct_outside_room_range": None}
        if len(df):
            row.update(avg_temp=round(df.temperature_c.mean(), 2), min_temp=round(df.temperature_c.min(), 2),
                       max_temp=round(df.temperature_c.max(), 2), avg_hum=round(df.humidity_pct.mean(), 1))
            if None not in (room.temp_min, room.temp_max, room.hum_min, room.hum_max):
                bad = ((df.temperature_c < room.temp_min) | (df.temperature_c > room.temp_max)
                       | (df.humidity_pct < room.hum_min) | (df.humidity_pct > room.hum_max))
                row["pct_outside_room_range"] = round(100 * bad.mean(), 1)
        row["alerts"] = Alert.query.filter(Alert.owner_id == owner_id, Alert.room_id == room.id,
                                           Alert.first_seen >= start, Alert.first_seen < end).count()
        row["batches_in_storage"] = FoodBatch.query.filter_by(room_id=room.id, lifecycle="in_storage").count()
        out.append(row)
    return out


def category_comparison(owner_id):
    out = []
    for cat in FoodCategory.query.filter_by(owner_id=owner_id).order_by(FoodCategory.name):
        bs = FoodBatch.query.join(FoodItem).filter(FoodBatch.owner_id == owner_id, FoodItem.category_id == cat.id).all()
        cnt = {"Fresh": 0, "At Risk": 0, "Spoiled": 0, "Unknown": 0}
        for b in bs:
            if b.lifecycle == "in_storage":
                cnt[b.effective_class or "Unknown"] += 1
        discarded = sum(1 for b in bs if b.lifecycle == "discarded")
        out.append({"category": cat.name, "total_batches": len(bs), "in_storage": sum(cnt.values()),
                    "discarded": discarded, "waste_rate_pct": round(100 * discarded / len(bs), 1) if bs else None, **cnt})
    return out


def status_counts(owner_id, room_id=None):
    q = FoodBatch.query.filter_by(owner_id=owner_id, lifecycle="in_storage")
    if room_id:
        q = q.filter_by(room_id=room_id)
    cnt = {"Fresh": 0, "At Risk": 0, "Spoiled": 0, "Unknown": 0}
    for b in q:
        cnt[b.effective_class or "Unknown"] += 1
    return cnt

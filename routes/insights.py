from datetime import timedelta

import pandas as pd

from flask import Blueprint, Response, flash, g, jsonify, redirect, render_template, request, url_for

from database.models import (Alert, FoodBatch, FoodCategory, FoodItem, StorageRoom, utcnow)
from extensions import db
from modules import analytics, report_data, report_generator
from modules.authentication import audit, login_required, owned_or_404
from modules.data_preprocessing import aggregate_readings
from modules.waste_logic import recommendations

bp = Blueprint("insights", __name__)


def _filters():
    a = request.args
    return {"days": a.get("days", 7, type=int), "start": a.get("date_from"), "end": a.get("date_to"),
            "bucket": a.get("bucket") if a.get("bucket") in ("hour", "day", "week", "month") else "day",
            "room_id": a.get("room_id", type=int), "category_id": a.get("category_id", type=int),
            "batch_id": a.get("batch_id", type=int), "source": a.get("source") or None}


def _validate_scope(uid, f):
    if f["room_id"]:
        owned_or_404(StorageRoom, f["room_id"])
    if f["category_id"]:
        owned_or_404(FoodCategory, f["category_id"])
    if f["batch_id"]:
        owned_or_404(FoodBatch, f["batch_id"])


@bp.route("/analytics")
@login_required
def analytics_page():
    uid = g.user.workspace_owner_id
    return render_template("analytics/historical_analytics.html", args=request.args,
                           rooms=StorageRoom.query.filter_by(owner_id=uid).order_by(StorageRoom.code).all(),
                           cats=FoodCategory.query.filter_by(owner_id=uid).order_by(FoodCategory.name).all(),
                           batches=FoodBatch.query.filter_by(owner_id=uid).order_by(FoodBatch.batch_code).all())


@bp.route("/api/analytics")
@login_required
def analytics_api():
    uid = g.user.workspace_owner_id
    f = _filters()
    _validate_scope(uid, f)
    start, end = analytics.parse_range(f["days"] if f["days"] in (1, 7, 30, 90, 365) else 30, f["start"], f["end"])
    return jsonify({
        "range": {"start": start.strftime("%Y-%m-%d %H:%M"), "end": end.strftime("%Y-%m-%d %H:%M"), "bucket": f["bucket"]},
        "filters": {k: v for k, v in f.items() if v and k not in ("days", "start", "end")},
        "climate": analytics.climate_trend(uid, start, end, f["bucket"], f["room_id"], f["source"], f["category_id"], f["batch_id"]),
        "spoilage": analytics.spoilage_trend(uid, start, end, f["bucket"], f["room_id"], f["category_id"], f["batch_id"]),
        "alerts": analytics.alert_trend(uid, start, end, f["bucket"], f["room_id"]),
        "inventory": analytics.inventory_trend(uid, start, end, f["bucket"], f["room_id"], f["category_id"]),
        "rooms": analytics.room_comparison(uid, start, end, f["source"]),
        "categories": analytics.category_comparison(uid)})


@bp.route("/api/analytics/aggregate")
@bp.route("/api/analytics/readings/aggregate")
@login_required
def analytics_aggregate_api():
    uid = g.user.workspace_owner_id
    f = _filters()
    _validate_scope(uid, f)
    start, end = analytics.parse_range(f["days"] if f["days"] in (1, 7, 30, 90, 365) else 30,
                                       f["start"], f["end"])
    aggregation = request.args.get("aggregation", f["bucket"])
    freq = {"hour": "h", "hourly": "h", "h": "h", "daily": "D", "day": "D",
            "week": "W-MON", "month": "MS"}.get(aggregation, "D")
    df = analytics.readings_frame(uid, start, end, f["room_id"], f["source"], f["category_id"], f["batch_id"])
    if df.empty:
        return jsonify({"aggregation": aggregation, "labels": [], "series": {}, "n_readings": 0})
    aggregated = aggregate_readings(df.rename(columns={"ts": "timestamp"}), freq=freq)
    aggregated["timestamp"] = pd.to_datetime(aggregated["timestamp"])
    if "room_id" in aggregated.columns:
        series = {}
        timestamps = sorted(aggregated["timestamp"].unique())
        labels = [ts.strftime("%Y-%m-%d %H:%M") if freq == "h" else ts.strftime("%Y-%m-%d")
                  for ts in timestamps]
        for room_id, group in aggregated.groupby("room_id"):
            room = db.session.get(StorageRoom, int(room_id))
            room_name = room.name if room and room.owner_id == uid else str(room_id)
            values = group.set_index("timestamp").reindex(timestamps)
            series[room_name] = {
                "temperature": [round(float(v), 2) if not pd.isna(v) else None
                                for v in values["temperature_c_mean"]],
                "humidity": [round(float(v), 1) if not pd.isna(v) else None
                             for v in values["humidity_pct_mean"]],
            }
    else:
        series = {}
        labels = []
    return jsonify({"aggregation": aggregation, "labels": labels, "series": series,
                    "n_readings": int(len(df))})


@bp.route("/waste")
@login_required
def waste():
    uid = g.user.workspace_owner_id
    today = utcnow().date()
    batches = []
    for b in FoodBatch.query.filter_by(owner_id=uid).all():
        batches.append({"obj": b, "batch_code": b.batch_code, "food": b.item.name, "category": b.item.category.name,
                        "room": b.room.name, "expiry_date": b.expiry_date, "storage_date": b.storage_date,
                        "latest_class": b.latest_class, "lifecycle": b.lifecycle})
    room_alerts = {}
    for a in Alert.query.filter(Alert.owner_id == uid, Alert.alert_type.in_(("temperature", "humidity", "prolonged")),
                                Alert.first_seen >= utcnow() - timedelta(days=30)):
        if a.room:
            room_alerts[a.room.name] = room_alerts.get(a.room.name, 0) + 1
    outcomes = {c["category"]: {"total": c["total_batches"], "discarded": c["discarded"]}
                for c in analytics.category_comparison(uid)}
    recs = recommendations(batches, today, room_alerts, outcomes)
    return render_template("analytics/food_waste.html", recs=recs, cats=analytics.category_comparison(uid),
                           room_alerts=room_alerts, n=len(batches))


@bp.route("/reports")
@login_required
def reports():
    uid = g.user.workspace_owner_id
    return render_template("analytics/reports.html", reports=report_data.REPORTS, args=request.args,
                           rooms=StorageRoom.query.filter_by(owner_id=uid).order_by(StorageRoom.code).all(),
                           cats=FoodCategory.query.filter_by(owner_id=uid).order_by(FoodCategory.name).all())


@bp.route("/reports/download")
@login_required
def report_download():
    uid = g.user.workspace_owner_id
    kind, fmt = request.args.get("kind", ""), request.args.get("format", "")
    if kind not in report_data.REPORTS or fmt not in ("pdf", "csv", "xlsx"):
        flash("Choose a valid report and format.", "danger")
        return redirect(url_for("insights.reports"))
    f = {k: request.args.get(k, "") for k in ("date_from", "date_to", "room_id", "category_id", "batch", "source")}
    if f["room_id"].isdigit():
        owned_or_404(StorageRoom, int(f["room_id"]))
    if f["category_id"].isdigit():
        owned_or_404(FoodCategory, int(f["category_id"]))
    title, cols, rows, summary = report_data.build(uid, kind, f)
    now = utcnow()
    shown = {"from": f["date_from"], "to": f["date_to"], "batch": f["batch"], "source": f["source"],
             "room": (db.session.get(StorageRoom, int(f["room_id"])).code if f["room_id"].isdigit() else ""),
             "category": (db.session.get(FoodCategory, int(f["category_id"])).name if f["category_id"].isdigit() else "")}
    if fmt == "csv":
        data, mime = report_generator.to_csv(title, cols, rows, shown, now), "text/csv; charset=utf-8"
    elif fmt == "xlsx":
        data, mime = (report_generator.to_xlsx(title, cols, rows, shown, now),
                      "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    else:
        data, mime = report_generator.to_pdf(title, cols, rows, shown, now, summary), "application/pdf"
    audit("report_download", "Report", None, f"{kind}.{fmt} rows={len(rows)}")
    db.session.commit()
    name = f"{kind}_report_{now:%Y%m%d_%H%M}.{fmt}"
    return Response(data, mimetype=mime, headers={"Content-Disposition": f'attachment; filename="{name}"',
                                                  "Cache-Control": "no-store"})

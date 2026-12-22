from datetime import datetime, timedelta
import math

import pandas as pd

from flask import Blueprint, flash, g, jsonify, redirect, render_template, request, url_for

from database.models import (Alert, FoodCategory, Notification, SensorReading, StorageRoom, ThresholdConfig,
                             ThresholdHistory, utcnow)
from extensions import db
from modules import alert_management as am
from modules import monitoring as mon
from modules.authentication import audit, fnum, login_required, owned_or_404, write_required
from modules.spoilage_prediction import predict_room
from modules.threshold_logic import ALLOWED_TRANSITIONS, validate_range

bp = Blueprint("monitoring", __name__)


# ------------------------------------------------------------------ monitoring health + manual entry
@bp.route("/monitoring")
@login_required
def monitoring_page():
    uid = g.user.workspace_owner_id
    rooms = StorageRoom.query.filter_by(owner_id=uid, is_active=True).order_by(StorageRoom.code).all()
    active_room_ids = [r.id for r in rooms]
    recent = (SensorReading.query.filter(SensorReading.owner_id == uid,
                                         SensorReading.room_id.in_(active_room_ids))
              .order_by(SensorReading.recorded_at.desc()).limit(15).all()) if active_room_ids else []
    return render_template("monitoring/monitoring.html", health=mon.room_health(uid), rooms=rooms, recent=recent,
                           now_local=utcnow().strftime("%Y-%m-%dT%H:%M"))


def _to_celsius(val, unit):
    if unit == "F":
        return (val - 32) * 5 / 9
    if unit == "K":
        return val - 273.15
    return val


@bp.route("/monitoring/readings", methods=["POST"])
@write_required
def add_reading():
    f = request.form
    room = db.session.get(StorageRoom, f.get("room_id", type=int) or 0)
    errors = []
    if room is None or room.owner_id != g.user.workspace_owner_id or not room.is_active:
        errors.append("Choose a valid, active room.")
    unit = f.get("unit", "C")
    if unit not in ("C", "F", "K"):
        errors.append("Invalid temperature unit.")
    temp_raw, e = fnum(f, "temperature", "Temperature", -80, 400)
    errors += [e] if e else []
    hum, e = fnum(f, "humidity", "Humidity", 0, 100)
    errors += [e] if e else []
    try:
        when = datetime.strptime(f.get("recorded_at", ""), "%Y-%m-%dT%H:%M")
        if when > utcnow() + timedelta(minutes=5):
            errors.append("Observation time cannot be in the future.")
    except ValueError:
        when = None
        errors.append("Observation time is required.")
    temp_c = None
    if temp_raw is not None and unit in ("C", "F", "K"):
        temp_c = round(_to_celsius(temp_raw, unit), 2)
        if not (-40 <= temp_c <= 60):
            errors.append("Temperature must be between -40 and 60 °C after conversion.")
    if errors:
        for e in errors:
            flash(e, "danger")
        return redirect(url_for("monitoring.monitoring_page"))
    r = mon.ingest_reading(g.user.workspace_owner_id, room, temp_c, hum, when, "manual", original_value=str(temp_raw),
                           original_unit=unit, entered_by=g.user.id, notes=f.get("notes", "").strip())
    predict_room(g.user.workspace_owner_id, room.id)
    audit("manual_reading", "SensorReading", r.id, room.code)
    db.session.commit()
    flash(f"Manual observation saved ({temp_c} °C, {hum} %).", "success")
    return redirect(request.referrer or url_for("monitoring.monitoring_page"))


@bp.route("/monitoring/import", methods=["POST"])
@write_required
def import_readings():
    upload = request.files.get("file") or request.files.get("csv_file") or request.files.get("csv")
    if upload is None or not upload.filename:
        flash("Choose a CSV file to import.", "danger")
        return redirect(url_for("monitoring.monitoring_page"))
    if upload.filename.rsplit(".", 1)[-1].lower() != "csv":
        flash("Only .csv files are accepted.", "danger")
        return redirect(url_for("monitoring.monitoring_page"))

    required = ("room_code", "recorded_at", "temperature_c", "humidity_pct")
    try:
        data = pd.read_csv(upload.stream)
    except (pd.errors.EmptyDataError, pd.errors.ParserError, UnicodeDecodeError, ValueError, OSError):
        flash("Imported rows: 0.", "success")
        flash("Skipped rows: 0.", "warning")
        flash("That file could not be read as CSV.", "danger")
        return redirect(url_for("monitoring.monitoring_page"))

    missing = [column for column in required if column not in data.columns]
    if missing:
        skipped = len(data)
        flash(f"Imported rows: 0.", "success")
        flash(f"Skipped rows: {skipped}.", "warning")
        flash("Missing required CSV columns: " + ", ".join(missing) + ".", "danger")
        return redirect(url_for("monitoring.monitoring_page"))

    uid = g.user.workspace_owner_id
    rooms = {room.code.strip(): room for room in
             StorageRoom.query.filter_by(owner_id=uid, is_active=True).all() if room.code}
    imported = 0
    skipped = 0
    future_limit = utcnow() + timedelta(minutes=5)

    for _, row in data.iterrows():
        try:
            if pd.isna(row["room_code"]):
                raise ValueError
            code = str(row["room_code"]).strip()
            room = rooms.get(code)
            if room is None:
                raise ValueError

            parsed_at = pd.to_datetime(row["recorded_at"], errors="coerce")
            if pd.isna(parsed_at):
                raise ValueError
            if isinstance(parsed_at, pd.Timestamp) and parsed_at.tzinfo is not None:
                parsed_at = parsed_at.tz_localize(None)
            when = parsed_at.to_pydatetime()
            if when > future_limit:
                raise ValueError

            temperature = float(pd.to_numeric(row["temperature_c"], errors="coerce"))
            humidity = float(pd.to_numeric(row["humidity_pct"], errors="coerce"))
            if not (math.isfinite(temperature) and -40 <= temperature <= 60):
                raise ValueError
            if not (math.isfinite(humidity) and 0 <= humidity <= 100):
                raise ValueError

            mon.ingest_reading(
                uid, room, round(temperature, 2), round(humidity, 2), when,
                "imported", entered_by=uid, notes="Imported historical reading"
            )
            imported += 1
        except (ValueError, TypeError, PermissionError, OverflowError):
            skipped += 1

    if imported:
        audit("historical_reading_import", "SensorReading", None, f"{imported} imported readings")
    db.session.commit()
    flash(f"Imported rows: {imported}.", "success")
    flash(f"Skipped rows: {skipped}.", "warning")
    return redirect(url_for("monitoring.monitoring_page"))


@bp.route("/monitoring/timeline")
@login_required
def timeline():
    a = request.args
    days = a.get("days", 7, type=int)
    days = days if days in (1, 3, 7, 30) else 7
    room_id = a.get("room_id", type=int)
    if room_id:
        owned_or_404(StorageRoom, room_id)
    kind = a.get("kind", "")
    events = mon.timeline(g.user.workspace_owner_id, room_id=room_id, since=utcnow() - timedelta(days=days), limit=400)
    if kind:
        events = [e for e in events if e["kind"].startswith(kind)]
    return render_template("monitoring/event_timeline.html", events=events, days=days, room_id=room_id, kind=kind,
                           rooms=StorageRoom.query.filter_by(owner_id=g.user.workspace_owner_id, is_active=True).order_by(StorageRoom.code).all())


@bp.route("/api/monitoring/health")
@login_required
def api_health():
    return jsonify([{"room": h["room"].name, "code": h["room"].code, "state": h["health"]["state"],
                     "label": h["health"]["label"], "age_seconds": h["health"]["age_seconds"],
                     "last_reading_at": h["last_reading_at"].isoformat() if h["last_reading_at"] else None,
                     "last_source": h["last_source"], "simulator": h["sim_state"],
                     "active_breaches": h["active_breaches"]} for h in mon.room_health(g.user.workspace_owner_id)])


# ------------------------------------------------------------------ thresholds
def _snapshot(t):
    return {"temp_min": t.temp_min, "temp_max": t.temp_max, "hum_min": t.hum_min, "hum_max": t.hum_max,
            "room": t.room.code if t.room else "all rooms", "category": t.category.name, "active": t.is_active}


@bp.route("/thresholds", methods=["GET", "POST"])
@login_required
def thresholds():
    uid = g.user.workspace_owner_id
    if request.method == "POST":
        if not g.user.can_write:
            return redirect(url_for("monitoring.thresholds"))
        f, errors = request.form, []
        cat = db.session.get(FoodCategory, f.get("category_id", type=int) or 0)
        if cat is None or cat.owner_id != uid:
            errors.append("Choose a valid food category.")
        room_id = f.get("room_id", type=int)
        room = None
        if room_id:
            room = db.session.get(StorageRoom, room_id)
            if room is None or room.owner_id != uid:
                errors.append("Choose a valid room (or all rooms).")
        vals = {}
        for k, label, lo, hi in (("temp_min", "Min temperature", -40, 60), ("temp_max", "Max temperature", -40, 60),
                                 ("hum_min", "Min humidity", 0, 100), ("hum_max", "Max humidity", 0, 100)):
            vals[k], e = fnum(f, k, label, lo, hi)
            errors += [e] if e else []
        if not errors:
            e = validate_range(*vals.values())
            errors += [e] if e else []
        reason = f.get("reason", "").strip()
        if len(reason) < 3:
            errors.append("A reason for the change is required (audit trail).")
        eff = utcnow()
        if f.get("effective_from"):
            try:
                eff = datetime.strptime(f["effective_from"], "%Y-%m-%dT%H:%M")
            except ValueError:
                errors.append("Effective date must be valid.")
        if errors:
            for e in errors:
                flash(e, "danger")
        else:
            existing = ThresholdConfig.query.filter_by(owner_id=uid, category_id=cat.id,
                                                       room_id=room.id if room else None).first()
            if existing:
                old = _snapshot(existing)
                for k, v in vals.items():
                    setattr(existing, k, v)
                existing.effective_from, existing.is_active, existing.updated_by = eff, True, uid
                db.session.flush()
                action, tid, new = "update", existing.id, _snapshot(existing)
            else:
                t = ThresholdConfig(owner_id=uid, category_id=cat.id, room_id=room.id if room else None,
                                    effective_from=eff, updated_by=uid, **vals)
                db.session.add(t)
                db.session.flush()
                action, tid, old, new = "create", t.id, None, _snapshot(t)
            db.session.add(ThresholdHistory(owner_id=uid, threshold_id=tid, category_name=cat.name,
                                            room_code=room.code if room else "all rooms", action=action,
                                            old_json=ThresholdHistory.dumps(old) if old else None,
                                            new_json=ThresholdHistory.dumps(new), reason=reason[:240], editor_id=uid,
                                            effective_from=eff))
            audit("threshold_" + action, "ThresholdConfig", tid, f"{cat.name}: {reason}")
            db.session.commit()
            flash("Threshold saved and recorded in the change history.", "success")
            return redirect(url_for("monitoring.thresholds"))
    a = request.args
    q = ThresholdConfig.query.join(FoodCategory).filter(ThresholdConfig.owner_id == uid)
    term = a.get("q", "").strip()
    if term:
        like = f"%{term}%"
        q = q.outerjoin(StorageRoom, ThresholdConfig.room_id == StorageRoom.id).filter(
            db.or_(FoodCategory.name.ilike(like), StorageRoom.name.ilike(like), StorageRoom.code.ilike(like)))
    if a.get("category_id", type=int):
        q = q.filter(ThresholdConfig.category_id == a.get("category_id", type=int))
    if a.get("room_id", type=int):
        q = q.filter(ThresholdConfig.room_id == a.get("room_id", type=int))
    status = a.get("status", "")
    if status == "active":
        q = q.filter(ThresholdConfig.is_active.is_(True))
    elif status == "inactive":
        q = q.filter(ThresholdConfig.is_active.is_(False))
    for key, col, op in (("temp_from", ThresholdConfig.temp_max, ">="), ("temp_to", ThresholdConfig.temp_min, "<=")):
        v = a.get(key, type=float)
        if v is not None:
            q = q.filter(col >= v if op == ">=" else col <= v)
    if a.get("date_from"):
        try:
            q = q.filter(ThresholdConfig.effective_from >= datetime.strptime(a["date_from"], "%Y-%m-%d"))
        except ValueError:
            flash("Ignored an invalid 'from' date.", "warning")
    cats = FoodCategory.query.filter_by(owner_id=uid).order_by(FoodCategory.name).all()
    return render_template("monitoring/thresholds.html", configs=q.order_by(FoodCategory.name).all(), cats=cats,
                           rooms=StorageRoom.query.filter_by(owner_id=uid, is_active=True).order_by(StorageRoom.code).all(), args=a,
                           now_local=utcnow().strftime("%Y-%m-%dT%H:%M"))


@bp.route("/thresholds/<int:tid>/toggle", methods=["POST"])
@write_required
def threshold_toggle(tid):
    t = owned_or_404(ThresholdConfig, tid)
    reason = request.form.get("reason", "").strip() or "Toggled from thresholds list"
    old = _snapshot(t)
    t.is_active = not t.is_active
    t.updated_by = g.user.id
    db.session.add(ThresholdHistory(owner_id=g.user.workspace_owner_id, threshold_id=t.id, category_name=t.category.name,
                                    room_code=t.room.code if t.room else "all rooms",
                                    action="activate" if t.is_active else "deactivate", old_json=ThresholdHistory.dumps(old),
                                    new_json=ThresholdHistory.dumps(_snapshot(t)), reason=reason[:240],
                                    editor_id=g.user.id, effective_from=utcnow()))
    audit("threshold_toggle", "ThresholdConfig", t.id, reason)
    db.session.commit()
    flash("Threshold " + ("activated." if t.is_active else "deactivated; the category default applies."), "info")
    return redirect(url_for("monitoring.thresholds"))


@bp.route("/thresholds/<int:tid>/delete", methods=["POST"])
@write_required
def threshold_delete(tid):
    t = owned_or_404(ThresholdConfig, tid)
    reason = request.form.get("reason", "").strip() or "Deleted from thresholds list"
    db.session.add(ThresholdHistory(owner_id=g.user.workspace_owner_id, threshold_id=t.id, category_name=t.category.name,
                                    room_code=t.room.code if t.room else "all rooms", action="delete",
                                    old_json=ThresholdHistory.dumps(_snapshot(t)), reason=reason[:240],
                                    editor_id=g.user.id, effective_from=utcnow()))
    audit("threshold_delete", "ThresholdConfig", t.id, reason)
    db.session.delete(t)
    db.session.commit()
    flash("Threshold deleted (kept in history).", "info")
    return redirect(url_for("monitoring.thresholds"))


@bp.route("/thresholds/history")
@login_required
def threshold_history():
    a = request.args
    q = ThresholdHistory.query.filter_by(owner_id=g.user.workspace_owner_id)
    term = a.get("q", "").strip()
    if term:
        like = f"%{term}%"
        q = q.filter(db.or_(ThresholdHistory.category_name.ilike(like), ThresholdHistory.room_code.ilike(like),
                            ThresholdHistory.reason.ilike(like)))
    if a.get("action"):
        q = q.filter_by(action=a["action"])
    for key, op in (("date_from", ">="), ("date_to", "<")):
        if a.get(key):
            try:
                d = datetime.strptime(a[key], "%Y-%m-%d") + (timedelta(days=1) if key == "date_to" else timedelta())
                q = q.filter(ThresholdHistory.at >= d if op == ">=" else ThresholdHistory.at < d)
            except ValueError:
                flash("Ignored an invalid date filter.", "warning")
    page = db.paginate(q.order_by(ThresholdHistory.at.desc()).statement, page=a.get("page", 1, type=int),
                       per_page=int(g.user.prefs.get("page_size", 15)), error_out=False)
    return render_template("monitoring/threshold_history.html", page=page, args=a,
                           loads=ThresholdHistory.loads)


# ------------------------------------------------------------------ alerts
@bp.route("/alerts")
@login_required
def alerts():
    a = request.args
    uid = g.user.workspace_owner_id
    am.run_escalations(uid)
    mon.check_stale_alerts(uid)
    db.session.commit()
    q = Alert.query.filter_by(owner_id=uid).filter(Alert.state.in_(("New", "Acknowledged", "In Progress")))
    if a.get("severity"):
        q = q.filter_by(severity=a["severity"])
    if a.get("type"):
        q = q.filter_by(alert_type=a["type"])
    if a.get("room_id", type=int):
        q = q.filter_by(room_id=a.get("room_id", type=int))
    if a.get("unread") == "1":
        q = q.filter_by(is_read=False)
    if a.get("q"):
        q = q.filter(Alert.title.ilike(f"%{a['q'].strip()}%"))
    sev_rank = db.case({"Critical": 0, "High": 1, "Medium": 2, "Low": 3}, value=Alert.severity, else_=4)
    page = db.paginate(q.order_by(sev_rank, Alert.last_seen.desc()).statement, page=a.get("page", 1, type=int),
                       per_page=int(g.user.prefs.get("page_size", 15)), error_out=False)
    return render_template("monitoring/alerts.html", page=page, args=a,
                           rooms=StorageRoom.query.filter_by(owner_id=uid, is_active=True).order_by(StorageRoom.code).all())


@bp.route("/alerts/<int:alert_id>")
@login_required
def alert_detail(alert_id):
    al = owned_or_404(Alert, alert_id)
    if not al.is_read:
        al.is_read = True
        Notification.query.filter_by(user_id=g.user.id, alert_id=al.id, is_read=False).update({"is_read": True})
        db.session.commit()
    return render_template("monitoring/alert_detail.html", alert=al, transitions=sorted(ALLOWED_TRANSITIONS[al.state]))


@bp.route("/alerts/<int:alert_id>/action", methods=["POST"])
@write_required
def alert_action(alert_id):
    al = owned_or_404(Alert, alert_id)
    f = request.form
    act = f.get("action")
    try:
        if act == "transition":
            am.transition(al, f.get("new_state", ""), g.user, f.get("note", ""))
        elif act == "assign":
            am.assign(al, g.user.id if f.get("assignee") == "me" else None, g.user)
        elif act == "note":
            am.add_note(al, g.user, f.get("note", ""), "note")
        elif act == "action":
            am.add_note(al, g.user, f.get("note", ""), "action")
        elif act == "unread":
            al.is_read = False
        else:
            raise ValueError("Unknown action.")
        audit("alert_" + str(act), "Alert", al.id, f.get("new_state", ""))
        db.session.commit()
        flash("Alert updated.", "success")
    except ValueError as e:
        db.session.rollback()
        flash(str(e), "danger")
    return redirect(url_for("monitoring.alert_detail", alert_id=al.id))


@bp.route("/notifications")
@login_required
def notifications():
    q = Notification.query.filter_by(user_id=g.user.id)
    if request.args.get("unread") == "1":
        q = q.filter_by(is_read=False)
    page = db.paginate(q.order_by(Notification.created_at.desc()).statement, page=request.args.get("page", 1, type=int),
                       per_page=25, error_out=False)
    return render_template("monitoring/notifications.html", page=page, unread=request.args.get("unread"))


@bp.route("/notifications/read", methods=["POST"])
@login_required
def notifications_read():
    nid = request.form.get("id", type=int)
    q = Notification.query.filter_by(user_id=g.user.id)
    if nid:
        q = q.filter_by(id=nid)
    q.update({"is_read": True})
    db.session.commit()
    return redirect(request.referrer or url_for("monitoring.notifications"))

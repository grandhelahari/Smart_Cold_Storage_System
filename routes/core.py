from datetime import date, datetime, timedelta

from flask import Blueprint, current_app, flash, g, jsonify, redirect, render_template, request, url_for
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from database.db_operations import next_batch_code
from database.models import (Alert, BatchTransfer, FoodBatch, FoodCategory, FoodItem, MonitoringEvent,
                             SensorReading, SpoilagePrediction, StorageRoom, ThresholdConfig, utcnow)
from extensions import db
from modules import analytics, monitoring
from modules.authentication import audit, fnum, login_required, owned_or_404, write_required
from modules.simulation import active_run
from modules.threshold_logic import validate_range
from modules.waste_logic import days_to_expiry

bp = Blueprint("core", __name__)
UNITS = ["kg", "g", "L", "pcs", "boxes", "crates", "packs"]


def _page_size():
    return int(g.user.prefs.get("page_size", 15))


# ------------------------------------------------------------------ dashboard
@bp.route("/")
@bp.route("/dashboard")
@login_required
def dashboard():
    uid = g.user.workspace_owner_id
    monitoring.check_expiry_alerts(uid)
    monitoring.check_stale_alerts(uid)
    db.session.commit()
    from modules.spoilage_prediction import refresh_active_predictions
    refresh_active_predictions(uid)
    db.session.commit()
    days = request.args.get("days", 7, type=int)
    days = days if days in (1, 7, 30) else 7
    source = request.args.get("source", "")
    today = utcnow().date()
    in_store = FoodBatch.query.filter_by(owner_id=uid, lifecycle="in_storage").all()
    qty = {}
    for b in in_store:
        qty[b.unit] = qty.get(b.unit, 0) + b.quantity
    expiring = [b for b in in_store if b.expiry_date and (b.expiry_date - today).days <= 3]
    expiring.sort(key=lambda b: b.expiry_date)
    health = monitoring.room_health(uid)
    room_cards = []
    for h in health:
        r = h["room"]
        last = (SensorReading.query.filter_by(room_id=r.id).order_by(SensorReading.recorded_at.desc()).first())
        room_cards.append({**h, "last": last, "classes": analytics.status_counts(uid, r.id)})
    alerts = Alert.query.filter(Alert.owner_id == uid, Alert.state.in_(("New", "Acknowledged", "In Progress")))
    return render_template(
        "dashboard.html", rooms_n=StorageRoom.query.filter_by(owner_id=uid).count(), items_n=len(in_store),
        qty=qty, status=analytics.status_counts(uid), expiring=expiring[:8], room_cards=room_cards,
        alerts_open=alerts.count(), alerts_recent=alerts.order_by(Alert.last_seen.desc()).limit(6).all(),
        predictions=(SpoilagePrediction.query.filter_by(owner_id=uid)
                     .filter(SpoilagePrediction.batch_id.isnot(None))
                     .filter(SpoilagePrediction.status == "ok")
                     .order_by(SpoilagePrediction.predicted_at.desc())
                     .limit(6).all()), sim=active_run(uid), days=days, source=source, today=today)


@bp.route("/api/dashboard/charts")
@login_required
def dashboard_charts():
    uid = g.user.workspace_owner_id
    days = request.args.get("days", 7, type=int)
    days = days if days in (1, 7, 30) else 7
    source = request.args.get("source") or None
    start, end = analytics.parse_range(days)
    alerts = {}
    for a in Alert.query.filter(Alert.owner_id == uid, Alert.state.in_(("New", "Acknowledged", "In Progress"))):
        alerts[a.severity] = alerts.get(a.severity, 0) + 1
    return jsonify({"range": {"start": start.isoformat(), "end": end.isoformat(), "days": days},
                    "source_filter": source or "all sources",
                    "status": analytics.status_counts(uid),
                    "climate": analytics.climate_trend(uid, start, end, "day", source=source),
                    "alerts_by_severity": alerts,
                    "rooms": analytics.room_comparison(uid, start, end, source)})


# ------------------------------------------------------------------ rooms
def _room_form(room=None):
    f = request.form
    errors = []
    code, name = f.get("code", "").strip().upper(), f.get("name", "").strip()
    if not (2 <= len(code) <= 20) or not all(c.isalnum() or c in "-_" for c in code):
        errors.append("Room ID must be 2-20 characters (letters, digits, - or _).")
    if not (2 <= len(name) <= 80):
        errors.append("Room name must be 2-80 characters.")
    vals = {}
    for k, label, lo, hi in (("temp_min", "Min temperature", -40, 60), ("temp_max", "Max temperature", -40, 60),
                             ("hum_min", "Min humidity", 0, 100), ("hum_max", "Max humidity", 0, 100)):
        v, e = fnum(f, k, label, lo, hi, required=False)
        vals[k] = v
        if e:
            errors.append(e)
    given = [v is not None for v in vals.values()]
    if any(given) and not all(given):
        errors.append("Provide all four safe-range limits, or none.")
    elif all(given) and not errors:
        e = validate_range(vals["temp_min"], vals["temp_max"], vals["hum_min"], vals["hum_max"])
        if e:
            errors.append(e)
    interval, e = fnum(f, "expected_interval_seconds", "Expected reading interval", 1, 86400 * 7, required=False)
    if e:
        errors.append(e)
    q = StorageRoom.query.filter_by(owner_id=g.user.workspace_owner_id, code=code)
    if room is not None:
        q = q.filter(StorageRoom.id != room.id)
    if q.first():
        errors.append("You already have a room with that ID.")
    return errors, dict(code=code, name=name, description=f.get("description", "").strip()[:1000],
                        expected_interval_seconds=int(interval or 300), is_active=f.get("is_active", "on") == "on", **vals)


@bp.route("/rooms")
@login_required
def rooms():
    q = request.args.get("q", "").strip()
    query = StorageRoom.query.filter_by(owner_id=g.user.workspace_owner_id)
    if q:
        like = f"%{q}%"
        query = query.filter(db.or_(StorageRoom.name.ilike(like), StorageRoom.code.ilike(like)))
    health = {h["room"].id: h for h in monitoring.room_health(g.user.workspace_owner_id)}
    return render_template("rooms/rooms.html", rooms=query.order_by(StorageRoom.code).all(), health=health, q=q)


@bp.route("/rooms/new", methods=["GET", "POST"])
@write_required
def room_new():
    if request.method == "POST":
        errors, data = _room_form()
        if errors:
            for e in errors:
                flash(e, "danger")
            return render_template("rooms/add_room.html", room=None, form=request.form), 400
        r = StorageRoom(owner_id=g.user.workspace_owner_id, **data)
        db.session.add(r)
        audit("room_create", "StorageRoom", None, data["code"])
        db.session.commit()
        flash(f"Room {r.code} created.", "success")
        return redirect(url_for("core.room_detail", room_id=r.id))
    return render_template("rooms/add_room.html", room=None, form={"is_active": "on"})


@bp.route("/rooms/<int:room_id>/edit", methods=["GET", "POST"])
@write_required
def room_edit(room_id):
    room = owned_or_404(StorageRoom, room_id)
    if request.method == "POST":
        errors, data = _room_form(room)
        if errors:
            for e in errors:
                flash(e, "danger")
            return render_template("rooms/add_room.html", room=room, form=request.form), 400
        for k, v in data.items():
            setattr(room, k, v)
        audit("room_edit", "StorageRoom", room.id, room.code)
        db.session.commit()
        flash("Room updated.", "success")
        return redirect(url_for("core.room_detail", room_id=room.id))
    form = {c.name: getattr(room, c.name) for c in StorageRoom.__table__.columns}
    form["is_active"] = "on" if room.is_active else ""
    return render_template("rooms/add_room.html", room=room, form=form)


@bp.route("/rooms/<int:room_id>/delete", methods=["POST"])
@write_required
def room_delete(room_id):
    room = owned_or_404(StorageRoom, room_id)
    if (FoodBatch.query.filter_by(room_id=room.id).count()
            or BatchTransfer.query.filter(db.or_(BatchTransfer.from_room_id == room.id,
                                                 BatchTransfer.to_room_id == room.id)).count()):
        flash("This room has batches or batch-transfer history. Move or delete those first (or mark the room inactive).", "danger")
        return redirect(url_for("core.room_detail", room_id=room.id))
    ThresholdConfig.query.filter_by(room_id=room.id).delete()
    Alert.query.filter_by(room_id=room.id).delete()
    from database.models import (BreachState, MonitoringHeartbeat, SpoilagePrediction as SP)
    for model in (BreachState, MonitoringHeartbeat):
        model.query.filter_by(room_id=room.id).delete()
    MonitoringEvent.query.filter_by(room_id=room.id).delete()
    SP.query.filter_by(room_id=room.id).update({"room_id": None})
    audit("room_delete", "StorageRoom", room.id, room.code)
    db.session.delete(room)
    db.session.commit()
    flash("Room deleted.", "info")
    return redirect(url_for("core.rooms"))


@bp.route("/rooms/<int:room_id>")
@login_required
def room_detail(room_id):
    room = owned_or_404(StorageRoom, room_id)
    now = utcnow()
    health = [h for h in monitoring.room_health(g.user.workspace_owner_id, now) if h["room"].id == room.id][0]
    last = SensorReading.query.filter_by(room_id=room.id).order_by(SensorReading.recorded_at.desc()).first()
    batches = FoodBatch.query.filter_by(room_id=room.id, lifecycle="in_storage").all()
    thr = None
    if last and None not in (room.temp_min, room.temp_max, room.hum_min, room.hum_max):
        from modules.threshold_logic import check_range
        thr = {"temperature": check_range(last.temperature_c, room.temp_min, room.temp_max),
               "humidity": check_range(last.humidity_pct, room.hum_min, room.hum_max)}
    alerts = Alert.query.filter_by(room_id=room.id).order_by(Alert.last_seen.desc()).limit(8).all()
    recent = SensorReading.query.filter_by(room_id=room.id).order_by(SensorReading.recorded_at.desc()).limit(12).all()
    return render_template("rooms/room_details.html", room=room, health=health, last=last, thr=thr, batches=batches,
                           counts=analytics.status_counts(g.user.workspace_owner_id, room.id), alerts=alerts, recent=recent)


@bp.route("/api/rooms/<int:room_id>/series")
@login_required
def room_series(room_id):
    room = owned_or_404(StorageRoom, room_id)
    days = request.args.get("days", 7, type=int)
    start, end = analytics.parse_range(days if days in (1, 7, 30) else 7)
    data = analytics.climate_trend(g.user.workspace_owner_id, start, end, "day", room_id=room.id,
                                   source=request.args.get("source") or None)
    data["range_limits"] = {"temp": [room.temp_min, room.temp_max], "hum": [room.hum_min, room.hum_max]}
    return jsonify(data)


# ------------------------------------------------------------------ categories
def _cat_form(cat=None):
    f, errors = request.form, []
    name = f.get("name", "").strip()
    if not (2 <= len(name) <= 60):
        errors.append("Category name must be 2-60 characters.")
    vals = {}
    for k, label, lo, hi in (("temp_min", "Min temperature", -40, 60), ("temp_max", "Max temperature", -40, 60),
                             ("hum_min", "Min humidity", 0, 100), ("hum_max", "Max humidity", 0, 100)):
        v, e = fnum(f, k, label, lo, hi)
        vals[k] = v
        if e:
            errors.append(e)
    if not errors:
        e = validate_range(*vals.values())
        if e:
            errors.append(e)
    shelf, e = fnum(f, "reference_shelf_life_days", "Reference shelf life", 0, 3650, required=False)
    if e:
        errors.append(e)
    q = FoodCategory.query.filter(FoodCategory.owner_id == g.user.workspace_owner_id, db.func.lower(FoodCategory.name) == name.lower())
    if cat is not None:
        q = q.filter(FoodCategory.id != cat.id)
    if q.first():
        errors.append("A category with that name already exists.")
    return errors, dict(name=name, notes=f.get("notes", "").strip()[:500],
                        reference_shelf_life_days=int(shelf) if shelf is not None else None, **vals)


@bp.route("/categories", methods=["GET", "POST"])
@login_required
def categories():
    rooms_ = (StorageRoom.query.filter_by(owner_id=g.user.workspace_owner_id, is_active=True)
              .order_by(StorageRoom.code).all())
    if request.method == "POST":
        if not g.user.can_write:
            return redirect(url_for("core.categories"))
        errors, data = _cat_form()
        create_initial_batch = request.form.get("create_initial_batch") == "on"
        initial_batch = None
        if create_initial_batch:
            room_id_raw = (request.form.get("initial_room_id") or "").strip()
            if room_id_raw:
                try:
                    room_id = int(room_id_raw)
                except ValueError:
                    room_id = 0
                room = next((r for r in rooms_ if r.id == room_id), None)
                if room is None:
                    errors.append("Choose a valid active storage room for the initial batch.")
            elif rooms_:
                room = rooms_[0]
            else:
                room = None
                errors.append("Add an active storage room before creating an initial batch.")

            quantity, e = fnum(request.form, "initial_quantity", "Initial quantity", 0.0001, 1_000_000,
                               required=False)
            if e:
                errors.append(e)
            unit = (request.form.get("initial_unit") or "").strip() or "kg"
            if unit not in UNITS:
                errors.append("Choose a valid unit for the initial batch.")
            initial_batch = {"room": room, "quantity": quantity if quantity is not None else 1.0, "unit": unit}
        if errors:
            for e in errors:
                flash(e, "danger")
        else:
            try:
                cat = FoodCategory(owner_id=g.user.workspace_owner_id, **data)
                db.session.add(cat)
                if initial_batch:
                    db.session.flush()
                    item = FoodItem(owner_id=g.user.workspace_owner_id, name=data["name"], category_id=cat.id)
                    db.session.add(item)
                    db.session.flush()
                    batch = FoodBatch(
                        owner_id=g.user.workspace_owner_id,
                        batch_code=next_batch_code(g.user.workspace_owner_id),
                        item_id=item.id,
                        room_id=initial_batch["room"].id,
                        quantity=initial_batch["quantity"],
                        unit=initial_batch["unit"],
                        storage_date=utcnow().date(),
                        expiry_date=None,
                    )
                    db.session.add(batch)
                    db.session.flush()
                    db.session.add(BatchTransfer(batch_id=batch.id, from_room_id=None, to_room_id=batch.room_id,
                                                 user_id=g.user.id, note="Initial storage"))
                    audit("category_create", "FoodCategory", cat.id, data["name"])
                    audit("batch_create", "FoodBatch", batch.id, batch.batch_code)
                else:
                    audit("category_create", "FoodCategory", None, data["name"])
                db.session.commit()
            except IntegrityError:
                db.session.rollback()
                flash("Could not save: a category or batch ID is already in use.", "danger")
            except SQLAlchemyError:
                db.session.rollback()
                current_app.logger.exception("Could not save food category and initial batch")
                flash("Could not save the category and initial batch. Please try again.", "danger")
            else:
                flash("Category and initial batch added." if initial_batch else "Category added.", "success")
                return redirect(url_for("core.categories"))
    cats = FoodCategory.query.filter_by(owner_id=g.user.workspace_owner_id).order_by(FoodCategory.name).all()
    counts = {c.id: FoodItem.query.filter_by(category_id=c.id).count() for c in cats}
    return render_template("categories.html", cats=cats, counts=counts, rooms=rooms_, units=UNITS,
                           form=request.form if request.method == "POST" else {})


@bp.route("/categories/<int:cat_id>/edit", methods=["POST"])
@write_required
def category_edit(cat_id):
    cat = owned_or_404(FoodCategory, cat_id)
    errors, data = _cat_form(cat)
    if errors:
        for e in errors:
            flash(e, "danger")
    else:
        for k, v in data.items():
            setattr(cat, k, v)
        audit("category_edit", "FoodCategory", cat.id, cat.name)
        db.session.commit()
        flash("Category updated. Existing threshold overrides are unchanged.", "success")
    return redirect(url_for("core.categories"))


@bp.route("/categories/<int:cat_id>/delete", methods=["POST"])
@write_required
def category_delete(cat_id):
    cat = owned_or_404(FoodCategory, cat_id)
    linked_items = FoodItem.query.filter_by(owner_id=g.user.workspace_owner_id, category_id=cat.id).all()
    used_items = [item for item in linked_items if FoodBatch.query.filter_by(item_id=item.id).count() > 0]
    thresholds = ThresholdConfig.query.filter_by(owner_id=g.user.workspace_owner_id, category_id=cat.id).all()
    if used_items:
        names = ", ".join(sorted({item.name for item in used_items}))
        flash(f"This category is in use by batches/foods ({names}) and cannot be deleted.", "danger")
        return redirect(url_for("core.categories"))

    # Remove only orphaned food definitions and this category's active/inactive threshold configs.
    # Threshold history is intentionally retained.
    for item in linked_items:
        db.session.delete(item)
    for threshold in thresholds:
        db.session.delete(threshold)
    audit("category_delete", "FoodCategory", cat.id,
          f"{cat.name}; removed {len(linked_items)} orphan food(s), {len(thresholds)} threshold(s)")
    db.session.delete(cat)
    db.session.commit()
    flash("Category deleted. Orphaned foods and thresholds were cleaned up.", "info")
    return redirect(url_for("core.categories"))


# ------------------------------------------------------------------ inventory / batches
def _batch_form(batch=None):
    f, errors = request.form, []
    uid = g.user.workspace_owner_id
    name = f.get("food_name", "").strip()
    if not (2 <= len(name) <= 80):
        errors.append("Food name must be 2-80 characters.")
    cat = db.session.get(FoodCategory, f.get("category_id", type=int) or 0)
    if cat is None or cat.owner_id != uid:
        errors.append("Choose a valid food category.")
    room = db.session.get(StorageRoom, f.get("room_id", type=int) or 0)
    if room is None or room.owner_id != uid:
        errors.append("Choose a valid storage room.")
    qty, e = fnum(f, "quantity", "Quantity", 0.0001, 1_000_000)
    if e:
        errors.append(e)
    unit = f.get("unit", "kg")
    if unit not in UNITS:
        errors.append("Choose a valid unit.")
    try:
        sd = datetime.strptime(f.get("storage_date", ""), "%Y-%m-%d").date()
        if sd > utcnow().date():
            errors.append("Storage date cannot be in the future.")
    except ValueError:
        sd = None
        errors.append("Storage date is required (YYYY-MM-DD).")
    ex = None
    if f.get("expiry_date"):
        try:
            ex = datetime.strptime(f["expiry_date"], "%Y-%m-%d").date()
            if sd and ex < sd:
                errors.append("Expiry date cannot be before the storage date.")
        except ValueError:
            errors.append("Expiry date must be YYYY-MM-DD.")
    code = f.get("batch_code", "").strip()
    if code:
        if not (3 <= len(code) <= 40) or not all(c.isalnum() or c in "-_." for c in code):
            errors.append("Batch ID: 3-40 characters (letters, digits, - _ .).")
        q = FoodBatch.query.filter(db.func.lower(FoodBatch.batch_code) == code.lower())
        if batch is not None:
            q = q.filter(FoodBatch.id != batch.id)
        if q.first():
            errors.append("That batch ID is already in use.")
    return errors, dict(food_name=name, cat=cat, room=room, quantity=qty, unit=unit, storage_date=sd,
                        expiry_date=ex, batch_code=code)


@bp.route("/inventory")
@login_required
def inventory():
    a = request.args
    q = (FoodBatch.query.join(FoodItem).join(FoodCategory, FoodItem.category_id == FoodCategory.id)
         .join(StorageRoom, FoodBatch.room_id == StorageRoom.id).filter(FoodBatch.owner_id == g.user.workspace_owner_id))
    term = a.get("q", "").strip()
    if term:
        like = f"%{term}%"
        q = q.filter(db.or_(FoodBatch.batch_code.ilike(like), FoodItem.name.ilike(like)))
    if a.get("room_id", type=int):
        q = q.filter(FoodBatch.room_id == a.get("room_id", type=int))
    if a.get("category_id", type=int):
        q = q.filter(FoodItem.category_id == a.get("category_id", type=int))
    status = a.get("status", "")
    if status == "Unknown":
        q = q.filter(FoodBatch.effective_class.is_(None))
    elif status in ("Fresh", "At Risk", "Spoiled"):
        q = q.filter(FoodBatch.effective_class == status)
    life = a.get("lifecycle", "in_storage")
    if life in ("in_storage", "dispatched", "discarded"):
        q = q.filter(FoodBatch.lifecycle == life)
    sort = {"expiry": FoodBatch.expiry_date.asc(), "stored": FoodBatch.storage_date.desc(),
            "qty": FoodBatch.quantity.desc(), "name": FoodItem.name.asc(), "code": FoodBatch.batch_code.asc()}
    q = q.order_by(sort.get(a.get("sort", "expiry"), FoodBatch.expiry_date.asc()), FoodBatch.id.desc())
    page = db.paginate(q.statement, page=a.get("page", 1, type=int), per_page=_page_size(), error_out=False)
    today = utcnow().date()
    return render_template("inventory/inventory.html", page=page, today=today, args=a, days_to_expiry=days_to_expiry,
                           rooms=StorageRoom.query.filter_by(owner_id=g.user.workspace_owner_id).order_by(StorageRoom.code).all(),
                           cats=FoodCategory.query.filter_by(owner_id=g.user.workspace_owner_id).order_by(FoodCategory.name).all())


def _choices():
    return (StorageRoom.query.filter_by(owner_id=g.user.workspace_owner_id, is_active=True).order_by(StorageRoom.code).all(),
            FoodCategory.query.filter_by(owner_id=g.user.workspace_owner_id).order_by(FoodCategory.name).all())


@bp.route("/inventory/new", methods=["GET", "POST"])
@write_required
def batch_new():
    rooms_, cats = _choices()
    if request.method == "POST":
        errors, d = _batch_form()
        if errors:
            for e in errors:
                flash(e, "danger")
            return render_template("inventory/add_food.html", batch=None, form=request.form, rooms=rooms_, cats=cats, units=UNITS), 400
        item = FoodItem.query.filter(FoodItem.owner_id == g.user.workspace_owner_id, db.func.lower(FoodItem.name) == d["food_name"].lower(),
                                     FoodItem.category_id == d["cat"].id).first()
        if item is None:
            item = FoodItem(owner_id=g.user.workspace_owner_id, name=d["food_name"], category_id=d["cat"].id)
            db.session.add(item)
            db.session.flush()
        try:
            b = FoodBatch(owner_id=g.user.workspace_owner_id, batch_code=d["batch_code"] or next_batch_code(g.user.workspace_owner_id),
                          item_id=item.id, room_id=d["room"].id, quantity=d["quantity"], unit=d["unit"],
                          storage_date=d["storage_date"], expiry_date=d["expiry_date"])
            db.session.add(b)
            db.session.flush()
            db.session.add(BatchTransfer(batch_id=b.id, from_room_id=None, to_room_id=b.room_id, user_id=g.user.id,
                                         note="Initial storage"))
            audit("batch_create", "FoodBatch", b.id, b.batch_code)
            db.session.commit()
        except IntegrityError:
            db.session.rollback()
            flash("Could not save: the batch ID is already in use.", "danger")
            return render_template("inventory/add_food.html", batch=None, form=request.form, rooms=rooms_, cats=cats, units=UNITS), 400
        flash(f"Batch {b.batch_code} added.", "success")
        return redirect(url_for("core.batch_detail", batch_id=b.id))
    return render_template("inventory/add_food.html", batch=None, rooms=rooms_, cats=cats, units=UNITS,
                           form={"storage_date": utcnow().date().isoformat(), "unit": "kg"})


@bp.route("/inventory/<int:batch_id>/edit", methods=["GET", "POST"])
@write_required
def batch_edit(batch_id):
    b = owned_or_404(FoodBatch, batch_id)
    rooms_, cats = _choices()
    if request.method == "POST":
        errors, d = _batch_form(b)
        if errors:
            for e in errors:
                flash(e, "danger")
            return render_template("inventory/edit_food.html", batch=b, form=request.form, rooms=rooms_, cats=cats, units=UNITS), 400
        item = FoodItem.query.filter(FoodItem.owner_id == g.user.workspace_owner_id, db.func.lower(FoodItem.name) == d["food_name"].lower(),
                                     FoodItem.category_id == d["cat"].id).first()
        if item is None:
            item = FoodItem(owner_id=g.user.workspace_owner_id, name=d["food_name"], category_id=d["cat"].id)
            db.session.add(item)
            db.session.flush()
        if d["room"].id != b.room_id:
            db.session.add(BatchTransfer(batch_id=b.id, from_room_id=b.room_id, to_room_id=d["room"].id,
                                         user_id=g.user.id, note="Changed via edit form"))
        b.item_id, b.room_id, b.quantity, b.unit = item.id, d["room"].id, d["quantity"], d["unit"]
        b.storage_date, b.expiry_date = d["storage_date"], d["expiry_date"]
        if d["batch_code"]:
            b.batch_code = d["batch_code"]
        audit("batch_edit", "FoodBatch", b.id, b.batch_code)
        db.session.commit()
        flash("Batch updated.", "success")
        return redirect(url_for("core.batch_detail", batch_id=b.id))
    form = {"food_name": b.item.name, "category_id": b.item.category_id, "room_id": b.room_id, "quantity": b.quantity,
            "unit": b.unit, "storage_date": b.storage_date, "expiry_date": b.expiry_date or "", "batch_code": b.batch_code}
    return render_template("inventory/edit_food.html", batch=b, form=form, rooms=rooms_, cats=cats, units=UNITS)


@bp.route("/batches/<int:batch_id>/delete", methods=["POST"])
@write_required
def batch_delete(batch_id):
    b = owned_or_404(FoodBatch, batch_id)
    from database.models import ShelfLifePrediction, VerifiedOutcome
    Alert.query.filter_by(batch_id=b.id).delete()
    VerifiedOutcome.query.filter_by(batch_id=b.id).delete()
    ShelfLifePrediction.query.filter_by(batch_id=b.id).delete()
    MonitoringEvent.query.filter_by(batch_id=b.id).delete()
    audit("batch_delete", "FoodBatch", b.id, b.batch_code)
    db.session.delete(b)
    db.session.commit()
    flash("Batch deleted.", "info")
    return redirect(url_for("core.inventory"))


@bp.route("/batches/<int:batch_id>")
@login_required
def batch_detail(batch_id):
    b = owned_or_404(FoodBatch, batch_id)
    from modules.spoilage_prediction import build_features, shelf_life_for_batch
    built = build_features(b)
    sl = shelf_life_for_batch(b)
    db.session.rollback()          # shelf-life lookup may stage a row; page views must not persist it
    return render_template("inventory/batch_details.html", batch=b, preds=b.predictions[:10], built=built, sl=sl,
                           timeline=monitoring.timeline(g.user.workspace_owner_id, batch_id=b.id, since=utcnow() - timedelta(days=60), limit=60),
                           alerts=Alert.query.filter_by(batch_id=b.id).order_by(Alert.last_seen.desc()).limit(8).all(),
                           rooms=StorageRoom.query.filter_by(owner_id=g.user.workspace_owner_id, is_active=True).all(),
                           days_left=days_to_expiry(b.expiry_date, utcnow().date()))


@bp.route("/batches/<int:batch_id>/transfer", methods=["POST"])
@write_required
def batch_transfer(batch_id):
    b = owned_or_404(FoodBatch, batch_id)
    room = db.session.get(StorageRoom, request.form.get("room_id", type=int) or 0)
    if room is None or room.owner_id != g.user.workspace_owner_id or not room.is_active:
        flash("Choose a valid, active destination room.", "danger")
    elif room.id == b.room_id:
        flash("The batch is already in that room.", "warning")
    elif b.lifecycle != "in_storage":
        flash("Only batches in storage can be moved.", "danger")
    else:
        old = b.room
        db.session.add(BatchTransfer(batch_id=b.id, from_room_id=old.id, to_room_id=room.id, user_id=g.user.id,
                                     note=request.form.get("note", "")[:200]))
        b.room_id = room.id
        db.session.add(MonitoringEvent(owner_id=g.user.workspace_owner_id, room_id=room.id, batch_id=b.id, event_type="transfer",
                                       message=f"Batch {b.batch_code} moved {old.name} → {room.name}"))
        audit("batch_transfer", "FoodBatch", b.id, f"{old.code}->{room.code}")
        db.session.commit()
        flash(f"Batch moved to {room.name}.", "success")
    return redirect(url_for("core.batch_detail", batch_id=b.id))


@bp.route("/batches/<int:batch_id>/lifecycle", methods=["POST"])
@write_required
def batch_lifecycle(batch_id):
    b = owned_or_404(FoodBatch, batch_id)
    new = request.form.get("lifecycle")
    if new not in ("in_storage", "dispatched", "discarded"):
        flash("Invalid status.", "danger")
    else:
        b.lifecycle, b.lifecycle_at = new, utcnow()
        b.lifecycle_note = request.form.get("note", "")[:200]
        audit("batch_lifecycle", "FoodBatch", b.id, new)
        db.session.commit()
        flash(f"Batch marked {new.replace('_', ' ')}.", "success")
    return redirect(url_for("core.batch_detail", batch_id=b.id))


@bp.route("/inventory/fefo")
@login_required
def fefo():
    return redirect(url_for("core.inventory"))

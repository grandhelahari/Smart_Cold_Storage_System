import json

from flask import Blueprint, flash, g, jsonify, redirect, render_template, request, url_for

from database.models import (FoodCategory, SensorReading, SimulatorRun, SpoilagePrediction, StorageRoom,
                             WhatIfScenario, utcnow)
from extensions import db
from modules import simulation as sim
from modules.authentication import audit, fnum, login_required, owned_or_404, write_required
from modules.reference_data import SCENARIOS
from modules.simulation_engine import QUALITY_TESTS
from modules.what_if_simulator import run_what_if

bp = Blueprint("simulation", __name__)


def _run_dict(r: SimulatorRun):
    return {"id": r.id, "uid": r.run_uid, "name": r.name, "scenario": r.scenario, "status": r.status,
            "ticks_done": r.ticks_done, "planned_ticks": r.planned_ticks, "readings": r.readings_generated,
            "seed": r.seed, "interval": r.interval_seconds,
            "last_reading_at": r.last_reading_at.isoformat() if r.last_reading_at else None,
            "source": "simulated"}


@bp.route("/simulator")
@login_required
def simulator():
    uid = g.user.workspace_owner_id
    runs = SimulatorRun.query.filter_by(owner_id=uid).order_by(SimulatorRun.id.desc()).limit(5).all()
    return render_template("simulation/multi_room_simulator.html", active=sim.active_run(uid), runs=runs,
                           scenarios=SCENARIOS, quality_tests=QUALITY_TESTS,
                           rooms=StorageRoom.query.filter_by(owner_id=uid, is_active=True).order_by(StorageRoom.code).all())


@bp.route("/simulator/start", methods=["POST"])
@write_required
def simulator_start():
    f = request.form
    errors = []
    room_ids = [int(x) for x in f.getlist("room_ids") if x.isdigit()]
    interval, e = fnum(f, "interval", "Interval (seconds)", 0.05, 86400)
    errors += [e] if e else []
    duration, e = fnum(f, "duration", "Duration (seconds)", 1, 30 * 86400)
    errors += [e] if e else []
    seed = f.get("seed", type=int)
    if seed is None:
        seed = int(utcnow().timestamp()) % 1_000_000
    tests = [t for t in f.getlist("quality_tests") if t in QUALITY_TESTS]
    if errors:
        for er in errors:
            flash(er, "danger")
        return redirect(url_for("simulation.simulator"))
    try:
        run = sim.start_run(g.user.workspace_owner_id, room_ids, f.get("scenario", ""), seed, interval, duration, tests,
                            f.get("name", "").strip(), g.user)
        flash(f"Simulation {run.run_uid} started - all generated readings are labelled SIMULATED.", "success")
    except ValueError as ex:
        db.session.rollback()
        flash(str(ex), "danger")
    return redirect(url_for("simulation.simulator"))


@bp.route("/simulator/<int:run_id>/<action>", methods=["POST"])
@write_required
def simulator_control(run_id, action):
    run = owned_or_404(SimulatorRun, run_id)
    fn = {"pause": sim.pause_run, "resume": sim.resume_run, "stop": sim.stop_run}.get(action)
    if fn is None:
        return jsonify(error="Unknown action"), 400
    try:
        fn(run, g.user)
        db.session.commit()
        msg = {"pause": "paused", "resume": "resumed", "stop": "stopped"}[action]
        if request.accept_mimetypes.best == "application/json":
            return jsonify(_run_dict(run))
        flash(f"Simulation {msg}.", "success")
    except ValueError as ex:
        db.session.rollback()
        if request.accept_mimetypes.best == "application/json":
            return jsonify(error=str(ex)), 400
        flash(str(ex), "danger")
    return redirect(url_for("simulation.simulator"))


@bp.route("/api/simulator/status")
@login_required
def simulator_status():
    run = sim.active_run(g.user.workspace_owner_id)
    if run is None:
        last = SimulatorRun.query.filter_by(owner_id=g.user.workspace_owner_id).order_by(SimulatorRun.id.desc()).first()
        return jsonify({"active": None, "last": _run_dict(last) if last else None})
    return jsonify({"active": _run_dict(run)})


@bp.route("/simulator/history")
@login_required
def simulator_history():
    a = request.args
    q = SimulatorRun.query.filter_by(owner_id=g.user.workspace_owner_id)
    if a.get("scenario"):
        q = q.filter_by(scenario=a["scenario"])
    if a.get("status"):
        q = q.filter_by(status=a["status"])
    page = db.paginate(q.order_by(SimulatorRun.id.desc()).statement, page=a.get("page", 1, type=int),
                       per_page=int(g.user.prefs.get("page_size", 15)), error_out=False)
    return render_template("simulation/simulator_history.html", page=page, args=a, scenarios=SCENARIOS,
                           loads=SimulatorRun.loads)


@bp.route("/simulator/runs/<int:run_id>")
@login_required
def simulator_run_detail(run_id):
    run = owned_or_404(SimulatorRun, run_id)
    readings = (SensorReading.query.filter_by(simulator_run_id=run.id).order_by(SensorReading.recorded_at.desc())
                .limit(60).all())
    rooms = StorageRoom.query.filter(StorageRoom.id.in_(run.loads(run.room_ids_json, []))).all()
    return render_template("simulation/run_detail.html", run=run, readings=readings, rooms=rooms,
                           tests=run.loads(run.quality_tests_json, []))


@bp.route("/simulator/runs/<int:run_id>/delete", methods=["POST"])
@write_required
def simulator_run_delete(run_id):
    run = owned_or_404(SimulatorRun, run_id)
    if run.status in ("running", "paused"):
        flash("Stop the simulation before deleting its run.", "danger")
        return redirect(url_for("simulation.simulator_run_detail", run_id=run.id))

    run_uid = run.run_uid
    run_readings = SensorReading.query.filter_by(owner_id=run.owner_id, simulator_run_id=run.id)
    reading_ids = db.select(SensorReading.id).where(
        SensorReading.owner_id == run.owner_id, SensorReading.simulator_run_id == run.id)
    SpoilagePrediction.query.filter(SpoilagePrediction.reading_id.in_(reading_ids)).update(
        {"reading_id": None}, synchronize_session=False)
    run_readings.delete(synchronize_session=False)
    audit("simulator_run_delete", "SimulatorRun", run.id, run_uid)
    db.session.delete(run)
    db.session.commit()
    flash(f"Simulation {run_uid} and its simulated readings were deleted.", "info")
    return redirect(url_for("simulation.simulator"))


# ------------------------------------------------------------------ What-If
@bp.route("/what-if", methods=["GET", "POST"])
@login_required
def what_if():
    uid = g.user.workspace_owner_id
    cats = FoodCategory.query.filter_by(owner_id=uid).order_by(FoodCategory.name).all()
    rooms = StorageRoom.query.filter_by(owner_id=uid).order_by(StorageRoom.code).all()
    result, form = None, request.form if request.method == "POST" else {}
    if request.method == "POST":
        f, errors = request.form, []
        cat = db.session.get(FoodCategory, f.get("category_id", type=int) or 0)
        if cat is None or cat.owner_id != uid:
            errors.append("Choose a valid category.")
        room = None
        if f.get("room_id"):
            room = db.session.get(StorageRoom, f.get("room_id", type=int) or 0)
            if room is None or room.owner_id != uid:
                errors.append("Choose a valid room.")
        t, e = fnum(f, "temperature", "Temperature", -40, 60)
        errors += [e] if e else []
        h, e = fnum(f, "humidity", "Humidity", 0, 100)
        errors += [e] if e else []
        hrs, e = fnum(f, "hours", "Storage duration (hours)", 0.1, 24 * 365)
        errors += [e] if e else []
        if errors:
            for er in errors:
                flash(er, "danger")
        else:
            result = run_what_if(uid, cat, room, t, h, hrs, utcnow())
            if f.get("save") == "1" and g.user.can_write:
                name = (f.get("name") or "").strip() or f"{cat.name} {t}°C/{h}% for {hrs}h"
                db.session.add(WhatIfScenario(owner_id=uid, name=name[:100],
                                              inputs_json=json.dumps(result["inputs"], default=str),
                                              outputs_json=json.dumps({k: result.get(k) for k in
                                                                       ("status", "scenario", "current", "influence", "range")},
                                                                      default=str)))
                audit("whatif_save", "WhatIfScenario", None, name)
                db.session.commit()
                flash("Scenario saved separately from your inventory and monitoring records.", "success")
    saved = WhatIfScenario.query.filter_by(owner_id=uid).order_by(WhatIfScenario.created_at.desc()).limit(15).all()
    return render_template("simulation/what_if_simulator.html", cats=cats, rooms=rooms, result=result, form=form,
                           saved=saved, loads=WhatIfScenario.loads)


@bp.route("/what-if/<int:sid>/delete", methods=["POST"])
@write_required
def what_if_delete(sid):
    s = owned_or_404(WhatIfScenario, sid)
    db.session.delete(s)
    db.session.commit()
    flash("Saved scenario deleted.", "info")
    return redirect(url_for("simulation.what_if"))

"""Simulator runtime: Start / Pause / Resume / Stop with safe worker lifecycle.
Everything generated here is stored with source_type='simulated' - it is never real sensor data."""
from __future__ import annotations

import logging
import threading
from collections import Counter
from datetime import datetime, timedelta

from flask import current_app

from database.models import FoodBatch, MonitoringEvent, SimulatorRun, StorageRoom, utcnow
from extensions import db
from modules import alert_management as am
from modules import monitoring
from modules.authentication import audit
from modules.simulation_engine import SCENARIO_NAMES, generate_series
from modules.spoilage_prediction import predict_room

log = logging.getLogger(__name__)
_WORKERS: dict[int, "Worker"] = {}
_LOCK = threading.Lock()
MAX_TICKS, MAX_READINGS = 5000, 25000
DEFAULT_RANGE = (2.0, 6.0, 70.0, 90.0)


def room_spec(room: StorageRoom) -> dict:
    """Set-point range the simulator generates around: the room's own safe range, else the most
    common stored category's range, else a documented default."""
    if None not in (room.temp_min, room.temp_max, room.hum_min, room.hum_max):
        return {"key": room.id, "temp_min": room.temp_min, "temp_max": room.temp_max,
                "hum_min": room.hum_min, "hum_max": room.hum_max, "range_source": "room safe range"}
    cats = Counter(b.item.category for b in FoodBatch.query.filter_by(room_id=room.id, lifecycle="in_storage"))
    if cats:
        c = cats.most_common(1)[0][0]
        return {"key": room.id, "temp_min": c.temp_min, "temp_max": c.temp_max, "hum_min": c.hum_min,
                "hum_max": c.hum_max, "range_source": f"category '{c.name}'"}
    t = DEFAULT_RANGE
    return {"key": room.id, "temp_min": t[0], "temp_max": t[1], "hum_min": t[2], "hum_max": t[3],
            "range_source": "generic default"}


def _validate(owner_id, room_ids, scenario, interval, duration, seed):
    if scenario not in SCENARIO_NAMES:
        raise ValueError("Unknown scenario.")
    if not (0.05 <= interval <= 86400):
        raise ValueError("Interval must be between 0.05 s and 24 h.")
    if not (interval <= duration <= 30 * 86400):
        raise ValueError("Duration must be at least one interval and at most 30 days.")
    if not (0 <= seed <= 2**31 - 1):
        raise ValueError("Seed must be an integer between 0 and 2147483647.")
    if not room_ids:
        raise ValueError("Select at least one room.")
    rooms = StorageRoom.query.filter(StorageRoom.owner_id == owner_id, StorageRoom.is_active.is_(True),
                                     StorageRoom.id.in_(room_ids)).all()
    if len(rooms) != len(set(room_ids)):
        raise ValueError("One or more rooms are invalid.")
    ticks = max(1, int(duration // interval))
    if ticks > MAX_TICKS or ticks * len(rooms) > MAX_READINGS:
        raise ValueError(f"Too many readings requested (limit {MAX_TICKS} ticks / {MAX_READINGS} readings).")
    return rooms, ticks


def active_run(owner_id: int):
    return SimulatorRun.query.filter(SimulatorRun.owner_id == owner_id,
                                     SimulatorRun.status.in_(("running", "paused"))).first()


def _new_run(owner_id, rooms, scenario, seed, interval, duration, ticks, tests, name, specs):
    run = SimulatorRun(owner_id=owner_id, name=name[:80], scenario=scenario, seed=seed, interval_seconds=interval,
                       duration_seconds=duration, planned_ticks=ticks, quality_tests_json=SimulatorRun.dumps(tests),
                       room_ids_json=SimulatorRun.dumps([r.id for r in rooms]), status="running")
    db.session.add(run)
    db.session.flush()
    db.session.add(MonitoringEvent(owner_id=owner_id, event_type="simulator_start", severity="info",
                                   source_type="simulated",
                                   message=f"Simulator run {run.run_uid} started: '{scenario}', seed {seed}, "
                                           f"{len(rooms)} room(s), interval {interval}s (SIMULATED data)"))
    return run


def emit_tick(run: SimulatorRun, tick: int, rows: list[dict], when: datetime | None = None,
              predict_every: int = 5) -> int:
    """Persist one tick of simulated readings (one per room). Used by the worker and by tests."""
    n = 0
    for r in rows:
        room = db.session.get(StorageRoom, r["room_key"])
        if room is None or room.owner_id != run.owner_id:
            continue
        monitoring.ingest_reading(run.owner_id, room, r["temperature_c"], r["humidity_pct"],
                                  when or r.get("recorded_at") or utcnow(), "simulated", simulator_run_id=run.id,
                                  scenario=run.scenario, quality_flag=r.get("quality_flag"))
        n += 1
    run.ticks_done = max(run.ticks_done or 0, tick + 1)
    run.readings_generated = (run.readings_generated or 0) + n
    run.last_reading_at = when or utcnow()
    if predict_every and (tick + 1) % predict_every == 0:
        for rid in run.loads(run.room_ids_json, []):
            predict_room(run.owner_id, rid, now=when)
        am.run_escalations(run.owner_id, now=when)
    return n


class Worker(threading.Thread):
    def __init__(self, app, run_id, by_tick, interval, ticks):
        super().__init__(daemon=True, name=f"sim-{run_id}")
        self.app, self.run_id, self.by_tick, self.interval, self.ticks = app, run_id, by_tick, interval, ticks
        self.run_gate = threading.Event()
        self.run_gate.set()
        self.stop_flag = threading.Event()

    def run(self):
        try:
            with self.app.app_context():
                for tick in range(self.ticks):
                    while not self.run_gate.is_set() and not self.stop_flag.is_set():
                        self.run_gate.wait(0.2)
                    if self.stop_flag.is_set():
                        break
                    run = db.session.get(SimulatorRun, self.run_id)
                    if run is None or run.status == "stopped":
                        break
                    try:
                        emit_tick(run, tick, self.by_tick.get(tick, []), when=utcnow())
                        db.session.commit()
                    except Exception:
                        db.session.rollback()
                        log.exception("simulator tick failed")
                    self.stop_flag.wait(self.interval)
                run = db.session.get(SimulatorRun, self.run_id)
                if run and run.status in ("running", "paused") and not self.stop_flag.is_set():
                    run.status, run.ended_at = "completed", utcnow()
                    db.session.add(MonitoringEvent(owner_id=run.owner_id, event_type="simulator_end",
                                                   severity="info", source_type="simulated",
                                                   message=f"Simulator run {run.run_uid} completed "
                                                           f"({run.readings_generated} simulated readings)"))
                    db.session.commit()
        finally:
            with _LOCK:
                _WORKERS.pop(self.run_id, None)
            db.session.remove()


def start_run(owner_id, room_ids, scenario, seed, interval, duration, quality_tests, name, user,
              spawn_worker: bool = True) -> SimulatorRun:
    with _LOCK:
        cur = active_run(owner_id)
        if cur is not None:
            if cur.id in _WORKERS and _WORKERS[cur.id].is_alive():
                raise ValueError(f"Run {cur.run_uid} is still {cur.status}. Stop it before starting a new run.")
            cur.status, cur.ended_at = "stopped", utcnow()      # orphan from an earlier process
            audit("simulator_orphan_closed", "SimulatorRun", cur.id, "Closed orphaned run after restart", user=user)
        rooms, ticks = _validate(owner_id, room_ids, scenario, interval, duration, seed)
        specs = [room_spec(r) for r in rooms]
        run = _new_run(owner_id, rooms, scenario, seed, interval, duration, ticks, quality_tests, name, specs)
        run.name = name or f"{scenario} (seed {seed})"
        series = generate_series(specs, scenario, seed, ticks, utcnow(), interval, quality_tests)
        by_tick: dict[int, list] = {}
        for r in series:
            by_tick.setdefault(r["tick"], []).append(r)
        audit("simulator_start", "SimulatorRun", run.id, f"{scenario}, seed {seed}", user=user)
        db.session.commit()
        if spawn_worker:
            w = Worker(current_app._get_current_object(), run.id, by_tick, interval, ticks)
            _WORKERS[run.id] = w
            w.start()
        else:
            run._by_tick = by_tick        # tests drive ticks synchronously
    return run


def _control(run: SimulatorRun, action: str, user):
    w = _WORKERS.get(run.id)
    now = utcnow()
    if action == "pause":
        if run.status != "running":
            raise ValueError("Only a running simulation can be paused.")
        run.status = "paused"
        w and w.run_gate.clear()
    elif action == "resume":
        if run.status != "paused":
            raise ValueError("Only a paused simulation can be resumed.")
        run.status = "running"
        w and w.run_gate.set()
    elif action == "stop":
        if run.status not in ("running", "paused"):
            raise ValueError("This simulation is not active.")
        run.status, run.ended_at = "stopped", now
        if w:
            w.stop_flag.set()
            w.run_gate.set()
    db.session.add(MonitoringEvent(owner_id=run.owner_id, event_type=f"simulator_{action}", severity="info",
                                   source_type="simulated", message=f"Simulator run {run.run_uid}: {action}"))
    audit(f"simulator_{action}", "SimulatorRun", run.id, run.run_uid, user=user)


pause_run = lambda run, user: _control(run, "pause", user)      # noqa: E731
resume_run = lambda run, user: _control(run, "resume", user)    # noqa: E731
stop_run = lambda run, user: _control(run, "stop", user)        # noqa: E731


def backfill_run(owner_id, room_ids, scenario, seed, ticks, interval, user, end: datetime | None = None,
                 quality_tests=None, name="", predict_every=0) -> SimulatorRun:
    """Synchronously generate a completed run of PAST simulated readings (used by the demo seeder
    and tests). Same labelling as a live run: source_type='simulated' + run metadata."""
    duration = ticks * interval
    rooms, ticks = _validate(owner_id, room_ids, scenario, interval, duration, seed)
    end = end or utcnow()
    start = end - timedelta(seconds=ticks * interval)
    specs = [room_spec(r) for r in rooms]
    run = _new_run(owner_id, rooms, scenario, seed, interval, duration, ticks, quality_tests or [],
                   name or f"{scenario} (backfill, seed {seed})", specs)
    by_tick: dict[int, list] = {}
    for r in generate_series(specs, scenario, seed, ticks, start, interval, quality_tests):
        by_tick.setdefault(r["tick"], []).append(r)
    for tick in range(ticks):
        emit_tick(run, tick, by_tick.get(tick, []), when=None, predict_every=predict_every)
    run.status, run.ended_at, run.started_at = "completed", end, start
    audit("simulator_backfill", "SimulatorRun", run.id, f"{scenario} seed {seed}", user=user)
    return run

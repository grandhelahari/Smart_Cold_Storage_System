"""Integration tests (Flask test client + SQLite in a temp dir).
Run with:  pytest -q"""
from datetime import datetime, timedelta
from io import BytesIO

import pytest

from app import create_app
from config import TestConfig, _database_uri
from database.models import (Alert, FoodBatch, SensorReading, SimulatorRun, SpoilagePrediction, StorageRoom,
                             User, WhatIfScenario, utcnow)
from extensions import db


@pytest.mark.parametrize(
    ("database_url", "expected"),
    [
        ("postgres://db.example/app", "postgresql+psycopg://db.example/app"),
        ("postgresql://db.example/app", "postgresql+psycopg://db.example/app"),
        ("sqlite:///local.db", "sqlite:///local.db"),
    ],
)
def test_database_uri_supports_railway_postgres(monkeypatch, database_url, expected):
    monkeypatch.setenv("DATABASE_URL", database_url)
    assert _database_uri() == expected


def test_sqlite_database_parent_is_created(tmp_path):
    database_path = tmp_path / "new" / "nested" / "cold_storage.db"

    class Cfg(TestConfig):
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{database_path}"
        UPLOAD_DIR = tmp_path / "raw"
        PROCESSED_DIR = tmp_path / "processed"
        MODEL_DIR = tmp_path / "models"
        QR_DIR = tmp_path / "qr"
        REPORT_DIR = tmp_path / "reports"

    create_app(Cfg)
    assert database_path.is_file()


def test_dashboard_seven_day_chart_has_exactly_seven_labels(client, app, monkeypatch):
    from modules import analytics

    fixed_now = datetime(2027, 1, 7, 12, 0, 0)
    monkeypatch.setattr(analytics, "utcnow", lambda: fixed_now)
    add_room(client)

    with app.app_context():
        room = StorageRoom.query.first()
        owner_id = room.owner_id
        for days_ago in range(6, -1, -1):
            db.session.add(SensorReading(
                owner_id=owner_id,
                room_id=room.id,
                recorded_at=fixed_now - timedelta(days=days_ago),
                temperature_c=2.0,
                humidity_pct=85.0,
                source_type="manual",
            ))
        db.session.commit()

    response = client.get("/api/dashboard/charts?days=7&source=manual")
    assert response.status_code == 200
    data = response.get_json()
    assert len(data["climate"]["labels"]) == 7
    assert data["range"]["days"] == 7


@pytest.fixture()
def app(tmp_path):
    class Cfg(TestConfig):
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmp_path / 't.db'}"
        UPLOAD_DIR = tmp_path / "raw"
        PROCESSED_DIR = tmp_path / "processed"
        MODEL_DIR = tmp_path / "models"
        QR_DIR = tmp_path / "qr"
        REPORT_DIR = tmp_path / "rep"
    a = create_app(Cfg)
    yield a


def register(client, name="alice", email="alice@example.com", pw="Passw0rdX"):
    return client.post("/register", data={"username": name, "email": email, "password": pw, "confirm": pw},
                       follow_redirects=True)


@pytest.fixture()
def client(app):
    c = app.test_client()
    register(c)
    return c


def add_room(client, code="CR-01"):
    return client.post("/rooms/new", data={"code": code, "name": "Chiller " + code, "temp_min": "0", "temp_max": "4",
                                           "hum_min": "80", "hum_max": "90", "expected_interval_seconds": "300",
                                           "is_active": "on"}, follow_redirects=True)


def add_batch(client, app, room_code="CR-01", food="Whole Milk"):
    from database.models import FoodCategory
    with app.app_context():
        cat = FoodCategory.query.filter_by(name="Dairy").first()
        room = StorageRoom.query.filter_by(code=room_code).first()
        cid, rid = cat.id, room.id
    return client.post("/inventory/new", data={"food_name": food, "category_id": cid, "room_id": rid, "quantity": "10",
                                               "unit": "kg", "storage_date": (utcnow() - timedelta(days=1)).date().isoformat(),
                                               "expiry_date": (utcnow() + timedelta(days=5)).date().isoformat()},
                       follow_redirects=True)


# ---------------------------------------------------------------- authentication
def test_pages_require_login(app):
    c = app.test_client()
    for url in ("/dashboard", "/rooms", "/inventory", "/alerts", "/reports", "/models", "/settings"):
        r = c.get(url)
        assert r.status_code == 302 and "/login" in r.headers["Location"]


def test_register_login_logout_and_password_rules(app):
    c = app.test_client()
    assert b"at least 8" in c.post("/register", data={"username": "bob", "email": "b@x.io", "password": "short",
                                                      "confirm": "short"}).data
    assert register(c, "bob", "b@x.io").status_code == 200
    assert c.post("/logout", follow_redirects=True).status_code == 200
    assert c.get("/dashboard").status_code == 302
    bad = c.post("/login", data={"identifier": "bob", "password": "wrong"})
    assert bad.status_code == 401
    ok = c.post("/login", data={"identifier": "b@x.io", "password": "Passw0rdX"})
    assert ok.status_code == 302
    with app.app_context():
        u = User.query.filter_by(username="bob").first()
        assert u.password_hash != "Passw0rdX" and u.check_password("Passw0rdX")


def test_workspace_owner_can_add_member(client, app):
    response = client.post("/settings/workspace/users", data={
        "username": "operator1",
        "email": "operator1@example.com",
        "password": "Passw0rdX",
        "role": "operator",
    }, follow_redirects=True)
    assert response.status_code == 200
    with app.app_context():
        owner = User.query.filter_by(username="alice").first()
        member = User.query.filter_by(username="operator1").first()
        assert member is not None
        assert member.workspace_id == owner.id
        assert member.workspace_owner_id == owner.id


def test_login_blocks_open_redirect(app):
    c = app.test_client()
    register(c)
    c.post("/logout")
    r = c.post("/login?next=//evil.example", data={"identifier": "alice", "password": "Passw0rdX"})
    assert r.headers["Location"].startswith("/") and "evil" not in r.headers["Location"]


def test_login_throttling(app):
    c = app.test_client()
    register(c)
    c.post("/logout")
    codes = [c.post("/login", data={"identifier": "alice", "password": "nope"}).status_code for _ in range(7)]
    assert 429 in codes


def test_csrf_enforced_when_enabled(tmp_path):
    class Cfg(TestConfig):
        SQLALCHEMY_DATABASE_URI = f"sqlite:///{tmp_path / 'c.db'}"
        WTF_CSRF_ENABLED = True
        UPLOAD_DIR, PROCESSED_DIR, MODEL_DIR = tmp_path / "a", tmp_path / "b", tmp_path / "c"
        QR_DIR, REPORT_DIR = tmp_path / "d", tmp_path / "e"
    c = create_app(Cfg).test_client()
    assert c.post("/register", data={"username": "x1x", "email": "x@x.io", "password": "Passw0rdX",
                                     "confirm": "Passw0rdX"}).status_code == 400


# ---------------------------------------------------------------- inventory + isolation
def test_room_and_batch_crud_with_validation(client, app):
    assert b"CR-01" in add_room(client).data
    assert b"already have a room" in add_room(client).data
    assert b"added" in add_batch(client, app).data
    bad = client.post("/inventory/new", data={"food_name": "x", "category_id": "999", "room_id": "999", "quantity": "-1",
                                              "unit": "kg", "storage_date": "2999-01-01"})
    assert bad.status_code == 400
    with app.app_context():
        b = FoodBatch.query.first()
        assert b.batch_code and b.qr_token and len(b.transfers) == 1
        bid = b.id
    assert client.get(f"/batches/{bid}").status_code == 200
    assert client.get("/inventory?q=milk&status=Unknown").status_code == 200
    assert client.get(f"/qr/{bid}.png").mimetype == "image/png"


def test_expired_fresh_batch_is_spoiled_in_inventory_and_predictions(client, app):
    add_room(client)
    add_batch(client, app)
    with app.app_context():
        batch = FoodBatch.query.first()
        batch.expiry_date = (utcnow() - timedelta(days=1)).date()
        batch.latest_class = "Fresh"
        db.session.add(SpoilagePrediction(owner_id=batch.owner_id, batch_id=batch.id, room_id=batch.room_id,
                                          status="ok", predicted_class="Fresh"))
        db.session.commit()

    inventory = client.get("/inventory").data
    assert b'b-spoiled">Spoiled' in inventory
    assert b"Whole Milk" not in client.get("/inventory?status=Fresh").data
    assert b"Whole Milk" in client.get("/inventory?status=Spoiled").data

    predictions = client.get("/predictions").data
    assert b'b-spoiled">Spoiled' in predictions
    assert b"Labelled expiry has passed" in predictions
    assert b"Whole Milk" not in client.get("/predictions?cls=Fresh").data
    assert b"Whole Milk" in client.get("/predictions?cls=Spoiled").data


def test_non_expired_spoiled_prediction_keeps_model_status_and_explains_it(client, app):
    add_room(client)
    add_batch(client, app, food="Apples")
    with app.app_context():
        batch = FoodBatch.query.first()
        batch.latest_class = "Spoiled"
        db.session.add(SpoilagePrediction(owner_id=batch.owner_id, batch_id=batch.id, room_id=batch.room_id,
                                          status="ok", predicted_class="Spoiled"))
        db.session.commit()
        batch_id = batch.id

    inventory = client.get("/inventory").data
    assert b'b-spoiled">Spoiled' in inventory
    assert b'<span class="badge-s b-risk ms-1" title="The model estimates spoilage before the labelled expiry date.">model estimate</span>' in inventory
    assert b"Apples" in client.get("/inventory?status=Spoiled").data
    assert b"Apples" not in client.get("/inventory?status=At+Risk").data

    predictions = client.get("/predictions").data
    assert b"Apples" in predictions
    assert b"Model estimates Spoiled before the labelled expiry date" in predictions
    assert b"5 days remain" in predictions
    assert b"Apples" in client.get("/predictions?cls=Spoiled").data
    assert b"Apples" not in client.get("/predictions?cls=At+Risk").data

    detail = client.get(f"/batches/{batch_id}").data
    assert b"Model estimates Spoiled before the labelled expiry date" in detail
    assert b"5 days remain" in detail

    dashboard = client.get("/dashboard").data
    assert b"No prediction" not in dashboard


def test_inventory_hides_add_batch_cta_but_creation_route_remains(client):
    inventory_page = client.get("/inventory")
    assert inventory_page.status_code == 200
    assert b"Add batch" not in inventory_page.data
    assert b"Add a batch" not in inventory_page.data
    assert client.get("/inventory/new").status_code == 200


def test_qr_url_uses_public_base_url_and_proxy_headers(client, app, monkeypatch):
    add_room(client)
    add_batch(client, app)
    with app.app_context():
        batch = FoodBatch.query.first()
        bid, token = batch.id, batch.qr_token

    captured = {}

    def capture(url):
        captured["url"] = url
        return b"png"

    monkeypatch.setattr("routes.qr.make_qr_png", capture)
    app.config["PUBLIC_BASE_URL"] = "https://public.example/"
    response = client.get(
        f"/qr/{bid}.png",
        headers={
            "X-Forwarded-Proto": "http",
            "X-Forwarded-Host": "internal.example",
        },
    )
    assert response.status_code == 200
    assert captured["url"] == f"https://public.example/b/{token}"

    app.config["PUBLIC_BASE_URL"] = ""
    captured.clear()
    response = client.get(
        f"/qr/{bid}.png",
        headers={
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "web-production-87d3e145.up.railway.app",
        },
    )
    assert response.status_code == 200
    assert captured["url"] == f"https://web-production-87d3e145.up.railway.app/b/{token}"


def test_invalid_batch_token_shows_clear_not_found_page(app):
    response = app.test_client().get("/b/not-a-real-token")
    assert response.status_code == 404
    assert b"Batch not found" in response.data


def test_users_cannot_see_each_others_records(client, app):
    add_room(client)
    add_batch(client, app)
    with app.app_context():
        bid = FoodBatch.query.first().id
        token = FoodBatch.query.first().qr_token
        rid = StorageRoom.query.first().id
    other = app.test_client()
    register(other, "mallory", "m@x.io")
    assert other.get(f"/batches/{bid}").status_code == 404
    assert other.get(f"/rooms/{rid}").status_code == 404
    assert other.get(f"/qr/{bid}.png").status_code == 404
    assert other.get(f"/b/{token}").status_code == 404           # a leaked QR token reveals nothing
    assert other.post(f"/batches/{bid}/delete").status_code == 404
    assert b"Whole Milk" not in other.get("/inventory").data


# ---------------------------------------------------------------- monitoring, alerts, sources
def test_manual_reading_breach_creates_one_deduplicated_alert(client, app):
    add_room(client)
    add_batch(client, app)
    with app.app_context():
        rid = StorageRoom.query.first().id
    for minutes in (0, 5, 10):
        t = (utcnow() - timedelta(minutes=30 - minutes)).strftime("%Y-%m-%dT%H:%M")
        client.post("/monitoring/readings", data={"room_id": rid, "temperature": "9.5", "unit": "C",
                                                  "humidity": "85", "recorded_at": t})
    with app.app_context():
        assert SensorReading.query.count() == 3
        assert all(r.source_type == "manual" for r in SensorReading.query.all())
        temp_alerts = Alert.query.filter_by(alert_type="temperature").all()
        assert 1 <= len(temp_alerts) <= 2                          # room-level + category-level, never one per reading
        assert max(a.occurrence_count for a in temp_alerts) >= 2


def test_fahrenheit_is_converted_and_original_kept(client, app):
    add_room(client)
    with app.app_context():
        rid = StorageRoom.query.first().id
    client.post("/monitoring/readings", data={"room_id": rid, "temperature": "39.2", "unit": "F", "humidity": "85",
                                              "recorded_at": (utcnow() - timedelta(minutes=2)).strftime("%Y-%m-%dT%H:%M")})
    with app.app_context():
        r = SensorReading.query.first()
        assert abs(r.temperature_c - 4.0) < 0.01 and r.original_unit == "F" and r.original_value == "39.2"


def test_invalid_reading_rejected(client, app):
    add_room(client)
    with app.app_context():
        rid = StorageRoom.query.first().id
    client.post("/monitoring/readings", data={"room_id": rid, "temperature": "999", "unit": "C", "humidity": "50",
                                              "recorded_at": "2026-01-01T10:00"})
    with app.app_context():
        assert SensorReading.query.count() == 0


def test_historical_csv_import_reuses_ingestion(client, app):
    add_room(client)
    csv_data = (
        b"room_code,recorded_at,temperature_c,humidity_pct\n"
        b"CR-01,2026-01-01T10:00:00,3.5,82\n"
        b"UNKNOWN,2026-01-01T10:00:00,4.0,82\n"
        b"CR-01,not-a-date,4.0,82\n"
        b"CR-01,2026-01-01T10:00:00,999,82\n"
    )
    response = client.post(
        "/monitoring/import",
        data={"file": (BytesIO(csv_data), "readings.csv")},
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert response.status_code == 200
    assert b"Imported rows: 1." in response.data
    assert b"Skipped rows: 3." in response.data
    with app.app_context():
        readings = SensorReading.query.all()
        assert len(readings) == 1
        assert readings[0].source_type == "imported"
        assert readings[0].temperature_c == 3.5


def test_alert_lifecycle_and_history(client, app):
    add_room(client)
    with app.app_context():
        rid = StorageRoom.query.first().id
    client.post("/monitoring/readings", data={"room_id": rid, "temperature": "12", "unit": "C", "humidity": "85",
                                              "recorded_at": (utcnow() - timedelta(minutes=3)).strftime("%Y-%m-%dT%H:%M")})
    with app.app_context():
        aid = Alert.query.first().id
    detail = client.get(f"/alerts/{aid}")
    assert detail.status_code == 200
    assert b"Assigned to" in detail.data
    assert b"Assign to me" in detail.data
    client.post(f"/alerts/{aid}/action", data={"action": "assign", "assignee": "me"})
    with app.app_context():
        assert db.session.get(Alert, aid).assigned_to is not None
    client.post(f"/alerts/{aid}/action", data={"action": "assign"})
    with app.app_context():
        assert db.session.get(Alert, aid).assigned_to is None
    client.post(f"/alerts/{aid}/action", data={"action": "transition", "new_state": "Acknowledged", "note": "on it"})
    client.post(f"/alerts/{aid}/action", data={"action": "transition", "new_state": "Closed"})   # illegal jump
    with app.app_context():
        a = db.session.get(Alert, aid)
        assert a.state == "Acknowledged" and a.acknowledged_by
        event_types = [e.event_type for e in a.events]
        assert event_types[0] == "created"
        assert "assigned" in event_types
        assert "state_change" in event_types


def test_alerts_page_excludes_resolved_history_even_with_state_query(client, app):
    with app.app_context():
        owner = User.query.filter_by(username="alice").first()
        db.session.add_all([
            Alert(owner_id=owner.id, alert_type="temperature", dedup_key="open-test",
                  severity="High", title="Active alert", state="New"),
            Alert(owner_id=owner.id, alert_type="temperature", dedup_key="resolved-test",
                  severity="Low", title="Resolved alert", state="Resolved"),
            Alert(owner_id=owner.id, alert_type="temperature", dedup_key="closed-test",
                  severity="Low", title="Historical alert", state="Closed"),
        ])
        db.session.commit()

    response = client.get("/alerts?state=all")

    assert response.status_code == 200
    assert b"Active alert" in response.data
    assert b"Resolved alert" not in response.data
    assert b"Historical alert" not in response.data
    assert b"All states" not in response.data
    with app.app_context():
        assert Alert.query.filter(Alert.title.in_(("Resolved alert", "Historical alert"))).count() == 2


def test_threshold_requires_reason_and_records_history(client, app):
    from database.models import FoodCategory, ThresholdHistory
    with app.app_context():
        cid = FoodCategory.query.filter_by(name="Dairy").first().id
    body = {"category_id": cid, "temp_min": "1", "temp_max": "5", "hum_min": "70", "hum_max": "85"}
    client.post("/thresholds", data={**body, "reason": ""})
    with app.app_context():
        assert ThresholdHistory.query.count() == 0
    client.post("/thresholds", data={**body, "reason": "Supplier guidance"})
    client.post("/thresholds", data={**body, "temp_max": "4", "reason": "Tighter"})
    with app.app_context():
        h = ThresholdHistory.query.order_by(ThresholdHistory.id).all()
        assert [x.action for x in h] == ["create", "update"] and h[1].reason == "Tighter"
    assert client.post("/thresholds", data={**body, "temp_min": "9", "reason": "bad"}).status_code == 200


# ---------------------------------------------------------------- simulation, model, what-if
def test_backfill_simulation_is_labelled_and_reproducible(client, app):
    from modules.simulation import backfill_run
    add_room(client)
    with app.app_context():
        user = User.query.first()
        rid = StorageRoom.query.first().id
        r1 = backfill_run(user.id, [rid], "Gradual Temperature Rise", 11, 40, 600, user)
        db.session.commit()
        vals1 = [x.temperature_c for x in SensorReading.query.filter_by(simulator_run_id=r1.id).order_by(SensorReading.id)]
        r2 = backfill_run(user.id, [rid], "Gradual Temperature Rise", 11, 40, 600, user)
        db.session.commit()
        vals2 = [x.temperature_c for x in SensorReading.query.filter_by(simulator_run_id=r2.id).order_by(SensorReading.id)]
        assert vals1 == vals2 and len(vals1) == 40
        assert {x.source_type for x in SensorReading.query.all()} == {"simulated"}
        assert Alert.query.count() >= 1 and r1.status == "completed"


def test_single_active_simulation_and_controls(client, app):
    from modules import simulation as sim
    add_room(client)
    with app.app_context():
        user = User.query.first()
        rid = StorageRoom.query.first().id
        run = sim.start_run(user.id, [rid], "Stable Storage", 1, 60, 600, [], "t", user, spawn_worker=False)
        # without a live worker thread the previous run is an orphan: it is closed, never duplicated
        run2 = sim.start_run(user.id, [rid], "Stable Storage", 2, 60, 600, [], "t2", user, spawn_worker=False)
        assert db.session.get(SimulatorRun, run.id).status == "stopped" and run2.id != run.id
        assert SimulatorRun.query.filter(SimulatorRun.status.in_(("running", "paused"))).count() == 1
        run = run2
        run = db.session.get(SimulatorRun, run.id)
        sim.pause_run(run, user)
        assert run.status == "paused"
        sim.resume_run(run, user)
        sim.stop_run(run, user)
        assert run.status == "stopped" and run.ended_at
        with pytest.raises(ValueError):
            sim.resume_run(run, user)


def test_simulator_run_delete_removes_run_and_readings_and_hides_quality_tag(client, app):
    from modules.simulation import backfill_run

    add_room(client)
    with app.app_context():
        user = User.query.first()
        room = StorageRoom.query.first()
        run = backfill_run(user.id, [room.id], "Stable Storage", 21, 3, 60, user)
        run_id = run.id
        run_readings = SensorReading.query.filter_by(simulator_run_id=run_id).all()
        assert run_readings
        run_readings[0].quality_flag = "spike"
        assert run_readings[0].quality_flag == "spike"
        prediction = SpoilagePrediction(owner_id=user.id, reading_id=run_readings[0].id)
        manual_reading = SensorReading(owner_id=user.id, room_id=room.id, recorded_at=utcnow(),
                                       temperature_c=2, humidity_pct=85, source_type="manual")
        db.session.add_all([prediction, manual_reading])
        db.session.commit()
        prediction_id = prediction.id

    detail = client.get(f"/simulator/runs/{run_id}")
    assert detail.status_code == 200
    assert b"Quality tag" not in detail.data
    assert b"spike" not in detail.data
    assert b'data-confirm="Delete simulation SIM-' in detail.data
    assert b'data-confirm="Delete simulation SIM-' in client.get("/simulator").data

    response = client.post(f"/simulator/runs/{run_id}/delete")
    assert response.status_code == 302 and response.headers["Location"].endswith("/simulator")
    with app.app_context():
        assert db.session.get(SimulatorRun, run_id) is None
        assert SensorReading.query.filter_by(simulator_run_id=run_id).count() == 0
        assert SensorReading.query.filter_by(source_type="manual").count() == 1
        assert db.session.get(SpoilagePrediction, prediction_id).reading_id is None


def test_cannot_delete_active_simulator_run(client, app):
    add_room(client)
    with app.app_context():
        user = User.query.first()
        room = StorageRoom.query.first()
        run = SimulatorRun(owner_id=user.id, scenario="Stable Storage", seed=1, interval_seconds=60,
                           duration_seconds=600, planned_ticks=10, room_ids_json=SimulatorRun.dumps([room.id]),
                           status="running")
        db.session.add(run)
        db.session.commit()
        run_id = run.id

    response = client.post(f"/simulator/runs/{run_id}/delete")

    assert response.status_code == 302
    assert response.headers["Location"].endswith(f"/simulator/runs/{run_id}")
    with app.app_context():
        assert db.session.get(SimulatorRun, run_id) is not None


def test_model_training_promotion_prediction_and_whatif_isolation(client, app):
    add_room(client)
    add_batch(client, app)
    client.post("/preprocessing/sample")
    from database.models import Dataset, ModelVersion
    with app.app_context():
        ds = Dataset.query.first()
        assert ds.is_synthetic and ds.rows_clean > 1000
        dsid = ds.id
    client.post("/models/train", data={"dataset_id": dsid})
    with app.app_context():
        mv = ModelVersion.query.filter_by(kind="classifier").first()
        assert mv.status == "candidate" and mv.loads(mv.acceptance_json)["passed"]
        mid = mv.id
        assert not ModelVersion.query.filter_by(kind="shelf_life").count()      # synthetic: no shelf-life model
    client.post(f"/models/{mid}/promote")
    with app.app_context():
        assert db.session.get(ModelVersion, mid).status == "production"
        FoodBatch.query.first().latest_class = "Spoiled"
        db.session.commit()
    # no readings yet -> complete fallback features and a valid classified result
    client.post("/predictions/run")
    with app.app_context():
        p = SpoilagePrediction.query.first()
        assert p.status == "ok"
        assert p.predicted_class in {"Fresh", "At Risk", "Spoiled"}
        assert p.risk_score is not None
        assert FoodBatch.query.first().latest_class == p.predicted_class
        assert FoodBatch.query.first().effective_class == p.predicted_class
        assert FoodBatch.query.filter(FoodBatch.effective_class.is_(None)).count() == 0
        before = (SensorReading.query.count(), SpoilagePrediction.query.count(), Alert.query.count(),
                  FoodBatch.query.count(), SimulatorRun.query.count())
        from database.models import FoodCategory
        cid = FoodCategory.query.filter_by(name="Dairy").first().id
    r = client.post("/what-if", data={"category_id": cid, "temperature": "12", "humidity": "60", "hours": "48", "save": "1",
                                      "name": "warm"})
    assert r.status_code == 200 and b"WHAT-IF" in r.data
    with app.app_context():
        after = (SensorReading.query.count(), SpoilagePrediction.query.count(), Alert.query.count(),
                 FoodBatch.query.count(), SimulatorRun.query.count())
        assert before == after and WhatIfScenario.query.count() == 1


def test_prediction_rerun_clears_old_insufficient_data(client, app, monkeypatch):
    add_room(client)
    add_batch(client, app)
    with app.app_context():
        batch = FoodBatch.query.first()
        batch_id = batch.id
        db.session.add(SpoilagePrediction(
            owner_id=batch.owner_id,
            batch_id=batch.id,
            room_id=batch.room_id,
            predicted_at=utcnow(),
            status="insufficient_data",
            insufficient_reason="Old insufficient result",
        ))
        db.session.commit()

    def fake_predict_batch(target):
        prediction = SpoilagePrediction(
            owner_id=target.owner_id,
            batch_id=target.id,
            room_id=target.room_id,
            predicted_at=utcnow(),
            status="ok",
            predicted_class="Fresh",
        )
        db.session.add(prediction)
        target.latest_class = "Fresh"
        return prediction

    import routes.ml as ml_routes
    monkeypatch.setattr(ml_routes, "predict_batch", fake_predict_batch)
    response = client.post("/predictions/run")
    assert response.status_code == 302
    with app.app_context():
        predictions = SpoilagePrediction.query.filter_by(batch_id=batch_id).all()
        assert len(predictions) == 1
        assert predictions[0].status == "ok"
        assert predictions[0].predicted_class == "Fresh"
        assert FoodBatch.query.get(batch_id).latest_class == "Fresh"


def test_one_reading_with_low_coverage_gets_valid_production_result(client, app, monkeypatch):
    add_room(client)
    add_batch(client, app)
    with app.app_context():
        batch = FoodBatch.query.first()
        now = utcnow()
        db.session.add(SensorReading(
            owner_id=batch.owner_id,
            room_id=batch.room_id,
            recorded_at=now - timedelta(hours=23),
            temperature_c=3.0,
            humidity_pct=85.0,
            source_type="manual",
        ))
        db.session.commit()
        batch_id = batch.id

    class FakePredictor:
        version_id = 123
        b = {}

        def predict(self, features):
            return {
                "status": "ok",
                "predicted_class": "Fresh",
                "risk_score": 20,
                "confidence": 0.8,
                "confidence_note": "Uncalibrated model score, not a guarantee",
                "factors": [],
            }

    from modules import model_management as mm
    from modules.spoilage_prediction import predict_batch
    monkeypatch.setattr(mm, "get_predictor", lambda owner_id: FakePredictor())
    with app.app_context():
        batch = db.session.get(FoodBatch, batch_id)
        prediction = predict_batch(batch, now=utcnow(), raise_alerts=False)
        db.session.commit()
        assert prediction.status == "ok"
        assert prediction.predicted_class == "Fresh"
        assert prediction.confidence_note == "Fallback estimate from limited sensor data; uncalibrated."
        assert "fallback" in prediction.loads(prediction.source_refs_json)


def test_dashboard_refresh_replaces_old_insufficient_prediction(client, app):
    add_room(client)
    add_batch(client, app)
    with app.app_context():
        batch = FoodBatch.query.first()
        batch_id = batch.id
        db.session.add(SpoilagePrediction(
            owner_id=batch.owner_id,
            batch_id=batch.id,
            room_id=batch.room_id,
            predicted_at=utcnow(),
            status="insufficient_data",
            insufficient_reason="Old insufficient result",
        ))
        db.session.commit()

    response = client.get("/dashboard")
    assert response.status_code == 200
    with app.app_context():
        predictions = SpoilagePrediction.query.filter_by(batch_id=batch_id).all()
        assert len(predictions) == 1
        assert predictions[0].status == "ok"
        assert predictions[0].predicted_class in {"Fresh", "At Risk", "Spoiled"}
        assert FoodBatch.query.get(batch_id).latest_class == predictions[0].predicted_class


def test_shelf_life_unavailable_message(client):
    r = client.get("/expiry")
    assert r.status_code == 200 and b"Not enough validated data" in r.data


def test_hourly_analytics_aggregation_api(client, app):
    add_room(client)
    r = client.get("/api/analytics/aggregate?bucket=hour&aggregation=hour")
    assert r.status_code == 200
    body = r.get_json()
    assert body["aggregation"] in ("hour", "hourly")
    assert "labels" in body and "series" in body


def test_dataset_category_mapping_download_and_delete(client, app):
    csv_data = (
        b"food_category,temperature_c,humidity_pct,storage_hours,"
        b"hours_outside_temp_range,hours_outside_hum_range,label\n"
        b"sushi,4,80,12,0,0,Fresh\n"
    )
    response = client.post(
        "/preprocessing",
        data={
            "file": (BytesIO(csv_data), "mapping.csv"),
            "name": "Mapped dataset",
            "version": "v1",
            "category_mapping": "sushi=Fish",
        },
        content_type="multipart/form-data",
        follow_redirects=True,
    )
    assert response.status_code == 200
    with app.app_context():
        from database.models import Dataset
        ds = Dataset.query.filter_by(name="Mapped dataset").first()
        assert ds is not None
        dsid = ds.id
        assert ds.processed_path
    download = client.get(f"/datasets/{dsid}/download")
    assert download.status_code == 200
    assert download.mimetype == "text/csv"
    assert b"Fish" in download.data
    delete = client.post(f"/datasets/{dsid}/delete", follow_redirects=True)
    assert delete.status_code == 200
    with app.app_context():
        from database.models import Dataset
        assert db.session.get(Dataset, dsid) is None


# ---------------------------------------------------------------- reports
@pytest.mark.parametrize("kind", ["inventory", "rooms", "readings", "predictions", "expiry", "alerts", "waste"])
@pytest.mark.parametrize("fmt,mime", [("csv", "text/csv"), ("xlsx", "spreadsheetml"), ("pdf", "application/pdf")])
def test_report_downloads(client, app, kind, fmt, mime):
    add_room(client)
    add_batch(client, app)
    r = client.get(f"/reports/download?kind={kind}&format={fmt}")
    assert r.status_code == 200 and mime in r.mimetype and len(r.data) > 100
    assert "attachment" in r.headers["Content-Disposition"]


def test_inventory_report_contains_real_records_only(client, app):
    add_room(client)
    add_batch(client, app, food="Zebra Cheese")
    body = client.get("/reports/download?kind=inventory&format=csv").data.decode("utf-8-sig")
    assert "Zebra Cheese" in body
    other = app.test_client()
    register(other, "eve", "e@x.io")
    assert "Zebra Cheese" not in other.get("/reports/download?kind=inventory&format=csv").data.decode("utf-8-sig")


def test_invalid_report_request_is_handled(client):
    assert client.get("/reports/download?kind=nope&format=csv").status_code == 302


def _new_category_data(name):
    return {"name": name, "temp_min": "0", "temp_max": "5", "hum_min": "50", "hum_max": "90"}


def test_category_creation_without_initial_batch_is_unchanged(client, app):
    from database.models import FoodCategory
    response = client.post("/categories", data=_new_category_data("Prepared Meals"), follow_redirects=True)
    assert response.status_code == 200 and b"Category added." in response.data
    with app.app_context():
        category = FoodCategory.query.filter_by(name="Prepared Meals").one()
        assert category.items == []
        assert FoodBatch.query.count() == 0


def test_category_creation_can_add_initial_batch_with_safe_defaults(client, app):
    from database.models import BatchTransfer, FoodCategory, FoodItem
    add_room(client)
    response = client.post("/categories", data={
        **_new_category_data("Prepared Meals"),
        "create_initial_batch": "on",
        "initial_room_id": "",
        "initial_quantity": "",
        "initial_unit": "",
    }, follow_redirects=True)
    assert response.status_code == 200 and b"Category and initial batch added." in response.data
    with app.app_context():
        owner = User.query.filter_by(username="alice").first()
        category = FoodCategory.query.filter_by(name="Prepared Meals").one()
        item = FoodItem.query.filter_by(category_id=category.id).one()
        batch = FoodBatch.query.filter_by(item_id=item.id).one()
        transfer = BatchTransfer.query.filter_by(batch_id=batch.id).one()
        assert item.name == "Prepared Meals"
        assert batch.owner_id == owner.workspace_owner_id
        assert batch.batch_code.startswith(f"B-{utcnow():%y%m%d}-{owner.workspace_owner_id}-")
        assert batch.room.code == "CR-01"
        assert batch.quantity == 1 and batch.unit == "kg"
        assert batch.storage_date == utcnow().date() and batch.expiry_date is None
        assert transfer.from_room_id is None and transfer.to_room_id == batch.room_id
        assert transfer.note == "Initial storage"


def test_category_initial_batch_uses_selected_room_quantity_and_unit(client, app):
    from database.models import FoodCategory, FoodItem
    add_room(client, "CR-01")
    add_room(client, "CR-02")
    with app.app_context():
        room_id = StorageRoom.query.filter_by(code="CR-02").one().id
    response = client.post("/categories", data={
        **_new_category_data("Prepared Meals Custom"),
        "create_initial_batch": "on",
        "initial_room_id": str(room_id),
        "initial_quantity": "12.5",
        "initial_unit": "boxes",
    }, follow_redirects=True)
    assert response.status_code == 200 and b"Category and initial batch added." in response.data
    with app.app_context():
        category = FoodCategory.query.filter_by(name="Prepared Meals Custom").one()
        item = FoodItem.query.filter_by(category_id=category.id).one()
        batch = FoodBatch.query.filter_by(item_id=item.id).one()
        assert batch.room_id == room_id
        assert batch.quantity == 12.5 and batch.unit == "boxes"


def test_initial_batch_failure_rolls_back_category_and_food_item(client, app, monkeypatch):
    from database.models import FoodCategory, FoodItem
    add_room(client)
    add_batch(client, app)
    with app.app_context():
        existing_code = FoodBatch.query.one().batch_code
    monkeypatch.setattr("routes.core.next_batch_code", lambda owner_id: existing_code)
    response = client.post("/categories", data={
        **_new_category_data("Prepared Meals"),
        "create_initial_batch": "on",
    }, follow_redirects=True)
    assert response.status_code == 200 and b"Could not save" in response.data
    with app.app_context():
        assert FoodCategory.query.filter_by(name="Prepared Meals").count() == 0
        assert FoodItem.query.filter_by(name="Prepared Meals").count() == 0
        assert FoodBatch.query.count() == 1


def test_category_delete_cleans_orphan_food_and_threshold(client, app):
    from database.models import FoodCategory, FoodItem, ThresholdConfig
    with app.app_context():
        owner = User.query.filter_by(username="alice").first()
        cat = FoodCategory(owner_id=owner.workspace_owner_id, name="flowers",
                           temp_min=10, temp_max=25, hum_min=40, hum_max=80)
        db.session.add(cat)
        db.session.flush()
        db.session.add(FoodItem(owner_id=owner.workspace_owner_id, name="rose", category_id=cat.id))
        db.session.add(ThresholdConfig(owner_id=owner.workspace_owner_id, category_id=cat.id,
                                       temp_min=10, temp_max=25, hum_min=40, hum_max=80))
        db.session.commit()
        cid = cat.id
    response = client.post(f"/categories/{cid}/delete", follow_redirects=True)
    assert response.status_code == 200
    with app.app_context():
        assert db.session.get(FoodCategory, cid) is None
        assert FoodItem.query.filter_by(category_id=cid).count() == 0
        assert ThresholdConfig.query.filter_by(category_id=cid).count() == 0


def test_inactive_room_is_hidden_from_monitoring_and_manual_entry(client, app):
    add_room(client, "CR-07")
    with app.app_context():
        room = StorageRoom.query.filter_by(code="CR-07").first()
        room.is_active = False
        db.session.commit()
        rid = room.id
    page = client.get("/monitoring")
    assert page.status_code == 200
    assert b"CR-07" not in page.data
    response = client.post("/monitoring/readings", data={"room_id": rid, "temperature": "5",
                                                         "unit": "C", "humidity": "80",
                                                         "recorded_at": utcnow().strftime("%Y-%m-%dT%H:%M")},
                           follow_redirects=True)
    assert b"valid, active room" in response.data
    with app.app_context():
        assert SensorReading.query.filter_by(room_id=rid).count() == 0


def test_every_page_renders_empty_and_populated(client, app):
    pages = ["/dashboard", "/rooms", "/rooms/new", "/categories", "/inventory", "/inventory/new",
             "/monitoring", "/monitoring/timeline", "/thresholds", "/thresholds/history", "/alerts", "/notifications",
             "/simulator", "/simulator/history", "/what-if", "/predictions", "/predictions/history", "/expiry",
             "/outcomes", "/preprocessing", "/models", "/models/versions", "/analytics", "/waste", "/reports",
             "/profile", "/settings", "/api/analytics", "/api/dashboard/charts", "/api/simulator/status",
             "/api/monitoring/health"]
    for url in pages:
        assert client.get(url).status_code == 200, url
    client.post("/settings/demo")                  # populated workspace (simulated data + synthetic model)
    for url in pages:
        assert client.get(url).status_code == 200, url


def test_hidden_pages_redirect_to_inventory(client):
    for url in ("/inventory/fefo", "/qr"):
        response = client.get(url)
        assert response.status_code == 302
        assert response.headers["Location"].endswith("/inventory")


def test_sidebar_hides_fefo_and_qr(client):
    response = client.get("/dashboard")
    assert b'href="/inventory/fefo"' not in response.data
    assert b'href="/qr"' not in response.data

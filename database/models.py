"""SQLAlchemy models. Every operational row carries owner_id (user-level isolation)
and every reading/prediction carries explicit source provenance."""
import json
import secrets
from datetime import datetime

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.ext.hybrid import hybrid_property
from werkzeug.security import check_password_hash, generate_password_hash

from extensions import db

SOURCE_TYPES = ("manual", "simulated", "imported")      # What-If lives in its own table
CLASSES = ("Fresh", "At Risk", "Spoiled")
ROLES = ("admin", "operator", "viewer")
ALERT_STATES = ("New", "Acknowledged", "In Progress", "Resolved", "Closed")
SEVERITIES = ("Low", "Medium", "High", "Critical")


def utcnow():
    """Naive UTC timestamps everywhere (SQLite-friendly, migration-friendly)."""
    return datetime.utcnow()


class JsonMixin:
    @staticmethod
    def dumps(obj):
        return json.dumps(obj, default=str)

    @staticmethod
    def loads(text, default=None):
        if not text:
            return default if default is not None else {}
        try:
            return json.loads(text)
        except (TypeError, ValueError):
            return default if default is not None else {}


class User(db.Model, JsonMixin):
    __tablename__ = "users"
    id = db.Column(db.Integer, primary_key=True)
    username = db.Column(db.String(40), unique=True, nullable=False, index=True)
    email = db.Column(db.String(120), unique=True, nullable=False, index=True)
    full_name = db.Column(db.String(120), default="")
    password_hash = db.Column(db.String(255), nullable=False)
    role = db.Column(db.String(20), nullable=False, default="admin")  # first user per install = admin
    workspace_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=True, index=True)
    prefs_json = db.Column(db.Text, default="{}")   # notification + display preferences
    created_at = db.Column(db.DateTime, default=utcnow)
    last_login_at = db.Column(db.DateTime)

    def set_password(self, raw):
        self.password_hash = generate_password_hash(raw)

    def check_password(self, raw):
        return check_password_hash(self.password_hash, raw)

    @property
    def prefs(self):
        base = {"notify_in_app": True, "notify_email": False, "min_severity": "Low",
                "page_size": 15, "temp_unit": "C", "theme": "light"}
        base.update(self.loads(self.prefs_json))
        return base

    @property
    def can_write(self):
        return self.role in ("admin", "operator")

    @property
    def workspace_owner_id(self):
        return self.workspace_id or self.id

    @property
    def is_admin(self):
        return self.role == "admin"


class StorageRoom(db.Model):
    __tablename__ = "storage_rooms"
    __table_args__ = (db.UniqueConstraint("owner_id", "code", name="uq_room_owner_code"),)
    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    code = db.Column(db.String(20), nullable=False)          # unique room ID e.g. CR-01
    name = db.Column(db.String(80), nullable=False)
    description = db.Column(db.Text, default="")
    temp_min = db.Column(db.Float)                            # room-level safe range (optional)
    temp_max = db.Column(db.Float)
    hum_min = db.Column(db.Float)
    hum_max = db.Column(db.Float)
    expected_interval_seconds = db.Column(db.Integer, default=300)
    is_active = db.Column(db.Boolean, default=True)
    created_at = db.Column(db.DateTime, default=utcnow)
    batches = db.relationship("FoodBatch", back_populates="room")
    readings = db.relationship("SensorReading", back_populates="room", cascade="all, delete-orphan")


class FoodCategory(db.Model):
    __tablename__ = "food_categories"
    __table_args__ = (db.UniqueConstraint("owner_id", "name", name="uq_cat_owner_name"),)
    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    name = db.Column(db.String(60), nullable=False)
    temp_min = db.Column(db.Float, nullable=False)
    temp_max = db.Column(db.Float, nullable=False)
    hum_min = db.Column(db.Float, nullable=False)
    hum_max = db.Column(db.Float, nullable=False)
    reference_shelf_life_days = db.Column(db.Integer)   # user/reference data, NOT a model estimate
    notes = db.Column(db.Text, default="")
    items = db.relationship("FoodItem", back_populates="category")


class FoodItem(db.Model):
    __tablename__ = "food_items"
    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    name = db.Column(db.String(80), nullable=False)
    category_id = db.Column(db.Integer, db.ForeignKey("food_categories.id"), nullable=False)
    description = db.Column(db.Text, default="")
    category = db.relationship("FoodCategory", back_populates="items")
    batches = db.relationship("FoodBatch", back_populates="item")


class FoodBatch(db.Model):
    __tablename__ = "food_batches"
    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    batch_code = db.Column(db.String(40), unique=True, nullable=False, index=True)
    item_id = db.Column(db.Integer, db.ForeignKey("food_items.id"), nullable=False)
    room_id = db.Column(db.Integer, db.ForeignKey("storage_rooms.id"), nullable=False)
    quantity = db.Column(db.Float, nullable=False)
    unit = db.Column(db.String(12), nullable=False, default="kg")
    storage_date = db.Column(db.Date, nullable=False)
    expiry_date = db.Column(db.Date)                       # known (user/manufacturer) expiry
    lifecycle = db.Column(db.String(15), nullable=False, default="in_storage")  # in_storage|dispatched|discarded
    lifecycle_at = db.Column(db.DateTime)
    lifecycle_note = db.Column(db.String(200), default="")
    latest_class = db.Column(db.String(20))                # cached from latest prediction
    qr_token = db.Column(db.String(64), unique=True, nullable=False,
                         default=lambda: secrets.token_urlsafe(24))
    created_at = db.Column(db.DateTime, default=utcnow)
    item = db.relationship("FoodItem", back_populates="batches")
    room = db.relationship("StorageRoom", back_populates="batches")
    transfers = db.relationship("BatchTransfer", back_populates="batch", cascade="all, delete-orphan")
    predictions = db.relationship("SpoilagePrediction", back_populates="batch",
                                  cascade="all, delete-orphan", order_by="SpoilagePrediction.predicted_at.desc()")

    @hybrid_property
    def is_expired(self):
        return self.expiry_date is not None and self.expiry_date < utcnow().date()

    @hybrid_property
    def effective_class(self):
        if self.is_expired:
            return "Spoiled"
        latest = self.predictions[0] if self.predictions else None
        if latest is not None:
            if latest.status != "ok" or latest.predicted_at.date() < self.storage_date:
                return None
        return self.latest_class

    @effective_class.expression
    def effective_class(cls):
        latest_status = (
            select(SpoilagePrediction.status)
            .where(SpoilagePrediction.batch_id == cls.id)
            .order_by(SpoilagePrediction.predicted_at.desc())
            .limit(1)
            .scalar_subquery()
        )
        latest_at = (
            select(SpoilagePrediction.predicted_at)
            .where(SpoilagePrediction.batch_id == cls.id)
            .order_by(SpoilagePrediction.predicted_at.desc())
            .limit(1)
            .scalar_subquery()
        )
        invalid_latest = and_(
            latest_status.is_not(None),
            or_(latest_status != "ok", func.date(latest_at) < cls.storage_date),
        )
        return case(
            (cls.expiry_date < utcnow().date(), "Spoiled"),
            (invalid_latest, None),
            else_=cls.latest_class,
        )


class BatchTransfer(db.Model):
    __tablename__ = "batch_transfers"
    id = db.Column(db.Integer, primary_key=True)
    batch_id = db.Column(db.Integer, db.ForeignKey("food_batches.id"), nullable=False, index=True)
    from_room_id = db.Column(db.Integer, db.ForeignKey("storage_rooms.id"))
    to_room_id = db.Column(db.Integer, db.ForeignKey("storage_rooms.id"), nullable=False)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    note = db.Column(db.String(200), default="")
    at = db.Column(db.DateTime, default=utcnow)
    batch = db.relationship("FoodBatch", back_populates="transfers")
    from_room = db.relationship("StorageRoom", foreign_keys=[from_room_id])
    to_room = db.relationship("StorageRoom", foreign_keys=[to_room_id])


class ThresholdConfig(db.Model):
    __tablename__ = "threshold_configs"
    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    category_id = db.Column(db.Integer, db.ForeignKey("food_categories.id"), nullable=False)
    room_id = db.Column(db.Integer, db.ForeignKey("storage_rooms.id"))  # NULL = all rooms
    temp_min = db.Column(db.Float, nullable=False)
    temp_max = db.Column(db.Float, nullable=False)
    hum_min = db.Column(db.Float, nullable=False)
    hum_max = db.Column(db.Float, nullable=False)
    effective_from = db.Column(db.DateTime, default=utcnow)
    is_active = db.Column(db.Boolean, default=True)
    updated_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    updated_at = db.Column(db.DateTime, default=utcnow, onupdate=utcnow)
    category = db.relationship("FoodCategory")
    room = db.relationship("StorageRoom")


class ThresholdHistory(db.Model, JsonMixin):
    __tablename__ = "threshold_history"
    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    threshold_id = db.Column(db.Integer, index=True)       # kept even if config later deleted
    category_name = db.Column(db.String(60))
    room_code = db.Column(db.String(20))
    action = db.Column(db.String(15), nullable=False)      # create|update|deactivate|delete
    old_json = db.Column(db.Text)
    new_json = db.Column(db.Text)
    reason = db.Column(db.String(240), nullable=False)
    editor_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    effective_from = db.Column(db.DateTime)
    at = db.Column(db.DateTime, default=utcnow, index=True)
    editor = db.relationship("User", foreign_keys=[editor_id])


class SimulatorRun(db.Model, JsonMixin):
    __tablename__ = "simulator_runs"
    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    run_uid = db.Column(db.String(24), unique=True, nullable=False,
                        default=lambda: "SIM-" + secrets.token_hex(5).upper())
    name = db.Column(db.String(80), default="")
    scenario = db.Column(db.String(40), nullable=False)
    seed = db.Column(db.Integer, nullable=False)
    interval_seconds = db.Column(db.Float, nullable=False)
    duration_seconds = db.Column(db.Float, nullable=False)
    planned_ticks = db.Column(db.Integer, nullable=False)
    ticks_done = db.Column(db.Integer, default=0)
    readings_generated = db.Column(db.Integer, default=0)
    quality_tests_json = db.Column(db.Text, default="[]")   # delayed/missing/spike tags
    room_ids_json = db.Column(db.Text, default="[]")
    status = db.Column(db.String(12), default="running")    # running|paused|stopped|completed
    started_at = db.Column(db.DateTime, default=utcnow)
    ended_at = db.Column(db.DateTime)
    last_reading_at = db.Column(db.DateTime)
    source_type = db.Column(db.String(12), default="simulated")


class SensorReading(db.Model):
    """Named SensorReading by the spec; it holds manual / simulated / imported values.
    No physical sensor exists - source_type always says where a value came from."""
    __tablename__ = "sensor_readings"
    __table_args__ = (db.Index("ix_reading_room_time", "room_id", "recorded_at"),)
    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    room_id = db.Column(db.Integer, db.ForeignKey("storage_rooms.id"), nullable=False)
    recorded_at = db.Column(db.DateTime, nullable=False)
    temperature_c = db.Column(db.Float, nullable=False)
    humidity_pct = db.Column(db.Float, nullable=False)
    source_type = db.Column(db.String(12), nullable=False)
    simulator_run_id = db.Column(db.Integer, db.ForeignKey("simulator_runs.id"), index=True)
    scenario = db.Column(db.String(40))
    quality_flag = db.Column(db.String(30))                  # e.g. delayed|spike|None
    original_value = db.Column(db.String(40))                # as entered (before unit conversion)
    original_unit = db.Column(db.String(4))
    entered_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    notes = db.Column(db.String(240), default="")
    room = db.relationship("StorageRoom", back_populates="readings")


class Dataset(db.Model, JsonMixin):
    __tablename__ = "datasets"
    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    name = db.Column(db.String(120), nullable=False)
    version = db.Column(db.String(30), nullable=False, default="v1")
    source_type = db.Column(db.String(12), default="imported")
    is_synthetic = db.Column(db.Boolean, default=False)
    provenance = db.Column(db.Text, default="")
    raw_path = db.Column(db.String(300))
    processed_path = db.Column(db.String(300))
    rows_raw = db.Column(db.Integer, default=0)
    rows_clean = db.Column(db.Integer, default=0)
    has_shelf_life_labels = db.Column(db.Boolean, default=False)
    imported_at = db.Column(db.DateTime, default=utcnow)


class PreprocessingRun(db.Model, JsonMixin):
    __tablename__ = "preprocessing_runs"
    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    dataset_id = db.Column(db.Integer, db.ForeignKey("datasets.id"), nullable=False)
    pipeline_version = db.Column(db.String(20), nullable=False)
    config_json = db.Column(db.Text, default="{}")
    report_json = db.Column(db.Text, default="{}")
    status = db.Column(db.String(12), default="completed")
    created_at = db.Column(db.DateTime, default=utcnow)
    dataset = db.relationship("Dataset")


class ModelVersion(db.Model, JsonMixin):
    __tablename__ = "model_versions"
    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    version_tag = db.Column(db.String(30), nullable=False)
    kind = db.Column(db.String(15), default="classifier")     # classifier | shelf_life
    algorithm = db.Column(db.String(40), nullable=False)
    artifact_path = db.Column(db.String(300), nullable=False)
    preprocessing_path = db.Column(db.String(300))
    preprocessing_version = db.Column(db.String(20))
    features_json = db.Column(db.Text, default="[]")
    dataset_id = db.Column(db.Integer, db.ForeignKey("datasets.id"))
    metrics_json = db.Column(db.Text, default="{}")
    baseline_json = db.Column(db.Text, default="{}")
    status = db.Column(db.String(12), default="candidate")    # candidate|production|archived|rejected
    acceptance_json = db.Column(db.Text, default="{}")
    notes = db.Column(db.Text, default="")
    created_at = db.Column(db.DateTime, default=utcnow)
    promoted_at = db.Column(db.DateTime)
    dataset = db.relationship("Dataset")


class SpoilagePrediction(db.Model, JsonMixin):
    __tablename__ = "spoilage_predictions"
    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    batch_id = db.Column(db.Integer, db.ForeignKey("food_batches.id"), index=True)
    room_id = db.Column(db.Integer, db.ForeignKey("storage_rooms.id"))
    reading_id = db.Column(db.Integer, db.ForeignKey("sensor_readings.id"))
    predicted_at = db.Column(db.DateTime, default=utcnow, index=True)
    status = db.Column(db.String(20), default="ok")           # ok | insufficient_data
    insufficient_reason = db.Column(db.String(200))
    predicted_class = db.Column(db.String(12))                # Fresh|At Risk|Spoiled (NULL if insufficient)
    risk_score = db.Column(db.Float)                          # 0-100, derived from class probabilities
    confidence = db.Column(db.Float)                          # max class probability (uncalibrated)
    confidence_note = db.Column(db.String(120), default="Uncalibrated model score, not a guarantee")
    features_json = db.Column(db.Text, default="{}")
    factors_json = db.Column(db.Text, default="[]")
    source_refs_json = db.Column(db.Text, default="{}")
    model_version_id = db.Column(db.Integer, db.ForeignKey("model_versions.id"))
    preprocessing_version = db.Column(db.String(20))
    batch = db.relationship("FoodBatch", back_populates="predictions")
    room = db.relationship("StorageRoom")
    model_version = db.relationship("ModelVersion")


class ShelfLifePrediction(db.Model, JsonMixin):
    __tablename__ = "shelf_life_predictions"
    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    batch_id = db.Column(db.Integer, db.ForeignKey("food_batches.id"), nullable=False, index=True)
    predicted_at = db.Column(db.DateTime, default=utcnow)
    remaining_days = db.Column(db.Float)
    estimated_date = db.Column(db.Date)
    model_version_id = db.Column(db.Integer, db.ForeignKey("model_versions.id"))
    limitations = db.Column(db.String(240), default="Model estimate; not the labelled expiry date")


class VerifiedOutcome(db.Model):
    __tablename__ = "verified_outcomes"
    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    batch_id = db.Column(db.Integer, db.ForeignKey("food_batches.id"), nullable=False, index=True)
    prediction_id = db.Column(db.Integer, db.ForeignKey("spoilage_predictions.id"))
    outcome_class = db.Column(db.String(12), nullable=False)
    inspector_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    inspected_at = db.Column(db.DateTime, default=utcnow)
    notes = db.Column(db.Text, default="")
    batch = db.relationship("FoodBatch")
    prediction = db.relationship("SpoilagePrediction")
    inspector = db.relationship("User", foreign_keys=[inspector_id])


class Alert(db.Model):
    __tablename__ = "alerts"
    __table_args__ = (db.Index("ix_alert_dedup", "owner_id", "dedup_key"),)
    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    alert_type = db.Column(db.String(30), nullable=False)    # temperature|humidity|prediction|expiry|prolonged|stale_data
    dedup_key = db.Column(db.String(120), nullable=False)
    severity = db.Column(db.String(10), nullable=False)
    title = db.Column(db.String(160), nullable=False)
    message = db.Column(db.Text, default="")
    room_id = db.Column(db.Integer, db.ForeignKey("storage_rooms.id"))
    batch_id = db.Column(db.Integer, db.ForeignKey("food_batches.id"))
    deviation = db.Column(db.Float)                           # magnitude outside the range
    duration_minutes = db.Column(db.Float, default=0)
    state = db.Column(db.String(15), nullable=False, default="New")
    assigned_to = db.Column(db.Integer, db.ForeignKey("users.id"))
    occurrence_count = db.Column(db.Integer, default=1)
    escalation_level = db.Column(db.Integer, default=0)
    first_seen = db.Column(db.DateTime, default=utcnow)
    last_seen = db.Column(db.DateTime, default=utcnow)
    suppressed_until = db.Column(db.DateTime)
    acknowledged_at = db.Column(db.DateTime)
    acknowledged_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    resolved_at = db.Column(db.DateTime)
    resolved_by = db.Column(db.Integer, db.ForeignKey("users.id"))
    closed_at = db.Column(db.DateTime)
    source_type = db.Column(db.String(12))                    # provenance of triggering data
    is_read = db.Column(db.Boolean, default=False)
    room = db.relationship("StorageRoom")
    batch = db.relationship("FoodBatch")
    assignee = db.relationship("User", foreign_keys=[assigned_to])
    events = db.relationship("AlertEvent", back_populates="alert", cascade="all, delete-orphan",
                             order_by="AlertEvent.at")


class AlertEvent(db.Model):
    __tablename__ = "alert_events"
    id = db.Column(db.Integer, primary_key=True)
    alert_id = db.Column(db.Integer, db.ForeignKey("alerts.id"), nullable=False, index=True)
    event_type = db.Column(db.String(25), nullable=False)    # created|repeat|state_change|assigned|note|escalated|action
    old_state = db.Column(db.String(15))
    new_state = db.Column(db.String(15))
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    note = db.Column(db.Text, default="")
    at = db.Column(db.DateTime, default=utcnow)
    alert = db.relationship("Alert", back_populates="events")
    user = db.relationship("User")


class Notification(db.Model):
    __tablename__ = "notifications"
    id = db.Column(db.Integer, primary_key=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    alert_id = db.Column(db.Integer, db.ForeignKey("alerts.id"))
    message = db.Column(db.String(240), nullable=False)
    severity = db.Column(db.String(10))
    is_read = db.Column(db.Boolean, default=False)
    created_at = db.Column(db.DateTime, default=utcnow, index=True)


class BreachState(db.Model):
    """Tracks continuing threshold breaches (duration + hysteresis recovery)."""
    __tablename__ = "breach_states"
    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    room_id = db.Column(db.Integer, db.ForeignKey("storage_rooms.id"), nullable=False, index=True)
    metric = db.Column(db.String(12), nullable=False)         # temperature | humidity
    scope = db.Column(db.String(24), nullable=False, default="room")   # room | cat:<category_id>
    direction = db.Column(db.String(6))                       # above | below
    started_at = db.Column(db.DateTime, nullable=False)
    last_breach_at = db.Column(db.DateTime, nullable=False)
    peak_deviation = db.Column(db.Float, default=0)
    in_range_streak = db.Column(db.Integer, default=0)
    ended_at = db.Column(db.DateTime)
    active = db.Column(db.Boolean, default=True)


class MonitoringHeartbeat(db.Model):
    __tablename__ = "monitoring_heartbeats"
    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    room_id = db.Column(db.Integer, db.ForeignKey("storage_rooms.id"), unique=True, nullable=False)
    last_reading_at = db.Column(db.DateTime)
    last_source = db.Column(db.String(12))
    missing_count = db.Column(db.Integer, default=0)
    updated_at = db.Column(db.DateTime, default=utcnow)
    room = db.relationship("StorageRoom")


class MonitoringEvent(db.Model):
    """Persisted timeline entries for things that are not readings themselves
    (breaches, transfers, predictions, simulator controls, alert actions)."""
    __tablename__ = "monitoring_events"
    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    room_id = db.Column(db.Integer, db.ForeignKey("storage_rooms.id"), index=True)
    batch_id = db.Column(db.Integer, db.ForeignKey("food_batches.id"), index=True)
    event_type = db.Column(db.String(30), nullable=False)
    severity = db.Column(db.String(10), default="info")
    message = db.Column(db.String(300), nullable=False)
    source_type = db.Column(db.String(12))
    at = db.Column(db.DateTime, default=utcnow, index=True)
    room = db.relationship("StorageRoom")


class WhatIfScenario(db.Model, JsonMixin):
    """Isolated: no foreign keys to rooms/batches/readings. Never touches operational data."""
    __tablename__ = "whatif_scenarios"
    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, db.ForeignKey("users.id"), nullable=False, index=True)
    name = db.Column(db.String(100), nullable=False)
    inputs_json = db.Column(db.Text, nullable=False)
    outputs_json = db.Column(db.Text, nullable=False)
    source_type = db.Column(db.String(12), default="what_if")
    created_at = db.Column(db.DateTime, default=utcnow)


class AuditLog(db.Model):
    __tablename__ = "audit_log"
    id = db.Column(db.Integer, primary_key=True)
    owner_id = db.Column(db.Integer, index=True)
    user_id = db.Column(db.Integer, db.ForeignKey("users.id"))
    action = db.Column(db.String(40), nullable=False)
    entity = db.Column(db.String(40))
    entity_id = db.Column(db.Integer)
    detail = db.Column(db.String(400), default="")
    at = db.Column(db.DateTime, default=utcnow, index=True)
    user = db.relationship("User")

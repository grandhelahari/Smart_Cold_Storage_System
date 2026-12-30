"""Flask configuration for development, production and tests."""
from datetime import timedelta
from pathlib import Path
import os


BASE_DIR = Path(__file__).resolve().parent


def _database_uri():
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        return f"sqlite:///{BASE_DIR / 'instance' / 'cold_storage.db'}"
    if database_url.startswith("postgres://"):
        database_url = "postgresql://" + database_url[len("postgres://"):]
    if database_url.startswith("postgresql://"):
        database_url = "postgresql+psycopg://" + database_url[len("postgresql://"):]
    return database_url


class Config:
    SECRET_KEY = os.environ.get("SECRET_KEY", "dev-change-me")
    PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").strip()
    SQLALCHEMY_DATABASE_URI = _database_uri()
    SQLALCHEMY_TRACK_MODIFICATIONS = False
    PERMANENT_SESSION_LIFETIME = timedelta(days=7)

    UPLOAD_DIR = BASE_DIR / "datasets" / "raw"
    PROCESSED_DIR = BASE_DIR / "datasets" / "processed"
    MODEL_DIR = BASE_DIR / "ml_models" / "artifacts"
    QR_DIR = BASE_DIR / "generated" / "qr_codes"
    REPORT_DIR = BASE_DIR / "generated" / "reports"
    ALLOWED_UPLOAD_EXTENSIONS = {"csv"}

    MIN_SHELF_LIFE_ROWS = 10
    RECOVERY_CONFIRM_READINGS = 3
    BREACH_MIN_DURATION_MINUTES = 0
    STALE_FACTOR = 2
    ALERT_COOLDOWN_MINUTES = 30
    ALERT_ESCALATION_MINUTES = 60
    MIN_TRAIN_ROWS = 200
    MIN_ACCEPT_MACRO_F1 = 0.70
    MIN_ACCEPT_ACCURACY = 0.70

    SMTP_HOST = os.environ.get("SMTP_HOST", "")
    SMTP_PORT = int(os.environ.get("SMTP_PORT", "587"))
    SMTP_USE_TLS = os.environ.get("SMTP_USE_TLS", "1") == "1"
    SMTP_USERNAME = os.environ.get("SMTP_USERNAME", "")
    SMTP_PASSWORD = os.environ.get("SMTP_PASSWORD", "")
    SMTP_FROM = os.environ.get("SMTP_FROM", "")


class TestConfig(Config):
    TESTING = True
    SECRET_KEY = "test-secret"
    WTF_CSRF_ENABLED = False

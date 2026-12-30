"""Smart Cold Storage Flask application."""
import os
from pathlib import Path

from flask import Flask, g
from sqlalchemy import inspect, make_url
from werkzeug.middleware.proxy_fix import ProxyFix

from config import Config
from database.db_operations import export_schema
from extensions import csrf, db
from modules.authentication import load_user
from routes import register_blueprints


def _ensure_workspace_column():
    """Add the workspace column to databases created by older releases."""
    with db.engine.begin() as connection:
        inspector = inspect(connection)
        if "users" not in inspector.get_table_names():
            return
        columns = {column["name"] for column in inspector.get_columns("users")}
        if "workspace_id" not in columns:
            connection.exec_driver_sql(
                "ALTER TABLE users ADD COLUMN workspace_id INTEGER REFERENCES users(id)"
            )
        indexes = {index["name"] for index in inspect(connection).get_indexes("users")}
        if "ix_users_workspace_id" not in indexes:
            connection.exec_driver_sql(
                "CREATE INDEX IF NOT EXISTS ix_users_workspace_id ON users(workspace_id)"
            )
        connection.exec_driver_sql(
            "UPDATE users SET workspace_id = id WHERE workspace_id IS NULL"
        )


def create_app(config_object=None):
    app = Flask(__name__)
    app.config.from_object(config_object or Config)
    app.wsgi_app = ProxyFix(
        app.wsgi_app,
        x_for=0,
        x_proto=1,
        x_host=1,
        x_port=0,
        x_prefix=0,
    )

    database_url = make_url(app.config["SQLALCHEMY_DATABASE_URI"])
    if database_url.get_backend_name() == "sqlite" and database_url.database not in (
        None, "", ":memory:"
    ):
        Path(database_url.database).expanduser().resolve().parent.mkdir(
            parents=True, exist_ok=True
        )

    db.init_app(app)
    csrf.init_app(app)
    register_blueprints(app)
    app.before_request(load_user)

    @app.template_filter("dt")
    def format_datetime(value, fmt="%Y-%m-%d %H:%M"):
        if value is None:
            return "—"
        return value.strftime(fmt)

    @app.template_filter("num")
    def format_number(value, digits=2):
        if value is None:
            return "—"
        return f"{float(value):.{int(digits)}f}"

    @app.context_processor
    def inject_template_globals():
        return {
            "current_user": g.get("user"),
            "project_name": "Smart Cold Storage",
            "unread_notifications": 0,
        }

    for key in ("UPLOAD_DIR", "PROCESSED_DIR", "MODEL_DIR", "QR_DIR", "REPORT_DIR"):
        Path(app.config[key]).mkdir(parents=True, exist_ok=True)

    with app.app_context():
        db.create_all()
        _ensure_workspace_column()

    @app.cli.command("export-schema")
    def export_schema_command():
        path = Path(app.config["SQLALCHEMY_DATABASE_URI"].split("sqlite:///")[-1])
        export_schema(path.with_suffix(".sql"))
        print(f"Schema exported to {path.with_suffix('.sql')}")

    return app


app = create_app()


if __name__ == "__main__":
    app.run(
        host="0.0.0.0",
        port=int(os.environ.get("PORT", "5000")),
        debug=False,
    )

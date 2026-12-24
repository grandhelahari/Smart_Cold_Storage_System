# Smart Cold Storage - Project Documentation

## 1. Overview

Smart Cold Storage is a Flask, SQLAlchemy and scikit-learn academic application for managing cold-room inventory, monitoring readings, alerts, predictions, reports and simulations. It is a software-only project: readings may be manual, historical/imported or simulated.

## 2. Architecture

- Flask application factory in `app.py`
- SQLAlchemy models in `database/models.py`
- SQLite database in `instance/cold_storage.db`
- Route blueprints in `routes/`
- Monitoring, analytics and alert services in `modules/`
- Random Forest and preprocessing logic in `ml_models/`
- Jinja templates in `templates/`
- Local CSS/JavaScript assets in `static/`

## 3. Offline UI assets

The application does not require internet access for Bootstrap or charts:

- Bootstrap CSS and JS: `static/vendor/bootstrap/`
- Bootstrap Icons: `static/vendor/bootstrap-icons/`
- Chart.js: `static/vendor/chartjs/chart.umd.min.js`

All application pages inherit the local assets through `templates/base.html`.

## 4. Database and ER diagram

The generated SQLite DDL is maintained at [database/schema.sql](../database/schema.sql).

The dbdiagram.io-compatible DBML source is [ER_DIAGRAM.dbml](ER_DIAGRAM.dbml). Import this file or paste its contents into dbdiagram.io to generate the visual ER diagram.

Main entity groups:

- Users/workspaces and notification preferences
- Storage rooms, food categories, items and batches
- Sensor readings, monitoring heartbeat and breach state
- Alerts, alert events and notifications
- Datasets, preprocessing runs and model versions
- Spoilage and shelf-life predictions
- Simulator runs, what-if scenarios and audit records

## 5. Important pages

### Dashboard

![Dashboard](screenshots/dashboard.png)

Shows workspace KPIs, room health, temperature/humidity charts, alerts and predictions.

### Inventory

![Inventory](screenshots/inventory.png)

Shows stored batches, lifecycle status and FEFO-related expiry information.

### Monitoring

![Monitoring](screenshots/monitoring.png)

Shows room readings, health, manual observations and historical CSV imports.

### Analytics

![Analytics](screenshots/analytics.png)

Shows hourly/daily/weekly/monthly trends, spoilage, alerts, inventory and room comparisons.

### Predictions

![Predictions](screenshots/predictions.png)

Shows model predictions, risk, confidence and insufficient-data states.

### Settings

![Settings](screenshots/settings.png)

Shows notification preferences, workspace-member administration and demo workspace controls.

### Login

![Login](screenshots/login.png)

Provides the authenticated entry point for the application.

## 6. Setup

```bash
python -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
python app.py
```

Open `http://127.0.0.1:5000`.

For an existing SQLite database, application startup safely adds the `users.workspace_id` column when missing and assigns existing users to their own workspace.

### Railway deployment

Deploy this repository as a Python service. `Procfile` starts Gunicorn on Railway's
`PORT`; no `package.json` is needed. Set a strong `SECRET_KEY` in the service variables.
For persistent application data, add a Railway PostgreSQL service and set the app's
`DATABASE_URL` to that service's `DATABASE_URL`. PostgreSQL URLs are normalized to the
included psycopg driver automatically. The local SQLite fallback is intended for
development; Railway's local filesystem is ephemeral.

## 7. Testing

Run:

```bash
pytest -q
```

The test suite verifies authentication, isolation, monitoring, alerts, datasets, reports, simulation, prediction and application rendering.

## 8. Academic scope

- Password-reset and HTTPS are intentionally not implemented.
- Email delivery is optional and depends on SMTP environment values.
- APScheduler escalation checks run every five minutes in non-test mode.
- The bundled demo is synthetic/simulated and must not be presented as real food-safety evidence.

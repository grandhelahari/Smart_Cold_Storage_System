from flask import Blueprint, flash, g, redirect, render_template, request, url_for

from database.db_operations import seed_demo_workspace
from database.models import SEVERITIES, AuditLog, User
from extensions import db
from modules.authentication import (audit, login_required, password_problem, write_required)

bp = Blueprint("settings", __name__)


@bp.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    if request.method == "POST":
        f = request.form
        full = f.get("full_name", "").strip()[:120]
        email = f.get("email", "").strip().lower()
        if "@" not in email or len(email) > 120:
            flash("Enter a valid email address.", "danger")
        elif User.query.filter(User.email == email, User.id != g.user.id).first():
            flash("That email is used by another account.", "danger")
        else:
            g.user.full_name, g.user.email = full, email
            audit("profile_update", "User", g.user.id)
            db.session.commit()
            flash("Profile updated.", "success")
            return redirect(url_for("settings.profile"))
    logs = AuditLog.query.filter_by(user_id=g.user.id).order_by(AuditLog.at.desc()).limit(15).all()
    return render_template("settings/profile.html", logs=logs)


@bp.route("/settings", methods=["GET", "POST"])
@login_required
def settings():
    if request.method == "POST":
        f = request.form
        kind = f.get("section")
        if kind == "password":
            if not g.user.check_password(f.get("current", "")):
                flash("Current password is incorrect.", "danger")
            elif f.get("new") != f.get("confirm"):
                flash("New passwords do not match.", "danger")
            elif password_problem(f.get("new", "")):
                flash(password_problem(f.get("new", "")), "danger")
            else:
                g.user.set_password(f["new"])
                audit("password_change", "User", g.user.id)
                db.session.commit()
                flash("Password changed.", "success")
        elif kind == "prefs":
            sev = f.get("min_severity", "Low")
            size = f.get("page_size", 15, type=int)
            prefs = {"notify_in_app": f.get("notify_in_app") == "on", "notify_email": f.get("notify_email") == "on",
                     "min_severity": sev if sev in SEVERITIES else "Low",
                     "page_size": size if size in (10, 15, 25, 50) else 15,
                     "temp_unit": "C", "theme": f.get("theme") if f.get("theme") in ("light", "dark") else "light"}
            g.user.prefs_json = User.dumps(prefs)
            audit("prefs_update", "User", g.user.id)
            db.session.commit()
            flash("Preferences saved. (Email notifications are optional and never block local use; no mail server "
                  "is configured by default.)", "success")
        return redirect(url_for("settings.settings"))
    return render_template("settings/settings.html", severities=SEVERITIES)


@bp.route("/settings/workspace/users", methods=["POST"])
@write_required
def add_workspace_user():
    if not g.user.is_admin or g.user.workspace_owner_id != g.user.id:
        flash("Only the workspace owner can add users.", "danger")
        return redirect(url_for("settings.settings"))
    username = request.form.get("username", "").strip()
    email = request.form.get("email", "").strip().lower()
    password = request.form.get("password", "")
    role = request.form.get("role", "operator")
    if len(username) < 3 or not email or "@" not in email:
        flash("Enter a valid username and email.", "danger")
    elif role not in ("operator", "viewer"):
        flash("Choose a valid role.", "danger")
    elif User.query.filter(db.func.lower(User.username) == username.lower()).first():
        flash("That username is already in use.", "danger")
    elif User.query.filter_by(email=email).first():
        flash("That email is already in use.", "danger")
    else:
        problem = password_problem(password)
        if problem:
            flash(problem, "danger")
        else:
            user = User(username=username, email=email, role=role,
                        workspace_id=g.user.workspace_owner_id)
            user.set_password(password)
            db.session.add(user)
            audit("workspace_user_add", "User", None, f"{username} ({role})")
            db.session.commit()
            flash(f"User '{username}' added to the workspace.", "success")
    return redirect(url_for("settings.settings"))


@bp.route("/settings/demo", methods=["POST"])
@write_required
def load_demo():
    summary = seed_demo_workspace(g.user)
    if "skipped" in summary:
        flash(summary["skipped"], "info")
    else:
        flash(f"Demo workspace created: {summary['rooms']} rooms, {summary['batches']} batches, "
              f"{summary['predictions']} predictions. All readings are SIMULATED and the model uses SYNTHETIC "
              "sample data.", "warning")
    return redirect(url_for("core.dashboard"))

import re

from flask import Blueprint, flash, g, redirect, render_template, request, session, url_for

from database.db_operations import ensure_default_categories
from database.models import User, utcnow
from extensions import db
from modules.authentication import (audit, clear_fails, password_problem, record_fail, safe_next, throttled)

bp = Blueprint("auth", __name__)
EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
USER_RE = re.compile(r"^[A-Za-z0-9_.-]{3,40}$")


@bp.route("/register", methods=["GET", "POST"])
def register():
    if g.user:
        return redirect(url_for("core.dashboard"))
    if request.method == "POST":
        f = request.form
        username, email = f.get("username", "").strip(), f.get("email", "").strip().lower()
        pw, pw2 = f.get("password", ""), f.get("confirm", "")
        errors = []
        if not USER_RE.match(username):
            errors.append("Username must be 3-40 characters: letters, digits, dot, dash or underscore.")
        if not EMAIL_RE.match(email) or len(email) > 120:
            errors.append("Enter a valid email address.")
        if pw != pw2:
            errors.append("Passwords do not match.")
        errors += [e for e in [password_problem(pw)] if e]
        if User.query.filter(db.func.lower(User.username) == username.lower()).first():
            errors.append("That username is taken.")
        if User.query.filter_by(email=email).first():
            errors.append("An account with that email already exists.")
        if errors:
            for e in errors:
                flash(e, "danger")
            return render_template("register.html", form=f), 400
        u = User(username=username, email=email, full_name=f.get("full_name", "").strip()[:120], role="admin")
        u.set_password(pw)
        db.session.add(u)
        db.session.flush()
        u.workspace_id = u.id
        ensure_default_categories(u.id)
        audit("register", "User", u.id, "account created", user=u)
        db.session.commit()
        session.clear()
        session["uid"] = u.id
        session.permanent = True
        flash("Welcome! Your workspace is ready - add a storage room to begin.", "success")
        return redirect(url_for("core.dashboard"))
    return render_template("register.html", form={})


@bp.route("/login", methods=["GET", "POST"])
def login():
    if g.user:
        return redirect(url_for("core.dashboard"))
    if request.method == "POST":
        ident = request.form.get("identifier", "").strip().lower()
        key = f"{ident}|{request.remote_addr}"
        if throttled(key):
            flash("Too many failed attempts. Try again in a few minutes.", "danger")
            return render_template("login.html"), 429
        u = User.query.filter((db.func.lower(User.username) == ident) | (User.email == ident)).first()
        if u and u.check_password(request.form.get("password", "")):
            clear_fails(key)
            session.clear()                       # new session id on login (fixation protection)
            session["uid"] = u.id
            session.permanent = True
            u.last_login_at = utcnow()
            audit("login", "User", u.id, "", user=u)
            db.session.commit()
            return redirect(safe_next(request.args.get("next")))
        record_fail(key)
        flash("Invalid username/email or password.", "danger")
        return render_template("login.html"), 401
    return render_template("login.html")


@bp.route("/logout", methods=["POST"])
def logout():
    session.clear()
    flash("You have been signed out.", "info")
    return redirect(url_for("auth.login"))

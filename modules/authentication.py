"""Session auth helpers, access-control decorators, ownership checks, audit + validation helpers."""
from __future__ import annotations

import re
import time
from functools import wraps

from flask import abort, flash, g, redirect, request, session, url_for

from database.models import AuditLog, User
from extensions import db

_FAILS: dict[str, list[float]] = {}          # simple in-process login throttle
MAX_FAILS, WINDOW = 5, 600


def load_user():
    uid = session.get("uid")
    g.user = db.session.get(User, uid) if uid else None


def login_required(view):
    @wraps(view)
    def wrapped(*a, **kw):
        if g.get("user") is None:
            flash("Please sign in to continue.", "warning")
            return redirect(url_for("auth.login", next=request.path))
        return view(*a, **kw)
    return wrapped


def write_required(view):
    """Mutations need an authorised (admin/operator) account; viewers are read-only."""
    @wraps(view)
    @login_required
    def wrapped(*a, **kw):
        if not g.user.can_write:
            abort(403)
        return view(*a, **kw)
    return wrapped


def admin_required(view):
    @wraps(view)
    @login_required
    def wrapped(*a, **kw):
        if not g.user.is_admin:
            abort(403)
        return view(*a, **kw)
    return wrapped


def owned_or_404(model, obj_id, user_id=None):
    """Fetch by id only if it belongs to the current user: foreign ids look like 'not found',
    so one user can never confirm another user's records exist."""
    obj = db.session.get(model, obj_id)
    uid = user_id if user_id is not None else g.user.workspace_owner_id
    if obj is None or getattr(obj, "owner_id", None) != uid:
        abort(404)
    return obj


def audit(action: str, entity: str = "", entity_id: int | None = None, detail: str = "", user=None):
    u = user or g.get("user")
    db.session.add(AuditLog(owner_id=u.id if u else None, user_id=u.id if u else None, action=action,
                            entity=entity, entity_id=entity_id, detail=detail[:400]))


def throttled(key: str) -> bool:
    now = time.time()
    _FAILS[key] = [t for t in _FAILS.get(key, []) if now - t < WINDOW]
    return len(_FAILS[key]) >= MAX_FAILS


def record_fail(key: str):
    _FAILS.setdefault(key, []).append(time.time())


def clear_fails(key: str):
    _FAILS.pop(key, None)


def password_problem(pw: str) -> str | None:
    if len(pw or "") < 8:
        return "Password must be at least 8 characters."
    if not re.search(r"[A-Za-z]", pw) or not re.search(r"\d", pw):
        return "Password must contain letters and at least one digit."
    return None


def safe_next(target: str | None) -> str:
    """Only allow same-site relative redirects (no open redirect)."""
    if target and target.startswith("/") and not target.startswith("//") and "\\" not in target:
        return target
    return url_for("core.dashboard")


def fnum(form, name, label, lo=None, hi=None, required=True):
    """Parse a float from a form with range validation. Returns (value, error)."""
    raw = (form.get(name) or "").strip()
    if raw == "":
        return (None, f"{label} is required.") if required else (None, None)
    try:
        v = float(raw)
    except ValueError:
        return None, f"{label} must be a number."
    if v != v or v in (float("inf"), float("-inf")):
        return None, f"{label} must be a finite number."
    if lo is not None and v < lo:
        return None, f"{label} must be at least {lo}."
    if hi is not None and v > hi:
        return None, f"{label} must be at most {hi}."
    return v, None

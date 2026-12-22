"""Alert lifecycle service: dedup, cooldown, escalation, assignment, notes, notifications."""
from __future__ import annotations

from datetime import datetime

from flask import current_app

from database.models import Alert, AlertEvent, Notification, User, utcnow
from extensions import db
from modules.email_notifications import send_email
from modules.threshold_logic import (SEV_ORDER, can_transition, dedup_decision, needs_escalation)


def _as_dict(a: Alert) -> dict:
    return {"state": a.state, "resolved_at": a.resolved_at, "closed_at": a.closed_at, "last_seen": a.last_seen,
            "severity": a.severity, "first_seen": a.first_seen, "escalation_level": a.escalation_level or 0,
            "last_escalated_at": getattr(a, "_last_escalated_at", None)}


def _notify(owner_id: int, alert: Alert, text: str):
    users = User.query.filter(db.or_(User.id == owner_id, User.workspace_id == owner_id)).all()
    for user in users:
        p = user.prefs
        if SEV_ORDER.index(alert.severity) < SEV_ORDER.index(p.get("min_severity", "Low")):
            continue
        if p.get("notify_in_app", True):
            db.session.add(Notification(user_id=user.id, alert_id=alert.id, message=text[:240],
                                       severity=alert.severity))
        if p.get("notify_email") and user.email:
            send_email(user.email, f"[{alert.severity}] {alert.title}",
                       f"{alert.title}\n\n{alert.message or text}\n\nSmart Cold Storage alert.")


def raise_alert(owner_id: int, alert_type: str, dedup_key: str, severity: str, title: str, message: str = "",
                room_id=None, batch_id=None, deviation=None, duration_minutes=0.0, source_type=None,
                now: datetime | None = None, cooldown_minutes: int | None = None) -> Alert | None:
    """Create a new alert, update the continuing one, or suppress (cooldown). Never duplicates."""
    now = now or utcnow()
    cooldown = current_app.config["ALERT_COOLDOWN_MINUTES"] if cooldown_minutes is None else cooldown_minutes
    existing = (Alert.query.filter_by(owner_id=owner_id, dedup_key=dedup_key)
                .order_by(Alert.id.desc()).first())
    decision = dedup_decision(_as_dict(existing) if existing else None, now, cooldown)
    if decision == "suppress":
        return None
    if decision == "update":
        existing.occurrence_count = (existing.occurrence_count or 1) + 1
        existing.last_seen = now
        existing.duration_minutes = max(existing.duration_minutes or 0, duration_minutes or 0)
        if deviation is not None:
            existing.deviation = max(existing.deviation or 0, deviation)
        existing.message = message or existing.message
        if SEV_ORDER.index(severity) > SEV_ORDER.index(existing.severity):
            db.session.add(AlertEvent(alert_id=existing.id, event_type="severity_raised",
                                      note=f"{existing.severity} -> {severity}", at=now))
            existing.severity = severity
            _notify(owner_id, existing, f"Alert raised to {severity}: {existing.title}")
        existing.source_type = source_type or existing.source_type
        return existing
    a = Alert(owner_id=owner_id, alert_type=alert_type, dedup_key=dedup_key, severity=severity, title=title[:160],
              message=message, room_id=room_id, batch_id=batch_id, deviation=deviation,
              duration_minutes=duration_minutes or 0, first_seen=now, last_seen=now, source_type=source_type)
    db.session.add(a)
    db.session.flush()
    db.session.add(AlertEvent(alert_id=a.id, event_type="created", new_state="New", note=message[:500], at=now))
    _notify(owner_id, a, f"[{severity}] {title}")
    return a


def note_recovery(owner_id: int, dedup_prefix: str, now: datetime, text: str):
    """Condition recovered (after hysteresis). The lifecycle stays human-controlled; we log it."""
    for a in Alert.query.filter(Alert.owner_id == owner_id, Alert.dedup_key.like(dedup_prefix + "%"),
                                Alert.state.in_(("New", "Acknowledged", "In Progress"))):
        db.session.add(AlertEvent(alert_id=a.id, event_type="recovered", note=text, at=now))


def transition(alert: Alert, new_state: str, user: User, note: str = "") -> None:
    if not can_transition(alert.state, new_state):
        raise ValueError(f"Cannot move an alert from {alert.state} to {new_state}.")
    now = utcnow()
    old = alert.state
    alert.state = new_state
    if new_state == "Acknowledged":
        alert.acknowledged_at, alert.acknowledged_by = now, user.id
    elif new_state == "Resolved":
        alert.resolved_at, alert.resolved_by = now, user.id
    elif new_state == "Closed":
        alert.closed_at = now
    elif new_state == "In Progress" and old == "Resolved":
        alert.resolved_at = None
    alert.is_read = True
    db.session.add(AlertEvent(alert_id=alert.id, event_type="state_change", old_state=old, new_state=new_state,
                              user_id=user.id, note=note[:500], at=now))


def assign(alert: Alert, assignee_id: int | None, user: User):
    if assignee_id is not None:
        assignee = db.session.get(User, assignee_id)
        if assignee is None or assignee.workspace_owner_id != alert.owner_id:
            raise ValueError("Unknown assignee or user is outside this workspace.")
    alert.assigned_to = assignee_id
    db.session.add(AlertEvent(alert_id=alert.id, event_type="assigned", user_id=user.id,
                              note="Unassigned" if assignee_id is None else f"Assigned to user #{assignee_id}"))


def add_note(alert: Alert, user: User, text: str, kind: str = "note"):
    text = (text or "").strip()
    if not text:
        raise ValueError("Note text is required.")
    db.session.add(AlertEvent(alert_id=alert.id, event_type=kind, user_id=user.id, note=text[:1000]))


def run_escalations(owner_id: int, now: datetime | None = None) -> int:
    now = now or utcnow()
    minutes = current_app.config["ALERT_ESCALATION_MINUTES"]
    n = 0
    for a in Alert.query.filter(Alert.owner_id == owner_id, Alert.state.in_(("New", "Acknowledged")),
                                Alert.severity.in_(("High", "Critical"))):
        last = a.events and [e for e in a.events if e.event_type == "escalated"]
        d = _as_dict(a)
        d["last_escalated_at"] = last[-1].at if last else None
        if needs_escalation(d, now, minutes):
            a.escalation_level = (a.escalation_level or 0) + 1
            db.session.add(AlertEvent(alert_id=a.id, event_type="escalated", at=now,
                                      note=f"Unresolved for {minutes} min: escalated to level {a.escalation_level}"))
            _notify(owner_id, a, f"ESCALATED (L{a.escalation_level}): {a.title}")
            n += 1
    return n

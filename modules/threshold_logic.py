"""Pure threshold / breach / alert-policy logic (no DB, no Flask)."""
from __future__ import annotations

import math
from datetime import datetime, timedelta

SEV_ORDER = ["Low", "Medium", "High", "Critical"]
SPOILED_RISK_THRESHOLD = 70.0

ALLOWED_TRANSITIONS = {
    "New": {"Acknowledged", "In Progress", "Resolved"},
    "Acknowledged": {"In Progress", "Resolved"},
    "In Progress": {"Resolved", "Acknowledged"},
    "Resolved": {"Closed", "In Progress"},      # reopen allowed until closed
    "Closed": set(),
}


def check_range(value: float, lo: float, hi: float) -> dict:
    """Returns state in {'in_range','above','below'} and deviation magnitude (0 if in range)."""
    if value > hi:
        return {"state": "above", "deviation": round(value - hi, 2)}
    if value < lo:
        return {"state": "below", "deviation": round(lo - value, 2)}
    return {"state": "in_range", "deviation": 0.0}


def validate_range(tmin, tmax, hmin, hmax) -> str | None:
    try:
        tmin, tmax, hmin, hmax = float(tmin), float(tmax), float(hmin), float(hmax)
    except (TypeError, ValueError):
        return "All limits must be numbers."
    if tmin >= tmax:
        return "Minimum temperature must be lower than maximum temperature."
    if hmin >= hmax:
        return "Minimum humidity must be lower than maximum humidity."
    if not (-40 <= tmin and tmax <= 60):
        return "Temperature limits must be between -40 and 60 °C."
    if not (0 <= hmin and hmax <= 100):
        return "Humidity limits must be between 0 and 100 %."
    return None


def resolve_range(category: dict, configs: list[dict], room_id, now: datetime) -> dict:
    """Precedence: active (category+room) config > active (category, all rooms) config >
    category default. configs: dicts with category_id, room_id, is_active, effective_from, limits."""
    cands = []
    for c in configs:
        if c.get("category_id") != category["id"] or not c.get("is_active", True):
            continue
        try:
            vals = tuple(float(c[k]) for k in ("temp_min", "temp_max", "hum_min", "hum_max"))
        except (KeyError, TypeError, ValueError):
            continue
        if not all(math.isfinite(v) for v in vals):
            continue
        if c.get("effective_from", now) is not None and c.get("effective_from", now) <= now:
            cands.append(c)
    for want_room in (room_id, None):
        m = [c for c in cands if c.get("room_id") == want_room]
        if m:
            c = max(m, key=lambda x: x.get("effective_from", now))
            return {"temp_min": c["temp_min"], "temp_max": c["temp_max"], "hum_min": c["hum_min"],
                    "hum_max": c["hum_max"], "source": "room-specific threshold" if want_room else "category threshold"}
    return {"temp_min": category["temp_min"], "temp_max": category["temp_max"], "hum_min": category["hum_min"],
            "hum_max": category["hum_max"], "source": "category default"}


def update_breach(state: dict | None, in_range: bool, deviation: float, direction: str | None,
                  now: datetime, recovery_readings: int = 3) -> tuple[dict | None, str]:
    """Hysteresis. A breach starts on the first out-of-range reading and only ENDS after
    `recovery_readings` consecutive in-range readings. Returns (new_state, event) where event
    is one of: started|continuing|recovering|ended|none."""
    if state is None or not state.get("active"):
        if in_range:
            return state, "none"
        return ({"active": True, "started_at": now, "last_breach_at": now, "peak_deviation": deviation,
                 "direction": direction, "in_range_streak": 0}, "started")
    s = dict(state)
    if not in_range:
        s.update(last_breach_at=now, in_range_streak=0, direction=direction or s.get("direction"),
                 peak_deviation=max(s.get("peak_deviation", 0), deviation))
        return s, "continuing"
    s["in_range_streak"] = s.get("in_range_streak", 0) + 1
    if s["in_range_streak"] >= recovery_readings:
        s.update(active=False, ended_at=now)
        return s, "ended"
    return s, "recovering"


def breach_duration_minutes(state: dict, now: datetime) -> float:
    return round((now - state["started_at"]).total_seconds() / 60.0, 1)


def _bump(sev: str, n: int) -> str:
    return SEV_ORDER[min(len(SEV_ORDER) - 1, SEV_ORDER.index(sev) + n)]


def severity_for_breach(deviation: float, range_width: float, duration_min: float) -> str:
    ratio = deviation / max(range_width, 1e-6)
    base = "Low" if ratio < 0.10 else "Medium" if ratio < 0.30 else "High" if ratio < 0.60 else "Critical"
    bump = (1 if duration_min >= 60 else 0) + (1 if duration_min >= 240 else 0)
    return _bump(base, bump)


def severity_for_prediction(predicted_class: str, risk_score: float | None) -> str | None:
    if predicted_class == "Spoiled":
        return "Critical" if (risk_score or 0) >= 90 else "High"
    if predicted_class == "At Risk":
        return "High" if (risk_score or 0) >= 70 else "Medium"
    return None


def policy_for_prediction(predicted_class: str, risk_score: float | None,
                          features: dict, ranges: dict) -> str:
    """Keep a model's Spoiled class only when evidence warrants it."""
    if predicted_class != "Spoiled":
        return predicted_class
    if risk_score is not None and risk_score >= SPOILED_RISK_THRESHOLD:
        return "Spoiled"

    temp_state = check_range(
        float(features["temperature_c"]), ranges["temp_min"], ranges["temp_max"]
    )
    hum_state = check_range(
        float(features["humidity_pct"]), ranges["hum_min"], ranges["hum_max"]
    )
    has_breach = (
        temp_state["state"] != "in_range"
        or hum_state["state"] != "in_range"
        or float(features["hours_outside_temp_range"]) > 0
        or float(features["hours_outside_hum_range"]) > 0
    )
    return "Spoiled" if has_breach else "At Risk"


def severity_for_expiry(days_left: int) -> str | None:
    if days_left < 0:
        return "High"
    if days_left <= 1:
        return "High"
    if days_left <= 3:
        return "Medium"
    if days_left <= 5:
        return "Low"
    return None


def dedup_decision(existing: dict | None, now: datetime, cooldown_minutes: int) -> str:
    """create | update | suppress.
    * no open alert for the key            -> create (unless inside the cooldown after it was closed/resolved)
    * open alert (New/Ack/In Progress)     -> update (occurrence count, last_seen, severity) - never a duplicate
    * recently resolved/closed alert       -> suppress until cooldown expires, then create a new one"""
    if existing is None:
        return "create"
    if existing["state"] in ("New", "Acknowledged", "In Progress"):
        return "update"
    ended = existing.get("resolved_at") or existing.get("closed_at") or existing.get("last_seen")
    if ended and now < ended + timedelta(minutes=cooldown_minutes):
        return "suppress"
    return "create"


def needs_escalation(alert: dict, now: datetime, escalation_minutes: int, max_level: int = 2) -> bool:
    """Unresolved High/Critical alerts escalate one level per `escalation_minutes` of no progress."""
    if alert["severity"] not in ("High", "Critical") or alert["state"] not in ("New", "Acknowledged"):
        return False
    if alert.get("escalation_level", 0) >= max_level:
        return False
    since = alert.get("last_escalated_at") or alert["first_seen"]
    return now >= since + timedelta(minutes=escalation_minutes)


def can_transition(old: str, new: str) -> bool:
    return new in ALLOWED_TRANSITIONS.get(old, set())


def reading_health(last_reading_at: datetime | None, now: datetime, expected_interval_s: int,
                   stale_factor: float = 3, sim_state: str | None = None, active: bool = True) -> dict:
    """Absence of data is NEVER reported as safe."""
    if not active:
        return {"state": "inactive", "label": "Inactive room", "age_seconds": None}
    if last_reading_at is None:
        return {"state": "no_data", "label": "No readings yet", "age_seconds": None}
    age = (now - last_reading_at).total_seconds()
    if age > expected_interval_s * stale_factor:
        return {"state": "stale", "label": "Stale / missing readings", "age_seconds": int(age)}
    if sim_state == "paused":
        return {"state": "paused", "label": "Simulator paused", "age_seconds": int(age)}
    return {"state": "fresh", "label": "Receiving readings", "age_seconds": int(age)}


def hours_outside_range(readings: list[tuple], lo: float, hi: float, until: datetime,
                        max_gap_seconds: float) -> dict:
    """readings: [(timestamp, value)] sorted ascending. Each reading is held until the next
    reading (or `until`), but never longer than max_gap_seconds - gaps in data are NOT counted
    as safe OR unsafe, they are reported as uncovered time.
    Returns {'hours_outside', 'hours_covered', 'n'}."""
    outside = covered = 0.0
    for i, (ts, val) in enumerate(readings):
        end = readings[i + 1][0] if i + 1 < len(readings) else until
        span = min(max(0.0, (end - ts).total_seconds()), max_gap_seconds)
        covered += span
        if val < lo or val > hi:
            outside += span
    return {"hours_outside": round(outside / 3600, 3), "hours_covered": round(covered / 3600, 3),
            "n": len(readings)}

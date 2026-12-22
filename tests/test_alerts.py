from datetime import date, datetime, timedelta

from modules.threshold_logic import (breach_duration_minutes, can_transition, check_range, dedup_decision,
                                     needs_escalation, reading_health, resolve_range, severity_for_breach,
                                     severity_for_expiry, severity_for_prediction, update_breach, validate_range)
from modules.waste_logic import fefo_order, recommendations

NOW = datetime(2026, 1, 1, 12, 0)


def test_range_check_reports_magnitude():
    assert check_range(7.5, 0, 4) == {"state": "above", "deviation": 3.5}
    assert check_range(-1, 0, 4)["state"] == "below"
    assert check_range(2, 0, 4)["deviation"] == 0


def test_validate_range():
    assert validate_range(0, 4, 80, 90) is None
    assert validate_range(5, 4, 80, 90) and validate_range(0, 4, 90, 80) and validate_range(0, 4, 80, 120)
    assert validate_range("a", 4, 80, 90)


def test_threshold_resolution_precedence():
    cat = {"id": 1, "temp_min": 0, "temp_max": 4, "hum_min": 80, "hum_max": 90}
    cfgs = [{"category_id": 1, "room_id": None, "temp_min": 1, "temp_max": 5, "hum_min": 70, "hum_max": 85,
             "effective_from": NOW - timedelta(days=1)},
            {"category_id": 1, "room_id": 9, "temp_min": 2, "temp_max": 3, "hum_min": 75, "hum_max": 80,
             "effective_from": NOW - timedelta(days=1)}]
    assert resolve_range(cat, cfgs, 9, NOW)["temp_max"] == 3
    assert resolve_range(cat, cfgs, 7, NOW)["temp_max"] == 5
    assert resolve_range(cat, [], 7, NOW)["source"] == "category default"
    future = [{**cfgs[1], "effective_from": NOW + timedelta(days=1)}]
    assert resolve_range(cat, future, 9, NOW)["source"] == "category default"


def test_hysteresis_requires_consecutive_recovery():
    s, ev = update_breach(None, False, 2.0, "above", NOW)
    assert ev == "started" and s["active"]
    s, ev = update_breach(s, True, 0, None, NOW + timedelta(minutes=5), 3)
    assert ev == "recovering" and s["active"]
    s, ev = update_breach(s, False, 1.0, "above", NOW + timedelta(minutes=10), 3)      # relapse resets streak
    assert ev == "continuing" and s["in_range_streak"] == 0 and s["peak_deviation"] == 2.0
    for i in range(3):
        s, ev = update_breach(s, True, 0, None, NOW + timedelta(minutes=15 + i), 3)
    assert ev == "ended" and not s["active"]
    assert breach_duration_minutes({"started_at": NOW}, NOW + timedelta(minutes=90)) == 90


def test_severity_scales_with_deviation_and_duration():
    assert severity_for_breach(0.2, 4, 5) == "Low"
    assert severity_for_breach(0.2, 4, 90) == "Medium"
    assert severity_for_breach(2, 4, 5) == "High"          # 50% of range width
    assert severity_for_breach(3, 4, 5) == "Critical"      # 75% of range width
    assert severity_for_breach(2, 4, 300) == "Critical"    # High bumped twice by duration, capped
    assert severity_for_prediction("Fresh", 5) is None
    assert severity_for_prediction("Spoiled", 95) == "Critical" and severity_for_prediction("At Risk", 40) == "Medium"
    assert severity_for_expiry(-2) == "High" and severity_for_expiry(30) is None


def test_deduplication_and_cooldown():
    assert dedup_decision(None, NOW, 30) == "create"
    assert dedup_decision({"state": "New"}, NOW, 30) == "update"
    assert dedup_decision({"state": "In Progress"}, NOW, 30) == "update"
    resolved = {"state": "Resolved", "resolved_at": NOW - timedelta(minutes=10)}
    assert dedup_decision(resolved, NOW, 30) == "suppress"
    assert dedup_decision({**resolved, "resolved_at": NOW - timedelta(minutes=45)}, NOW, 30) == "create"


def test_escalation_and_lifecycle():
    a = {"severity": "High", "state": "New", "first_seen": NOW - timedelta(minutes=90), "escalation_level": 0}
    assert needs_escalation(a, NOW, 60)
    assert not needs_escalation({**a, "state": "Resolved"}, NOW, 60)
    assert not needs_escalation({**a, "severity": "Low"}, NOW, 60)
    assert not needs_escalation({**a, "escalation_level": 2}, NOW, 60)
    assert can_transition("New", "Acknowledged") and can_transition("Resolved", "Closed")
    assert not can_transition("Closed", "New") and not can_transition("New", "Closed")


def test_missing_data_is_never_safe():
    assert reading_health(None, NOW, 300)["state"] == "no_data"
    assert reading_health(NOW - timedelta(hours=2), NOW, 300)["state"] == "stale"
    assert reading_health(NOW - timedelta(seconds=60), NOW, 300)["state"] == "fresh"
    assert reading_health(NOW, NOW, 300, active=False)["state"] == "inactive"


def test_fefo_order_and_recommendations():
    today = date(2026, 1, 1)
    b = [dict(batch_code="B3", food="Milk", category="Dairy", room="R1", expiry_date=date(2026, 1, 20),
              storage_date=date(2025, 12, 28), lifecycle="in_storage", latest_class="Fresh"),
         dict(batch_code="B1", food="Fish", category="Fish", room="R1", expiry_date=date(2026, 1, 2),
              storage_date=date(2025, 12, 30), lifecycle="in_storage", latest_class="Spoiled"),
         dict(batch_code="B2", food="Rice", category="Other Perishables", room="R2", expiry_date=None,
              storage_date=date(2025, 12, 1), lifecycle="in_storage", latest_class=None),
         dict(batch_code="B0", food="Old", category="Meat", room="R2", expiry_date=date(2025, 12, 25),
              storage_date=date(2025, 12, 1), lifecycle="in_storage", latest_class=None),
         dict(batch_code="BX", food="Gone", category="Meat", room="R2", expiry_date=date(2025, 12, 1),
              storage_date=date(2025, 11, 1), lifecycle="discarded", latest_class=None)]
    order = [x["batch_code"] for x in fefo_order([dict(x) for x in b])]
    assert order == ["B0", "B1", "B3", "B2"]                       # no-expiry last, discarded excluded
    recs = recommendations(b, today, {"Room 1": 4, "Room 2": 1}, {"Meat": {"total": 4, "discarded": 2},
                                                                   "Dairy": {"total": 2, "discarded": 2}})
    rules = {r["rule"] for r in recs}
    assert {"Expired", "Approaching expiry (FEFO)", "Predicted Spoiled", "Recurring unsafe room",
            "High-wastage category"} <= rules
    assert not any(r["target"] == "Dairy" for r in recs)          # too few batches to judge


def test_hours_outside_range_does_not_count_data_gaps():
    from modules.threshold_logic import hours_outside_range
    t = NOW
    r = [(t, 2.0), (t + timedelta(minutes=10), 9.0), (t + timedelta(minutes=20), 9.5),
         (t + timedelta(hours=5), 2.0)]                       # 4h40m gap after the 9.5 reading
    out = hours_outside_range(r, 0, 4, t + timedelta(hours=5, minutes=10), max_gap_seconds=900)
    assert out["n"] == 4
    assert abs(out["hours_outside"] - (10 + 15) / 60) < 1e-3     # 10 min + capped 15 min
    assert out["hours_covered"] < 1.0                            # the gap is uncovered, not "safe"

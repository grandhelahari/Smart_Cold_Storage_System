"""Transparent rule-based FEFO and food-waste recommendations. These are RULES, not AI."""
from __future__ import annotations

from collections import Counter
from datetime import date


def fefo_order(batches: list[dict]) -> list[dict]:
    """First-Expiring-First-Out. Only batches in storage; batches with no known expiry go last
    (they cannot be ranked by expiry) and are marked as such."""
    live = [b for b in batches if b.get("lifecycle", "in_storage") == "in_storage"]
    ranked = sorted(live, key=lambda b: (b.get("expiry_date") is None, b.get("expiry_date") or date.max,
                                         b.get("storage_date") or date.max))
    for i, b in enumerate(ranked, 1):
        b["fefo_rank"] = i
        b["fefo_note"] = "no known expiry date - cannot be ranked by expiry" if b.get("expiry_date") is None else ""
    return ranked


def days_to_expiry(expiry: date | None, today: date) -> int | None:
    return None if expiry is None else (expiry - today).days


def recommendations(batches: list[dict], today: date, room_alert_counts: dict[str, int],
                    category_outcomes: dict[str, dict], near_days: int = 3,
                    repeat_alert_threshold: int = 3, min_category_batches: int = 3,
                    waste_rate_threshold: float = 0.2) -> list[dict]:
    """batches: dicts with batch_code, food, category, room, expiry_date, latest_class, lifecycle.
    room_alert_counts: room name -> number of threshold alerts in the lookback window.
    category_outcomes: category -> {'total': n, 'discarded': n}."""
    recs = []
    live = [b for b in batches if b.get("lifecycle") == "in_storage"]
    for b in fefo_order(list(live)):
        d = days_to_expiry(b.get("expiry_date"), today)
        if d is not None and d < 0:
            recs.append({"priority": 1, "rule": "Expired", "target": b["batch_code"],
                         "text": f"{b['food']} ({b['batch_code']}) passed its labelled expiry {-d} day(s) ago. "
                                 "Inspect and remove/discard according to your safety process."})
        elif d is not None and d <= near_days:
            recs.append({"priority": 2, "rule": "Approaching expiry (FEFO)", "target": b["batch_code"],
                         "text": f"{b['food']} ({b['batch_code']}) expires in {d} day(s) - dispatch or use first "
                                 f"(FEFO rank {b['fefo_rank']})."})
    for b in live:
        if b.get("latest_class") == "Spoiled":
            recs.append({"priority": 1, "rule": "Predicted Spoiled", "target": b["batch_code"],
                         "text": f"Model estimates {b['batch_code']} as Spoiled. This is an estimate: inspect it "
                                 "and record a verified outcome."})
        elif b.get("latest_class") == "At Risk":
            recs.append({"priority": 2, "rule": "Predicted At Risk", "target": b["batch_code"],
                         "text": f"Model estimates {b['batch_code']} as At Risk: check storage conditions and "
                                 "prioritise it for use."})
    for room, n in sorted(room_alert_counts.items(), key=lambda kv: -kv[1]):
        if n >= repeat_alert_threshold:
            recs.append({"priority": 2, "rule": "Recurring unsafe room", "target": room,
                         "text": f"{room} raised {n} threshold alerts in the review window - check the room's "
                                 "cooling and door practice before storing more stock."})
    for cat, o in category_outcomes.items():
        if o["total"] >= min_category_batches and o["discarded"] / o["total"] >= waste_rate_threshold:
            rate = 100 * o["discarded"] / o["total"]
            recs.append({"priority": 3, "rule": "High-wastage category", "target": cat,
                         "text": f"{cat}: {o['discarded']} of {o['total']} batches discarded ({rate:.0f}%). "
                                 "Consider smaller purchase batches or tighter turnover."})
    recs.sort(key=lambda r: (r["priority"], r["rule"]))
    return recs

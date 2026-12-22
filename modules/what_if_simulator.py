"""What-If scenarios: a pure model query. Reads configuration + the latest reading for the
comparison baseline, but NEVER writes to inventory, readings, predictions, alerts or run history."""
from __future__ import annotations

from datetime import datetime

from database.models import FoodCategory, SensorReading, StorageRoom
from modules import model_management as mm
from modules.monitoring import threshold_dicts
from modules.threshold_logic import resolve_range
from modules.reference_data import CLASSES


def _features(cat_name, rng, temp, hum, hours):
    """Assumption (shown in the UI): the chosen temperature/humidity are held for the whole duration,
    so the time outside the safe range equals the duration when the value is outside it."""
    out_t = hours if (temp < rng["temp_min"] or temp > rng["temp_max"]) else 0.0
    out_h = hours if (hum < rng["hum_min"] or hum > rng["hum_max"]) else 0.0
    return {"food_category": cat_name, "temperature_c": temp, "humidity_pct": hum, "storage_hours": hours,
            "hours_outside_temp_range": out_t, "hours_outside_hum_range": out_h}


def run_what_if(owner_id: int, category: FoodCategory, room: StorageRoom | None, temp: float, hum: float,
                hours: float, now: datetime) -> dict:
    pred = mm.get_predictor(owner_id)
    rng = resolve_range({"id": category.id, "temp_min": category.temp_min, "temp_max": category.temp_max,
                         "hum_min": category.hum_min, "hum_max": category.hum_max},
                        threshold_dicts(owner_id), room.id if room else None, now)
    base = {"range": rng, "assumption": "Temperature and humidity are assumed constant for the whole duration.",
            "inputs": {"category": category.name, "room": room.name if room else None, "temperature_c": temp,
                       "humidity_pct": hum, "storage_hours": hours}}
    if pred is None:
        return {**base, "status": "no_model",
                "reason": "No production model. Import a dataset, train a candidate and promote it first."}
    scenario = pred.predict(_features(category.name, rng, temp, hum, hours))
    out = {**base, "status": scenario["status"], "scenario": scenario, "current": None, "influence": [],
           "shelf_life": {"enabled": False, "reason": mm.shelf_life_status(owner_id).get("reason")
                          if not mm.shelf_life_status(owner_id)["enabled"] else "Available on batch pages."}}
    if scenario["status"] != "ok":
        out["reason"] = scenario["reason"]
        return out
    last = None
    if room:
        last = (SensorReading.query.filter_by(owner_id=owner_id, room_id=room.id)
                .order_by(SensorReading.recorded_at.desc()).first())
    if last:
        cur = pred.predict(_features(category.name, rng, last.temperature_c, last.humidity_pct, hours))
        out["current"] = {**cur, "temperature_c": last.temperature_c, "humidity_pct": last.humidity_pct,
                          "source_type": last.source_type, "recorded_at": last.recorded_at}
        if cur["status"] == "ok":
            changes = {"temperature_c": last.temperature_c, "humidity_pct": last.humidity_pct}
            for key, cur_val in changes.items():
                scn = {"temperature_c": temp, "humidity_pct": hum}
                if abs(scn[key] - cur_val) < 1e-9:
                    continue
                reverted = dict(scn, **{key: cur_val})
                alt = pred.predict(_features(category.name, rng, reverted["temperature_c"],
                                             reverted["humidity_pct"], hours))
                if alt["status"] == "ok":
                    out["influence"].append({"input": key, "scenario_value": scn[key], "current_value": cur_val,
                                             "risk_score_effect": round(scenario["risk_score"] - alt["risk_score"], 1)})
    out["influence"].sort(key=lambda d: abs(d["risk_score_effect"]), reverse=True)
    return out

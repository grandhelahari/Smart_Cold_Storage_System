"""Pure, seeded simulation engine. Generates software-simulated readings only.
Nothing here is, or may be presented as, a real sensor reading."""
from __future__ import annotations

from datetime import datetime, timedelta

import numpy as np

SCENARIO_NAMES = ["Stable Storage", "Gradual Temperature Rise", "Humidity Fluctuation",
                  "Door-Open-like Disturbance", "Prolonged Unsafe Conditions"]
QUALITY_TESTS = ["delayed_readings", "missing_intervals", "abnormal_spikes"]


def _shape(scenario: str, tick: int, ticks: int, rng, t_mid, t_half, h_mid, h_half):
    p = tick / max(1, ticks - 1)
    t = t_mid + rng.normal(0, 0.15 * t_half)
    h = h_mid + rng.normal(0, 0.10 * h_half)
    if scenario == "Gradual Temperature Rise":
        t += p * 2.8 * t_half
    elif scenario == "Humidity Fluctuation":
        h += 1.8 * h_half * np.sin(2 * np.pi * tick / max(6, ticks / 4.0)) + rng.normal(0, 0.2 * h_half)
    elif scenario == "Door-Open-like Disturbance":
        period = max(12, ticks // 5)
        k = tick % period
        if k < 4:
            t += (2.2 - 0.5 * k) * t_half * (1.0 + rng.normal(0, 0.05))
            h += 0.8 * h_half
    elif scenario == "Prolonged Unsafe Conditions":
        if p > 0.10:
            t += 1.8 * t_half + rng.normal(0, 0.2 * t_half)
            h += 1.6 * h_half
    return t, h


def generate_series(rooms: list[dict], scenario: str, seed: int, ticks: int, start: datetime,
                    interval_seconds: float, quality_tests: list[str] | None = None) -> list[dict]:
    """rooms: [{key, temp_min, temp_max, hum_min, hum_max}]  (key = any hashable id).
    Deterministic for a given (rooms, scenario, seed, ticks, quality_tests): independent
    room streams, each with its own RNG derived from the seed."""
    if scenario not in SCENARIO_NAMES:
        raise ValueError(f"Unknown scenario '{scenario}'")
    if ticks < 1 or interval_seconds <= 0:
        raise ValueError("ticks and interval must be positive")
    tests = set(quality_tests or [])
    unknown = tests - set(QUALITY_TESTS)
    if unknown:
        raise ValueError(f"Unknown quality tests: {sorted(unknown)}")
    out = []
    for idx, room in enumerate(rooms):
        rng = np.random.default_rng([seed, idx])
        t_mid = (room["temp_min"] + room["temp_max"]) / 2
        t_half = max(0.5, (room["temp_max"] - room["temp_min"]) / 2)
        h_mid = (room["hum_min"] + room["hum_max"]) / 2
        h_half = max(2.0, (room["hum_max"] - room["hum_min"]) / 2)
        for tick in range(ticks):
            t, h = _shape(scenario, tick, ticks, rng, t_mid, t_half, h_mid, h_half)
            flag = None
            when = start + timedelta(seconds=tick * interval_seconds)
            # data-quality tests are tagged so they can never be confused with real behaviour
            if "missing_intervals" in tests and rng.random() < 0.05:
                continue                                    # reading never arrives (a gap)
            if "abnormal_spikes" in tests and rng.random() < 0.03:
                t += rng.choice([-1, 1]) * 4 * t_half
                flag = "spike"
            if "delayed_readings" in tests and rng.random() < 0.05:
                when = when + timedelta(seconds=interval_seconds * 1.5)
                flag = flag or "delayed"
            out.append({"room_key": room["key"], "tick": tick, "recorded_at": when,
                        "temperature_c": round(float(t), 2),
                        "humidity_pct": round(float(np.clip(h, 0, 100)), 1), "quality_flag": flag})
    out.sort(key=lambda r: (r["tick"], str(r["room_key"])))
    return out

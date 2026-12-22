from datetime import datetime

import pytest

from modules.simulation_engine import SCENARIO_NAMES, generate_series

ROOMS = [{"key": 1, "temp_min": 0, "temp_max": 4, "hum_min": 80, "hum_max": 90},
         {"key": 2, "temp_min": 2, "temp_max": 8, "hum_min": 85, "hum_max": 95}]
T0 = datetime(2026, 1, 1)


def series(scn, seed=5, ticks=60, **kw):
    return generate_series(ROOMS, scn, seed, ticks, T0, 60, **kw)


def test_reproducible_with_same_seed_and_different_with_other_seed():
    assert series("Stable Storage") == series("Stable Storage")
    assert series("Stable Storage", seed=6) != series("Stable Storage")


def test_independent_room_streams():
    s = series("Stable Storage")
    r1 = [x["temperature_c"] for x in s if x["room_key"] == 1]
    r2 = [x["temperature_c"] for x in s if x["room_key"] == 2]
    assert r1 != r2 and len(r1) == len(r2) == 60


def test_scenarios_behave_as_named():
    stable = [x["temperature_c"] for x in series("Stable Storage") if x["room_key"] == 1]
    assert all(0 <= t <= 4 for t in stable)
    rise = [x["temperature_c"] for x in series("Gradual Temperature Rise") if x["room_key"] == 1]
    assert rise[-1] > 4 and rise[-1] > rise[0]
    unsafe = [x for x in series("Prolonged Unsafe Conditions") if x["room_key"] == 1 and x["tick"] > 12]
    assert all(x["temperature_c"] > 4 for x in unsafe)
    hum = [x["humidity_pct"] for x in series("Humidity Fluctuation") if x["room_key"] == 1]
    assert max(hum) > 90 and min(hum) < 80


def test_quality_tests_are_tagged_and_create_gaps():
    s = series("Stable Storage", ticks=400, quality_tests=["missing_intervals", "abnormal_spikes", "delayed_readings"])
    assert len([x for x in s if x["room_key"] == 1]) < 400            # gaps exist
    flags = {x["quality_flag"] for x in s}
    assert {"spike", "delayed"} <= flags


def test_invalid_input_rejected():
    with pytest.raises(ValueError):
        series("Not A Scenario")
    with pytest.raises(ValueError):
        generate_series(ROOMS, "Stable Storage", 1, 0, T0, 60)
    with pytest.raises(ValueError):
        series("Stable Storage", quality_tests=["bogus"])


def test_all_named_scenarios_run():
    for n in SCENARIO_NAMES:
        assert series(n)

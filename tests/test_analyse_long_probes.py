"""The long-probe analysis on synthetic histories whose answer is built in:
a slow mode of known size (or none), probes that repeat exactly or
scatter by a known amount, and the runs the criteria must leave out — air
that drifts, a cable that starts warm, a probe the controller abandoned."""

import importlib.util
import json
import pathlib
import random
import sys
import time

import pytest

from wallmonitor import thermal
from wallmonitor.db import Database

spec = importlib.util.spec_from_file_location(
    "analyse_long_probes", pathlib.Path(__file__).parent.parent / "contrib" / "analyse_long_probes.py"
)
alp = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = alp
spec.loader.exec_module(alp)

TAU_S = 720.0
RISE_REF = 30.0
DT = 20.0
DAY = 86400.0
PROBE_REASON = "calibration probe due (cold cable): capping to 40A for 75min"


@pytest.fixture
def db(tmp_path):
    database = Database(str(tmp_path / "test.db"))
    yield database
    database.close()


def _seed(db, start_ts, air_c, steps, rise_ref=RISE_REF, slow_c=0.0, slow_tau_s=3600.0, slow_exp=2.0,
          air_drift_c=0.0, warm_c=0.0, noise_c=0.0, rng=None):
    """Idle lead-in at the idle level for the air, then charging segments
    [(amps, seconds), ...] on a first-order model with the I^2 law, plus a
    slow mode of slow_c at 48 A that scales as I^slow_exp. Air ramps linearly by air_drift_c over the
    charge; warm_c starts the handle that far above its idle level."""
    total = sum(s for _, s in steps)
    ts = start_ts - 1800
    while ts < start_ts:
        db.insert_vitals(ts, {
            "vehicle_connected": 0, "contactor_closed": 0, "vehicle_current_a": 0.0,
            "handle_temp_c": round(thermal.idle_handle_c(air_c), 2), "pcba_temp_c": 38.0, "mcu_temp_c": 46.0,
        }, None, 0.0)
        ts += DT
    for minute in range(-30, int(total / 60) + 2):
        frac = min(max(minute * 60.0 / total, 0.0), 1.0)
        db.insert_ambient(start_ts + 60 * minute, air_c + air_drift_c * frac)
    sid = db.start_session(start_ts)
    temp = thermal.idle_handle_c(air_c) + warm_c
    slow = 0.0
    ts = start_ts
    for amps, seconds in steps:
        end = ts + seconds
        while ts < end:
            air = air_c + air_drift_c * min((ts - start_ts) / total, 1.0)
            jitter = rng.gauss(0.0, noise_c) if rng is not None and noise_c else 0.0
            db.insert_vitals(ts, {
                "vehicle_connected": 1, "contactor_closed": 1, "vehicle_current_a": amps,
                "handle_temp_c": round(temp + slow + jitter, 3), "pcba_temp_c": 55.0, "mcu_temp_c": 50.0,
            }, sid, amps * 233.0)
            scale = (amps / thermal.REF_CURRENT_A) ** 2
            temp += DT * (air + rise_ref * scale - temp) / TAU_S
            slow += DT * (slow_c * (amps / thermal.REF_CURRENT_A) ** slow_exp - slow) / slow_tau_s
            ts += DT
    db.close_session(sid, ts, "vehicle_disconnected")
    return sid


def _probe(db, start_ts, air_c, hold_s=4500.0, **kw):
    """A long cold probe as the controller runs one: two minutes at full
    rate, the cap to 40 A, the hold, then back to full rate."""
    sid = _seed(db, start_ts, air_c, [(48.6, 120), (40.0, hold_s), (48.6, 600)], **kw)
    db.add_event(start_ts + 120 - 10, "amp_capped", {
        "to_a": 40.0, "reason": PROBE_REASON, "probe": {"amps": 40.0, "cable": "cold"},
    })
    db.add_event(start_ts + 120 + hold_s + 5, "amp_restored", {
        "to_a": 48.0, "reason": "probe complete: held 40A for 75min, restoring to 48A",
    })
    return sid


def _history(db, now, n=4, slow_c=0.0, air_c=10.0, rng=None, rise_sd=0.0, slow_exp=2.0, slow_tau_s=3600.0):
    """Full-rate cold starts long enough to be the comparison group."""
    for i in range(n):
        rise = RISE_REF + (rng.gauss(0.0, rise_sd) if rng and rise_sd else 0.0)
        _seed(db, now - (45.5 - i) * DAY, air_c, [(48.6, 4800)], rise_ref=rise, slow_c=slow_c, slow_exp=slow_exp,
              slow_tau_s=slow_tau_s)


def _run(tmp_path, capsys, *extra):
    out = tmp_path / "probes.json"
    assert alp.main(["--db", str(tmp_path / "test.db"), "--json", str(out), "--verbose", *extra]) == 0
    return json.loads(out.read_text()), capsys.readouterr().out


def test_a_slow_mode_shows_as_excess_and_scales_with_the_current_law(db, tmp_path, capsys):
    now = time.time()
    rng = random.Random(1)
    _history(db, now, n=6, slow_c=40.0, slow_tau_s=14400.0, rng=rng, rise_sd=0.6)
    for i in range(6):
        _probe(db, now - (20 - 3 * i) * DAY, 10.0, slow_c=40.0, slow_tau_s=14400.0, rise_ref=RISE_REF + rng.gauss(0.0, 0.6))
    data, text = _run(tmp_path, capsys)
    slow = data["slow_mode"]
    assert slow["n_probes"] == 6 and slow["n_full_rate"] == 6
    assert slow["excess_c"] >= 2.0 and slow["excess_pass"] is True
    # The slow mode was built on the I^2 law, so the probe/full-rate ratio is
    # about (40/48.6)^2 = 0.68 and its interval covers the prediction.
    assert slow["ratio"] == pytest.approx(0.68, abs=0.06)
    assert slow["ratio_pass"] is True
    assert "build the two-mode model" in text
    # The excess ratio the plan first named reads further from the law.
    assert slow["excess_ratio"] < slow["ratio"]


def test_a_slow_mode_that_ignores_the_current_fails_the_law(db, tmp_path, capsys):
    # Slow warming of the same size at 40 A as at full rate: the structure
    # warming, not resistive heat. The ratio is about 1, not 0.68.
    now = time.time()
    rng = random.Random(2)
    _history(db, now, n=6, slow_c=6.0, slow_exp=0.0, rng=rng, rise_sd=0.6)
    for i in range(6):
        _probe(db, now - (20 - 3 * i) * DAY, 10.0, slow_c=6.0, slow_exp=0.0,
               rise_ref=RISE_REF + rng.gauss(0.0, 0.6))
    data, text = _run(tmp_path, capsys)
    slow = data["slow_mode"]
    assert slow["ratio"] > 0.85
    assert slow["ratio_pass"] is False
    assert "no second time constant" in text


def test_no_slow_mode_reads_no_excess_and_says_ship_the_offset(db, tmp_path, capsys):
    now = time.time()
    _history(db, now, n=4)
    for i in range(5):
        _probe(db, now - (20 - 3 * i) * DAY, 10.0)
    data, text = _run(tmp_path, capsys)
    slow = data["slow_mode"]
    assert abs(slow["excess_c"]) < 0.5
    assert slow["excess_pass"] is False
    assert "no second time constant" in text


def test_drifting_air_and_a_warm_cable_do_not_qualify(db, tmp_path, capsys):
    now = time.time()
    _history(db, now, n=3)
    _probe(db, now - 10 * DAY, 10.0, air_drift_c=3.0)
    _probe(db, now - 7 * DAY, 10.0, warm_c=4.0)
    _probe(db, now - 4 * DAY, 10.0)
    data, _ = _run(tmp_path, capsys)
    probes = sorted(data["probes"], key=lambda p: p["start_ts"])
    assert [p["qualifies"] for p in probes] == [False, False, True]
    assert "air drift" in probes[0]["why_not"]
    assert "start offset" in probes[1]["why_not"]


def test_an_abandoned_probe_is_kept_at_the_length_it_reached(db, tmp_path, capsys):
    now = time.time()
    _history(db, now, n=3)
    start = now - 5 * DAY
    _seed(db, start, 10.0, [(48.6, 120), (40.0, 3000), (32.0, 900)])
    db.add_event(start + 110, "amp_capped", {
        "to_a": 40.0, "reason": PROBE_REASON, "probe": {"amps": 40.0, "cable": "cold"},
    })
    db.add_event(start + 120 + 3000 + 5, "amp_capped", {
        "to_a": 32.0, "reason": "forecast trips at 40A; probe abandoned (thermal cap below the 40A probe current)",
    })
    data, text = _run(tmp_path, capsys)
    (probe,) = data["probes"]
    assert probe["outcome"] == "abandoned: thermal cap"
    assert probe["reached_min"] == pytest.approx(50.0, abs=1.0)
    assert probe["excess_c"] is not None and probe["r75_c"] is None and probe["r30_c"] is not None
    assert "abandoned: thermal cap: 1" in text


def test_short_probes_and_probes_before_since_are_not_long_probes(db, tmp_path, capsys):
    now = time.time()
    _history(db, now, n=3)
    start = now - 6 * DAY
    _seed(db, start, 10.0, [(48.6, 120), (40.0, 2400), (48.6, 600)])
    db.add_event(start + 110, "amp_capped", {
        "to_a": 40.0, "reason": "calibration probe due (cold cable): capping to 40A for 40min",
        "probe": {"amps": 40.0, "cable": "cold"},
    })
    _probe(db, now - 30 * DAY, 10.0)
    _probe(db, now - 3 * DAY, 10.0)
    since = time.strftime("%Y-%m-%d", time.localtime(now - 20 * DAY))
    data, _ = _run(tmp_path, capsys, "--since", since)
    assert len(data["probes"]) == 1
    # A probe's run is never counted as a full-rate comparison.
    assert all(f["current_a"] > 45 for f in data["full_rate"])


def test_identical_probes_pass_the_scatter_look(db, tmp_path, capsys):
    now = time.time()
    _history(db, now, n=3)
    for i in range(12):
        _probe(db, now - (40 - 3 * i) * DAY, 10.0 + (i % 3))
    data, text = _run(tmp_path, capsys)
    scatter = data["scatter"]
    assert scatter["n_matched"] == 12
    assert scatter["scatter_k"] < 0.3
    assert scatter["verdict"].startswith("pass")


def test_scatter_is_withheld_before_the_look_unless_peeking(db, tmp_path, capsys):
    now = time.time()
    _history(db, now, n=3)
    for i in range(4):
        _probe(db, now - (20 - 3 * i) * DAY, 10.0)
    data, text = _run(tmp_path, capsys)
    assert "scatter_k" not in data["scatter"]
    assert "waiting: 4 of 12" in text
    data, text = _run(tmp_path, capsys, "--peek")
    assert "scatter_k" in data["scatter"] and "not the planned look" in data["scatter"]["verdict"]


def _measured(r75, air=10.0):
    return alp.Measured(1, 0.0, 40.0, "probe", 75.0, 75.0, "complete", r75_c=r75, air_r75_c=air, qualifies=True)


@pytest.mark.parametrize("n, spread, verdict", [
    (12, 0.5, "pass"),
    (12, 1.2, "one final look"),  # MAD-scatter of 1.4826 * 1.2 ≈ 1.78 K
    (12, 1.6, "stop"),            # ≈ 2.37 K
    (16, 1.2, "stop"),            # the final look: only a pass carries on
])
def test_the_look_rule(n, spread, verdict):
    # Alternating ±spread around 20 K: the median absolute deviation is spread.
    rows = [_measured(20.0 + (spread if i % 2 else -spread)) for i in range(n)]
    out = alp.scatter_verdict(rows, peek=False)
    assert out["scatter_k"] == pytest.approx(alp.MAD_TO_SD * spread)
    assert out["verdict"].startswith(verdict)


def test_air_matching_leaves_out_probes_in_other_weather():
    rows = [_measured(20.0, air) for air in (8, 9, 10, 11, 12, 10, 9, 11, 10, 10, 9, 11)]
    rows += [_measured(35.0, 25.0)]
    matched = alp.air_matched(rows, "r75_c", "air_r75_c")
    assert len(matched) == 12 and all(row.air_r75_c < 20 for row in matched)


def test_next_step_logic():
    assert alp.slow_mode_next_step_ok({"excess_pass": False}) is False
    assert alp.slow_mode_next_step_ok({"excess_pass": True}) is None
    assert alp.slow_mode_next_step_ok({"excess_pass": True, "ratio_ci": None, "ratio_pass": None}) is False
    assert alp.slow_mode_next_step_ok({"excess_pass": True, "ratio_ci": (0.5, 0.8), "ratio_pass": True}) is True

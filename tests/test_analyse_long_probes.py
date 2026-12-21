"""The long-probe analysis on synthetic histories whose answer is built in:
a slow mode of known size and current law (or none), probes that repeat
exactly or scatter by a known amount, and the runs the criteria must leave
out — air that drifts, a cable that starts warm, a probe the controller
abandoned."""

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
COMPLETE_REASON = "probe complete: held 40A for 75min, restoring to 48A"


@pytest.fixture
def db(tmp_path):
    database = Database(str(tmp_path / "test.db"))
    yield database
    database.close()


def _seed(db, start_ts, air_c, steps, rise_ref=RISE_REF, slow_c=0.0, slow_tau_s=3600.0, slow_exp=2.0,
          air_drift_c=0.0, warm_c=0.0, noise_c=0.0, air_noise_c=0.0, rng=None, plug_lead_s=0.0):
    """Idle lead-in at the idle level for the air, then charging segments
    [(amps, seconds), ...] from start_ts on a first-order model with the I^2
    law, plus a slow mode of slow_c at 48 A that scales as I^slow_exp. Air
    ramps linearly by air_drift_c over the charge; warm_c starts the handle
    that far above its idle level; the session opens plug_lead_s before the
    charge starts (a scheduled charge)."""
    total = sum(s for _, s in steps)
    idle = thermal.idle_handle_c(air_c)
    ts = start_ts - 1800 - plug_lead_s
    sid = None
    while ts < start_ts:
        if sid is None and plug_lead_s and ts >= start_ts - plug_lead_s:
            sid = db.start_session(ts)
        db.insert_vitals(ts, {
            "vehicle_connected": int(sid is not None), "contactor_closed": 0, "vehicle_current_a": 0.0,
            "handle_temp_c": round(idle, 2), "pcba_temp_c": 38.0, "mcu_temp_c": 46.0,
        }, sid, 0.0)
        ts += DT
    if sid is None:
        sid = db.start_session(start_ts)
    for minute in range(-30 - int(plug_lead_s / 60), int(total / 60) + 2):
        frac = min(max(minute * 60.0 / total, 0.0), 1.0)
        jitter = rng.gauss(0.0, air_noise_c) if rng is not None and air_noise_c else 0.0
        db.insert_ambient(start_ts + 60 * minute, round(air_c + air_drift_c * frac + jitter, 2))
    temp = idle + warm_c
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


def _probe(db, start_ts, air_c, hold_s=4500.0, complete_event=True, **kw):
    """A long cold probe as the controller runs one: two minutes at full
    rate, the cap to 40 A, the hold, then back to full rate."""
    sid = _seed(db, start_ts, air_c, [(48.6, 120), (40.0, hold_s), (48.6, 600)], **kw)
    db.add_event(start_ts + 120 - 10, "amp_capped", {
        "to_a": 40.0, "reason": PROBE_REASON, "probe": {"amps": 40.0, "cable": "cold"},
    })
    reason = COMPLETE_REASON if complete_event else "operator restore"
    db.add_event(start_ts + 120 + hold_s + 5, "amp_restored", {"to_a": 48.0, "reason": reason})
    return sid


def _history(db, now, n=4, slow_c=0.0, air_c=10.0, rng=None, rise_sd=0.0, slow_exp=2.0, slow_tau_s=3600.0,
             **kw):
    """Full-rate cold starts long enough to be the comparison group."""
    for i in range(n):
        rise = RISE_REF + (rng.gauss(0.0, rise_sd) if rng and rise_sd else 0.0)
        _seed(db, now - (45.5 - i) * DAY, air_c, [(48.6, 4800)], rise_ref=rise, slow_c=slow_c, slow_exp=slow_exp,
              slow_tau_s=slow_tau_s, rng=rng, **kw)


def _series(db, now, n_probes, slow_c, slow_exp, slow_tau_s, seed, rise_sd=0.6, noise_c=0.0, air_noise_c=0.0,
            n_full=6):
    """Full-rate history and probes sharing one slow mode, with run-to-run
    spread in the rise and optional measurement noise."""
    rng = random.Random(seed)
    kw = dict(slow_c=slow_c, slow_exp=slow_exp, slow_tau_s=slow_tau_s, noise_c=noise_c, air_noise_c=air_noise_c)
    _history(db, now, n=n_full, rng=rng, rise_sd=rise_sd, **kw)
    for i in range(n_probes):
        rise = RISE_REF + (rng.gauss(0.0, rise_sd) if rise_sd else 0.0)
        _probe(db, now - (30 - 3 * i) * DAY, 10.0, rise_ref=rise, rng=rng, **kw)


def _run(tmp_path, capsys, *extra):
    out = tmp_path / "probes.json"
    assert alp.main(["--db", str(tmp_path / "test.db"), "--json", str(out), "--verbose", *extra]) == 0
    return json.loads(out.read_text()), capsys.readouterr().out


# --- criteria (a) and (b): the slow mode -------------------------------------


def test_a_slow_mode_on_the_joule_law_passes_both_criteria(db, tmp_path, capsys):
    now = time.time()
    _series(db, now, 8, slow_c=40.0, slow_exp=2.0, slow_tau_s=14400.0, seed=1, noise_c=0.05, air_noise_c=0.1)
    data, text = _run(tmp_path, capsys)
    slow, law = data["slow_mode"], data["slow_mode"]["law"]
    assert slow["n_probes"] == 8 and slow["provisional"] is False
    assert slow["excess_c"] >= 2.0 and slow["excess_pass"] is True
    # Built on I^2: the slow-mode ratio is (40/48.6)^2 = 0.68, inside the
    # band and below a current-independent 1.0.
    assert law["ratio"] == pytest.approx(0.677, abs=0.04)
    assert law["verdict"] == "PASS"
    assert law["ratio_ci"][1] < 1.0
    assert law["exponent"] == pytest.approx(2.0, abs=0.4)
    assert "build the two-mode model" in text
    # The excess ratio the plan first named reads further from the law.
    assert slow["excess_ratio"] < law["ratio"]


def test_the_band_is_the_law_itself_not_a_tolerance(db, tmp_path, capsys):
    # No noise at all: the ratio's interval is a point, so it passes only if
    # the band holds the true law. The band reaches I^2 even though the
    # install's fitted exponent, pulled down by the slow mode, sits below 2.
    now = time.time()
    _series(db, now, 8, slow_c=16.0, slow_exp=2.0, slow_tau_s=7200.0, seed=3, rise_sd=0.0)
    data, _ = _run(tmp_path, capsys)
    law = data["slow_mode"]["law"]
    lo, hi = law["ratio_ci"]
    assert hi - lo < 0.02
    assert law["current_exp"] < 2.0
    se = law["current_exp_se"] or 0.0
    assert law["band"][0] == pytest.approx(law["base"] ** 2)
    assert law["band"][1] == pytest.approx(law["base"] ** (law["current_exp"] - 2 * se))
    assert law["ratio"] == pytest.approx(law["base"] ** 2, abs=0.015)
    assert law["verdict"] == "PASS"


def test_a_slow_mode_that_ignores_the_current_never_passes_the_law(db, tmp_path, capsys):
    # Slow warming of the same size at 40 A as at full rate (the structure
    # warming, not resistive heat), with measurement noise.
    now = time.time()
    _series(db, now, 8, slow_c=16.0, slow_exp=0.0, slow_tau_s=7200.0, seed=2, noise_c=0.05, air_noise_c=0.1)
    data, text = _run(tmp_path, capsys)
    law = data["slow_mode"]["law"]
    assert law["ratio"] > 0.9
    assert law["verdict"] in ("FAIL", "INCONCLUSIVE")
    assert "build the two-mode model" not in text


def test_no_slow_mode_reads_no_excess_and_says_ship_the_offset(db, tmp_path, capsys):
    # Only four full-rate runs: too few for the law, but an excess FAIL at
    # eight probes does not need them.
    now = time.time()
    _history(db, now, n=4)
    for i in range(8):
        _probe(db, now - (30 - 3 * i) * DAY, 10.0)
    data, text = _run(tmp_path, capsys)
    slow = data["slow_mode"]
    assert abs(slow["excess_c"]) < 0.5
    assert slow["excess_pass"] is False
    # The rise still grows past the window (the fast mode has not finished),
    # by what a single time constant gives and no more.
    assert slow["late_rise_c"] == pytest.approx(slow["late_rise_fast_c"], abs=0.3)
    assert "no second time constant" in text
    # With no slow warming at full rate the ratio has nothing to divide by.
    assert slow["law"]["verdict"] == "INCONCLUSIVE"


def test_the_verdicts_are_provisional_below_eight_probes(db, tmp_path, capsys):
    now = time.time()
    _history(db, now, n=4)
    for i in range(5):
        _probe(db, now - (20 - 3 * i) * DAY, 10.0)
    data, text = _run(tmp_path, capsys)
    assert data["slow_mode"]["provisional"] is True
    assert data["slow_mode"]["excess_pass"] is False
    assert "provisional: wait for 8 qualifying probes (have 5)" in text
    assert "no second time constant" not in text


# --- which runs count --------------------------------------------------------


def test_drifting_air_and_a_warm_cable_do_not_qualify(db, tmp_path, capsys):
    now = time.time()
    _history(db, now, n=3)
    _probe(db, now - 10 * DAY, 10.0, air_drift_c=3.0)
    _probe(db, now - 7 * DAY, 10.0, warm_c=4.0)
    _probe(db, now - 4 * DAY, 10.0)
    data, text = _run(tmp_path, capsys)
    probes = sorted(data["probes"], key=lambda p: p["start_ts"])
    assert [p["qualifies"] for p in probes] == [False, False, True]
    assert "air drift" in probes[0]["why_not"]
    assert "start offset" in probes[1]["why_not"]
    # 10 C air is below the built-in idle model's range: flagged, not hidden.
    assert all(p["idle_out_of_range"] for p in probes)
    assert "3 probes started outside it" in text


def test_a_charge_that_starts_an_hour_after_plug_in_still_qualifies(db, tmp_path, capsys):
    now = time.time()
    _history(db, now, n=3)
    _probe(db, now - 4 * DAY, 10.0, plug_lead_s=3600.0)
    data, _ = _run(tmp_path, capsys)
    (probe,) = data["probes"]
    assert probe["start_offset_c"] == pytest.approx(0.0, abs=0.2)
    assert probe["head_min"] == pytest.approx(2.0, abs=0.4)
    assert probe["qualifies"] is True


def test_a_brief_draw_at_plug_in_does_not_move_the_charge_start(db, tmp_path, capsys):
    # The car draws for 40 s at plug-in, then waits an hour for its schedule.
    now = time.time()
    _history(db, now, n=3)
    start = now - 4 * DAY
    _probe(db, start, 10.0, plug_lead_s=3600.0)
    sid = db.sessions_range(start - 3700, start)[0]["id"]
    for k in range(3):
        db.insert_vitals(start - 3590 + 10 + 20 * k, {
            "vehicle_connected": 1, "contactor_closed": 1, "vehicle_current_a": 48.6,
            "handle_temp_c": round(thermal.idle_handle_c(10.0), 2), "pcba_temp_c": 40.0, "mcu_temp_c": 46.0,
        }, sid, 11000.0)
    data, _ = _run(tmp_path, capsys)
    (probe,) = data["probes"]
    assert probe["head_min"] == pytest.approx(2.0, abs=0.4)
    assert probe["late_slope_k10"] is not None and probe["qualifies"] is True


def test_an_invalid_handle_read_in_the_head_does_not_cost_the_probe(db, tmp_path, capsys):
    # The device reports 255 for a momentarily invalid read, often at a
    # connector transition: one lands in the probe's two minutes at full rate.
    now = time.time()
    _history(db, now, n=3)
    start = now - 4 * DAY
    sid = _probe(db, start, 10.0)
    db.insert_vitals(start + 60 + 10, {
        "vehicle_connected": 1, "contactor_closed": 1, "vehicle_current_a": 48.6,
        "handle_temp_c": 255, "pcba_temp_c": 55.0, "mcu_temp_c": 50.0,
    }, sid, 11000.0)
    data, _ = _run(tmp_path, capsys)
    (probe,) = data["probes"]
    assert probe["head_min"] == pytest.approx(2.0, abs=0.4)
    assert probe["start_offset_c"] == pytest.approx(0.0, abs=0.2)
    assert probe["qualifies"] is True


def test_the_cars_own_air_sensor_is_ignored(db, tmp_path, capsys):
    now = time.time()
    _history(db, now, n=3)
    start = now - 4 * DAY
    _probe(db, start, 10.0)
    for minute in range(-30, 90):
        db.insert_ambient(start + 60 * minute + 30, 30.0, source="car")
    data, _ = _run(tmp_path, capsys)
    (probe,) = data["probes"]
    assert probe["air_last_c"] == pytest.approx(10.0, abs=0.01)
    assert probe["qualifies"] is True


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
    data, text = _run(tmp_path, capsys, "--peek")
    (probe,) = data["probes"]
    assert probe["outcome"] == "abandoned: thermal cap"
    assert probe["reached_min"] == pytest.approx(50.0, abs=1.0)
    assert probe["excess_c"] is not None and probe["r75_c"] is None and probe["r30_c"] is not None
    assert probe["late_slope_k10"] is None
    assert "abandoned: thermal cap: 1" in text


def test_a_probe_just_short_of_its_hold_is_complete_only_if_the_controller_says_so(db, tmp_path, capsys):
    now = time.time()
    _history(db, now, n=3)
    _probe(db, now - 7 * DAY, 10.0, hold_s=4500.0 - 240.0)
    _probe(db, now - 4 * DAY, 10.0, hold_s=4500.0 - 240.0, complete_event=False)
    data, _ = _run(tmp_path, capsys)
    said, silent = sorted(data["probes"], key=lambda p: p["start_ts"])
    assert said["outcome"] == "complete" and said["short_s"] == pytest.approx(260.0, abs=25.0)
    assert said["cap_delay_s"] == pytest.approx(10.0, abs=1.0)
    assert said["late_slope_k10"] is not None
    assert silent["outcome"] == "abandoned: amp restored"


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


# --- check 8: probe repeatability -------------------------------------------


def test_identical_probes_pass_the_scatter_look_at_the_known_rise(db, tmp_path, capsys):
    now = time.time()
    _history(db, now, n=3)
    for i in range(12):
        _probe(db, now - (40 - 3 * i) * DAY, 10.0 + (i % 3))
    data, _ = _run(tmp_path, capsys)
    scatter = data["scatter"]
    look = scatter["first_look"]
    assert look["n"] == 12 and look["scatter_k"] < 0.3
    assert scatter["verdict"].startswith("pass") and scatter["decided"] is True
    # Minutes 65-75 at 40 A: the I^2 rise, 30 * (40/48)^2 = 20.8 K, less
    # what is left of the lag (e^-5.4 of the way from the start).
    assert look["r75_median_c"] == pytest.approx(20.8, abs=0.15)
    assert all(isinstance(p["r75_c"], float) for p in data["probes"])


def test_scatter_and_r75_are_withheld_before_the_look_unless_peeking(db, tmp_path, capsys):
    now = time.time()
    _history(db, now, n=3)
    for i in range(4):
        _probe(db, now - (20 - 3 * i) * DAY, 10.0)
    data, text = _run(tmp_path, capsys)
    assert "first_look" not in data["scatter"] and "peek" not in data["scatter"]
    assert "waiting: 4 of 12" in text
    assert all(p["r75_c"] == "withheld" and p["r30_c"] == "withheld" for p in data["probes"])
    # Nor can R75 be rebuilt from what is shown: last_c less air_last_c is R75.
    assert all(p["last_c"] == "withheld" and p["window_c"] == "withheld" for p in data["probes"])
    assert "R75 median" not in text
    data, _ = _run(tmp_path, capsys, "--peek")
    assert "not the planned look" in data["scatter"]["peek"]["note"]
    assert all(isinstance(p["r75_c"], float) for p in data["probes"])


def _measured(r75, air=10.0, ts=0.0):
    return alp.Measured(1, ts, 40.0, "probe", 75.0, 75.0, "complete", r75_c=r75, air_r75_c=air, qualifies=True)


def _alternating(n, spread, centre=20.0):
    return [_measured(centre + (spread if i % 2 else -spread), ts=float(i)) for i in range(n)]


@pytest.mark.parametrize("n, spread, verdict", [
    (12, 0.5, "pass"),
    (12, 1.2, "one final look"),  # MAD-scatter of 1.4826 * 1.2 ≈ 1.78 K
    (12, 1.6, "stop"),            # ≈ 2.37 K
    (16, 1.2, "stop"),            # the final look: only a pass carries on
])
def test_the_look_rule(n, spread, verdict):
    # Alternating ±spread around 20 K: the median absolute deviation is spread.
    out = alp.scatter_verdict(_alternating(n, spread), peek=True)
    look = out.get("final_look") or out.get("first_look") or out["peek"]
    assert look["scatter_k"] == pytest.approx(alp.MAD_TO_SD * spread)
    assert out["verdict"].startswith(verdict)


def test_a_marginal_first_look_is_not_retaken_at_13_to_15():
    # Deviations of 1.0 and 1.4 K about 20 K, six each: MAD 1.2, scatter 1.78 K.
    rows = [_measured(v, ts=float(i)) for i, v in enumerate([19.0, 21.0, 18.6, 21.4] * 3)]
    calm = [_measured(20.0, ts=20.0 + i) for i in range(4)]
    # Three more probes on the median would bring a fresh scatter under
    # 1.5 K, but the look at 12 stands until the final look at 16.
    assert alp.robust_scatter([r.r75_c for r in rows + calm[:3]]) <= alp.SCATTER_PASS_K
    for k in range(1, 4):
        out = alp.scatter_verdict(rows + calm[:k], peek=False)
        assert out["verdict"].startswith("one final look") and out["decided"] is False
        # The figures are withheld while the final look is pending; which
        # probes the look used is kept.
        assert set(out["first_look"]) == {"n", "start_ts", "through_ts"} and out["first_look"]["n"] == 12
    out = alp.scatter_verdict(rows + calm, peek=False)
    assert out["decided"] is True and out["final_look"]["n"] == 16
    assert out["first_look"]["scatter_k"] == pytest.approx(alp.MAD_TO_SD * 1.2)


def test_a_pass_at_twelve_stands_when_later_probes_scatter():
    rows = _alternating(12, 0.5) + [_measured(20.0 + d, ts=100.0 + i) for i, d in enumerate((-6, 7, -5, 8, 9))]
    out = alp.scatter_verdict(rows, peek=False)
    assert out["verdict"].startswith("pass") and out["first_look"]["n"] == 12
    assert out["first_look"]["through_ts"] == 11.0


def test_air_matching_leaves_out_probes_in_other_weather():
    rows = [_measured(20.0, air) for air in (8, 9, 10, 11, 12, 10, 9, 11, 10, 10, 9, 11)]
    rows += [_measured(35.0, 25.0)]
    matched = alp.air_matched(rows, "r75_c", "air_r75_c")
    assert len(matched) == 12 and all(row.air_r75_c < 20 for row in matched)


# --- the statistics ----------------------------------------------------------


def _sloped(group, current_a, slow_k10, ts):
    return alp.Measured(1, ts, current_a, group, 75.0, 75.0, "complete", qualifies=True,
                        late_slope_k10=slow_k10 + 0.01, fast_slope_k10=0.01)


def test_a_loose_fitted_exponent_does_not_stretch_the_band_to_one():
    # An exponent of 1.2 ± 0.6 would reach n = 0, a ratio of 1.0, and pass a
    # current-independent warming; the band stops at the exponent range's floor.
    params = thermal.ThermalParams(current_exp=1.2, current_exp_se=0.6)
    probes = [_sloped("probe", 40.0, 0.96 + 0.01 * (i % 3), i) for i in range(6)]
    full = [_sloped("full_rate", 48.0, 1.0 + 0.01 * (i % 3), 100 + i) for i in range(6)]
    law = alp.current_law(probes, full, params, random.Random(1))
    assert law["band"][1] == pytest.approx((40 / 48) ** thermal.CURRENT_EXP_RANGE[0])
    assert law["verdict"] == "FAIL"


def test_a_structural_inconclusive_ships_the_offset_once_not_provisional():
    # A fast-mode remainder too large to correct is the install's, not the
    # sample's: more probes won't move it, so it counts as the law not shown.
    slow = {"provisional": False, "law_provisional": False, "excess_pass": True,
            "law": {"verdict": "INCONCLUSIVE", "structural": True}}
    assert alp.slow_mode_next_step_ok(slow) is False
    assert alp.slow_next_step(slow) == alp.STRUCTURAL_NEXT
    assert "ship the offset" in alp.STRUCTURAL_NEXT and "wait" not in alp.STRUCTURAL_NEXT
    assert alp.slow_mode_next_step_ok({**slow, "provisional": True}) is None
    assert alp.slow_mode_next_step_ok({**slow, "law_provisional": True}) is None


def test_the_t_interval_at_three_probes_is_wider_than_min_to_max():
    lo, hi = alp.t_interval([1.0, 2.0, 3.0])
    assert (lo, hi) == pytest.approx((2.0 - 2.484, 2.0 + 2.484), abs=0.001)


def test_one_rare_nonpositive_resample_does_not_void_the_ratio():
    rng = random.Random(1)
    # Four or five of five resampled at -0.5 (0.7 % of resamples) give a mean <= 0.
    ci = alp.bootstrap_ratio([0.7, 0.7, 0.7], [1.0, 1.0, 1.0, 1.0, -0.5], rng)
    assert ci is not None and ci[0] < 1.0 < ci[1]
    assert alp.bootstrap_ratio([0.7, 0.7, 0.7], [1.0, -0.5, -0.5], rng) is None


def test_next_step_logic():
    ready = {"provisional": False, "law_provisional": False, "excess_pass": True}
    assert alp.slow_mode_next_step_ok({"provisional": True, "excess_pass": False}) is None
    assert alp.slow_mode_next_step_ok({**ready, "excess_pass": False, "law": {}}) is False
    # An excess FAIL stands on the probes alone; a PASS waits for the law's runs.
    assert alp.slow_mode_next_step_ok({**ready, "law_provisional": True, "excess_pass": False}) is False
    assert alp.slow_mode_next_step_ok({**ready, "law_provisional": True, "law": {"verdict": "PASS"}}) is None
    assert alp.slow_mode_next_step_ok({**ready, "law": {}}) is None
    assert alp.slow_mode_next_step_ok({**ready, "law": {"verdict": "INCONCLUSIVE"}}) is None
    assert alp.slow_mode_next_step_ok({**ready, "law": {"verdict": "FAIL"}}) is False
    assert alp.slow_mode_next_step_ok({**ready, "law": {"verdict": "PASS"}}) is True

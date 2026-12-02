"""Circuit resistance from start-of-charge ramps: the fit, its gates, the
trend, the database queries it relies on, and the /api/circuit endpoint."""

import math
import random
import time

import pytest
from aiohttp.test_utils import TestClient, TestServer

from wallmonitor import circuit, thermal
from wallmonitor.db import Database
from wallmonitor.poller import EventBus
from wallmonitor.simulator import SimState
from wallmonitor.web import make_app


@pytest.fixture
def db(tmp_path):
    database = Database(str(tmp_path / "test.db"))
    yield database
    database.close()


def _ramp_rows(z_ohm=0.113, start=1000.0, peak_a=48.0, ramp_s=32.0, dt=2.0, noise_v=0.1,
               wander_v_per_s=0.0, seed=1, step_at=None, step_v=0.0):
    """Samples around one contactor close: a few open samples, a linear
    current ramp to peak_a, then a plateau. Utility voltage drifts linearly
    by wander_v_per_s; step_at/step_v adds a household load switching on."""
    rng = random.Random(seed)
    rows = []
    ts = start - 6.0
    while ts <= start + ramp_s + 40.0:
        closed = ts >= start
        amps = 0.0 if not closed else min(peak_a, peak_a * (ts - start) / ramp_s)
        volts = 240.0 + wander_v_per_s * (ts - start) - z_ohm * amps + rng.uniform(-noise_v, noise_v)
        if step_at is not None and ts >= start + step_at:
            volts -= step_v
        rows.append({"ts": ts, "grid_v": round(volts, 1), "vehicle_current_a": round(amps, 1),
                     "contactor_closed": 1 if closed else 0})
        ts += dt
    return rows


def test_fit_ramp_recovers_resistance():
    fit = circuit.fit_ramp(_ramp_rows(z_ohm=0.113))
    assert fit is not None
    assert abs(fit["z_mohm"] - 113.0) < 4.0
    assert fit["r2"] > 0.98 and fit["points"] >= circuit.MIN_POINTS
    assert fit["ts"] == 1000.0  # the ramp starts at the close, not before it


def test_fit_ramp_reads_through_slow_utility_wander():
    # 0.02 V/s is 0.6 V over the ramp, a fast wander by utility standards:
    # it biases the estimate by a few percent, not by the whole sag.
    fit = circuit.fit_ramp(_ramp_rows(z_ohm=0.113, wander_v_per_s=0.02))
    assert fit is not None and abs(fit["z_mohm"] - 113.0) < 15.0


@pytest.mark.parametrize("rows, why", [
    (_ramp_rows(peak_a=8.0), "current span under MIN_SPAN_A"),
    (_ramp_rows(ramp_s=4.0, dt=2.0)[:6], "too few closed samples"),
    ([dict(row, contactor_closed=0) for row in _ramp_rows()], "contactor never closes"),
    (_ramp_rows(z_ohm=-0.1), "voltage rises with current"),
    (_ramp_rows(step_at=14.0, step_v=4.0), "a household load bends the line"),
])
def test_fit_ramp_rejects(rows, why):
    assert circuit.fit_ramp(rows) is None, why


def test_fit_ramp_stops_at_a_sample_gap():
    rows = _ramp_rows()
    # A 30 s poller gap after the third closed sample leaves too short a run.
    closed_idx = [idx for idx, row in enumerate(rows) if row["contactor_closed"]]
    cut = closed_idx[3]
    gapped = rows[:cut] + [dict(row, ts=row["ts"] + 30.0) for row in rows[cut:]]
    assert circuit.fit_ramp(gapped) is None


def _trend_fits(n=60, days=120.0, z0=113.0, slope_per_day=0.0, ambient=None, amb_coef=0.0, sd=2.0, seed=3):
    """Synthetic per-ramp fits. ambient(day) is the seasonal course; each
    ramp adds the day-to-day swing real garage air has on top of it."""
    rng = random.Random(seed)
    fits = []
    for idx in range(n):
        day = days * idx / (n - 1)
        amb = None if ambient is None else round(ambient(day) + rng.uniform(-4.0, 4.0), 2)
        z = z0 + slope_per_day * day + (amb_coef * amb if amb is not None else 0.0) + rng.gauss(0.0, sd)
        fits.append({"ts": 1_700_000_000 + day * 86400, "z_mohm": z, "ambient_c": amb})
    return fits


def test_trend_flat_is_stable():
    trend = circuit.impedance_trend(_trend_fits())
    assert trend is not None
    assert not trend["rising"] and not trend["lead"]
    assert trend["delta_ci95_mohm"][0] < 0 < trend["delta_ci95_mohm"][1]
    assert abs(trend["floor_mohm"] - 0.05 * 113.0) < 0.5


def test_trend_confirms_a_real_rise():
    # 20 mOhm over 120 days: a loosening termination, well past the 5 % floor.
    trend = circuit.impedance_trend(_trend_fits(slope_per_day=20.0 / 120.0))
    assert trend["rising"] and trend["delta_ci95_mohm"][0] > trend["floor_mohm"]


def test_trend_holds_the_season_against_ambient():
    # Garage air cools 15 C over the span and copper follows it: without the
    # ambient term that reads as a falling trend; with it, flat.
    cooling = lambda day: 30.0 - 15.0 * day / 120.0  # noqa: E731
    fits = _trend_fits(ambient=cooling, amb_coef=0.4, sd=1.0)
    trend = circuit.impedance_trend(fits)
    assert trend["covariates"] == ["ambient"]
    assert abs(trend["ambient_coef_mohm_per_c"] - 0.4) < 0.15
    assert trend["delta_ci95_mohm"][0] < 0 < trend["delta_ci95_mohm"][1]
    # Same data with the sensor missing: the season is all the slope can see.
    blind = circuit.impedance_trend([dict(fit, ambient_c=None) for fit in fits])
    assert blind["covariates"] == [] and blind["delta_mohm"] < -4.0


def test_trend_uses_ambient_when_a_sensor_arrives_late():
    # The first 10 % of fits predate the sensor: the ambient term still runs,
    # on the fits it covers.
    cooling = lambda day: 30.0 - 15.0 * day / 120.0  # noqa: E731
    fits = _trend_fits(ambient=cooling, amb_coef=0.4, sd=1.0)
    for fit in fits[:6]:
        fit["ambient_c"] = None
    trend = circuit.impedance_trend(fits)
    assert trend["covariates"] == ["ambient"] and trend["n"] == len(fits) - 6


def test_trend_falls_back_to_time_only_when_ambient_tracks_the_calendar():
    fits = _trend_fits()
    for idx, fit in enumerate(fits):
        fit["ambient_c"] = 30.0 - 0.25 * idx  # exactly collinear with time
    trend = circuit.impedance_trend(fits)
    assert trend is not None and trend["covariates"] == []


def test_trend_compares_ramps_at_the_typical_peak_only():
    # Mostly full-current ramps; a late cluster of small ramps reads 6 mOhm
    # higher, as a real install's ~14 A ramps do. They must not become a rise.
    fits = _trend_fits(n=80, sd=1.0)
    for idx, fit in enumerate(fits):
        fit["peak_a"] = 48.8
        if idx >= 66:
            fit["peak_a"], fit["z_mohm"] = 13.8, fit["z_mohm"] + 6.0
    trend = circuit.impedance_trend(fits)
    assert trend["off_peak_n"] == 14 and trend["n"] == 66
    assert abs(trend["min_peak_a"] - 0.85 * 48.8) < 0.1
    assert not trend["rising"] and abs(trend["delta_mohm"]) < 2.0
    mixed = circuit.impedance_trend(fits, min_peak_a=0.0)
    assert mixed["delta_mohm"] > 3.0  # what mixing them in would have read


def test_trend_needs_enough_history_and_respects_the_anchor():
    assert circuit.impedance_trend(_trend_fits(n=5)) is None
    assert circuit.impedance_trend(_trend_fits(days=7.0)) is None
    fits = _trend_fits()
    anchor = fits[30]["ts"]
    trend = circuit.impedance_trend(fits, anchor_ts=anchor)
    assert trend["n"] == 30 and trend["anchor_ts"] == anchor


def _seed_session_with_ramps(db, start_ts, closes, z_ohm=0.113):
    """One session whose contactor closes at each offset in closes, with a
    full ramp after each close and the contactor open between them."""
    sid = db.start_session(start_ts)
    end_ts = start_ts
    for offset in closes:
        for row in _ramp_rows(z_ohm=z_ohm, start=start_ts + offset, seed=int(offset)):
            db.insert_vitals(row["ts"], {
                "vehicle_connected": 1, "contactor_closed": row["contactor_closed"],
                "vehicle_current_a": row["vehicle_current_a"], "grid_v": row["grid_v"],
            }, sid, row["vehicle_current_a"] * row["grid_v"])
            end_ts = row["ts"]
        db.insert_vitals(end_ts + 2.0, {"vehicle_connected": 1, "contactor_closed": 0,
                                        "vehicle_current_a": 0.0, "grid_v": 240.0}, sid, 0.0)
    db.close_session(sid, end_ts + 4.0, "vehicle_disconnected")
    return sid


async def test_contactor_closes_and_ramp_samples(db):
    now = time.time()
    _seed_session_with_ramps(db, now - 3600, closes=[10.0, 600.0])
    closes = db.contactor_closes(now - 3700, now)
    assert [round(ts - (now - 3600)) for ts in closes] == [10, 600]
    rows = db.ramp_samples(closes[0] - 5.0, closes[0] + 60.0)
    assert set(rows[0]) == {"ts", "grid_v", "vehicle_current_a", "contactor_closed"}


async def test_impedance_fits_every_close_and_caches_closed_sessions(db, monkeypatch):
    now = time.time()
    sid = _seed_session_with_ramps(db, now - 7200, closes=[10.0, 900.0, 1800.0])
    db.insert_ambient(now - 7300, 21.5, source="ecowitt")
    db.insert_ambient(now - 7200 + 900, 21.0, source="ecowitt")
    cache: dict = {}
    fits = circuit.impedance_fits(db, now, cache=cache)
    assert len(fits) == 3 and all(abs(fit["z_mohm"] - 113.0) < 5.0 for fit in fits)
    assert all(fit["session_id"] == sid for fit in fits)
    assert fits[0]["ambient_c"] == 21.5 and fits[0]["ambient_source"] == "measured"
    assert sid in cache
    # A closed session is read from the cache, never refitted.
    monkeypatch.setattr(circuit, "fit_ramp", lambda rows: pytest.fail("refitted a cached session"))
    assert circuit.impedance_fits(db, now, cache=cache) == fits


async def test_api_circuit(db):
    now = time.time()
    for day in range(20):
        _seed_session_with_ramps(db, now - (20 - day) * 86400, closes=[10.0])
    app = make_app(db, EventBus(), None)
    client = TestClient(TestServer(app))
    await client.start_server()
    try:
        res = await client.get("/api/circuit")
        assert res.status == 200
        body = await res.json()
        assert len(body["fits"]) == 20
        assert body["trend"] is not None and not body["trend"]["rising"]
        assert abs(body["trend"]["median_mohm"] - 113.0) < 5.0
        # The anchor the heat-rise watch uses applies here too.
        db.set_setting(thermal.BASELINE_ANCHOR_KEY, repr(now - 5 * 86400))
        body = await (await client.get("/api/circuit")).json()
        assert body["baseline_anchor_ts"] is not None and body["trend"] is None  # 5 fits < MIN_TREND_FITS
    finally:
        await client.close()


@pytest.mark.parametrize("split_phase, source_mohm", [(True, 135.0), (False, 250.0)])
def test_simulator_ramp_reads_its_source_resistance(split_phase, source_mohm):
    # Sample the simulator's charging ramp at the 2 s active cadence by
    # pinning its clock: 55 s of idle+connected precede charging.
    rows = []
    base = time.time()
    for step in range(-3, 20):
        sim = SimState(split_phase=split_phase, start=base - (55.0 + step * 2.0))
        sim.rng = random.Random(step)
        vitals = sim.vitals()
        rows.append({"ts": base + step * 2.0, "grid_v": vitals["grid_v"],
                     "vehicle_current_a": vitals["vehicle_current_a"],
                     "contactor_closed": 1 if vitals["contactor_closed"] else 0})
    fit = circuit.fit_ramp(rows)
    assert fit is not None
    assert math.isclose(fit["z_mohm"], source_mohm, rel_tol=0.15)

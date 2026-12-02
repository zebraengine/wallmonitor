"""Scoring the logged forecasts on a synthetic history whose truth is known:
first-order sessions (the backtest tests' generator) with forecast rows
logged the way the poller logs them, deliberately biased, so every score
has an exact expected value."""

import importlib.util
import json
import math
import pathlib
import sys
import time

import pytest

from wallmonitor import thermal
from wallmonitor.db import Database

ROOT = pathlib.Path(__file__).parent.parent


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


sl = _load("score_logged_forecasts", ROOT / "contrib" / "score_logged_forecasts.py")
gen = _load("_bt_test_gen", ROOT / "tests" / "test_backtest_forecast.py")

AMBIENT = 25.0
AMPS = 48.6
PLATEAU = AMBIENT + gen.RISE_REF * (AMPS / thermal.REF_CURRENT_A) ** 2


@pytest.fixture
def db(tmp_path):
    database = Database(str(tmp_path / "test.db"))
    yield database
    database.close()


def _log(db, sid, start, seconds, bias_c, payload_extra=None, model_s=120.0):
    """Forecast rows every 30 s: model basis for the first model_s, then
    trajectory; steady state = the true plateau + bias_c; logged tau = the
    true tau, so every horizon error is exactly bias * (1 - exp(-h/tau))."""
    vitals = {round(v["ts"]): v for v in db.vitals_range(start - 1, start + seconds + 1, 100_000)}
    ts = start + 30.0
    while ts < start + seconds:
        handle = vitals[round(ts)]["handle_temp_c"]
        out = {
            "model": {"tau_min": gen.TAU_S / 60.0, "rise_ref_c": gen.RISE_REF, "fit_rmse_c": 0.3, "trip_c": 65.0,
                      "current_exp": 2.0},
            "forecast": {"basis": "model" if ts - start < model_s else "trajectory",
                         "steady_state_c": PLATEAU + bias_c, "will_trip": False, "minutes_to_trip": None,
                         "ambient_source": "measured", **(payload_extra or {})},
            "handle_c": handle, "current_a": AMPS,
        }
        db.insert_forecast(ts, out, sid)
        ts += 30.0


def _run(db, tmp_path, *extra):
    out = tmp_path / "logged.json"
    assert sl.main(["--db", str(tmp_path / "test.db"), "--json", str(out), *extra]) == 0
    return json.loads(out.read_text())


def test_scores_have_their_exact_expected_values(db, tmp_path, capsys):
    now = time.time()
    for i in range(4):
        start = now - (10 - i) * 14400
        sid = gen._seed(db, start, ambient_c=AMBIENT, steps=[(AMPS, 3600)])
        _log(db, sid, start, 3600, bias_c=-3.0)
    data = _run(db, tmp_path)
    text = capsys.readouterr().out
    assert "Primary cell" in text and "Controller agreement" in text
    runs = data["runs"]
    # Constant garage air: no drift across a run.
    assert all(r["ambient_drift_c"] == pytest.approx(0.0) for r in runs)
    assert len(runs) == 4 and all(r["kind"] == "cold_start" for r in runs)
    tau = gen.TAU_S / 60.0
    for run in runs:
        by_label = {m["label"]: m for m in run["moments"]}
        assert set(by_label) >= {"model", "first_traj", "traj_10", "traj_20", "traj_30"}
        for moment in run["moments"]:
            for horizon, error in moment["horizon_err"].items():
                expected = -3.0 * (1 - math.exp(-float(horizon) / tau))
                assert error == pytest.approx(expected, abs=0.15), (moment["label"], horizon)
            # 3 C under the plateau the handle then reaches: an optimistic
            # error the one-sided bound sees without any truth model.
            assert moment["below_later_max_c"] is not None
        # The model row is scored against the plateau; a trajectory row is
        # never scored against the fit truth it shares samples with.
        assert by_label["model"]["plateau_err"]["fit"] == pytest.approx(-3.0, abs=0.5)
        assert "fit" not in by_label["traj_10"]["plateau_err"]


def test_rows_off_the_run_current_are_dropped_and_counted(db, tmp_path):
    now = time.time()
    start = now - 14400
    sid = gen._seed(db, start, ambient_c=AMBIENT, steps=[(AMPS, 2400)])
    _log(db, sid, start, 2400, bias_c=0.0)
    db.insert_forecast(start + 600 + 5, {"forecast": {"basis": "trajectory", "steady_state_c": 50.0},
                                         "model": {"tau_min": 12.0}, "handle_c": 40.0, "current_a": 32.0}, sid)
    data = _run(db, tmp_path, "--no-replay")
    assert data["counts"]["dropped"] == 1
    assert data["counts"]["assigned"] == data["counts"]["rows"] - 1


def test_epochs_controller_agreement_and_replay(db, tmp_path, capsys):
    now = time.time()
    starts = [now - (10 - i) * 14400 for i in range(4)]
    for i, start in enumerate(starts):
        sid = gen._seed(db, start, ambient_c=AMBIENT, steps=[(AMPS, 2400)])
        # A field that first appears in the third session dates a release.
        _log(db, sid, start, 2400, bias_c=0.0, payload_extra={"sustainable_max_a": 48.0} if i >= 2 else None)
    # The controller acted on the forecast logged at that moment.
    db.add_event(starts[3] + 600 + 2, "amp_capped", {"to_a": 40.0, "basis": "trajectory",
                                                     "steady_state_c": PLATEAU, "minutes_to_trip": None})
    data = _run(db, tmp_path)
    text = capsys.readouterr().out
    # current_exp is in every row (it dates the first one); the new field
    # dates the third session.
    assert [label for _, label in data["epochs"]] == ["fitted current exponent", "sustainable current"]
    assert data["epochs"][1][0] == pytest.approx(starts[2] + 30.0, abs=1.0)
    assert {r["epoch"] for r in data["runs"]} == {"+fitted current exponent", "+sustainable current"}
    matched = [a for a in data["agreement"] if a["matched"]]
    assert len(matched) == 1 and matched[0]["diff_c"] == pytest.approx(0.0) and matched[0]["basis_same"]
    # Replay agreement: the logged ambient is back-solved from the logged
    # plateau and matches the sensor the replay reads.
    with_ambient = [r for r in data["replay"] if r.get("logged_ambient_c") is not None]
    assert with_ambient and all(r["logged_ambient_c"] == pytest.approx(AMBIENT, abs=0.2) for r in with_ambient)
    assert "Replay agreement" in text


def test_trip_timeline_controller_row_and_restarts(db, tmp_path):
    """A trip after logging began gets its lead from the first sustained
    will_trip call; a trip before logging began is not a case; the
    controller is matched to the row it could have seen, not the one after
    its cap; a parameter change inside a session is counted."""
    now = time.time()
    start = now - 14400
    sid = gen._seed(db, start, ambient_c=AMBIENT, steps=[(AMPS, 2400)])
    _log(db, sid, start, 2400, bias_c=0.0)
    trip_ts = start + 1800
    for k in range(4):  # a sustained call from 10 min before the trip
        ts = trip_ts - 600 + 30 * k + 5
        db.insert_forecast(ts, {"model": {"tau_min": 10.0, "rise_ref_c": 40.0},
                                "forecast": {"basis": "trajectory", "steady_state_c": 66.0, "will_trip": True,
                                             "minutes_to_trip": 10.0},
                                "handle_c": 60.0, "current_a": AMPS}, sid)
    db.raise_alert(start - 86400 * 3, "40", "test")  # before any logged forecast
    db.clear_alert(start - 86400 * 3 + 60, "40", "test")
    db.raise_alert(trip_ts, "40", "test")
    db.add_event(start + 900 + 10, "amp_capped", {"basis": "trajectory", "steady_state_c": PLATEAU - 1.0})
    data = _run(db, tmp_path, "--no-replay")
    assert len(data["trips"]) == 1
    assert data["trips"][0]["lead_min"] == pytest.approx(10.0 - 5 / 60, abs=0.2)
    matched = [a for a in data["agreement"] if a["matched"]]
    assert len(matched) == 1 and matched[0]["diff_c"] == pytest.approx(-1.0)
    # The 66 C rows carry a different model: a parameter change mid-session.
    assert data["restarts"][str(sid)]["param_sets"] == 2


def test_trajectory_rows_are_never_scored_on_samples_they_share(db, tmp_path):
    """On a run long enough for last-minutes truth, a trajectory row whose
    window reaches into the last minutes is not scored against them; fit
    truth is model rows only."""
    now = time.time()
    start = now - 14400
    sid = gen._seed(db, start, ambient_c=AMBIENT, steps=[(AMPS, 5400)])
    _log(db, sid, start, 5400, bias_c=-2.0)
    run = sl.bt.Run(sid, 0, start, start + 5400, AMPS, samples=[(start, 30.0), (start + 5400, PLATEAU)])
    run.plateau_c, run.free = PLATEAU, True
    late = {"ts": start + 5400 - 60, "basis": "trajectory", "steady_state_c": PLATEAU - 2.0, "handle_c": PLATEAU,
            "tau_min": 12.0}
    early = dict(late, ts=start + 1800)
    assert "last" not in sl.score_moment("late", late, run, PLATEAU).plateau_err
    assert sl.score_moment("early", early, run, PLATEAU).plateau_err == {"last": pytest.approx(-2.0)}
    model = dict(early, basis="model")
    assert set(sl.score_moment("model", model, run, PLATEAU).plateau_err) == {"fit", "last"}


def test_one_sided_bound_only_applies_to_a_warming_run():
    """On a step-down the handle starts hot and cools toward a lower
    plateau: a forecast below the hot start is right, not optimistic."""
    start = 1_000_000.0
    cooling = [(start + 10 * k, 50.0 + 12.0 * math.exp(-10 * k / 720.0)) for k in range(360)]
    run = sl.bt.Run(1, 1, start, cooling[-1][0], 40.0, samples=cooling)
    row = {"ts": start + 100, "basis": "model", "steady_state_c": 50.0, "handle_c": cooling[10][1], "tau_min": 12.0}
    moment = sl.score_moment("model", row, run, None)
    assert not moment.bounded and moment.below_later_max_c is None
    warming = [(ts, 112.0 - temp) for ts, temp in cooling]  # 50 -> 62, rising
    run = sl.bt.Run(1, 0, start, warming[-1][0], 48.0, samples=warming)
    row = dict(row, steady_state_c=58.0, handle_c=warming[10][1])
    moment = sl.score_moment("model", row, run, None)
    assert moment.bounded and moment.below_later_max_c == pytest.approx(max(t for _, t in warming[11:]) - 58.0)


def test_a_hot_start_cooling_down_is_not_a_near_miss():
    start = 1_000_000.0
    cooling = [(start + 10 * k, 50.0 + 14.0 * math.exp(-10 * k / 720.0)) for k in range(60)]
    assert sl.warming_peak(sl.bt.Run(1, 1, start, cooling[-1][0], 40.0, samples=cooling)) is None
    warming = [(ts, 114.0 - temp) for ts, temp in cooling]
    assert sl.warming_peak(sl.bt.Run(1, 0, start, warming[-1][0], 48.0, samples=warming)) == pytest.approx(
        max(t for _, t in warming))


def test_controller_is_matched_to_the_row_it_could_have_seen():
    rows = [{"ts": 100.0, "basis": "trajectory", "steady_state_c": 60.0},
            {"ts": 130.0, "basis": "model", "steady_state_c": 50.0}]  # after the cap: new current
    events = [{"ts": 115.0, "kind": "amp_capped", "detail": json.dumps({"basis": "trajectory", "steady_state_c": 60.5})},
              {"ts": 300.0, "kind": "amp_restored", "detail": json.dumps({"basis": "model", "steady_state_c": 40.0})}]
    first, second = sl.controller_agreement(events, rows)
    assert first["matched"] and first["basis_same"] and first["diff_c"] == pytest.approx(0.5)
    assert not second["matched"]  # nothing logged in the 30 s before it

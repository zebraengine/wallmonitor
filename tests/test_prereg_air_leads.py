"""The registered retest: its regression recovers a planted pressure effect,
its decision rule says what was registered, and it never looks at charges
from before the registration."""

import importlib.util
import pathlib
import random
import sys

import pytest

from wallmonitor.db import Database

ROOT = pathlib.Path(__file__).parent.parent


def _load(name, path):
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


pr = _load("prereg_air_leads", ROOT / "contrib" / "prereg_air_leads.py")
gen = _load("_prereg_test_gen", ROOT / "tests" / "test_backtest_forecast.py")


def _rows(n_weeks, per_week, pressure_coef, seed=3):
    """Charges with rise = 30 + 0.3*air + pressure_coef*(p - 1010) + noise,
    week-to-week offsets, and pressure varying within each week."""
    rnd = random.Random(seed)
    rows, offsets = [], {}
    first_week = int(pr.PREREG_START_TS // pr.WEEK_S) + 1  # whole fixed-effect weeks, as the fit groups them
    for week in range(n_weeks):
        for k in range(per_week):
            ts = (first_week + week) * pr.WEEK_S + k * (pr.WEEK_S / per_week) + 3600.0
            offset = offsets.setdefault(int(ts // pr.WEEK_S), rnd.gauss(0, 2))
            air, pressure = rnd.uniform(5, 20), rnd.uniform(990, 1030)
            rows.append({"start_ts": ts, "air_c": air, "pressure_hpa": pressure,
                         "rise_ref_c": 30 + offset + 0.3 * air + pressure_coef * (pressure - 1010) + rnd.gauss(0, 1.0)})
    return rows


def test_week_fit_recovers_a_planted_pressure_effect():
    fit = pr.week_fit(_rows(12, 7, pressure_coef=-0.15), ["pressure_hpa"])
    assert fit["n"] == 84 and fit["weeks"] == 12
    for term, truth in (("pressure_hpa", -0.15), ("air_c", 0.3)):
        estimate = fit["terms"][term]
        assert abs(estimate["coef"] - truth) < 3 * estimate["se"], (term, estimate)


def test_the_registered_decision_rule():
    strong = pr.week_fit(_rows(12, 7, pressure_coef=-0.15), ["pressure_hpa"])
    null = [-0.02 + 0.001 * i for i in range(40)]  # unrelated pressure: coefficients near zero
    assert pr.verdict(strong, null) == "confirmed"
    # A null as strong as the effect itself means the effect is what any pressure series gives.
    assert pr.verdict(strong, [-0.2] * 40) == "inconclusive"
    assert pr.verdict(pr.week_fit(_rows(12, 7, pressure_coef=0.0), ["pressure_hpa"]), null) == "refuted"
    # One look only, and only once enough has accumulated.
    assert pr.verdict(pr.week_fit(_rows(9, 9, pressure_coef=-0.15), ["pressure_hpa"]), null) == "not yet"
    assert pr.verdict(pr.week_fit(_rows(12, 6, pressure_coef=-0.15), ["pressure_hpa"]), null) == "not yet"
    assert pr.verdict(None, null) == "not yet"


def test_charges_before_the_registration_are_never_used(tmp_path):
    db = Database(str(tmp_path / "test.db"))
    try:
        for i, start in enumerate([pr.PREREG_START_TS - 3 * 86400, pr.PREREG_START_TS + 86400]):
            gen._seed(db, start, ambient_c=12.0, steps=[(48.6, 2400)])
            for minute in range(-20, 3):
                db.insert_ambient(start + 60 * minute, 12.0, 40.0, 1000.0 + i, source="ecowitt")
        rows = pr.charges(pr.open_read_only(str(tmp_path / "test.db")), pr.PREREG_START_TS + 2 * 86400,
                          pr.PREREG_START_TS)
    finally:
        db.close()
    assert len(rows) == 1 and rows[0]["start_ts"] >= pr.PREREG_START_TS
    assert rows[0]["pressure_hpa"] == pytest.approx(1001.0)
    assert rows[0]["pressure_24h_hpa"] is None  # no sensor a day earlier in this history

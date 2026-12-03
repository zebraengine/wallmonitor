#!/usr/bin/env python3
"""The pre-registered retest of the heat-rise watch's unexplained leads.

On the history up to 2026-12-02, an exploratory search for why the fitted
heat rise moves with garage air turned up three leads it could not explain
and could not tell from chance: barometric pressure (about -0.16 C/hPa,
resting on a handful of charges), pressure a day earlier, and grid voltage.
Exploring them further on the same charges would only find more patterns;
the honest test is fresh data, analysed exactly as written down before it
existed. This script is that analysis, frozen. Do not tune it: change
anything here and the test is no longer the one that was registered.

See docs/thermal-model.md, "Leads registered for a retest".

Primary (the only one with a verdict):
    rise_ref_c ~ garage air + garage pressure + week fixed effects,
    full-current charges starting at or after PREREG_START_TS.
    One look, once there are >= MIN_N charges across >= MIN_WEEKS weeks.
    Confirmed: coefficient <= -0.08 C/hPa, t <= -2.7, and below the 5th
    percentile of the day-shift null. Refuted: coefficient >= -0.03.
    Anything between: inconclusive.

Secondary (reported, no verdict): pressure 24 h earlier; grid voltage over
the fit window; start hour as sin/cos. Each added alone to air + weeks.

Read-only: point it at a copy of the database, or the live one; it opens
the file with mode=ro either way.
"""

from __future__ import annotations

import argparse
import json
import math
import sqlite3
import statistics
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from wallmonitor import db as dbmod  # noqa: E402
from wallmonitor import thermal  # noqa: E402

PREREG_START_TS = 1796259600.0  # 2026-12-02 20:00 US Eastern; nothing before it is in this test
FULL_A = 48.6  # the install's operating current, fixed when the test was registered
FULL_BAND_A = 2.0
MIN_N = 75
MIN_WEEKS = 10
WEEK_S = 7 * 86400.0
PRESSURE_WINDOW_S = (-900.0, 60.0)  # median garage pressure around the charge start
VOLTAGE_WINDOW_S = 1800.0  # median grid voltage over the fit window
CONFIRM_COEF = -0.08
CONFIRM_T = -2.7
REFUTE_COEF = -0.03
NULL_SHIFT_DAYS = [d for d in range(-60, 61) if abs(d) >= 4]


def open_read_only(path: str) -> dbmod.Database:
    database = object.__new__(dbmod.Database)
    database.path = path
    database._conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True, check_same_thread=False)
    database._conn.row_factory = sqlite3.Row
    database._lock = threading.Lock()
    database._diag_backfilled = database.get_setting(dbmod.DIAG_BACKFILL_SETTING) == "1"
    return database


def _median_or_none(values: list[float]) -> float | None:
    return statistics.median(values) if values else None


def garage_pressure(database: dbmod.Database, ts: float) -> float | None:
    rows = database.ambient_range(ts + PRESSURE_WINDOW_S[0], ts + PRESSURE_WINDOW_S[1], 500)
    return _median_or_none([r["pressure_hpa"] for r in rows
                            if r.get("pressure_hpa") is not None and r.get("source") != "car"])


def grid_voltage(database: dbmod.Database, ts: float) -> float | None:
    rows = database._conn.execute(
        "SELECT grid_v FROM vitals_samples WHERE ts >= ? AND ts <= ? AND grid_v IS NOT NULL",
        (ts, ts + VOLTAGE_WINDOW_S)).fetchall()
    return _median_or_none([row[0] for row in rows])


def charges(database: dbmod.Database, now: float, start_ts: float) -> list[dict]:
    """Full-current, free-running fits from start_ts on, exactly as the watch
    sees them, with the registered covariates attached."""
    lookback = max(30.0, (now - start_ts) / 86400.0 + 1.0)
    fits = thermal.fit_sessions(database, now, lookback)
    thermal.fit_history(database, now, fits=fits)  # renormalises rise_ref_c with the install's exponent
    out = []
    for fit in fits:
        if (fit["start_ts"] < start_ts or fit["rise_ref_c"] is None or not fit.get("free_plateau", True)
                or fit.get("ambient_c") is None or abs(fit["current_a"] - FULL_A) > FULL_BAND_A):
            continue
        ts = fit["start_ts"]
        hour = time.localtime(ts).tm_hour + time.localtime(ts).tm_min / 60.0
        out.append({
            "start_ts": ts, "rise_ref_c": fit["rise_ref_c"], "air_c": fit["ambient_c"],
            "pressure_hpa": garage_pressure(database, ts),
            "pressure_24h_hpa": garage_pressure(database, ts - 86400.0),
            "grid_v": grid_voltage(database, ts),
            "hour_sin": math.sin(2 * math.pi * hour / 24.0), "hour_cos": math.cos(2 * math.pi * hour / 24.0),
        })
    return out


def week_fit(rows: list[dict], terms: list[str]) -> dict | None:
    """OLS of rise_ref_c on air, the named terms and week fixed effects.
    Returns each term's coefficient, SE and t (air included)."""
    rows = [r for r in rows if all(r.get(k) is not None for k in terms)]
    weeks = sorted({int(r["start_ts"] // WEEK_S) for r in rows})
    names = ["air_c", *terms]
    means = {k: sum(r[k] for r in rows) / len(rows) for k in names} if rows else {}
    design = [[1.0] + [r[k] - means[k] for k in names]
              + [1.0 if int(r["start_ts"] // WEEK_S) == w else 0.0 for w in weeks[1:]] for r in rows]
    result = thermal._ols([r["rise_ref_c"] for r in rows], design) if rows else None
    if result is None:
        return None
    beta, se, resid_sd, dof = result
    return {"n": len(rows), "weeks": len(weeks), "dof": dof, "resid_sd": resid_sd,
            "terms": {k: {"coef": beta[1 + i], "se": se[1 + i], "t": beta[1 + i] / se[1 + i] if se[1 + i] else None}
                      for i, k in enumerate(names)}}


def shift_null(database: dbmod.Database, rows: list[dict]) -> list[float]:
    """The pressure coefficient with each charge's pressure taken from a day
    the same number of days away: pressure with the same weather statistics
    but no relation to the charge. Shifts under 4 days are skipped."""
    coefs = []
    for days in NULL_SHIFT_DAYS:
        shifted = [dict(r, pressure_hpa=garage_pressure(database, r["start_ts"] + days * 86400.0)) for r in rows]
        fit = week_fit(shifted, ["pressure_hpa"])
        if fit is not None and fit["n"] >= 0.8 * len(rows):
            coefs.append(fit["terms"]["pressure_hpa"]["coef"])
    return coefs


def null_p5(null_coefs: list[float]) -> float | None:
    """The 5th percentile of the null: the coefficient only 5% of
    unrelated-pressure shifts reach below."""
    return sorted(null_coefs)[int(0.05 * (len(null_coefs) - 1))] if null_coefs else None


def verdict(primary: dict | None, null_coefs: list[float]) -> str:
    """The registered decision rule, on the primary fit."""
    if primary is None or primary["n"] < MIN_N or primary["weeks"] < MIN_WEEKS:
        return "not yet"
    term = primary["terms"]["pressure_hpa"]
    if term["coef"] >= REFUTE_COEF:
        return "refuted"
    p5 = null_p5(null_coefs)
    if (term["coef"] <= CONFIRM_COEF and term["t"] is not None and term["t"] <= CONFIRM_T
            and p5 is not None and term["coef"] < p5):
        return "confirmed"
    return "inconclusive"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True, help="path to wallmonitor.db (opened read-only)")
    parser.add_argument("--json", help="also write the full result here")
    parser.add_argument("--no-null", action="store_true", help="skip the day-shift null (faster; no verdict)")
    args = parser.parse_args(argv)

    database = open_read_only(args.db)
    now = time.time()
    rows = charges(database, now, PREREG_START_TS)
    primary = week_fit(rows, ["pressure_hpa"])
    weeks = len({int(r["start_ts"] // WEEK_S) for r in rows})
    print(f"full-current charges since the registration: {len(rows)} across {weeks} weeks "
          f"(the one look needs {MIN_N} across {MIN_WEEKS})")
    ready = primary is not None and primary["n"] >= MIN_N and primary["weeks"] >= MIN_WEEKS
    null_coefs = shift_null(database, rows) if ready and not args.no_null else []
    outcome = verdict(primary, null_coefs) if (null_coefs or not ready) else "not run (--no-null)"
    if primary is not None:
        term = primary["terms"]["pressure_hpa"]
        print(f"primary: pressure {term['coef']:+.3f} +- {term['se']:.3f} C/hPa (t {term['t']:+.2f}); "
              f"air {primary['terms']['air_c']['coef']:+.3f}")
    if null_coefs:
        print(f"day-shift null: {len(null_coefs)} shifts, 5th percentile {null_p5(null_coefs):+.3f}")
    print(f"verdict: {outcome}")
    secondary = {term: week_fit(rows, [term]) for term in ("pressure_24h_hpa", "grid_v")}
    secondary["hour"] = week_fit(rows, ["hour_sin", "hour_cos"])
    for name, fit in secondary.items():
        if fit is not None:
            shown = "  ".join(f"{k} {v['coef']:+.3f} (t {v['t']:+.2f})" for k, v in fit["terms"].items())
            print(f"secondary {name}: {shown}")
    if args.json:
        Path(args.json).write_text(json.dumps({
            "registered_start_ts": PREREG_START_TS, "n": len(rows), "weeks": weeks, "verdict": outcome,
            "primary": primary, "null_coefs": null_coefs, "secondary": secondary, "rows": rows,
        }, indent=1))
    return 0


if __name__ == "__main__":
    sys.exit(main())

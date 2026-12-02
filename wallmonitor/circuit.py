"""Circuit resistance per charge, from the voltage sag across the
start-of-charge current ramp.

When a charge starts, the vehicle ramps its current from ~0 A to the
charging rate over tens of seconds, and the charger's grid voltage sags in
proportion: V = V_open - Z * I. Z is the resistance of everything between
the charger's voltage sense point and the utility transformer: the branch
circuit, the breaker, the panel terminations, the service conductors and the
transformer itself. Utility voltage wanders far more slowly than a ramp
lasts, so each ramp is its own reference and no panel-side meter is needed.

A termination loosening anywhere in that path adds resistance, and it shows
here directly, in ohms, before it shows as heat. The handle and cable sit
downstream of the sense point and are not included; the heat-rise watch in
thermal.py covers them. The two watches are complementary, not redundant.

Copper's resistance rises about 0.39 % per °C, so the trend is held against
ambient when the history spans enough of it to separate the two.
"""

from __future__ import annotations

from statistics import median

from . import thermal
from .db import Database

# A ramp is the run of contactor-closed samples from the close up to the
# first sample at PLATEAU_FRAC of that run's peak current, within
# RAMP_MAX_S. Recorded Gen 3 ramps take ~30 s at the 2 s active cadence.
RAMP_MAX_S = 120.0
PLATEAU_FRAC = 0.95
MAX_GAP_S = 10.0          # a poller hiccup longer than this ends the ramp
MIN_POINTS = 5
# A smaller current step is too short a lever arm. 10 A, not more, so a
# 16 A install's ramps qualify; low-current ramps are noisier, and the R^2
# gate below is what weeds out the ones that are too noisy.
MIN_SPAN_A = 10.0
# A household load switching mid-ramp (a compressor starting, say) bends the
# V-I line and drags that ramp's reading. On a real install's 499 ramps the
# median R^2 is 0.985; 0.95 keeps 90 % of them and cuts the ramp-to-ramp
# scatter from 8.0 to 6.3 mOhm without moving the median.
MIN_R2 = 0.95
Z_PLAUSIBLE_MOHM = (1.0, 1000.0)
MAX_CLOSES_PER_SESSION = 6
LOOKBACK_DAYS = 365.0

# The trend's verdict floor: a change smaller than this is not called a
# rise however tight its interval. 5 % of the install's own median keeps it
# proportional to the circuit (a 30 m conductor run starts higher than a
# 5 m one).
DRIFT_FLOOR_FRAC = 0.05
MIN_TREND_FITS = 10
MIN_TREND_DAYS = 14.0
AMBIENT_MIN_SPAN_C = 4.0  # narrower than this, the ambient term is unidentifiable
AMBIENT_MIN_COVERAGE = 0.8
TYPICAL_PEAK_FRAC = 0.85  # trend compares ramps reaching this share of the typical peak
AMBIENT_WINDOW_S = 900.0


def fit_ramp(rows: list[dict]) -> dict | None:
    """Fit V = V_open - Z * I over one start-of-charge ramp.

    rows: samples from just before a contactor close onward (ts, grid_v,
    vehicle_current_a, contactor_closed), oldest first. Returns None when the
    window holds no ramp worth fitting: too few points, too small a current
    span, a bent line (R^2 under MIN_R2), or an implausible resistance."""
    closed: list[dict] = []
    for row in rows:
        if not row.get("contactor_closed"):
            if closed:
                break
            continue
        if row.get("grid_v") is None or row.get("vehicle_current_a") is None:
            continue
        if closed and (row["ts"] - closed[-1]["ts"] > MAX_GAP_S
                       or row["ts"] - closed[0]["ts"] > RAMP_MAX_S):
            break
        closed.append(row)
    if len(closed) < MIN_POINTS:
        return None
    peak = max(row["vehicle_current_a"] for row in closed)
    ramp: list[dict] = []
    for row in closed:
        ramp.append(row)
        if row["vehicle_current_a"] >= PLATEAU_FRAC * peak:
            break
    currents = [row["vehicle_current_a"] for row in ramp]
    volts = [row["grid_v"] for row in ramp]
    span = max(currents) - min(currents)
    if len(ramp) < MIN_POINTS or span < MIN_SPAN_A:
        return None
    result = thermal._ols(volts, [[1.0, amps] for amps in currents])
    if result is None:
        return None
    (v_open, slope), (_, slope_se), resid_sd, dof = result
    v_bar = sum(volts) / len(volts)
    syy = sum((volt - v_bar) ** 2 for volt in volts)
    r2 = 1.0 - (resid_sd ** 2 * dof) / syy if syy > 0 else 0.0
    z_mohm = -slope * 1000.0
    if r2 < MIN_R2 or not Z_PLAUSIBLE_MOHM[0] <= z_mohm <= Z_PLAUSIBLE_MOHM[1]:
        return None
    return {
        "ts": ramp[0]["ts"],
        "z_mohm": round(z_mohm, 2),
        "z_se_mohm": round(slope_se * 1000.0, 2),
        "r2": round(r2, 4),
        "points": len(ramp),
        "span_a": round(span, 1),
        "peak_a": round(peak, 1),
        "v_open": round(v_open, 1),
    }


def impedance_fits(db: Database, now: float, lookback_days: float = LOOKBACK_DAYS,
                   cache: dict | None = None) -> list[dict]:
    """One fit per contactor close in every session of the lookback, oldest
    first, each tagged with its session and the measured ambient (when a
    sensor covered the preceding AMBIENT_WINDOW_S).

    cache, when given, maps a closed session's id to its fits and is filled
    as sessions are fitted: a finished session's ramps never change, so a
    caller that keeps the dict refits only the open session."""
    fits: list[dict] = []
    for sess in db.sessions_range(now - lookback_days * 86400, now):
        closed = sess.get("end_ts") is not None
        if cache is not None and closed and sess["id"] in cache:
            fits.extend(cache[sess["id"]])
            continue
        end = sess["end_ts"] if closed else now
        session_fits = []
        for close_ts in db.contactor_closes(sess["start_ts"] - 30.0, end)[:MAX_CLOSES_PER_SESSION]:
            rows = db.ramp_samples(close_ts - 5.0, min(end, close_ts + RAMP_MAX_S + MAX_GAP_S))
            fit = fit_ramp(rows)
            if fit is None:
                continue
            ambient = thermal._measured_ambient(db, fit["ts"] - AMBIENT_WINDOW_S, fit["ts"])
            fit["session_id"] = sess["id"]
            fit["ambient_c"] = round(ambient[0], 2) if ambient else None
            fit["ambient_source"] = ambient[1] if ambient else None
            session_fits.append(fit)
        if cache is not None and closed:
            cache[sess["id"]] = session_fits
        fits.extend(session_fits)
    fits.sort(key=lambda fit: fit["ts"])
    return fits


def impedance_trend(fits: list[dict], anchor_ts: float | None = None,
                    min_peak_a: float | None = None) -> dict | None:
    """Regress per-charge resistance on time, and on ambient when the
    history spans at least AMBIENT_MIN_SPAN_C of it, and read the time
    coefficient. Fits before the verified-baseline anchor (the same one the
    heat-rise watch uses) sit out, so the comparison means "against verified
    healthy".

    Only ramps that reach TYPICAL_PEAK_FRAC of the install's typical peak
    current are compared (min_peak_a overrides the threshold). A smaller
    ramp reads systematically higher (on one install, 119 mOhm for ~14 A
    ramps against 113 for ~49 A ones), and the car and the amp controller
    choose when those happen, so mixing them in would let the charge mix
    steer the slope.

    Verdicts: rising when the 95 % interval on the change over the span
    clears the floor, lead when the estimate clears it but the interval does
    not. None until MIN_TREND_FITS fits span MIN_TREND_DAYS."""
    use = [fit for fit in fits if anchor_ts is None or fit["ts"] >= anchor_ts]
    peaks = [fit["peak_a"] for fit in use if fit.get("peak_a") is not None]
    if min_peak_a is None and peaks:
        min_peak_a = round(TYPICAL_PEAK_FRAC * median(peaks), 1)
    if min_peak_a is not None:
        comparable = [fit for fit in use if (fit.get("peak_a") or 0.0) >= min_peak_a]
        off_peak_n = len(use) - len(comparable)
        use = comparable
    else:
        off_peak_n = 0
    if len(use) < MIN_TREND_FITS:
        return None
    t0 = use[0]["ts"]
    days = [(fit["ts"] - t0) / 86400.0 for fit in use]
    span_days = days[-1]
    if span_days < MIN_TREND_DAYS:
        return None
    # The ambient term runs on the fits a sensor covered, when they are most
    # of the history: a sensor added later shouldn't switch the control off
    # for good, and a handful of covered fits shouldn't steer the slope.
    covered = [idx for idx, fit in enumerate(use) if fit.get("ambient_c") is not None]
    covered_ambients = [use[idx]["ambient_c"] for idx in covered]
    with_ambient = (len(covered) >= AMBIENT_MIN_COVERAGE * len(use)
                    and len(covered) >= MIN_TREND_FITS
                    and max(covered_ambients) - min(covered_ambients) >= AMBIENT_MIN_SPAN_C)
    if with_ambient:
        use = [use[idx] for idx in covered]
        days = [days[idx] for idx in covered]
        span_days = days[-1] - days[0]
        days = [day - days[0] for day in days]
    z = [fit["z_mohm"] for fit in use]
    design = [[1.0, day] + ([fit["ambient_c"]] if with_ambient else []) for day, fit in zip(days, use)]
    result = thermal._ols(z, design)
    if result is None and with_ambient:
        # Ambient that moved in lockstep with the calendar can't be told
        # apart from it; fall back to the time-only trend rather than none.
        trend = impedance_trend([dict(fit, ambient_c=None) for fit in use], anchor_ts, min_peak_a)
        if trend is not None:
            trend["off_peak_n"] = off_peak_n
        return trend
    if result is None:
        return None
    beta, se, resid_sd, dof = result
    t_mult = thermal._t95(dof)
    slope, slope_se = beta[1], se[1]
    delta = slope * span_days
    ci = ((slope - t_mult * slope_se) * span_days, (slope + t_mult * slope_se) * span_days)
    z_median = median(z)
    floor = DRIFT_FLOOR_FRAC * z_median
    rising = ci[0] > floor
    return {
        "n": len(use),
        "span_days": round(span_days, 1),
        "median_mohm": round(z_median, 1),
        "resid_sd_mohm": round(resid_sd, 2),
        "dof": dof,
        "slope_mohm_per_month": round(slope * 30.0, 2),
        "delta_mohm": round(delta, 2),
        "delta_ci95_mohm": [round(ci[0], 2), round(ci[1], 2)],
        "floor_mohm": round(floor, 2),
        "rising": rising,
        "lead": not rising and delta > floor,
        "covariates": ["ambient"] if with_ambient else [],
        "ambient_coef_mohm_per_c": round(beta[2], 3) if with_ambient else None,
        "ambient_coef_se": round(se[2], 3) if with_ambient else None,
        "anchor_ts": anchor_ts,
        "min_peak_a": min_peak_a,
        "off_peak_n": off_peak_n,
    }

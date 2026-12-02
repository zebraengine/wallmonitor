"""Circuit resistance per charge, from the voltage sag across the
start-of-charge current ramp.

When a charge starts, the vehicle ramps its current from ~0 A to the
charging rate over tens of seconds, and the charger's grid voltage sags in
proportion: V = V_open - Z * I. Z is the resistance of everything between
the charger's voltage sense point and the utility transformer: the branch
circuit and its breaker, any feeder and subpanel in between (with the
terminations at both panels), the service conductors and the transformer
itself. Utility voltage mostly wanders more slowly than a ramp lasts, so
each ramp is its own reference and no panel-side meter is needed.

A termination loosening anywhere in that path adds resistance, and that
resistance is what makes it heat. The handle temperature sensor can't see
heat at a panel lug or breaker; this measurement sees the resistance behind
it. The handle and cable sit downstream of the voltage sense point and are
not included; the heat-rise watch in thermal.py covers them. The two
watches are complementary, not redundant.

Copper's and aluminium's resistance both rise about 0.4 % per °C, so the
trend is held against ambient when the history spans enough of it to
separate the two. The ambient sensor tracks the air near it: conductors
elsewhere (a basement run, a buried feeder) follow other temperatures, so
the seasonal correction is partial.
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
# 16 A install's ramps qualify; small ramps are noisier, which the
# per-session medians and the trend's interval absorb.
MIN_SPAN_A = 10.0
# A household load switching mid-ramp (a compressor starting, say) bends the
# V-I line and drags that ramp's reading. The gate is on the scatter of the
# points about the fitted line, in volts, which doesn't depend on the slope.
# (An R^2 gate does: R^2 grows with (Z * span)^2, so on a small ramp only the
# ramps noise happened to steepen pass, and the survivors read high. On one
# install, 10-20 A ramps read 110.9 mOhm ungated and 119.2 under R^2 >= 0.95.)
# fit_ramp applies only a loose sanity cap; the trend rejects ramps scattered
# more than RESID_FACTOR times the install's own median, so the gate follows
# each install's utility noise rather than one install's.
MAX_RESID_V = 1.0   # 2.5x one install's 99th percentile (0.39 V)
RESID_FACTOR = 2.0
Z_PLAUSIBLE_MOHM = (1.0, 1000.0)
MAX_CLOSES_PER_SESSION = 6
LOOKBACK_DAYS = 365.0

# Materiality floor, in watts at one termination at the install's typical
# charge current: a fault is worth an inspection by the heat it makes, not
# by its milliohms alone (3 mOhm is ~7 W at 48 A but under 1 W at 16 A). As
# a resistance it is absolute, not a share of the circuit's: a failing
# termination adds the same milliohms at the end of a 5 m run or a 50 m
# feeder, so a long run must not raise the bar. As in the heat-rise watch,
# the effective threshold reported is the larger of this floor and what the
# install's own scatter needs to confirm a change.
RISE_FLOOR_W = 7.0
FALLBACK_FLOOR_MOHM = 3.0   # when no ramp carries its peak current
MIN_TREND_FITS = 10         # sessions, not ramps
MIN_TREND_DAYS = 14.0
AMBIENT_MIN_SPAN_C = 4.0    # narrower than this, the ambient term is unidentifiable
AMBIENT_MIN_COVERAGE = 0.8
AMBIENT_WINDOW_S = 900.0
# Ramps are compared at one operating point: within PEAK_BAND_FRAC of the
# install's usual current. The usual current is the upper quartile of the
# per-session peak currents of the newest TYPICAL_FROM_LAST sessions (the
# 16th of 20 in order), so it holds at full current while the amp controller
# caps some hot-weather sessions, and only moves down once four in five
# recent sessions agree (a lasting change of charge current); the comparison
# then restarts at the new current instead of freezing on the old one. It is
# asymmetric on purpose: it moves up once one in four recent sessions runs
# higher, so an install that mostly charges low but often at full rate is
# compared at full rate, and its low sessions sit out. The band is two-sided so the
# old and new populations never mix. Ramps away from the usual current are a
# different operating point, and the amp controller picks those when the
# handle is hot, which would tie them to the season.
PEAK_BAND_FRAC = 0.15
TYPICAL_FROM_LAST = 20
TYPICAL_QUANTILE = 0.75
# Step check: a termination can go bad over days, and a slope fitted over a
# year dilutes a late step to almost nothing. The sessions of the newest
# STEP_RECENT_DAYS are compared with a baseline frozen at the first
# BASELINE_DAYS of sessions after the anchor ("verified healthy"), in one
# regression with the ambient term, so a fault that persists stays visible
# instead of migrating into a moving baseline.
STEP_RECENT_DAYS = 14.0
STEP_MIN_RECENT = 5
BASELINE_DAYS = 30.0
# Only the step check can call a rise. The slope over the whole history is
# reported and can raise a lead, but any seasonal misfit (a buried or
# basement run following a lagged temperature the air sensor doesn't see)
# bends a long slope: in simulation, letting the slope confirm a rise made a
# flat install with a 30-60 day lagged run read "rising" on 13-23 % of
# days, against 2-4 % for the step alone. The cost is speed: a sudden 6 mOhm
# fault took a median 24 days to call instead of 16, a gradual 8 mOhm drift
# over six months 166 days instead of 96. The page re-runs the check on
# every view, so both checks use 3 standard errors, and "rising" must hold
# on each of the newest PERSIST_SESSIONS evaluations, not only the latest.
STEP_SE_MULT = 3.0
SLOPE_SE_MULT = 3.0
PERSIST_SESSIONS = 3
# Conductor resistance rises ~0.4 % per degree. When the fitted ambient
# coefficient is significantly negative (the season and a real change
# overlapping can do that), the verdict instead has to hold at both ends of
# the physically possible range: no ambient effect, and the whole circuit
# following ambient at this rate.
TEMPCO_PER_C = 0.004


def lookback_days(anchor_ts: float | None, now: float) -> float:
    """How far back to fit: LOOKBACK_DAYS, or back to the anchor when that
    is older, so the step check's baseline (the first BASELINE_DAYS after
    the anchor) stays frozen however long ago the anchor was set. Without
    an anchor the baseline is the start of the last LOOKBACK_DAYS, which
    rolls forward."""
    if anchor_ts is None:
        return LOOKBACK_DAYS
    return max(LOOKBACK_DAYS, (now - anchor_ts) / 86400.0 + 1.0)


def fit_ramp(rows: list[dict]) -> dict | None:
    """Fit V = V_open - Z * I over one start-of-charge ramp.

    rows: samples from just before a contactor close onward (ts, grid_v,
    vehicle_current_a, contactor_closed), oldest first. Returns None when the
    window holds no ramp worth fitting: too few points, too small a current
    span, a bent line (points scattered more than MAX_RESID_V about it), or
    an implausible resistance."""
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
    if resid_sd > MAX_RESID_V or not Z_PLAUSIBLE_MOHM[0] <= z_mohm <= Z_PLAUSIBLE_MOHM[1]:
        return None
    return {
        "ts": ramp[0]["ts"],
        "z_mohm": round(z_mohm, 2),
        "z_se_mohm": round(slope_se * 1000.0, 2),
        "r2": round(r2, 4),
        "resid_v": round(resid_sd, 3),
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


def _session_points(fits: list[dict]) -> list[dict]:
    """One point per session: the median of its ramps, at its first ramp's
    time, with the mean ambient of the ramps a sensor covered. Ramps from
    one session share their conditions (feeder temperature, transformer
    loading), so treating them as independent would overstate how sure the
    trend is."""
    groups: dict = {}
    for fit in fits:
        groups.setdefault(fit.get("session_id", ("ts", fit["ts"])), []).append(fit)
    points = []
    for group in groups.values():
        ambients = [fit["ambient_c"] for fit in group if fit.get("ambient_c") is not None]
        points.append({
            "ts": group[0]["ts"],
            "z_mohm": median(fit["z_mohm"] for fit in group),
            "ambient_c": sum(ambients) / len(ambients) if ambients else None,
            "ramps": len(group),
        })
    points.sort(key=lambda point: point["ts"])
    return points


def _fit_points(points: list[dict], t0: float, with_ambient: bool):
    design = [[1.0, (point["ts"] - t0) / 86400.0] + ([point["ambient_c"]] if with_ambient else [])
              for point in points]
    return thermal._ols([point["z_mohm"] for point in points], design)


def _typical_peak(fits: list[dict]) -> float | None:
    """Upper quartile of the per-session peak current over the newest
    TYPICAL_FROM_LAST sessions (see PEAK_BAND_FRAC)."""
    peaks: dict = {}
    for fit in fits:
        if fit.get("peak_a") is None:
            continue
        key = fit.get("session_id", ("ts", fit["ts"]))
        peaks[key] = max(peaks.get(key, 0.0), fit["peak_a"])
    newest = list(peaks.values())[-TYPICAL_FROM_LAST:]  # dicts keep time order
    if not newest:
        return None
    ordered = sorted(newest)
    return ordered[min(len(ordered) - 1, int(TYPICAL_QUANTILE * len(ordered)))]


def _checks(points: list[dict], now: float, with_ambient: bool, floor: float):
    """Slope and step checks on one set of session points. Returns the slope
    fit's numbers, the step dict (or None), and whether each is confirmed."""
    t0 = points[0]["ts"]
    span_days = (points[-1]["ts"] - t0) / 86400.0
    result = _fit_points(points, t0, with_ambient)
    if result is None:
        return None
    beta, se, resid_sd, dof = result
    t_mult = SLOPE_SE_MULT or thermal._t95(dof)
    delta = beta[1] * span_days
    delta_se = se[1] * span_days
    ci = (delta - t_mult * delta_se, delta + t_mult * delta_se)
    step = _step_check(points, now, with_ambient)
    return {
        "beta": beta, "se": se, "resid_sd": resid_sd, "dof": dof, "t_mult": t_mult,
        "span_days": span_days, "delta": delta, "delta_se": delta_se, "ci": ci, "step": step,
        "step_confirmed": step is not None and step["ci_mohm"][0] > 0.0 and step["mohm"] >= floor,
    }


def _confirmed(points: list[dict], with_ambient: bool, floor: float, main: dict | None) -> tuple[bool, bool]:
    """Whether a check is confirmed on the latest history, and whether it
    also was on the history as it stood at each of the previous
    PERSIST_SESSIONS - 1 sessions, so one noisy charge can't flip it."""
    if main is None:
        return False, False
    now_ok = main["step_confirmed"]
    if not now_ok:
        return False, False
    for back in range(1, PERSIST_SESSIONS):
        earlier = points[:-back]
        if len(earlier) < MIN_TREND_FITS:
            return True, False
        past = _checks(earlier, earlier[-1]["ts"], with_ambient, floor)
        if past is None or not past["step_confirmed"]:
            return True, False
    return True, True


def impedance_trend(fits: list[dict], anchor_ts: float | None = None,
                    now: float | None = None) -> dict | None:
    """Watch per-session circuit resistance for a rise: a slope over the
    whole history since the verified-baseline anchor (the same one the
    heat-rise watch uses), and a step check of the newest STEP_RECENT_DAYS
    against the first BASELINE_DAYS after the anchor.

    Ramps first pass the install-relative scatter gate and the operating
    point band (see PEAK_BAND_FRAC), then collapse to one median per session.
    Both checks hold resistance against ambient when a sensor covered most
    sessions across AMBIENT_MIN_SPAN_C; conductor resistance rises ~0.4 %
    per degree, so without that term the seasons move it too.

    Verdicts: rising only from the step check, when its interval of
    STEP_SE_MULT standard errors clears zero, the step reaches the floor,
    and that has held on each of the newest PERSIST_SESSIONS evaluations
    (see SLOPE_SE_MULT for why the slope can't call a rise); lead when the
    slope or the step reaches the floor without that. Without an ambient
    term the verdict is capped at lead. With a significantly negative one
    (unphysical; a change overlapping the season can cause it), the step
    must hold at both physical bounds of the coefficient instead.
    The intervals are nominal: per-session medians remove the within-session
    correlation, but slow shared drivers across sessions remain. None until
    MIN_TREND_FITS sessions span MIN_TREND_DAYS."""
    use = [fit for fit in fits if anchor_ts is None or fit["ts"] >= anchor_ts]
    if not use:
        return None
    # The step's "last STEP_RECENT_DAYS" end at the newest charge, not at the
    # request: a confirmed rise must not fade while the car is away.
    request_ts = now if now is not None else use[-1]["ts"]
    resids = [fit["resid_v"] for fit in use if fit.get("resid_v") is not None]
    max_resid = RESID_FACTOR * median(resids) if resids else None
    gated = [fit for fit in use
             if max_resid is None or fit.get("resid_v") is None or fit["resid_v"] <= max_resid]
    scatter_rejected_n = len(use) - len(gated)
    typical_a = _typical_peak(gated)
    if typical_a is not None:
        band = [fit for fit in gated
                if fit.get("peak_a") is not None and abs(fit["peak_a"] - typical_a) <= PEAK_BAND_FRAC * typical_a]
    else:
        band = gated
    off_peak_n = len(gated) - len(band)

    points = _session_points(band)
    covered = [point for point in points if point["ambient_c"] is not None]
    with_ambient = (len(covered) >= AMBIENT_MIN_COVERAGE * len(points)
                    and len(covered) >= MIN_TREND_FITS
                    and max(p["ambient_c"] for p in covered) - min(p["ambient_c"] for p in covered)
                    >= AMBIENT_MIN_SPAN_C)
    if with_ambient:
        points = covered
    if len(points) < MIN_TREND_FITS:
        return None
    if (points[-1]["ts"] - points[0]["ts"]) / 86400.0 < MIN_TREND_DAYS:
        return None
    floor = (RISE_FLOOR_W / typical_a ** 2 * 1000.0) if typical_a else FALLBACK_FLOOR_MOHM
    now = min(request_ts, points[-1]["ts"])
    main = _checks(points, now, with_ambient, floor)
    if main is None and with_ambient:
        # Ambient that moved in lockstep with the calendar can't be told
        # apart from it; fall back to the time-only fit rather than none.
        with_ambient = False
        main = _checks(points, now, False, floor)
    if main is None:
        return None

    uncontrolled: list[str] = []
    ambient_bounded = False
    beta, se = main["beta"], main["se"]
    ambient_coef = beta[2] if with_ambient else None
    ambient_se = se[2] if with_ambient else None
    if not with_ambient:
        uncontrolled.append("no_ambient")
        confirmed_now, confirmed = _confirmed(points, with_ambient, floor, main)
    elif ambient_coef + 2.0 * ambient_se < 0.0:
        # Unphysical coefficient: hold the verdict at both physical bounds.
        bound = TEMPCO_PER_C * median(point["z_mohm"] for point in points)
        confirmed_now = confirmed = True
        for coef in (0.0, bound):
            adjusted = [dict(point, z_mohm=point["z_mohm"] - coef * point["ambient_c"]) for point in points]
            now_b, held_b = _confirmed(adjusted, False, floor, _checks(adjusted, now, False, floor))
            confirmed_now, confirmed = confirmed_now and now_b, confirmed and held_b
        ambient_bounded = True
    else:
        confirmed_now, confirmed = _confirmed(points, with_ambient, floor, main)

    step = main["step"]
    delta, ci = main["delta"], main["ci"]
    past_floor = delta >= floor or (step is not None and step["mohm"] >= floor)
    rising = confirmed and not uncontrolled
    return {
        "n": len(points),
        "ramps": sum(point["ramps"] for point in points),
        "span_days": round(main["span_days"], 1),
        "median_mohm": round(median(point["z_mohm"] for point in points), 1),
        "resid_sd_mohm": round(main["resid_sd"], 2),
        "dof": main["dof"],
        "slope_mohm_per_month": round(beta[1] * 30.0, 2),
        "delta_mohm": round(delta, 2),
        "delta_ci_mohm": [round(ci[0], 2), round(ci[1], 2)],
        "slope_se_mult": round(main["t_mult"], 2),
        "slope_threshold_mohm": round(max(floor, main["t_mult"] * main["delta_se"]), 2),
        "step": step,
        "typical_peak_a": round(typical_a, 1) if typical_a else None,
        "floor_w": RISE_FLOOR_W,
        "floor_mohm": round(floor, 2),
        "rising": rising,
        "lead": past_floor and not rising,
        "confirmed_now": confirmed_now,
        "uncontrolled": uncontrolled,
        "ambient_bounded": ambient_bounded,
        "covariates": ["ambient"] if with_ambient else [],
        "ambient_coef_mohm_per_c": round(ambient_coef, 3) if with_ambient else None,
        "ambient_coef_se": round(ambient_se, 3) if with_ambient else None,
        "off_peak_n": off_peak_n,
        "scatter_rejected_n": scatter_rejected_n,
        "max_resid_v": round(max_resid, 3) if max_resid is not None else None,
        "anchor_ts": anchor_ts,
        "last_charge_ts": points[-1]["ts"],
        "points": [{"ts": point["ts"], "z_mohm": round(point["z_mohm"], 2)} for point in points],
    }


def _step_check(points: list[dict], now: float, with_ambient: bool) -> dict | None:
    """The newest STEP_RECENT_DAYS of sessions against the baseline frozen at
    the first BASELINE_DAYS of sessions (ending before the recent window),
    fitted together as level + ambient + a recent-window offset, so the
    offset's standard error carries the ambient coefficient's uncertainty.

    The coefficient comes from these two windows only, not the whole
    history: a fault in the history between them would bias a whole-history
    coefficient and, in simulation, un-flag a persistent fault within two
    months. The cost is that when the recent window sits a season away from
    the baseline, the interval widens and the check says less; it fails
    towards "can't tell", not towards a wrong verdict. None when either side
    is too thin to say."""
    since = now - STEP_RECENT_DAYS * 86400.0
    base_end = min(points[0]["ts"] + BASELINE_DAYS * 86400.0, since)
    recent = [point for point in points if point["ts"] >= since]
    base = [point for point in points if point["ts"] < base_end]
    if len(recent) < STEP_MIN_RECENT or len(base) < MIN_TREND_FITS:
        return None
    rows = base + recent
    design = [[1.0] + ([point["ambient_c"]] if with_ambient else []) + [1.0 if point["ts"] >= since else 0.0]
              for point in rows]
    result = thermal._ols([point["z_mohm"] for point in rows], design)
    if result is None:
        return None
    beta, se, _resid_sd, _dof = result
    step, step_se = beta[-1], se[-1]
    amb_gap = 0.0
    if with_ambient:
        amb_gap = (sum(point["ambient_c"] for point in recent) / len(recent)
                   - sum(point["ambient_c"] for point in base) / len(base))
    return {
        "mohm": round(step, 2),
        "ci_mohm": [round(step - STEP_SE_MULT * step_se, 2), round(step + STEP_SE_MULT * step_se, 2)],
        "se_mult": STEP_SE_MULT,
        "recent_n": len(recent),
        "baseline_n": len(base),
        "ambient_gap_c": round(amb_gap, 1),
        "since_ts": since,
        "days": STEP_RECENT_DAYS,
    }

#!/usr/bin/env python3
"""Analyse the long cold probes: does the handle keep warming after the
model's window, and do the probes repeat well enough to watch for
degradation?

The amp controller's long cold probes (``--probe-cable cold
--probe-hold-min 75``, see docs/amp-control.md) hold one current from a
cold cable for over an hour. They answer two questions, and the criteria
for both were written down before the series started. This tool applies
them as written; it does not choose thresholds.

**1. The slow mode** (docs/thermal-model.md, "Next"). The forecast's single
time constant under-reads long runs. Per run, the *excess* is the mean
handle over the run's last ten minutes minus its *window plateau*: the
exponential fitted over only the first window the model's fitter sees
(thermal's prefix span, ~30 min). A second, slower time constant is built
only if all three hold:

- the probes' excess is at least 2 °C, with an interval that excludes zero;
- the probe/full-rate excess ratio is consistent with the current law;
- the two-mode model, scored walk-forward, beats a run-length offset.

This tool decides the first two. The third needs the model itself, so it is
only worth building when they pass.

**The current law is tested on the late warming rate, not the excess.** The
plan as written compared excesses. On a synthetic history whose slow mode
follows the I^2 law exactly, the excess ratio reads 0.57–0.64 against the
law's 0.68, depending on the slow mode's time constant: the window fit lets tau float, which soaks up a different share
of the slow mode at each current, and the handle's idle offset and the
probe's minutes at full rate make the excess affine in the current, not
proportional to it. The handle's warming rate over the hold's last
LATE_SLOPE_MIN minutes, net of the air's, is linear in the slow mode once
the fast mode has died away (e^-5 of it, at tau 12 min); it reads 0.64–0.66
on the same histories, the rest being the full-rate runs' fast-mode remainder.
The excess ratio is still printed beside it. "Consistent" means the ratio's
interval overlaps the law's prediction under the install's fitted exponent
± 2 standard errors, widened by RATIO_TOLERANCE for that remainder. Full-rate cold starts, truncated to the
probe's hold, are the comparison. A probe abandoned before its hold (a
lower thermal cap, the charge ending) is analysed at the length it reached
rather than dropped: the hot days that cut probes short are the ones with
the most slow warming, and dropping them would bias the excess low.

**2. Probe repeatability** (the degradation watch's check 8). R75 is the
mean handle over minutes 65–75 of a completed probe minus the mean garage
air over the same minutes: the standards' own rise-over-ambient. Air is
matched, never modelled: only probes within ±4 °C of their median air are
compared, and the scatter is 1.4826 × their median absolute deviation.
R30 (minutes 28–32) is reported the same way as a fallback. The look rule:

- at 12 matched probes: scatter above 2.0 K stops the design; 1.5–2.0 K
  waits for one final look at 16; 1.5 K or under passes;
- at 16: 1.5 K or under passes, anything else stops.

So that the look is taken once, at the count it was planned for, the
scatter is withheld until there are 12 matched probes unless ``--peek`` is
given.

**Qualifying runs.** Both questions use only runs whose garage air moved
under 1 °C between the window and the last ten minutes, and whose handle
started within 1 °C of its idle level for the air before the session (a
truly cold cable). The car's roaming sensor is never used as air.

Errors and gaps are reported, not hidden: every probe is listed with its
outcome and why it does or does not qualify.

Read-only. Point it at a copy of wallmonitor.db, or at the live file: SQLite
WAL readers do not block the writer.

Example:
    uv run python contrib/analyse_long_probes.py --db ../wallmonitor.db
    uv run python contrib/analyse_long_probes.py --db ../wallmonitor.db --json probes.json --verbose
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import pathlib
import random
import re
import sys
import time
from dataclasses import asdict, dataclass
from statistics import mean, median

from wallmonitor import thermal
from wallmonitor.db import Database

_spec = importlib.util.spec_from_file_location(
    "backtest_forecast", pathlib.Path(__file__).with_name("backtest_forecast.py"))
bt = importlib.util.module_from_spec(_spec)
sys.modules.setdefault(_spec.name, bt)
_spec.loader.exec_module(bt)

LONG_HOLD_MIN = 60.0  # a probe whose planned hold is at least this long is a long probe
LAST_MIN = 10.0  # the excess and R75 average the handle over this many final minutes
LATE_SLOPE_MIN = 15.0  # the current law is tested on the warming rate over the hold's last minutes
R30_FROM_MIN, R30_TO_MIN = 28.0, 32.0
PAST_WINDOW_MIN = 10.0  # an abandoned probe must run this far past the window to say anything
COMPLETE_SLACK_S = 90.0  # the controller's hold clock ticks; a run this short of the hold is complete
END_MATCH_S = 180.0  # an amp event or session end this close to a run's end is what ended it
MAX_AIR_DRIFT_C = 1.0
MAX_START_OFFSET_C = 1.0
AIR_MATCH_C = 4.0
FULL_RATE_A = bt.FULL_RATE_A
EXCESS_MIN_C = 2.0
RATIO_TOLERANCE = 0.10  # the late slope's fast-mode remainder: 3-6 % on synthetic I^2 histories
LOOK_FIRST, LOOK_FINAL = 12, 16
SCATTER_PASS_K, SCATTER_STOP_K = 1.5, 2.0
CHECK8_MARGINAL_K = 3.0
MAD_TO_SD = 1.4826
BOOT_N = 4000
BOOT_SEED = 20261202
HOLD_RE = re.compile(r"for (\d+(?:\.\d+)?)\s*min")


@dataclass
class ProbeStart:
    ts: float
    amps: float
    cable: str
    hold_min: float | None  # from the controller's reason text; None on events that don't say


@dataclass
class Measured:
    """One run, truncated to the hold, measured the same way whether it is a
    probe or a full-rate comparison."""

    session_id: int
    start_ts: float
    current_a: float
    group: str  # "probe" | "full_rate"
    hold_min: float
    reached_min: float
    outcome: str  # complete | abandoned: <why>
    window_c: float | None = None
    last_c: float | None = None
    excess_c: float | None = None
    air_window_c: float | None = None
    air_last_c: float | None = None
    air_drift_c: float | None = None
    start_offset_c: float | None = None
    r75_c: float | None = None
    air_r75_c: float | None = None
    r30_c: float | None = None
    air_r30_c: float | None = None
    late_slope_k10: float | None = None  # handle minus air warming rate, K per 10 min, end of a complete run
    qualifies: bool = False
    why_not: str = ""

    @property
    def complete(self) -> bool:
        return self.outcome == "complete"


# ---------------------------------------------------------------------------


def probe_starts(db: Database, sess: dict) -> list[ProbeStart]:
    """Every calibration probe the controller started in this session, with
    the hold it planned. The hold is only in the reason text ("capping to
    40A for 75min"); every controller that ran long probes writes it, so a
    probe whose event does not say is not a long one."""
    starts = []
    for event in db.events_range(sess["start_ts"] - 60, sess["end_ts"] + 60, kinds=["amp_capped"]):
        try:
            detail = json.loads(event["detail"]) if event.get("detail") else {}
        except ValueError:
            continue
        reason = detail.get("reason") or ""
        probe = detail.get("probe")
        if probe:
            amps, cable = float(probe.get("amps") or 0.0), probe.get("cable") or "any"
        elif "calibration probe" in reason:
            amps, cable = float(detail.get("to_a") or 0.0), "any"
        else:
            continue
        match = HOLD_RE.search(reason)
        starts.append(ProbeStart(event["ts"], amps, cable, float(match.group(1)) if match else None))
    return starts


def _slope_per_10min(samples: list[tuple[float, float]], t0: float, t1: float) -> float | None:
    points = [(ts, value) for ts, value in samples if t0 <= ts <= t1]
    if len(points) < 5:
        return None
    mx = mean(ts for ts, _ in points)
    my = mean(value for _, value in points)
    sxx = sum((ts - mx) ** 2 for ts, _ in points)
    if sxx <= 0:
        return None
    return 600.0 * sum((ts - mx) * (value - my) for ts, value in points) / sxx


def _mean_between(samples: list[tuple[float, float]], t0: float, t1: float) -> float | None:
    values = [value for ts, value in samples if t0 <= ts <= t1]
    return mean(values) if values else None


def first_charging_handle(db: Database, sess: dict) -> float | None:
    """The handle at the session's first charging sample. Not the first
    run's: a probe's run starts after a couple of minutes at full rate,
    already warmer, and the ramp before it is too short to be a run."""
    for row in db.vitals_range(sess["start_ts"] - 1, sess["start_ts"] + 900, 5000):
        if row.get("contactor_closed") and (row.get("vehicle_current_a") or 0) >= 6.0 \
                and row.get("handle_temp_c") is not None:
            return row["handle_temp_c"]
    return None


def end_reason(db: Database, sess: dict, run: bt.Run) -> str:
    """Why a probe ended before its hold, from what the log shows at its end."""
    if run.tripped:
        return "alert 40"
    for event in db.events_range(run.end_ts - END_MATCH_S, run.end_ts + END_MATCH_S,
                                 kinds=["amp_capped", "amp_restored"]):
        try:
            detail = json.loads(event["detail"]) if event.get("detail") else {}
        except ValueError:
            detail = {}
        if event["kind"] == "amp_capped" and (detail.get("to_a") or 1e9) < run.current_a:
            return "thermal cap"
        return event["kind"].replace("_", " ")
    if sess.get("end_ts") and sess["end_ts"] - run.end_ts <= END_MATCH_S:
        return "charge ended"
    return "current changed"


def measure(db: Database, sess: dict, run: bt.Run, group: str, hold_min: float, outcome: str,
            window_s: float, idle_model: thermal.IdleOffset, session_start_c: float | None) -> Measured:
    """The excess, R75/R30 and the qualifying checks for one run, cut at the hold."""
    hold_s = hold_min * 60.0
    t0 = run.start_ts
    samples = [(ts, temp) for ts, temp in run.samples if ts - t0 <= hold_s]
    reached_s = samples[-1][0] - t0
    m = Measured(sess["id"], t0, round(run.current_a, 1), group, hold_min, round(reached_s / 60.0, 1), outcome)

    air = db.ambient_series(sess["start_ts"] - 900.0, t0 + reached_s + 60.0, exclude_source="car")
    head = [(ts, temp) for ts, temp in samples if ts - t0 <= window_s]
    if len(head) >= thermal.MIN_SEGMENT_SAMPLES:
        fit = thermal._fit_exponential(head)
        m.window_c = fit[1] if fit is not None else None
    last_from = t0 + reached_s - LAST_MIN * 60.0
    m.last_c = _mean_between(samples, last_from, t0 + reached_s)
    if m.window_c is not None and m.last_c is not None and reached_s >= window_s + PAST_WINDOW_MIN * 60.0:
        m.excess_c = m.last_c - m.window_c

    m.air_window_c = _mean_between(air, t0, t0 + window_s)
    m.air_last_c = _mean_between(air, last_from, t0 + reached_s)
    if m.air_window_c is not None and m.air_last_c is not None:
        m.air_drift_c = m.air_last_c - m.air_window_c

    air_before = _mean_between(air, sess["start_ts"] - 900.0, sess["start_ts"])
    if air_before is not None and session_start_c is not None:
        m.start_offset_c = session_start_c - thermal.idle_handle_c(air_before, idle_model)

    if outcome == "complete" and reached_s >= hold_s - COMPLETE_SLACK_S:
        r_from, r_to = t0 + hold_s - LAST_MIN * 60.0, t0 + hold_s
        handle, air_mean = _mean_between(samples, r_from, r_to), _mean_between(air, r_from, r_to)
        if handle is not None and air_mean is not None:
            m.r75_c, m.air_r75_c = handle - air_mean, air_mean
        s_from = t0 + hold_s - LATE_SLOPE_MIN * 60.0
        handle_slope = _slope_per_10min(samples, s_from, r_to)
        air_slope = _slope_per_10min(air, s_from, r_to)
        if handle_slope is not None and air_slope is not None:
            m.late_slope_k10 = handle_slope - air_slope
    if reached_s >= R30_TO_MIN * 60.0:
        r_from, r_to = t0 + R30_FROM_MIN * 60.0, t0 + R30_TO_MIN * 60.0
        handle, air_mean = _mean_between(samples, r_from, r_to), _mean_between(air, r_from, r_to)
        if handle is not None and air_mean is not None:
            m.r30_c, m.air_r30_c = handle - air_mean, air_mean

    reasons = []
    if not run.free:
        reasons.append("current regulated")
    if m.excess_c is None:
        reasons.append("too short past the window" if m.window_c is not None else "no window fit")
    if m.air_drift_c is None:
        reasons.append("no garage air")
    elif abs(m.air_drift_c) > MAX_AIR_DRIFT_C:
        reasons.append(f"air drift {m.air_drift_c:+.1f}")
    if m.start_offset_c is None:
        reasons.append("no start offset")
    elif abs(m.start_offset_c) > MAX_START_OFFSET_C:
        reasons.append(f"start offset {m.start_offset_c:+.1f}")
    m.qualifies = not reasons
    m.why_not = ", ".join(reasons)
    return m


def collect(db: Database, since_ts: float, now: float, params: thermal.ThermalParams,
            idle_model: thermal.IdleOffset, amps: float, hold_min: float,
            compare_days: float) -> tuple[list[Measured], list[Measured]]:
    """Long cold probes at `amps` since since_ts, and full-rate cold starts
    from compare_days before the first of them, every one cut at the hold."""
    window_s = max(thermal.PREFIX_SPAN_MIN_S, thermal.PREFIX_SPAN_TAU * params.tau_min * 60.0)
    sessions = [
        sess for sess in db.sessions_range(since_ts - compare_days * 86400.0, now)
        if sess.get("end_ts")
    ]
    sessions.sort(key=lambda sess: sess["start_ts"])
    probes: list[Measured] = []
    candidates: list[tuple[dict, bt.Run, float | None]] = []
    for sess in sessions:
        runs = bt.build_runs(db, sess, params, 3.0, idle_model, truth_tau_min=params.tau_min)
        if not runs:
            continue
        session_start_c = first_charging_handle(db, sess)
        starts = probe_starts(db, sess)
        for run in runs:
            start = next(
                (p for p in starts
                 if -30.0 <= run.start_ts - p.ts <= 180.0 and abs(run.current_a - p.amps) <= 2.0),
                None,
            )
            if start is not None:
                planned = start.hold_min
                if (run.start_ts < since_ts or start.cable != "cold" or planned is None
                        or planned < LONG_HOLD_MIN or abs(start.amps - amps) > 2.0):
                    continue
                complete = run.span_s >= planned * 60.0 - COMPLETE_SLACK_S
                outcome = "complete" if complete else f"abandoned: {end_reason(db, sess, run)}"
                probes.append(measure(db, sess, run, "probe", min(planned, hold_min), outcome,
                                      window_s, idle_model, session_start_c))
            elif (run.kind == "cold_start" and not run.probe and run.current_a >= FULL_RATE_A
                  and not run.tripped and run.span_s >= hold_min * 60.0 - COMPLETE_SLACK_S):
                candidates.append((sess, run, session_start_c))
    first_probe = min((p.start_ts for p in probes), default=since_ts)
    full_rate = [
        measure(db, sess, run, "full_rate", hold_min, "complete", window_s, idle_model, start_c)
        for sess, run, start_c in candidates
        if run.start_ts >= first_probe - compare_days * 86400.0
    ]
    return probes, full_rate


# ---------------------------------------------------------------------------


def bootstrap_mean(values: list[float], rng: random.Random) -> tuple[float, float]:
    """95 % percentile interval of the mean. Probes are days apart, so they
    are resampled as independent runs."""
    n = len(values)
    means = sorted(mean(rng.choices(values, k=n)) for _ in range(BOOT_N))
    return means[int(0.025 * BOOT_N)], means[int(0.975 * BOOT_N) - 1]


def bootstrap_ratio(num: list[float], den: list[float], rng: random.Random) -> tuple[float, float] | None:
    """95 % interval of mean(num)/mean(den), each group resampled on its own.
    None when the denominator's resamples cross zero: no ratio is defined."""
    ratios = []
    for _ in range(BOOT_N):
        d = mean(rng.choices(den, k=len(den)))
        if d <= 0:
            return None
        ratios.append(mean(rng.choices(num, k=len(num))) / d)
    ratios.sort()
    return ratios[int(0.025 * BOOT_N)], ratios[int(0.975 * BOOT_N) - 1]


def robust_scatter(values: list[float]) -> float:
    centre = median(values)
    return MAD_TO_SD * median(abs(v - centre) for v in values)


def air_matched(rows: list[Measured], value: str, air: str) -> list[Measured]:
    """Rows with the value, whose air is within ±AIR_MATCH_C of their median air."""
    have = [row for row in rows if getattr(row, value) is not None and getattr(row, air) is not None]
    if not have:
        return []
    centre = median(getattr(row, air) for row in have)
    return [row for row in have if abs(getattr(row, air) - centre) <= AIR_MATCH_C]


def slow_mode_verdict(probes: list[Measured], full_rate: list[Measured], current_exp: float,
                      rng: random.Random, current_exp_se: float | None = None) -> dict:
    usable = [p for p in probes if p.qualifies and p.excess_c is not None]
    complete = [p for p in usable if p.complete]
    comparison = [f for f in full_rate if f.qualifies and f.excess_c is not None]
    out: dict = {"n_probes": len(usable), "n_complete": len(complete), "n_full_rate": len(comparison)}
    if len(usable) >= 3:
        values = [p.excess_c for p in usable]
        lo, hi = bootstrap_mean(values, rng)
        out.update(excess_c=mean(values), excess_ci=(lo, hi), excess_pass=mean(values) >= EXCESS_MIN_C and lo > 0)
        if len(complete) >= 3:
            out["excess_complete_c"] = mean(p.excess_c for p in complete)
    sloped = [p for p in complete if p.late_slope_k10 is not None]
    sloped_full = [f for f in comparison if f.late_slope_k10 is not None]
    if len(sloped) >= 3 and len(sloped_full) >= 3:
        num, den = [p.late_slope_k10 for p in sloped], [f.late_slope_k10 for f in sloped_full]
        i_probe = median(p.current_a for p in sloped)
        i_full = median(f.current_a for f in sloped_full)
        base = i_probe / i_full
        spread = 2.0 * current_exp_se if current_exp_se else 0.0
        # base < 1, so a larger exponent predicts a smaller ratio.
        band = (base ** (current_exp + spread) * (1 - RATIO_TOLERANCE),
                base ** max(current_exp - spread, 0.0) * (1 + RATIO_TOLERANCE))
        predicted = {"fitted": base ** current_exp, "I2": base ** 2, "band": band}
        out.update(probe_slope_k10=mean(num), full_rate_slope_k10=mean(den),
                   ratio=mean(num) / mean(den) if mean(den) > 0 else None,
                   predicted=predicted, current_exp=current_exp, n_ratio=(len(num), len(den)))
        ci = bootstrap_ratio(num, den, rng)
        out["ratio_ci"] = ci
        out["ratio_pass"] = None if ci is None else ci[0] <= band[1] and band[0] <= ci[1]
        full_excess = mean(f.excess_c for f in comparison)
        out["full_rate_excess_c"] = full_excess
        if "excess_complete_c" in out and full_excess > 0:
            out["excess_ratio"] = out["excess_complete_c"] / full_excess
    return out


def slow_mode_next_step_ok(slow: dict) -> bool | None:
    """True when criteria 1 and 2 both pass, False when either has failed
    (an untestable ratio counts as failed: the law can't be checked), None
    while either is still waiting for runs."""
    if slow.get("excess_pass") is False or slow.get("ratio_pass") is False:
        return False
    if "excess_pass" not in slow or "ratio_ci" not in slow:
        return None
    return slow["ratio_pass"] is True and slow["excess_pass"] is True


def slow_next_step(slow: dict) -> str:
    ok = slow_mode_next_step_ok(slow)
    if ok is None:
        return "wait for more probes"
    if ok:
        return "build the two-mode model and score it walk-forward against a run-length offset"
    return "no second time constant; ship the offset or a margin"


def scatter_verdict(probes: list[Measured], peek: bool) -> dict:
    usable = [p for p in probes if p.qualifies and p.complete]
    matched = air_matched(usable, "r75_c", "air_r75_c")
    out: dict = {"n_complete": len(usable), "n_matched": len(matched)}
    r30 = air_matched([p for p in probes if p.qualifies], "r30_c", "air_r30_c")
    out["n_r30"] = len(r30)
    if len(matched) < LOOK_FIRST and not peek:
        out["verdict"] = f"waiting: {len(matched)} of {LOOK_FIRST} matched probes"
        return out
    if len(matched) < 3:
        out["verdict"] = "too few probes to estimate a scatter"
        return out
    sigma = robust_scatter([p.r75_c for p in matched])
    out.update(scatter_k=sigma, r75_median_c=median(p.r75_c for p in matched),
               air_range_c=(min(p.air_r75_c for p in matched), max(p.air_r75_c for p in matched)))
    if len(r30) >= 3:
        out["r30_scatter_k"] = robust_scatter([p.r30_c for p in r30])
    out["check8"] = ("pass" if sigma <= SCATTER_PASS_K else "marginal (failure level only)"
                     if sigma <= CHECK8_MARGINAL_K else "fail")
    if len(matched) < LOOK_FIRST:
        out["verdict"] = f"peek at {len(matched)} probes: not the planned look, no decision"
    elif sigma <= SCATTER_PASS_K:
        out["verdict"] = "pass: design the probe-step rule"
    elif len(matched) >= LOOK_FINAL or sigma > SCATTER_STOP_K:
        out["verdict"] = "stop: the probes do not repeat well enough to warn at +5 K"
    else:
        out["verdict"] = f"one final look at {LOOK_FINAL} probes"
    return out


# ---------------------------------------------------------------------------


def _fmt(value: float | None, spec: str = "+.1f") -> str:
    return "—" if value is None else format(value, spec)


def report(probes: list[Measured], full_rate: list[Measured], slow: dict, scatter: dict,
           params: thermal.ThermalParams, verbose: bool) -> None:
    print(f"Long cold probes: {len(probes)} found, "
          f"{sum(p.complete for p in probes)} complete, {sum(not p.complete for p in probes)} abandoned; "
          f"{sum(p.qualifies for p in probes)} qualify. Full-rate cold starts for comparison: "
          f"{len(full_rate)}, {sum(f.qualifies for f in full_rate)} qualify.")
    print(f"Window plateau from the first "
          f"{max(thermal.PREFIX_SPAN_MIN_S, thermal.PREFIX_SPAN_TAU * params.tau_min * 60) / 60:.0f} min "
          f"(install tau {params.tau_min:.1f} min).")
    abandoned: dict[str, int] = {}
    for p in probes:
        if not p.complete:
            abandoned[p.outcome] = abandoned.get(p.outcome, 0) + 1
    for why, n in sorted(abandoned.items()):
        print(f"  {why}: {n}")

    print("\n1. Slow mode")
    if "excess_c" not in slow:
        print(f"  not enough qualifying probes ({slow['n_probes']}, need 3)")
    else:
        lo, hi = slow["excess_ci"]
        print(f"  probe excess over the window plateau: {slow['excess_c']:+.2f} C "
              f"(95% {lo:+.2f}..{hi:+.2f}, n {slow['n_probes']}; complete only "
              f"{_fmt(slow.get('excess_complete_c'), '+.2f')})")
        print(f"  criterion: >= {EXCESS_MIN_C:g} C with an interval above zero -> "
              f"{'PASS' if slow['excess_pass'] else 'FAIL'}")
    if "predicted" in slow:
        pred = slow["predicted"]
        ci = slow["ratio_ci"]
        ratio_txt = _fmt(slow["ratio"], ".2f")
        ci_txt = "undefined (full-rate warming not clearly above zero)" if ci is None else f"{ci[0]:.2f}..{ci[1]:.2f}"
        n_probe, n_full = slow["n_ratio"]
        print(f"  warming over the last {LATE_SLOPE_MIN:g} min, net of air: probes {slow['probe_slope_k10']:+.2f}, "
              f"full rate {slow['full_rate_slope_k10']:+.2f} K/10 min (n {n_probe}, {n_full}); "
              f"ratio {ratio_txt}, 95% {ci_txt}")
        print(f"  current law predicts {pred['fitted']:.2f} (fitted exponent {slow['current_exp']:.2f}; "
              f"accepted {pred['band'][0]:.2f}..{pred['band'][1]:.2f}), {pred['I2']:.2f} under I^2")
        verdict = "UNTESTABLE" if slow["ratio_pass"] is None else ("PASS" if slow["ratio_pass"] else "FAIL")
        print(f"  criterion: ratio consistent with the current law -> {verdict}")
        print(f"  (as written, on the excess: full rate {slow['full_rate_excess_c']:+.2f} C, ratio "
              f"{_fmt(slow.get('excess_ratio'), '.2f')}; biased low under the law, see the docstring)")
    else:
        print(f"  ratio: needs 3 complete probes and 3 full-rate runs "
              f"(have {slow['n_complete']} and {slow['n_full_rate']})")
    print(f"  next: {slow_next_step(slow)}")

    print("\n2. Probe repeatability (R75, air-matched)")
    print(f"  complete qualifying probes {scatter['n_complete']}, within ±{AIR_MATCH_C:g} C of their median air "
          f"{scatter['n_matched']}")
    if "scatter_k" in scatter:
        lo, hi = scatter["air_range_c"]
        print(f"  R75 median {scatter['r75_median_c']:.1f} K, scatter {scatter['scatter_k']:.2f} K "
              f"(air {lo:.1f}..{hi:.1f} C); R30 scatter {_fmt(scatter.get('r30_scatter_k'), '.2f')} K "
              f"(n {scatter['n_r30']})")
        print(f"  check 8: {scatter['check8']}")
    print(f"  verdict: {scatter['verdict']}")

    if verbose:
        print("\nRuns")
        print(f"  {'start':16} {'group':9} {'A':>5} {'min':>5} {'excess':>7} {'R75':>6} {'R30':>6} "
              f"{'air':>5} {'drift':>6} {'offset':>6}  outcome / why not")
        for m in sorted(probes + full_rate, key=lambda row: row.start_ts):
            stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(m.start_ts))
            note = m.outcome + ("" if m.qualifies else f" — {m.why_not}")
            print(f"  {stamp:16} {m.group:9} {m.current_a:5.1f} {m.reached_min:5.1f} {_fmt(m.excess_c):>7} "
                  f"{_fmt(m.r75_c):>6} {_fmt(m.r30_c):>6} {_fmt(m.air_last_c, '.1f'):>5} "
                  f"{_fmt(m.air_drift_c):>6} {_fmt(m.start_offset_c):>6}  {note}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True, help="path to a wallmonitor.db (read-only)")
    parser.add_argument("--since", help="only probes from this date on (YYYY-MM-DD, local time); default: all")
    parser.add_argument("--amps", type=float, default=40.0, help="the probe current (default %(default)s)")
    parser.add_argument("--hold-min", type=float, default=75.0,
                        help="runs are cut at this hold (default %(default)s)")
    parser.add_argument("--compare-days", type=float, default=30.0,
                        help="full-rate cold starts from this many days before the first probe on "
                             "(default %(default)s), so both groups see similar weather")
    parser.add_argument("--peek", action="store_true",
                        help=f"show the probe scatter before {LOOK_FIRST} matched probes: not the planned look")
    parser.add_argument("--json", help="also write every run and both verdicts here")
    parser.add_argument("--verbose", action="store_true", help="list every run")
    args = parser.parse_args(argv)

    db = Database(args.db)
    now = time.time()
    since_ts = time.mktime(time.strptime(args.since, "%Y-%m-%d")) if args.since else 0.0
    params = thermal.fit_history(db, now)
    idle_model = thermal.load_idle_offset(db)
    probes, full_rate = collect(db, since_ts, now, params, idle_model, args.amps, args.hold_min, args.compare_days)
    rng = random.Random(BOOT_SEED)
    slow = slow_mode_verdict(probes, full_rate, params.current_exp, rng, params.current_exp_se)
    scatter = scatter_verdict(probes, args.peek)
    report(probes, full_rate, slow, scatter, params, args.verbose)
    if args.json:
        with open(args.json, "w") as fh:
            json.dump({"probes": [asdict(p) for p in probes], "full_rate": [asdict(f) for f in full_rate],
                       "slow_mode": slow, "scatter": scatter}, fh, indent=1, default=str)
    db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

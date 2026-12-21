#!/usr/bin/env python3
"""Analyse the long cold probes: does the handle keep warming after the
model's window, and do the probes repeat well enough to watch for
degradation?

The amp controller's long cold probes (``--probe-cable cold
--probe-hold-min 75``, see docs/amp-control.md) hold one current from a
cold cable for over an hour. They answer two questions, and the criteria
for both were written down before the series started. This tool applies
them; it does not choose thresholds. Where it reads a criterion other than
literally, the amendment is dated in docs/thermal-model.md and the reason
is below.

**1. The slow mode** (docs/thermal-model.md, "Next"). The forecast's single
time constant under-reads long runs. Per run, the *excess* is the mean
handle over the run's last ten minutes minus its *window plateau*: the
exponential fitted over only the first window the model's fitter sees
(thermal's prefix span, at least 30 min). A second, slower time constant is
built only if all three hold:

- the probes' excess is at least 2 °C, with an interval that excludes zero;
- the probe/full-rate ratio is consistent with the current law;
- the two-mode model, scored walk-forward, beats a run-length offset.

This tool decides the first two. The third needs the model itself, so it is
only worth building when they pass. Both verdicts are provisional until
PROVISIONAL_N qualifying probes (the plan said 8–10); the current law's
also until PROVISIONAL_FULL_N full-rate runs with a late rate.

The excess measures what the fitter's window fails to anticipate: the
model's shortfall, which is what a second time constant would fix. It is
not the size of the slow warming: a free-tau fit over the window soaks up
part of any slow mode, the more so the longer the window. A FAIL on the
excess does not mean the handle stops warming, so a model-free figure is
printed beside it: rise over air at the end of the run minus rise over air
at the end of the window, next to what a single time constant gives for
the same (the fast mode has not finished at the window's end).

**The current law is tested on the late warming rate, not the excess**
(amended 2026-12-21, before any probe was analysed). The excess ratio is
biased low under the law, because the window fit absorbs a different share
of the slow mode at each current. Instead: the handle's warming rate, net
of the air's, over minutes 60–75 counted from the start of charging, for
probes and for full-rate cold starts alike. Each run's rate is corrected
for what is left of the fast mode, which is not negligible: a probe starts
its 40 A run two minutes up the full-rate curve, so its fast-mode remainder
is smaller than a full-rate run's. The remainder comes from the install's
own tau and rise, from that run's handle at its start. What is left is the
slow mode's rate, and the ratio of the two groups' means should be
(I_probe / I_full)^n. The verdict is three-way:

- PASS: the ratio's interval overlaps the law's band **and** lies below
  1.0, the value for a slow warming that does not depend on the current.
  The band is the law as the model states it: exponents from the install's
  fitted one (± 2 standard errors) to the I^2 prior it is fitted away from,
  and nothing wider. The fitted exponent alone is not enough: a slow mode
  pulls it below 2, so a history built exactly on I^2 would fail it;
- FAIL: the interval misses the band;
- INCONCLUSIVE: anything else; also when the full-rate rate is not clearly
  above zero, or when the fast-mode remainder is more than
  FAST_SHARE_MAX of either group's observed rate (the correction then leans
  too hard on the install's tau). That last case is a property of the
  install, not of the sample, so more probes will not settle it: once the
  verdicts are no longer provisional it counts as "the law not shown", and
  the next step is the offset.

40 A against 48 A is an 18 % change in current, so the implied exponent's
interval is wide. The test separates "scales with current like heating"
from "does not depend on the current"; it does not pin the exponent.

**2. Probe repeatability** (the degradation watch's check 8). R75 is the
mean handle over minutes 65–75 of a completed probe minus the mean garage
air over the same minutes: the standards' own rise-over-ambient. Air is
matched, never modelled: only probes within ±4 °C of their median air are
compared, and the scatter is 1.4826 × their median absolute deviation.
R30 (minutes 28–32) is reported the same way as a fallback. Check 8 passes
at 1.5 K or under, is marginal (it can only see a failure-sized drift) up
to 3.0 K, and fails above. The look rule:

- at 12 matched probes: scatter above 2.0 K stops the design; 1.5–2.0 K
  waits for one final look at 16; 1.5 K or under passes;
- at 16: 1.5 K or under passes, anything else stops.

Each look is taken on a fixed set: the first probes, in time order, that
give 12 (then 16) air-matched ones, so a later run does not retake it.
Which probes qualify depends on the install's fit and idle calibration,
which move with history, so the JSON records each look's probes by start
time: a later run that disagrees with a recorded look should be read
against that list. Until a decision is reached, the scatter and every probe's
R75 and R30 are withheld, in the text, ``--verbose`` and ``--json`` alike,
unless ``--peek`` is given (with the two figures R75 could be rebuilt
from: a probe's last_c and window_c).

**Qualifying runs.** Both questions use only runs whose garage air moved
under 1 °C between the window and the last ten minutes, whose current held
flat up to the hold, and whose handle started within 1 °C of its idle level
for the air in the 15 minutes before charging began (a truly cold cable).
The idle model is calibrated over a range of air; outside it the level is
held at the edge, so runs in colder air are flagged and the probes' median
offset printed, to tell a systematic shift from warm cables. The car's
roaming sensor is never used as air.

**A completed probe** is one whose run reached the planned hold to within
COMPLETE_SLACK_S, or that the controller itself logged as complete ("probe
complete: ...") with the run within COMPLETE_EVENT_SLACK_S of the hold.
``--verbose`` prints each probe's cap-to-run delay and shortfall. A probe
abandoned before its hold (a lower thermal cap, the charge ending) is
analysed at the length it reached rather than dropped: the hot days that
cut probes short are the ones with the most slow warming.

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
import math
import pathlib
import random
import re
import sys
import time
from dataclasses import asdict, dataclass
from statistics import mean, median, stdev

from wallmonitor import thermal
from wallmonitor.db import Database

_spec = importlib.util.spec_from_file_location(
    "backtest_forecast", pathlib.Path(__file__).with_name("backtest_forecast.py"))
bt = importlib.util.module_from_spec(_spec)
sys.modules.setdefault(_spec.name, bt)
_spec.loader.exec_module(bt)

LONG_HOLD_MIN = 60.0  # a probe whose planned hold is at least this long is a long probe
LAST_MIN = 10.0  # the excess and R75 average the handle over this many final minutes
LATE_SLOPE_MIN = 15.0  # the current law is tested on the warming rate over this many minutes up to the hold
LATE_SLOPE_COVER = 0.8  # a run must cover this share of that window to have a rate
R30_FROM_MIN, R30_TO_MIN = 28.0, 32.0
PAST_WINDOW_MIN = 10.0  # an abandoned probe must run this far past the window to say anything
COMPLETE_SLACK_S = 90.0  # a run this short of the hold is complete on its own evidence
COMPLETE_EVENT_SLACK_S = 300.0  # ... or this short, when the controller logged the probe complete
END_MATCH_S = 180.0  # an amp event or session end this close to a run's end is what ended it
GAP_S = 300.0  # no samples for this long after a run, inside the session, is a data gap
MAX_AIR_DRIFT_C = 1.0
MAX_START_OFFSET_C = 1.0
AIR_MATCH_C = 4.0
FULL_RATE_A = bt.FULL_RATE_A
EXCESS_MIN_C = 2.0
FAST_SHARE_MAX = 0.25  # above this share of the observed rate, the fast-mode correction decides the verdict
CURRENT_INDEPENDENT = 1.0  # the ratio for a slow warming that ignores the current
JOULE_EXP = 2.0  # the current law's prior: resistive heat
PROVISIONAL_N = 8
PROVISIONAL_FULL_N = 5  # full-rate runs with a late rate: below this the ratio's bootstrap is too coarse
LOOK_FIRST, LOOK_FINAL = 12, 16
SCATTER_PASS_K, SCATTER_STOP_K = 1.5, 2.0
CHECK8_MARGINAL_K = 3.0  # degradation design, check 8: marginal up to this, fail above
MAD_TO_SD = 1.4826
BOOT_N = 4000
BOOT_SEED = 20261202
NONPOSITIVE_MAX = 0.025  # a ratio interval needs the denominator above zero in all but this share of resamples
HOLD_RE = re.compile(r"for (\d+(?:\.\d+)?)\s*min")
# Two-sided 95 % Student t, by degrees of freedom.
T95 = (12.706, 4.303, 3.182, 2.776, 2.571, 2.447, 2.365, 2.306, 2.262, 2.228, 2.201, 2.179, 2.160, 2.145,
       2.131, 2.120, 2.110, 2.101, 2.093, 2.086, 2.080, 2.074, 2.069, 2.064, 2.060, 2.056, 2.052, 2.048,
       2.045, 2.042)
# R75 and R30, and the two figures R75 could be rebuilt from (last_c less
# air_last_c is R75 for a complete probe; window_c plus excess_c is last_c).
WITHHELD = ("r75_c", "r30_c", "last_c", "window_c")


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
    head_min: float = 0.0  # charging before this run began (a probe's minutes at full rate)
    cap_delay_s: float | None = None  # probe: the controller's cap event to the run's first sample
    short_s: float | None = None  # probe: how far the run fell short of the planned hold
    window_c: float | None = None
    last_c: float | None = None
    excess_c: float | None = None
    late_rise_c: float | None = None  # model-free: rise over air, last ten minutes minus the window's last ten
    late_rise_fast_c: float | None = None  # what a single time constant gives for the same
    air_window_c: float | None = None
    air_last_c: float | None = None
    air_drift_c: float | None = None
    air_before_c: float | None = None
    idle_out_of_range: bool = False  # air before charging outside the idle model's calibrated range
    start_offset_c: float | None = None
    r75_c: float | None = None
    air_r75_c: float | None = None
    r30_c: float | None = None
    air_r30_c: float | None = None
    late_slope_k10: float | None = None  # handle minus air warming rate, K per 10 min, charge minutes 60-75
    fast_slope_k10: float | None = None  # the single-mode model's remainder over the same samples
    qualifies: bool = False
    why_not: str = ""

    @property
    def complete(self) -> bool:
        return self.outcome == "complete"

    @property
    def slow_slope_k10(self) -> float | None:
        if self.late_slope_k10 is None or self.fast_slope_k10 is None:
            return None
        return self.late_slope_k10 - self.fast_slope_k10


# ---------------------------------------------------------------------------


def _detail(event: dict) -> dict:
    try:
        return json.loads(event["detail"]) if event.get("detail") else {}
    except ValueError:
        return {}


def probe_starts(db: Database, sess: dict) -> list[ProbeStart]:
    """Every calibration probe the controller started in this session, with
    the hold it planned. The hold is only in the reason text ("capping to
    40A for 75min"); every controller that ran long probes writes it, so a
    probe whose event does not say is not a long one."""
    starts = []
    for event in db.events_range(sess["start_ts"] - 60, sess["end_ts"] + 60, kinds=["amp_capped"]):
        detail = _detail(event)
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


def _charging(row: dict) -> bool:
    return bool(row.get("contactor_closed")) and (row.get("vehicle_current_a") or 0) >= 6.0


def charge_start(db: Database, sess: dict, run: bt.Run) -> tuple[float, float] | None:
    """(ts, handle) where the unbroken stretch of charging that holds this
    run began. Not the session's start, which is plug-in (a scheduled charge
    starts later), nor its first charging sample (a car may draw briefly at
    plug-in and then wait); and not the run's own start, since a probe's run
    follows a couple of minutes at full rate, already warmer."""
    rows = db.vitals_range(sess["start_ts"] - 1, run.start_ts, 500_000)
    first = None
    last_ts = None
    for row in reversed(rows):
        if not _charging(row) or (last_ts is not None and last_ts - row["ts"] > thermal.SEGMENT_SPLIT_GAP_S):
            break
        last_ts = row["ts"]
        # An invalid handle read (the device's 255, NULL here) is common at
        # connector transitions: it does not end the stretch, it just can't
        # be the start reading.
        if row.get("handle_temp_c") is not None:
            first = row
    return (first["ts"], first["handle_temp_c"]) if first is not None else None


def probe_completed_event(db: Database, run: bt.Run) -> bool:
    """Did the controller log this probe complete when the run ended?"""
    return any(
        "probe complete" in (_detail(event).get("reason") or "")
        for event in db.events_range(run.end_ts - END_MATCH_S, run.end_ts + END_MATCH_S)
    )


def end_reason(db: Database, sess: dict, run: bt.Run) -> str:
    """Why a probe ended before its hold, from what the log shows at its end."""
    if run.tripped:
        return "alert 40"
    for event in db.events_range(run.end_ts - END_MATCH_S, run.end_ts + END_MATCH_S,
                                 kinds=["amp_capped", "amp_restored"]):
        if event["kind"] == "amp_capped" and (_detail(event).get("to_a") or 1e9) < run.current_a:
            return "thermal cap"
        return event["kind"].replace("_", " ")
    if sess.get("end_ts") and sess["end_ts"] - run.end_ts <= END_MATCH_S:
        return "charge ended"
    following = db.vitals_range(run.end_ts + 1, run.end_ts + GAP_S, 10)
    if not following:
        return "data gap"
    return "current changed"


def held_flat(db: Database, run: bt.Run, until_ts: float) -> bool:
    """The charger left the current alone up to until_ts (thermal's own
    test, on the run cut at the hold rather than end to end)."""
    rows = [row for row in db.vitals_range(run.start_ts, until_ts, 500_000)
            if _charging(row) and row.get("vehicle_current_a") is not None]
    if len(rows) < 8:
        return True
    return thermal._free_plateau(rows, thermal._current_sag_a(rows))


def single_mode(params: thermal.ThermalParams, current_a: float, start_rise_c: float, t0: float,
                times: list[float]) -> list[tuple[float, float]]:
    """The single-mode model's rise over air at these times, from the run's
    own start: rise_at(I) - (rise_at(I) - start_rise) e^(-t/tau)."""
    tau_s = params.tau_min * 60.0
    rise = params.rise_at(current_a)
    return [(ts, rise - (rise - start_rise_c) * math.exp(-(ts - t0) / tau_s)) for ts in times]


def measure(db: Database, sess: dict, run: bt.Run, group: str, hold_min: float, outcome: str,
            window_s: float, params: thermal.ThermalParams, idle_model: thermal.IdleOffset,
            started: tuple[float, float] | None, full_hold: bool = True) -> Measured:
    """The excess, R75/R30, the late rate and the qualifying checks for one
    run, cut at the hold. full_hold is False for a probe planned shorter
    than the hold: it has no R75 or late rate to pool with the others."""
    hold_s = hold_min * 60.0
    t0 = run.start_ts
    samples = [(ts, temp) for ts, temp in run.samples if ts - t0 <= hold_s]
    reached_s = samples[-1][0] - t0
    m = Measured(sess["id"], t0, round(run.current_a, 1), group, hold_min, round(reached_s / 60.0, 1), outcome)
    charge_ts = started[0] if started is not None else t0
    head_s = max(t0 - charge_ts, 0.0)
    m.head_min = round(head_s / 60.0, 2)

    air = db.ambient_series(charge_ts - 900.0, t0 + reached_s + 60.0, exclude_source="car")
    head = [(ts, temp) for ts, temp in samples if ts - t0 <= window_s]
    if len(head) >= thermal.MIN_SEGMENT_SAMPLES:
        fit = thermal._fit_exponential(head)
        m.window_c = fit[1] if fit is not None else None
    end_ts = t0 + reached_s
    last_from = end_ts - LAST_MIN * 60.0
    m.last_c = _mean_between(samples, last_from, end_ts)
    past_window = reached_s >= window_s + PAST_WINDOW_MIN * 60.0
    if m.window_c is not None and m.last_c is not None and past_window:
        m.excess_c = m.last_c - m.window_c

    air_start = _mean_between(air, t0 - 120.0, t0 + 120.0)
    start_rise = samples[0][1] - air_start if air_start is not None else None
    m.air_window_c = _mean_between(air, t0, t0 + window_s)
    m.air_last_c = _mean_between(air, last_from, end_ts)
    if m.air_window_c is not None and m.air_last_c is not None:
        m.air_drift_c = m.air_last_c - m.air_window_c
    window_end_air = _mean_between(air, t0 + window_s - LAST_MIN * 60.0, t0 + window_s)
    window_end_handle = _mean_between(samples, t0 + window_s - LAST_MIN * 60.0, t0 + window_s)
    if past_window and None not in (m.last_c, m.air_last_c, window_end_air, window_end_handle, start_rise):
        m.late_rise_c = (m.last_c - m.air_last_c) - (window_end_handle - window_end_air)
        curve = single_mode(params, run.current_a, start_rise, t0, [ts for ts, _ in samples])
        m.late_rise_fast_c = (_mean_between(curve, last_from, end_ts)
                              - _mean_between(curve, t0 + window_s - LAST_MIN * 60.0, t0 + window_s))

    m.air_before_c = _mean_between(air, charge_ts - 900.0, charge_ts)
    if m.air_before_c is not None and started is not None:
        lo, hi = idle_model.ambient_range_c
        m.idle_out_of_range = not lo <= m.air_before_c <= hi
        m.start_offset_c = started[1] - thermal.idle_handle_c(m.air_before_c, idle_model)

    if outcome == "complete" and full_hold:
        r_to = t0 + min(reached_s, hold_s)
        r_from = r_to - LAST_MIN * 60.0
        handle, air_mean = _mean_between(samples, r_from, r_to), _mean_between(air, r_from, r_to)
        if handle is not None and air_mean is not None:
            m.r75_c, m.air_r75_c = handle - air_mean, air_mean
        # Minutes hold-15..hold counted from the start of charging, so a
        # probe and a full-rate run are read at the same age of the slow mode.
        s_to = min(t0 + hold_s - head_s, end_ts)
        s_from = t0 + hold_s - head_s - LATE_SLOPE_MIN * 60.0
        if s_to - s_from >= LATE_SLOPE_COVER * LATE_SLOPE_MIN * 60.0:
            handle_slope = _slope_per_10min(samples, s_from, s_to)
            air_slope = _slope_per_10min(air, s_from, s_to)
            times = [ts for ts, _ in samples if s_from <= ts <= s_to]
            if handle_slope is not None and air_slope is not None and start_rise is not None and times:
                m.late_slope_k10 = handle_slope - air_slope
                m.fast_slope_k10 = _slope_per_10min(single_mode(params, run.current_a, start_rise, t0, times),
                                                    s_from, s_to)
    if reached_s >= R30_TO_MIN * 60.0:
        r_from, r_to = t0 + R30_FROM_MIN * 60.0, t0 + R30_TO_MIN * 60.0
        handle, air_mean = _mean_between(samples, r_from, r_to), _mean_between(air, r_from, r_to)
        if handle is not None and air_mean is not None:
            m.r30_c, m.air_r30_c = handle - air_mean, air_mean

    reasons = []
    if not held_flat(db, run, end_ts):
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


def window_s_for(params: thermal.ThermalParams) -> float:
    return max(thermal.PREFIX_SPAN_MIN_S, thermal.PREFIX_SPAN_TAU * params.tau_min * 60.0)


def collect(db: Database, since_ts: float, now: float, params: thermal.ThermalParams,
            idle_model: thermal.IdleOffset, amps: float, hold_min: float,
            compare_days: float) -> tuple[list[Measured], list[Measured]]:
    """Long cold probes at `amps` since since_ts, and full-rate cold starts
    from compare_days before the first of them, every one cut at the hold."""
    window_s = window_s_for(params)
    sessions = [
        sess for sess in db.sessions_range(since_ts - compare_days * 86400.0, now)
        if sess.get("end_ts")
    ]
    sessions.sort(key=lambda sess: sess["start_ts"])
    probes: list[Measured] = []
    candidates: list[tuple[dict, bt.Run, tuple[float, float] | None]] = []
    for sess in sessions:
        runs = bt.build_runs(db, sess, params, 3.0, idle_model, truth_tau_min=params.tau_min)
        if not runs:
            continue
        starts = probe_starts(db, sess)
        for run in runs:
            started = charge_start(db, sess, run)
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
                short_s = planned * 60.0 - run.span_s
                complete = short_s <= COMPLETE_SLACK_S or (
                    short_s <= COMPLETE_EVENT_SLACK_S and probe_completed_event(db, run))
                outcome = "complete" if complete else f"abandoned: {end_reason(db, sess, run)}"
                m = measure(db, sess, run, "probe", min(planned, hold_min), outcome, window_s, params,
                            idle_model, started, full_hold=planned >= hold_min)
                m.cap_delay_s = round(run.start_ts - start.ts, 1)
                m.short_s = round(max(short_s, 0.0), 1)
                probes.append(m)
            elif (run.kind == "cold_start" and not run.probe and run.current_a >= FULL_RATE_A
                  and run.span_s >= hold_min * 60.0 - COMPLETE_SLACK_S):
                candidates.append((sess, run, started))
    first_probe = min((p.start_ts for p in probes), default=since_ts)
    full_rate = [
        measure(db, sess, run, "full_rate", hold_min, "complete", window_s, params, idle_model, started)
        for sess, run, started in candidates
        if run.start_ts >= first_probe - compare_days * 86400.0
    ]
    return probes, full_rate


# ---------------------------------------------------------------------------


def t_interval(values: list[float]) -> tuple[float, float]:
    """95 % Student t interval of the mean: at six to twelve probes a
    percentile bootstrap under-covers, and at three it is just min..max."""
    n = len(values)
    centre = mean(values)
    if n < 2:
        return centre, centre
    df = n - 1
    t = T95[df - 1] if df <= len(T95) else (2.0 if df <= 60 else 1.96)
    half = t * stdev(values) / math.sqrt(n)
    return centre - half, centre + half


def bootstrap_ratio(num: list[float], den: list[float], rng: random.Random) -> tuple[float, float] | None:
    """95 % interval of mean(num)/mean(den), each group resampled on its own.
    None when the denominator's resamples reach zero more than
    NONPOSITIVE_MAX of the time: the ratio's interval is then unbounded."""
    ratios = []
    nonpositive = 0
    for _ in range(BOOT_N):
        d = mean(rng.choices(den, k=len(den)))
        n = mean(rng.choices(num, k=len(num)))
        if d <= 0:
            nonpositive += 1
            continue
        ratios.append(n / d)
    if nonpositive > NONPOSITIVE_MAX * BOOT_N:
        return None
    ratios.sort()
    # The non-positive resamples sit above every finite ratio.
    k = len(ratios) + nonpositive
    hi_index = int(0.975 * k) - 1
    return ratios[int(0.025 * k)], ratios[hi_index] if hi_index < len(ratios) else math.inf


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


def implied_exponent(ratio: float | None, base: float) -> float | None:
    if ratio is None or ratio <= 0 or not math.isfinite(ratio) or base <= 0 or base == 1.0:
        return None
    return math.log(ratio) / math.log(base)


def current_law(probes: list[Measured], full_rate: list[Measured], params: thermal.ThermalParams,
                rng: random.Random) -> dict:
    """Criterion (b), as amended: the slow mode's late warming rate at the
    probe current over that at full rate, against (I_probe / I_full)^n."""
    sloped = [p for p in probes if p.qualifies and p.complete and p.slow_slope_k10 is not None]
    sloped_full = [f for f in full_rate if f.qualifies and f.slow_slope_k10 is not None]
    out: dict = {"n_ratio": (len(sloped), len(sloped_full))}
    if len(sloped) < 3 or len(sloped_full) < 3:
        return out
    num = [p.slow_slope_k10 for p in sloped]
    den = [f.slow_slope_k10 for f in sloped_full]
    base = median(p.current_a for p in sloped) / median(f.current_a for f in sloped_full)
    n, se = params.current_exp, params.current_exp_se or 0.0
    # The law spans the install's fitted exponent (± 2 SE) and the Joule
    # prior it was fitted away from: heat that scales as I^2 is the physical
    # case, and the fitted exponent is itself pulled low by any slow mode.
    exp_lo = min(max(n - 2.0 * se, thermal.CURRENT_EXP_RANGE[0]), JOULE_EXP)
    exp_hi = max(n + 2.0 * se, JOULE_EXP)
    # base < 1, so a larger exponent predicts a smaller ratio.
    band = (base ** exp_hi, base ** exp_lo)
    observed = (mean(p.late_slope_k10 for p in sloped), mean(f.late_slope_k10 for f in sloped_full))
    fast = (mean(p.fast_slope_k10 for p in sloped), mean(f.fast_slope_k10 for f in sloped_full))
    shares = tuple(f / o if o > 0 else math.inf for f, o in zip(fast, observed))
    ratio = mean(num) / mean(den) if mean(den) > 0 else None
    ci = bootstrap_ratio(num, den, rng)
    out.update(
        base=base, current_exp=n, current_exp_se=params.current_exp_se, band=band,
        predicted_fitted=base ** n, predicted_i2=base ** 2,
        observed_k10=observed, fast_k10=fast, fast_share=shares,
        probe_slow_k10=mean(num), full_rate_slow_k10=mean(den), ratio=ratio, ratio_ci=ci,
        exponent=implied_exponent(ratio, base),
        exponent_ci=None if ci is None else (implied_exponent(ci[1], base), implied_exponent(ci[0], base)),
    )
    if ci is None:
        out["verdict"], out["why"] = "INCONCLUSIVE", "full-rate slow warming not clearly above zero"
    elif max(shares) > FAST_SHARE_MAX:
        # A property of the install (its tau, the slow mode's size), not of
        # the sample: more probes will not move it.
        out["verdict"], out["structural"] = "INCONCLUSIVE", True
        out["why"] = (f"the fast-mode remainder is {max(shares):.0%} of the observed rate; "
                      f"the correction leans on the install's tau, and more probes will not change that")
    elif ci[1] < band[0] or ci[0] > band[1]:
        out["verdict"], out["why"] = "FAIL", "the interval misses the law's band"
    elif ci[1] < CURRENT_INDEPENDENT:
        out["verdict"], out["why"] = "PASS", (
            "inside the band and below a current-independent warming (40 A against 48 A cannot "
            "rule out a weaker law, e.g. linear)")
    else:
        out["verdict"], out["why"] = "INCONCLUSIVE", (
            f"the interval reaches {CURRENT_INDEPENDENT:g}: a warming that ignores the current fits too")
    return out


def slow_mode_verdict(probes: list[Measured], full_rate: list[Measured], params: thermal.ThermalParams,
                      rng: random.Random) -> dict:
    usable = [p for p in probes if p.qualifies and p.excess_c is not None]
    complete = [p for p in usable if p.complete]
    comparison = [f for f in full_rate if f.qualifies and f.excess_c is not None]
    n_full_sloped = sum(1 for f in comparison if f.slow_slope_k10 is not None)
    out: dict = {"n_probes": len(usable), "n_complete": len(complete), "n_full_rate": len(comparison),
                 "n_full_rate_sloped": n_full_sloped,
                 "provisional": len(usable) < PROVISIONAL_N,
                 "law_provisional": len(usable) < PROVISIONAL_N or n_full_sloped < PROVISIONAL_FULL_N}
    if len(usable) >= 3:
        values = [p.excess_c for p in usable]
        lo, hi = t_interval(values)
        out.update(excess_c=mean(values), excess_ci=(lo, hi), excess_pass=mean(values) >= EXCESS_MIN_C and lo > 0)
        if complete:
            out["excess_complete_c"] = mean(p.excess_c for p in complete)
        rises = [p for p in usable if p.late_rise_c is not None]
        if rises:
            out["late_rise_c"] = mean(p.late_rise_c for p in rises)
            out["late_rise_fast_c"] = mean(p.late_rise_fast_c for p in rises)
    if comparison:
        out["full_rate_excess_c"] = mean(f.excess_c for f in comparison)
        if out.get("excess_complete_c") is not None and out["full_rate_excess_c"] > 0:
            out["excess_ratio"] = out["excess_complete_c"] / out["full_rate_excess_c"]
    out["law"] = current_law(probes, full_rate, params, rng)
    return out


def slow_mode_next_step_ok(slow: dict) -> bool | None:
    """True when criteria 1 and 2 both pass, False when either has failed
    or the law's test is inconclusive for a reason more probes cannot fix,
    None while waiting. Criterion 1 needs only the probes to stop being
    provisional; criterion 2 also needs the full-rate runs."""
    if slow.get("provisional", True) or "excess_pass" not in slow:
        return None
    if slow["excess_pass"] is False:
        return False
    if slow.get("law_provisional", True):
        return None
    law = slow.get("law", {})
    if law.get("verdict") == "FAIL" or law.get("structural"):
        return False
    if law.get("verdict") == "PASS":
        return True
    return None


STRUCTURAL_NEXT = ("current law not shown, and more probes will not show it here: "
                   "no second time constant; ship the offset or a margin")


def slow_next_step(slow: dict) -> str:
    ok = slow_mode_next_step_ok(slow)
    if ok is False and slow.get("law", {}).get("structural") and slow.get("excess_pass"):
        return STRUCTURAL_NEXT
    if ok is None:
        if slow.get("provisional", True):
            return f"provisional: wait for {PROVISIONAL_N} qualifying probes (have {slow.get('n_probes', 0)})"
        if slow.get("law_provisional", True):
            return (f"criterion (a) passed; the law is provisional: wait for {PROVISIONAL_FULL_N} full-rate runs "
                    f"with a late rate (have {slow.get('n_full_rate_sloped', 0)})")
        return "wait for more probes"
    if ok:
        return "build the two-mode model and score it walk-forward against a run-length offset"
    return "no second time constant; ship the offset or a margin"


def look_set(rows: list[Measured], target: int) -> list[Measured] | None:
    """The air-matched set from the fewest probes, in time order, that
    gives `target` matched ones: the same set whenever the tool is run."""
    ordered = sorted(rows, key=lambda row: row.start_ts)
    for k in range(target, len(ordered) + 1):
        matched = air_matched(ordered[:k], "r75_c", "air_r75_c")
        if len(matched) >= target:
            return matched
    return None


def _scatter_of(rows: list[Measured]) -> dict:
    sigma = robust_scatter([p.r75_c for p in rows])
    out = {
        "n": len(rows), "scatter_k": sigma, "r75_median_c": median(p.r75_c for p in rows),
        "air_range_c": (min(p.air_r75_c for p in rows), max(p.air_r75_c for p in rows)),
        "through_ts": max(p.start_ts for p in rows),
        "start_ts": sorted(p.start_ts for p in rows),
        "check8": ("pass" if sigma <= SCATTER_PASS_K else "marginal (failure level only)"
                   if sigma <= CHECK8_MARGINAL_K else "fail"),
    }
    r30 = [p.r30_c for p in rows if p.r30_c is not None]
    if len(r30) >= 3:
        out["r30_scatter_k"] = robust_scatter(r30)
    return out


def scatter_verdict(probes: list[Measured], peek: bool) -> dict:
    usable = [p for p in probes if p.qualifies and p.complete and p.r75_c is not None]
    now_matched = air_matched(usable, "r75_c", "air_r75_c")
    out: dict = {"n_complete": len(usable), "n_matched": len(now_matched), "decided": False}
    first = look_set(usable, LOOK_FIRST)
    if first is None:
        out["verdict"] = f"waiting: {len(now_matched)} of {LOOK_FIRST} matched probes"
    else:
        out["first_look"] = _scatter_of(first)
        sigma = out["first_look"]["scatter_k"]
        if sigma <= SCATTER_PASS_K:
            out["verdict"], out["decided"] = "pass: design the probe-step rule", True
        elif sigma > SCATTER_STOP_K:
            out["verdict"], out["decided"] = "stop: the probes do not repeat well enough to warn at +5 K", True
        else:
            final = look_set(usable, LOOK_FINAL)
            if final is None:
                out["verdict"] = (f"one final look at {LOOK_FINAL} probes "
                                  f"(have {len(now_matched)}; the look at {LOOK_FIRST} stands)")
            else:
                out["final_look"] = _scatter_of(final)
                out["decided"] = True
                out["verdict"] = ("pass: design the probe-step rule" if out["final_look"]["scatter_k"] <= SCATTER_PASS_K
                                  else "stop: the probes do not repeat well enough to warn at +5 K")
    if not out["decided"]:
        if peek and len(now_matched) >= 3:
            out["peek"] = _scatter_of(now_matched)
            out["peek"]["note"] = "not the planned look, no decision"
        elif "first_look" in out:
            # The first look's figures stay hidden while the final one is
            # pending; which probes it used is kept.
            out["first_look"] = {key: out["first_look"][key] for key in ("n", "start_ts", "through_ts")}
    return out


def withhold(rows: list[Measured], scatter: dict, peek: bool) -> list[dict]:
    """Probe rows for printing or JSON, with R75 and R30 blanked until the
    look has decided (unless peeking)."""
    hide = not scatter.get("decided") and not peek
    out = []
    for row in rows:
        data = asdict(row)
        data["slow_slope_k10"] = row.slow_slope_k10
        if hide and row.group == "probe":
            for key in WITHHELD:
                data[key] = "withheld" if data[key] is not None else None
        out.append(data)
    return out


# ---------------------------------------------------------------------------


def _fmt(value, spec: str = "+.1f") -> str:
    if value is None:
        return "—"
    if isinstance(value, str):
        return "hid"
    return format(value, spec)


def air_sources(db: Database, t_from: float, t_to: float) -> dict[str, int]:
    rows = db._rows("SELECT COALESCE(source, '?') AS source, COUNT(*) AS n FROM ambient_samples "
                    "WHERE ts >= ? AND ts <= ? GROUP BY source", (t_from, t_to))
    return {row["source"]: row["n"] for row in rows}


def report(probes: list[Measured], full_rate: list[Measured], slow: dict, scatter: dict,
           params: thermal.ThermalParams, idle_model: thermal.IdleOffset, sources: dict[str, int],
           verbose: bool, peek: bool) -> None:
    window_min = window_s_for(params) / 60.0
    print(f"Long cold probes: {len(probes)} found, "
          f"{sum(p.complete for p in probes)} complete, {sum(not p.complete for p in probes)} abandoned; "
          f"{sum(p.qualifies for p in probes)} qualify. Full-rate cold starts for comparison: "
          f"{len(full_rate)}, {sum(f.qualifies for f in full_rate)} qualify.")
    se = f" ± {params.current_exp_se:.2f}" if params.current_exp_se else ""
    print(f"Install: tau {params.tau_min:.1f} min, rise {params.rise_ref_c:.1f} C at 48 A, "
          f"current exponent {params.current_exp:.2f}{se}; window plateau from the first {window_min:.0f} min.")
    if window_min > thermal.PREFIX_SPAN_MIN_S / 60.0 + 0.5:
        print(f"  note: the window is longer than {thermal.PREFIX_SPAN_MIN_S / 60:.0f} min, so the fit "
              "absorbs more of any slow mode and the excess reads smaller")
    abandoned: dict[str, int] = {}
    for p in probes:
        if not p.complete:
            abandoned[p.outcome] = abandoned.get(p.outcome, 0) + 1
    for why, n in sorted(abandoned.items()):
        print(f"  {why}: {n}")
    offsets = [p.start_offset_c for p in probes if p.start_offset_c is not None]
    lo, hi = idle_model.ambient_range_c
    outside = sum(p.idle_out_of_range for p in probes)
    if offsets:
        print(f"  probes' start offset from idle: median {median(offsets):+.2f} C "
              f"(idle model {idle_model.source}, air {lo:g}..{hi:g} C; {outside} probes started outside it)")
    groups = [(name, [r.air_last_c for r in rows if r.qualifies and r.air_last_c is not None])
              for name, rows in (("probes", probes), ("full rate", full_rate))]
    if all(airs for _, airs in groups):
        medians = [median(airs) for _, airs in groups]
        gap = " — more than the scatter check's ±4 C apart" if abs(medians[0] - medians[1]) > AIR_MATCH_C else ""
        print(f"  median air: probes {medians[0]:.1f} C, full rate {medians[1]:.1f} C{gap}")
    if sources:
        print("  air sources: " + ", ".join(f"{name} {n}" for name, n in sorted(sources.items()))
              + " (car excluded)")

    if slow["provisional"]:
        why = f" — provisional below {PROVISIONAL_N} qualifying probes"
    elif slow["law_provisional"]:
        why = f" — criterion (b) provisional below {PROVISIONAL_FULL_N} full-rate runs with a late rate"
    else:
        why = ""
    print("\n1. Slow mode" + why)
    if "excess_c" not in slow:
        print(f"  not enough qualifying probes ({slow['n_probes']}, need 3)")
    else:
        lo, hi = slow["excess_ci"]
        print(f"  probe excess over the window plateau: {slow['excess_c']:+.2f} C "
              f"(95% t {lo:+.2f}..{hi:+.2f}, n {slow['n_probes']}; complete only "
              f"{_fmt(slow.get('excess_complete_c'), '+.2f')}; full rate {_fmt(slow.get('full_rate_excess_c'), '+.2f')})")
        print(f"  criterion (a): >= {EXCESS_MIN_C:g} C with an interval above zero -> "
              f"{'PASS' if slow['excess_pass'] else 'FAIL'}")
        print(f"  model-free: rise over air grew {_fmt(slow.get('late_rise_c'), '+.2f')} C from the window's end "
              f"to the run's; a single time constant gives {_fmt(slow.get('late_rise_fast_c'), '+.2f')} "
              "(a FAIL above is the model's shortfall, not proof the handle stops warming)")
    law = slow["law"]
    if "verdict" in law:
        obs, fast, share = law["observed_k10"], law["fast_k10"], law["fast_share"]
        n_probe, n_full = law["n_ratio"]
        print(f"  warming over charge minutes {75 - LATE_SLOPE_MIN:g}-75, net of air (K/10 min): "
              f"probes {obs[0]:+.3f} observed, {fast[0]:+.3f} fast-mode ({share[0]:.0%}); "
              f"full rate {obs[1]:+.3f}, {fast[1]:+.3f} ({share[1]:.0%}); n {n_probe}, {n_full}")
        ci = law["ratio_ci"]
        ci_txt = "undefined" if ci is None else f"{ci[0]:.2f}..{ci[1]:.2f}"
        exp_ci = law["exponent_ci"]
        exp_txt = "—" if exp_ci is None else f"{_fmt(exp_ci[0], '.1f')}..{_fmt(exp_ci[1], '.1f')}"
        print(f"  slow-mode ratio {_fmt(law['ratio'], '.2f')} (95% {ci_txt}); implied exponent "
              f"{_fmt(law['exponent'], '.1f')} ({exp_txt})")
        print(f"  law's band {law['band'][0]:.2f}..{law['band'][1]:.2f} (fitted {law['predicted_fitted']:.2f}, "
              f"I^2 {law['predicted_i2']:.2f}); current-independent {CURRENT_INDEPENDENT:g}")
        print("  (a slow mode stretches the install's tau, so the fast-mode correction runs a little large: "
              "the ratio and exponent read slightly toward 1)")
        print(f"  criterion (b): {law['verdict']} — {law['why']}")
        print(f"  (as first written, on the excess: ratio {_fmt(slow.get('excess_ratio'), '.2f')}; "
              "biased low under the law, see the docstring)")
    else:
        n_probe, n_full = law["n_ratio"]
        print(f"  criterion (b): needs 3 complete probes and 3 full-rate runs with a late rate "
              f"(have {n_probe} and {n_full})")
    print(f"  next: {slow_next_step(slow)}")

    print("\n2. Probe repeatability (R75, air-matched)")
    print(f"  complete qualifying probes {scatter['n_complete']}, within ±{AIR_MATCH_C:g} C of their median air "
          f"{scatter['n_matched']}")
    for key, label in (("first_look", f"look at {LOOK_FIRST}"), ("final_look", f"final look at {LOOK_FINAL}"),
                       ("peek", "peek")):
        look = scatter.get(key)
        if look:
            lo, hi = look["air_range_c"]
            through = time.strftime("%Y-%m-%d", time.localtime(look["through_ts"]))
            print(f"  {label} (n {look['n']}, probes through {through}): R75 median {look['r75_median_c']:.1f} K, "
                  f"scatter {look['scatter_k']:.2f} K (air {lo:.1f}..{hi:.1f} C); R30 scatter "
                  f"{_fmt(look.get('r30_scatter_k'), '.2f')} K; check 8: {look['check8']}"
                  + (f" — {look['note']}" if look.get("note") else ""))
    print(f"  verdict: {scatter['verdict']}")

    if verbose:
        print("\nRuns" + ("" if scatter.get("decided") or peek else " (probe R75/R30 withheld until the look)"))
        print(f"  {'start':16} {'group':9} {'A':>5} {'min':>5} {'head':>4} {'delay':>5} {'short':>5} "
              f"{'excess':>7} {'R75':>6} {'R30':>6} {'slow':>6} {'air':>5} {'drift':>6} {'offset':>6}"
              "  outcome / why not")
        rows = withhold(sorted(probes + full_rate, key=lambda row: row.start_ts), scatter, peek)
        for m in rows:
            stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(m["start_ts"]))
            note = m["outcome"] + ("" if m["qualifies"] else f" — {m['why_not']}")
            if m["idle_out_of_range"]:
                note += " (air outside the idle model)"
            print(f"  {stamp:16} {m['group']:9} {m['current_a']:5.1f} {m['reached_min']:5.1f} "
                  f"{m['head_min']:4.1f} {_fmt(m['cap_delay_s'], '.0f'):>5} {_fmt(m['short_s'], '.0f'):>5} "
                  f"{_fmt(m['excess_c']):>7} {_fmt(m['r75_c']):>6} {_fmt(m['r30_c']):>6} "
                  f"{_fmt(m['slow_slope_k10'], '+.2f'):>6} {_fmt(m['air_last_c'], '.1f'):>5} "
                  f"{_fmt(m['air_drift_c']):>6} {_fmt(m['start_offset_c']):>6}  {note}")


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
                        help="show the probe scatter and R75s before the look decides: not the planned look")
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
    slow = slow_mode_verdict(probes, full_rate, params, rng)
    scatter = scatter_verdict(probes, args.peek)
    starts = [row.start_ts for row in probes + full_rate]
    sources = air_sources(db, min(starts), now) if starts else {}
    report(probes, full_rate, slow, scatter, params, idle_model, sources, args.verbose, args.peek)
    if args.json:
        model = {
            "tau_min": params.tau_min, "rise_ref_c": params.rise_ref_c, "window_min": window_s_for(params) / 60.0,
            "current_exp": params.current_exp, "current_exp_se": params.current_exp_se,
            "idle_source": idle_model.source, "idle_ambient_range_c": idle_model.ambient_range_c,
            "air_sources": sources,
        }
        with open(args.json, "w") as fh:
            json.dump({"model": model, "probes": withhold(probes, scatter, args.peek),
                       "full_rate": withhold(full_rate, scatter, args.peek),
                       "slow_mode": slow, "scatter": scatter}, fh, indent=1, default=str)
    db.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

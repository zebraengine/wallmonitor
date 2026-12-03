#!/usr/bin/env python3
"""Score the thermal forecast against what the handle actually did, over
every recorded session.

Three model changes in one evening were each checked by replaying one or
two hand-picked moments, and each found its counter-example within the
hour. This replays the whole history and scores every way the forecast can
be made against the plateau the handle actually reached, per scenario, so
a change to the model is judged on all of it at once.

Two questions, scored separately:

1. **In-run forecast.** While the current holds steady, how far off is the
   projected plateau — the live forecast — as a function of how long it has
   held? Trajectory basis (the run's own samples so far, the install's tau)
   against model basis (an ambient plus the current law).

2. **Cross-current prediction.** At every current change, and at every
   session start, what would the plateau at the *new* current have been
   predicted as from each ambient on offer — the LAN sensor, the ambient the
   previous run's trajectory implies, the warmer of the two, the idle handle
   before the session — under each current law: the I^2 prior and the
   install's fitted exponent. This is the number a restore, or the end of a
   calibration probe, is decided on.

**Walk-forward.** Each session is scored with the parameters the live
service would have had when it started *under today's code*: today's fitter
replayed over the newest thermal.FORECAST_SESSIONS sessions that had
*finished* by then, within thermal's 120-day lookback (the poller refits at
every session end). It is not what the service actually forecast then —
the fitter itself has changed since; the recorded live forecasts are the
check for that. An earlier version scored every
session with all the other sessions' fits, later ones included — so August
was graded with a model learned mostly from November, which no live
forecast ever had, and the error by month was mostly that. `--params
leave-one-out` keeps the old scoring for comparison. The live service fits
from whatever it has, even one fit; parameters from fewer than
--min-prior-fits fits are noise, so those sessions are counted and left
out. (The per-session fits are computed once over the whole history, and
thermal.fit_sessions walks it newest first, so a fit's own tau prior leans
on *later* fits; the prefix floors bind at this install's tau, so that is
second order next to which fits enter the parameters.)

**Three references, not two.** Every run that becomes truth also carries
its **window plateau**: the same exponential fitted over only the first
window the model's fitter would see (thermal's prefix span, ~30 min). The
model learns from window plateaus; truth is where the run ended up. So a
cold-start error splits roughly into model − window (mostly the
parameters) and window − truth (the handle kept warming after the window:
a second, slower mode — or garage air warming during the charge, which this
raw window fit cannot tell apart; it does not de-trend ambient the way the
fitter does). The summary table reports both, by month, air band and run
length, with the parameters each stratum was scored with, beside a
constant-offset baseline learned walk-forward from the newest earlier truths
of the same kind — a model change has to beat that, not just the raw model.

Under --truth fit, a run long enough for --truth last whose whole-run fit
fails the RMSE gate takes its last minutes as truth instead: the runs a
single exponential fits worst are the ones with the strongest slow mode,
and demoting them to proxies would hide exactly that.

Ground truth is the plateau observed in a run that held its current for at
least --observe-tau time constants: an exponential fitted to the whole run
with tau free, the same fit the model's own parameters come from (or, with
--truth last, the handle's own final minutes). Shorter runs are still
inputs (they imply an ambient) but never truth.

The history is not a neutral sample, and the tool says so rather than
pretending. The charger trims current itself as the handle nears the trip
point and then holds it there, so a plateau from a run whose current
sagged is a setpoint, not an equilibrium: those runs are excluded from
truth and counted. A run whose true plateau lay above the trip point
tripped, folded back and ended, so it never lasted long enough to become
truth: that censors exactly the optimistic errors this tool exists to
find. Two things are done about it. Every run that tripped is listed with
what each method predicted for it — a prediction under the trip point is a
miss the tables cannot show. And every free-running run that was cut short
(capped, tripped, or simply ended) after at least one time constant is
scored against its own trajectory projection, with that projection's
standard error reported alongside, as a proxy truth: the projection needs
no ambient and no current law, so it is an independent reading of where
the run was heading. The hot-day full-rate population lives almost
entirely in that table.

Errors are predicted minus actual. Negative is optimistic — the handle ran
hotter than promised — which is the direction that trips the charger.

Read-only. Point it at a copy of wallmonitor.db, or at the live file: SQLite
WAL readers do not block the writer.

Example:
    uv run python contrib/backtest_forecast.py --db ../wallmonitor.db
    uv run python contrib/backtest_forecast.py --db ../wallmonitor.db --json out.json
"""

from __future__ import annotations

import argparse
import json
import random
import sys
import time
from dataclasses import asdict, dataclass, field
from statistics import median

from wallmonitor import thermal
from wallmonitor.db import Database

MIN_RUN_S = 120.0
TICK_S = 30.0
FIRST_TICK_S = 120.0
LAST_TICK_S = 1200.0
OPTIMISTIC_C = 2.0  # a plateau under-read by this much is the dangerous kind of wrong
HOT_AMBIENT_C = 29.0
WARM_START_C = 3.0  # handle this far above its idle level at a session's first run
BUCKETS_MIN = ((2, 5), (5, 10), (10, 20))
PROXY_MIN_TAU = 1.0  # a cut-short run is projected only once it has run this long
PROXY_MAX_SE_C = 1.5  # ...and only if the projection is this sure of itself
LIVE_LOOKBACK_DAYS = 120.0  # what the poller's fit_sessions() reaches back
FULL_RATE_A = 45.0  # the summary is scored at full rate, where current and air are not confounded
SUMMARY_METHOD = "sensor/n"  # the deployed forecast's own prediction at a session start
OFFSET_MIN_PRIOR = 5  # earlier truths needed before the offset baseline predicts
OFFSET_WINDOW = 15  # ...and it learns from at most this many newest ones, so it can follow a step
SPAN_BANDS_MIN = ((0.0, 45.0), (45.0, 60.0), (60.0, 1e9))
LONG_PROBE_S = 3600.0  # probes held this long are grouped apart from the short ones
BOOTSTRAP_MIN_BLOCKS = 8  # fewer weeks than this and the interval means little: none is printed
BOOTSTRAP_N = 2000
BOOTSTRAP_BLOCK_S = 7 * 86400.0  # errors a week apart share weather and charging habits; resample weeks


@dataclass
class Run:
    session_id: int
    index: int
    start_ts: float
    end_ts: float
    current_a: float
    samples: list[tuple[float, float]] = field(repr=False)
    handle_start_c: float = 0.0
    plateau_c: float | None = None  # truth: see --truth
    truth_source: str | None = None  # "fit" or "last": which reading became plateau_c
    plateau_rmse_c: float | None = None
    fit_c: float | None = None  # exponential over the whole run, tau free
    fit_tau_min: float | None = None
    window_c: float | None = None  # the same fit over the fitter's prefix window — what the model learns from
    last_c: float | None = None  # median handle over the run's last 3 min — model-free
    max_c: float | None = None
    sensor_ambient_c: float | None = None  # LAN/car sensor at the run's start: its newest sample, as live
    idle_ambient_c: float | None = None  # from the idle handle before the session (first run)
    implied_ambient_c: float | None = None  # this run's own trajectory, through the current law
    kind: str = ""  # cold_start | warm_start | step_down | step_up
    probe: bool = False  # started by the amp controller's calibration probe (from its amp_capped event)
    probe_cable: str | None = None  # the probe's cable condition: any | cold | warm
    hot: bool = False
    sag_a: float = 0.0
    free: bool = True  # current held flat end to end: the plateau is the connector's own equilibrium
    tripped: bool = False  # alert 40 raised inside this run: its plateau was above the trip point
    projected_c: float | None = None  # proxy truth for a cut-short run: its own trajectory projection
    projected_se_c: float | None = None

    @property
    def span_s(self) -> float:
        return self.end_ts - self.start_ts


@dataclass
class TickScore:
    session_id: int
    kind: str
    probe: bool
    hot: bool
    minutes: float
    basis: str
    error_c: float


@dataclass
class BoundaryScore:
    session_id: int
    kind: str
    probe: bool
    hot: bool
    probe_condition: str | None  # "32A cold", "40A cold 60+ min" etc., for grouping
    from_a: float | None
    to_a: float
    actual_c: float
    predictions: dict[str, float]  # "<ambient>/<law>" -> predicted plateau
    se_c: float | None = None  # set when actual_c is a projection rather than an observation
    start_ts: float = 0.0
    ambient_c: float | None = None  # the sensor at the change, for stratifying
    window_c: float | None = None  # the run's window plateau (observed truths only)
    prior_fits: int = 0  # fits behind the parameters this change was predicted with
    rise_ref_c: float | None = None  # ...and their rise at 48 A and current exponent
    current_exp: float | None = None
    span_min: float = 0.0  # how long the run held its current
    truth_source: str | None = None


# ---------------------------------------------------------------------------


def split_runs(rows: list[dict]) -> list[list[dict]]:
    """Steady-current runs, the way the live forecast sees them: a run ends
    when current leaves the band around its first sample, when the
    contactor opens, or after a charging gap. Ramp-up samples fall into
    runs too short to keep."""
    runs: list[list[dict]] = []
    current: list[dict] = []
    for row in rows:
        amps = row.get("vehicle_current_a") or 0.0
        if not row.get("contactor_closed") or amps < 6.0 or row.get("handle_temp_c") is None:
            if current:
                runs.append(current)
                current = []
            continue
        if current:
            ref = current[0]["vehicle_current_a"]
            if abs(amps - ref) > max(2.0, 0.1 * ref) or row["ts"] - current[-1]["ts"] > thermal.SEGMENT_SPLIT_GAP_S:
                runs.append(current)
                current = []
        current.append(row)
    if current:
        runs.append(current)
    return [run for run in runs if run[-1]["ts"] - run[0]["ts"] >= MIN_RUN_S]


def observe_plateau(run: Run, tau_min: float, observe_tau: float, truth: str) -> None:
    """Fill in what the run actually reached. `truth` picks which reading
    becomes plateau_c: "fit" — an exponential over the whole run with tau
    free (needs >= observe_tau time constants; rejects a poor fit); "last" —
    the handle's own median over the last three minutes, model-free (needs
    >= observe_tau + 2 time constants, so the lag has worked itself out)."""
    samples = run.samples
    span = run.span_s
    run.max_c = max(temp for _, temp in samples)
    if not run.free or run.tripped:
        # A regulated run's plateau is a setpoint the charger chose; a run
        # that tripped has a plateau above the trip point that was never
        # observed. Neither is a truth the forecast can be scored against —
        # both are counted, because leaving them out silently censors
        # exactly the optimistic errors this tool exists to find.
        return
    tail = [temp for ts, temp in samples if samples[-1][0] - ts <= 180.0]
    run.last_c = median(tail) if tail else None
    fit = thermal._fit_exponential(samples)
    if fit is not None:
        run.fit_tau_min, run.fit_c, run.plateau_rmse_c = fit[0] / 60.0, fit[1], fit[2]
    window_s = max(thermal.PREFIX_SPAN_MIN_S, thermal.PREFIX_SPAN_TAU * tau_min * 60.0)
    head = [(ts, temp) for ts, temp in samples if ts - samples[0][0] <= window_s]
    if len(head) >= thermal.MIN_SEGMENT_SAMPLES:
        window_fit = thermal._fit_exponential(head)
        run.window_c = window_fit[1] if window_fit is not None else None
    long_for_last = span >= (observe_tau + 2.0) * tau_min * 60.0 and run.last_c is not None
    if truth == "fit":
        if span >= observe_tau * tau_min * 60.0 and fit is not None and fit[2] <= thermal.MAX_FIT_RMSE_C:
            run.plateau_c, run.truth_source = fit[1], "fit"
        elif long_for_last:
            # One exponential can't follow a run with a strong slow mode,
            # and those are the runs that matter most here: take the
            # handle's own last minutes rather than demote it to a proxy.
            run.plateau_c, run.truth_source = run.last_c, "last"
    elif long_for_last:
        run.plateau_c, run.truth_source = run.last_c, "last"


def project_cut_short(run: Run, tau_min: float) -> None:
    """Proxy truth for a run that ended before its plateau: where its own
    trajectory was heading, with the projection's standard error. Only for
    free-running runs — a regulated run's trajectory flattens because the
    current fell — that ran at least PROXY_MIN_TAU and project with an SE
    under PROXY_MAX_SE_C. A run that tripped qualifies: the projection is
    the plateau it would have reached had the charger let it."""
    if run.plateau_c is not None or not run.free or run.span_s < PROXY_MIN_TAU * tau_min * 60.0:
        return
    if len(run.samples) < thermal.TRAJECTORY_MIN_SAMPLES:
        return
    t_inf, se = thermal._project_t_inf(run.samples, tau_min)
    if se is None or se > PROXY_MAX_SE_C:
        return
    run.projected_c, run.projected_se_c = t_inf, se


def params_without(fits: list[dict], sid: int, current_exp: float | None = None) -> thermal.ThermalParams:
    """Model parameters from every fit but the scored session's own —
    tau, the current exponent (or a forced one), and rise_ref under it.
    Leave-one-out: later sessions' fits included."""
    return params_from([fit for fit in fits if fit["session_id"] != sid], current_exp)


def sessions_before(sessions: list[dict], start_ts: float) -> list[int]:
    """The session ids the live service would have fitted from when a
    session started at start_ts: finished by then, inside the poller's
    lookback, newest thermal.FORECAST_SESSIONS of them (thermal.fit_sessions
    and forecast_fits)."""
    eligible = [
        sess for sess in sessions
        if sess.get("end_ts") and sess["end_ts"] < start_ts
        and sess["start_ts"] >= start_ts - LIVE_LOOKBACK_DAYS * 86400
    ]
    eligible.sort(key=lambda sess: sess["start_ts"], reverse=True)
    return [sess["id"] for sess in eligible[:thermal.FORECAST_SESSIONS]]


def params_before(fits: list[dict], sessions: list[dict], start_ts: float,
                  current_exp: float | None = None) -> thermal.ThermalParams:
    """Walk-forward: the parameters the live service had when a session
    starting at start_ts began."""
    ids = set(sessions_before(sessions, start_ts))
    return params_from([fit for fit in fits if fit["session_id"] in ids], current_exp)


def params_from(others: list[dict], current_exp: float | None = None) -> thermal.ThermalParams:
    """fit_history's aggregation over a given set of fits: tau, the current
    exponent (or a forced one), and rise_ref under it."""
    if current_exp is None:
        current_exp, exp_fits, exp_se = thermal._fit_current_exponent(others)
    else:
        exp_fits, exp_se = 0, None
    taus = [fit["tau_min"] for fit in others]
    rises = [
        fit["rise_c"] * (thermal.REF_CURRENT_A / fit["current_a"]) ** current_exp
        for fit in others
        if fit.get("rise_c") is not None
    ]
    return thermal.ThermalParams(
        tau_min=median(taus) if taus else thermal.DEFAULT_TAU_MIN,
        rise_ref_c=median(rises) if rises else thermal.DEFAULT_RISE_REF_C,
        tau_fits=len(taus),
        rise_fits=len(rises),
        current_exp=current_exp,
        current_exp_fits=exp_fits,
        current_exp_se=exp_se,
    )


def probe_starts(db: Database, sess: dict) -> list[tuple[float, float, str]]:
    """(ts, amps, cable) for every calibration probe the amp controller
    started in this session, from its amp_capped events. Probes before the
    plan existed carry no condition and read as "any"."""
    starts = []
    for event in db.events_range(sess["start_ts"] - 60, sess["end_ts"] + 60, kinds=["amp_capped"]):
        try:
            detail = json.loads(event["detail"]) if event.get("detail") else {}
        except ValueError:
            continue
        probe = detail.get("probe")
        if probe:
            starts.append((event["ts"], float(probe.get("amps") or 0.0), probe.get("cable") or "any"))
        elif "calibration probe" in (detail.get("reason") or ""):
            starts.append((event["ts"], float(detail.get("to_a") or 0.0), "any"))
    return starts


def build_runs(db: Database, sess: dict, params: thermal.ThermalParams, observe_tau: float,
               idle_model: thermal.IdleOffset, truth: str = "fit", truth_tau_min: float | None = None) -> list[Run]:
    """Every steady-current run of a session. `params` is what was known
    when it started (implied ambient); truth_tau_min fixes what counts as
    an observed plateau, the same for every session whatever the scoring."""
    truth_tau = truth_tau_min if truth_tau_min is not None else params.tau_min
    rows = db.vitals_range(sess["start_ts"] - 1, sess["end_ts"] + 1, 500_000)
    probes = probe_starts(db, sess)
    runs: list[Run] = []
    for index, raw in enumerate(split_runs(rows)):
        samples = [(row["ts"], row["handle_temp_c"]) for row in raw]
        run = Run(
            session_id=sess["id"], index=index, start_ts=samples[0][0], end_ts=samples[-1][0],
            current_a=median(row["vehicle_current_a"] for row in raw), samples=samples,
            handle_start_c=samples[0][1],
        )
        run.sag_a = thermal._current_sag_a(raw)
        run.free = thermal._free_plateau(raw, run.sag_a)
        run.tripped = any(
            alert.get("alert") == "40" and run.start_ts <= alert["first_ts"] <= run.end_ts + 60
            for alert in db.alerts_range(run.start_ts, run.end_ts + 60)
        )
        observe_plateau(run, truth_tau, observe_tau, truth)
        project_cut_short(run, truth_tau)
        # The newest sample at the change, as the live forecast reads it
        # (thermal._latest_measured_ambient) — not a smoothed median, which on
        # one install read 0.7 C warmer than what the service actually used.
        measured = thermal._latest_measured_ambient(db, run.start_ts)
        run.sensor_ambient_c = measured[0] if measured is not None else None
        if index == 0:
            run.idle_ambient_c = thermal._ambient_before(db, sess["start_ts"], idle_model)
        if len(samples) >= thermal.TRAJECTORY_MIN_SAMPLES:
            t_inf, _se = thermal._project_t_inf(samples, params.tau_min)
            run.implied_ambient_c = t_inf - params.rise_at(run.current_a)
        # A probe run begins within a couple of minutes of the controller's
        # cap event (the ramp to the probe current falls into a run too
        # short to keep) at that current.
        for probe_ts, probe_amps, cable in probes:
            if -30.0 <= run.start_ts - probe_ts <= 180.0 and abs(run.current_a - probe_amps) <= 2.0:
                run.probe, run.probe_cable = True, cable
        ambient_for_hot = run.sensor_ambient_c if run.sensor_ambient_c is not None else run.idle_ambient_c
        run.hot = ambient_for_hot is not None and ambient_for_hot >= HOT_AMBIENT_C
        if index == 0:
            baseline = ambient_for_hot
            idle_level = thermal.idle_handle_c(baseline, idle_model) if baseline is not None else None
            run.kind = (
                "warm_start" if idle_level is not None and run.handle_start_c > idle_level + WARM_START_C
                else "cold_start"
            )
        else:
            run.kind = "step_down" if run.current_a < runs[-1].current_a else "step_up"
        runs.append(run)
    return runs


def score_ticks(run: Run, params: thermal.ThermalParams) -> list[TickScore]:
    """The live forecast, tick by tick, against the plateau this run reached."""
    if run.plateau_c is None:
        return []
    scores: list[TickScore] = []
    t0 = run.start_ts
    model_sensor = (
        run.sensor_ambient_c + params.rise_at(run.current_a) if run.sensor_ambient_c is not None else None
    )
    tick = FIRST_TICK_S
    while tick <= min(LAST_TICK_S, run.span_s):
        window = [(ts, temp) for ts, temp in run.samples if ts - t0 <= tick]
        minutes = tick / 60.0
        if len(window) >= thermal.TRAJECTORY_MIN_SAMPLES:
            t_inf, _se = thermal._project_t_inf(window, params.tau_min)
            scores.append(TickScore(run.session_id, run.kind, run.probe, run.hot, minutes, "trajectory", t_inf - run.plateau_c))
        if model_sensor is not None:
            scores.append(TickScore(run.session_id, run.kind, run.probe, run.hot, minutes, "model/sensor", model_sensor - run.plateau_c))
        tick += TICK_S
    return scores


def predictions_for(run: Run, prev: Run | None, laws: dict[str, thermal.ThermalParams]) -> dict[str, float]:
    """What each ambient, under each current law, predicts for the plateau
    at this run's current, from what was known when it started."""
    ambients: dict[str, float] = {}
    if run.sensor_ambient_c is not None:
        ambients["sensor"] = run.sensor_ambient_c
    if prev is None:
        if run.idle_ambient_c is not None:
            ambients["idle"] = run.idle_ambient_c
    elif prev.implied_ambient_c is not None:
        ambients["implied"] = prev.implied_ambient_c
        if run.sensor_ambient_c is not None:
            ambients["warmer"] = max(run.sensor_ambient_c, prev.implied_ambient_c)
    return {
        f"{name}/{law}": ambient + params.rise_at(run.current_a)
        for name, ambient in ambients.items()
        for law, params in laws.items()
    }


def score_boundary(run: Run, prev: Run | None, laws: dict[str, thermal.ThermalParams]) -> BoundaryScore | None:
    """The cross-current prediction at this run's start against what the
    run reached — its observed plateau, or for a cut-short run its own
    projection (flagged by se_c)."""
    actual, se = (run.plateau_c, None) if run.plateau_c is not None else (run.projected_c, run.projected_se_c)
    if actual is None:
        return None
    predictions = predictions_for(run, prev, laws)
    if not predictions:
        return None
    return BoundaryScore(
        run.session_id, run.kind, run.probe, run.hot,
        # Long holds are their own group: truth depends on run length, so 40-min
        # and 75-min probes at one condition must not be pooled.
        (f"{round(run.current_a):d}A {run.probe_cable}{' 60+ min' if run.span_s >= LONG_PROBE_S else ''}"
         if run.probe else None),
        prev.current_a if prev is not None else None, run.current_a, actual, predictions, se,
        start_ts=run.start_ts, ambient_c=run.sensor_ambient_c,
        window_c=run.window_c if se is None else None,
        rise_ref_c=laws["n"].rise_ref_c if "n" in laws else None,
        current_exp=laws["n"].current_exp if "n" in laws else None,
        span_min=run.span_s / 60.0, truth_source=run.truth_source,
    )


# ---------------------------------------------------------------------------


def _pct(values: list[float], p: float) -> float:
    ordered = sorted(values)
    return ordered[min(len(ordered) - 1, int(round(p * (len(ordered) - 1))))]


def _stats(errors: list[float]) -> str:
    if not errors:
        return f"{'-':>5} {'-':>6} {'-':>6} {'-':>6} {'-':>5}"
    absolute = [abs(e) for e in errors]
    optimistic = sum(1 for e in errors if e < -OPTIMISTIC_C) / len(errors)
    return f"{len(errors):>5} {median(errors):>+6.2f} {median(absolute):>6.2f} {_pct(absolute, 0.9):>6.2f} {optimistic:>5.0%}"


STATS_HEADER = f"{'n':>5} {'bias':>6} {'|med|':>6} {'|p90|':>6} {'opt':>5}"


def _boundary_table(boundaries: list[BoundaryScore], kinds: list[str], with_se: bool = False) -> None:
    methods = sorted({m for b in boundaries for m in b.predictions})
    groups: list[tuple[str, list[BoundaryScore]]] = [(kind, [b for b in boundaries if b.kind == kind]) for kind in kinds]
    groups += [("probe", [b for b in boundaries if b.probe])]
    groups += [
        (f"probe {condition}", [b for b in boundaries if b.probe_condition == condition])
        for condition in sorted({b.probe_condition for b in boundaries if b.probe_condition})
    ]
    groups += [("hot", [b for b in boundaries if b.hot]), ("all", boundaries)]
    for label, group in groups:
        if not group:
            continue
        se_note = f", projection SE median {median(b.se_c for b in group):.2f} C" if with_se else ""
        print(f"  {label} ({len(group)} changes{se_note})          {STATS_HEADER}")
        for method in methods:
            errors = [b.predictions[method] - b.actual_c for b in group if method in b.predictions]
            if errors:
                print(f"    {method:<14} {_stats(errors)}")


def block_bootstrap_ci(errors: list[tuple[float, float]], n: int = BOOTSTRAP_N,
                       block_s: float = BOOTSTRAP_BLOCK_S, seed: int = 0) -> tuple[float, float] | None:
    """95% interval of the median error, resampling whole weeks: errors a
    few days apart share weather and charging habits, so counting them as
    independent overstates how sure the median is. `errors` is (ts, error)."""
    blocks: dict[int, list[float]] = {}
    for ts, error in errors:
        blocks.setdefault(int(ts // block_s), []).append(error)
    if len(blocks) < BOOTSTRAP_MIN_BLOCKS:
        return None
    keys = list(blocks)
    rng = random.Random(seed)
    medians = []
    for _ in range(n):
        sample = [error for key in rng.choices(keys, k=len(keys)) for error in blocks[key]]
        medians.append(median(sample))
    return _pct(medians, 0.025), _pct(medians, 0.975)


def offset_baseline(population: list[BoundaryScore], method: str = SUMMARY_METHOD) -> dict[int, float]:
    """A constant-offset correction learned walk-forward: each change's
    prediction shifted by the median error of the newest OFFSET_WINDOW
    earlier truths of the same kind (observed from observed, proxy from
    proxy — the two truths read differently). Any model change has to beat
    this, not just the raw model. Keyed by id(); changes with fewer than
    OFFSET_MIN_PRIOR earlier truths are absent."""
    ordered = sorted(population, key=lambda b: b.start_ts)
    corrected: dict[int, float] = {}
    for b in population:
        earlier = [o.predictions[method] - o.actual_c for o in ordered
                   if (o.se_c is None) == (b.se_c is None)
                   and o.start_ts < b.start_ts and o.session_id != b.session_id][-OFFSET_WINDOW:]
        if len(earlier) >= OFFSET_MIN_PRIOR:
            corrected[id(b)] = b.predictions[method] - median(earlier)
    return corrected


def acceptance_summary(boundaries: list[BoundaryScore], method: str = SUMMARY_METHOD) -> None:
    """The deployed forecast at full-rate cold starts, by month and air
    band: the acceptance table for any model change. For observed truths
    the error splits into model - window (the parameters) and window -
    truth (what the handle did after the window the model learns from)."""
    population = [
        b for b in boundaries
        if b.kind == "cold_start" and b.to_a >= FULL_RATE_A and method in b.predictions
    ]
    if not population:
        return
    corrected = offset_baseline(population, method)
    airs = sorted(b.ambient_c for b in population if b.ambient_c is not None)
    cuts = (_pct(airs, 1 / 3), _pct(airs, 2 / 3)) if len(airs) >= 6 else None
    print(f"== Summary: {method} at cold starts >= {FULL_RATE_A:g} A, by month and air band")
    print("   model = the deployed forecast; rise = median rise at 48 A it was scored with; CI = 95% week-block")
    print(f"   bootstrap of the bias (none under {BOOTSTRAP_MIN_BLOCKS} weeks); offset = the same rows shifted by the median error of")
    print(f"   the newest {OFFSET_WINDOW} earlier truths of the same kind, beside the raw model on those rows (the baseline a")
    print("   model change must beat); model-window / window-truth = the error split at the raw window plateau")
    for label, with_se in (("observed truth", False), ("proxy truth (cut-short runs)", True)):
        rows = [b for b in population if (b.se_c is not None) == with_se]
        if not rows:
            continue
        sources = sorted({b.truth_source for b in rows if b.truth_source})
        print(f"  {label}" + (" — truth from: " + ", ".join(
            f"{src} {sum(1 for b in rows if b.truth_source == src)}" for src in sources) if sources else ""))
        print(f"    {'stratum':<16} {STATS_HEADER} {'rise':>5} {'CI':>15} | {'raw':>6} offset {STATS_HEADER}"
              + ("" if with_se else f" | {'mod-win':>7} {'win-tru':>7} {'fit/last':>8}"))
        strata: list[tuple[str, list[BoundaryScore]]] = [("all", rows)]
        for month in sorted({time.strftime("%Y-%m", time.localtime(b.start_ts)) for b in rows}):
            strata.append((month, [b for b in rows if time.strftime("%Y-%m", time.localtime(b.start_ts)) == month]))
        if cuts:
            strata += [
                (f"air < {cuts[0]:.1f}", [b for b in rows if b.ambient_c is not None and b.ambient_c < cuts[0]]),
                (f"air {cuts[0]:.1f}-{cuts[1]:.1f}",
                 [b for b in rows if b.ambient_c is not None and cuts[0] <= b.ambient_c < cuts[1]]),
                (f"air >= {cuts[1]:.1f}", [b for b in rows if b.ambient_c is not None and b.ambient_c >= cuts[1]]),
            ]
        strata += [
            (f"run {lo:.0f}-{hi:.0f} min" if hi < 1e8 else f"run >= {lo:.0f} min",
             [b for b in rows if lo <= b.span_min < hi])
            for lo, hi in SPAN_BANDS_MIN
        ]
        for name, group in strata:
            if not group:
                continue
            errors = [b.predictions[method] - b.actual_c for b in group]
            ci = block_bootstrap_ci([(b.start_ts, b.predictions[method] - b.actual_c) for b in group])
            ci_text = f"[{ci[0]:+.1f}, {ci[1]:+.1f}]" if ci else "-"
            offset_rows = [b for b in group if id(b) in corrected]
            offset_errors = [corrected[id(b)] - b.actual_c for b in offset_rows]
            raw_same = median(b.predictions[method] - b.actual_c for b in offset_rows) if offset_rows else None
            rises = [b.rise_ref_c for b in group if b.rise_ref_c is not None]
            rise_text = f"{median(rises):5.1f}" if rises else f"{'-':>5}"
            raw_text = f"{raw_same:+6.2f}" if raw_same is not None else f"{'-':>6}"
            line = f"    {name:<16} {_stats(errors)} {rise_text} {ci_text:>15} | {raw_text} {'':>6} {_stats(offset_errors)}"
            if not with_se:
                split = [b for b in group if b.window_c is not None]
                if split:
                    line += (f" | {median(b.predictions[method] - b.window_c for b in split):>+7.2f}"
                             f" {median(b.window_c - b.actual_c for b in split):>+7.2f}")
                # Which truth carries the row: a long-run row can be all
                # last-minutes truths, a short-run row all extrapolations.
                n_fit = sum(1 for b in group if b.truth_source == "fit")
                line += f" {f'{n_fit}/{len(group) - n_fit}':>8}"
            print(line)
    print()


def report(runs: list[Run], ticks: list[TickScore], boundaries: list[BoundaryScore],
           params: thermal.ThermalParams, observe_tau: float,
           trip_predictions: dict[tuple[int, int], dict[str, float]], scoring: str = "walk-forward") -> None:
    observed = [run for run in runs if run.plateau_c is not None]
    print(
        f"model: tau {params.tau_min:.2f} min, rise {params.rise_ref_c:.1f} C at {thermal.REF_CURRENT_A:g} A, "
        f"n = {params.current_exp:.2f} ({params.current_exp_fits} fits)"
    )
    long_enough = [run for run in runs if run.span_s >= observe_tau * params.tau_min * 60.0]
    regulated = [run for run in long_enough if not run.free]
    tripped = [run for run in runs if run.tripped]
    projected = [run for run in runs if run.projected_c is not None]
    print(
        f"runs: {len(runs)} steady-current runs in {len({run.session_id for run in runs})} sessions; "
        f"{len(long_enough)} held >= {observe_tau:g} tau, of which {len(observed)} are scored as truth"
    )
    print(
        f"  not truth: {len(regulated)} regulated (current sagged > {thermal.FREE_CURRENT_SAG_FRAC:.1%} — the "
        f"charger chose that plateau); {len(tripped)} runs tripped (plateau above {thermal.TRIP_HANDLE_C:g} C, "
        f"never observed)"
    )
    print(
        f"  proxy truth: {len(projected)} free-running runs cut short after >= {PROXY_MIN_TAU:g} tau, scored "
        f"against their own projection (SE <= {PROXY_MAX_SE_C:g} C) in the last table"
    )
    kinds = sorted({run.kind for run in observed})
    print("  by kind:", ", ".join(f"{kind} {sum(1 for r in observed if r.kind == kind)}" for kind in kinds),
          f"| probe {sum(1 for r in observed if r.probe)}, hot {sum(1 for r in observed if r.hot)}")
    print()
    print("== In-run forecast: projected plateau vs observed, by minutes at steady current")
    print("   (bias = median signed error, predicted - actual; opt = share optimistic by > "
          f"{OPTIMISTIC_C:g} C)")
    bases = sorted({tick.basis for tick in ticks})
    print(f"{'basis':<14}" + "".join(f"  {lo:>2}-{hi:<2} min {STATS_HEADER}" for lo, hi in BUCKETS_MIN))
    for basis in bases:
        row = f"{basis:<14}"
        for lo, hi in BUCKETS_MIN:
            errors = [t.error_c for t in ticks if t.basis == basis and lo <= t.minutes < hi]
            row += f"  {'':>10}{_stats(errors)}"
        print(row)
    print()
    print("  trajectory basis by scenario, 5-10 min:")
    for kind in kinds:
        errors = [t.error_c for t in ticks if t.basis == "trajectory" and t.kind == kind and 5 <= t.minutes < 10]
        print(f"    {kind:<12} {_stats(errors)}")
    for flag in ("probe", "hot"):
        errors = [t.error_c for t in ticks if t.basis == "trajectory" and getattr(t, flag) and 5 <= t.minutes < 10]
        print(f"    {flag:<12} {_stats(errors)}")
    print()
    print("== Cross-current prediction: plateau at the new current, from what was known at the change")
    print("   ambient: sensor = LAN/car sensor at the change; implied = previous run's trajectory through the")
    print("   current law; warmer = max(sensor, implied); idle = handle before the session (session start only)")
    law_source = ("fitted from the sessions finished before each one (walk-forward)" if scoring == "walk-forward"
                  else "fitted with the scored session left out (leave-one-out)")
    print(f"   law: I2 = the I^2 prior; n = the install's fitted exponent, {law_source}")
    clean = [b for b in boundaries if b.se_c is None]
    proxy = [b for b in boundaries if b.se_c is not None]
    _boundary_table(clean, kinds)
    if tripped:
        print()
        print("== Runs that tripped: what each method predicted for a plateau that was in fact above the trip point")
        print("   (a prediction under 65 C is an optimistic miss the tables above cannot show)")
        for run in tripped:
            preds = trip_predictions.get((run.session_id, run.index), {})
            summary = ", ".join(f"{m} {v:.1f}" for m, v in sorted(preds.items()))
            print(f"  s{run.session_id:<4} run{run.index} {run.kind:<10} {run.current_a:5.1f}A "
                  f"{run.span_s / 60:4.0f}min max {run.max_c:.1f} | {summary or 'no ambient known'}")
    if proxy:
        print()
        print("== Cut-short runs: the same prediction against the run's own trajectory projection (proxy truth)")
        print("   These are the runs the controller capped or the charger tripped — the population the clean")
        print("   tables cannot contain. The projection needs no ambient and no current law.")
        proxy_kinds = sorted({b.kind for b in proxy})
        _boundary_table(proxy, proxy_kinds, with_se=True)
    print()
    acceptance_summary(boundaries)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True, help="path to a wallmonitor.db (read-only)")
    parser.add_argument("--lookback-days", type=float, default=180.0)
    parser.add_argument("--observe-tau", type=float, default=3.0,
                        help="a run must hold this many time constants for its plateau to count as truth (default %(default)s)")
    parser.add_argument("--truth", choices=("fit", "last"), default="fit",
                        help="what counts as the plateau a run reached: an exponential fitted over the whole run "
                             "(fit), or the handle's own last three minutes, needing two more time constants (last)")
    parser.add_argument("--params", choices=("walk-forward", "leave-one-out"), default="walk-forward",
                        help="what each session is scored with: the parameters the live service had when it "
                             "started (walk-forward), or every other session's fits, later ones included "
                             "(leave-one-out, the old scoring)")
    parser.add_argument("--min-prior-fits", type=int, default=10,
                        help="walk-forward: sessions with fewer fits behind them are left out (default %(default)s)")
    parser.add_argument("--json", help="also write every run, tick score and boundary score here")
    parser.add_argument("--verbose", action="store_true", help="list every run")
    args = parser.parse_args(argv)

    db = Database(args.db)
    now = time.time()
    walk_forward = args.params == "walk-forward"
    # Walk-forward needs the fits the earliest scored session would have
    # had, which reach back the poller's own lookback before it.
    fit_days = args.lookback_days + (LIVE_LOOKBACK_DAYS if walk_forward else 0.0)
    all_fits = thermal.fit_sessions(db, now, lookback_days=fit_days)
    params = thermal.fit_history(db, now, fits=all_fits)  # today's model: fixes what counts as truth
    fits = all_fits if walk_forward else thermal.forecast_fits(all_fits)
    idle_model = thermal.load_idle_offset(db)
    fitted_sessions = [
        sess for sess in db.sessions_range(now - fit_days * 86400, now)
        if sess.get("end_ts") and (sess.get("charging_s") or 0) >= thermal.MIN_SEGMENT_S
    ]
    sessions = [sess for sess in fitted_sessions if sess["start_ts"] >= now - args.lookback_days * 86400]
    sessions.sort(key=lambda sess: sess["start_ts"])
    warmup: list[int] = []
    scored_params: list[thermal.ThermalParams] = []

    runs: list[Run] = []
    ticks: list[TickScore] = []
    boundaries: list[BoundaryScore] = []
    trip_predictions: dict[tuple[int, int], dict[str, float]] = {}
    for sess in sessions:
        if walk_forward:
            laws = {
                "n": params_before(fits, fitted_sessions, sess["start_ts"]),
                "I2": params_before(fits, fitted_sessions, sess["start_ts"], current_exp=thermal.DEFAULT_CURRENT_EXP),
            }
            if laws["n"].tau_fits < args.min_prior_fits:
                warmup.append(sess["id"])
                continue
        else:
            laws = {
                "n": params_without(fits, sess["id"]),
                "I2": params_without(fits, sess["id"], current_exp=thermal.DEFAULT_CURRENT_EXP),
            }
        scored_params.append(laws["n"])
        session_runs = build_runs(db, sess, laws["n"], args.observe_tau, idle_model, args.truth,
                                  truth_tau_min=params.tau_min)
        for index, run in enumerate(session_runs):
            prev = session_runs[index - 1] if index else None
            ticks.extend(score_ticks(run, laws["n"]))
            boundary = score_boundary(run, prev, laws)
            if boundary is not None:
                boundary.prior_fits = laws["n"].tau_fits
                boundaries.append(boundary)
            if run.tripped:
                trip_predictions[(run.session_id, run.index)] = predictions_for(run, prev, laws)
            if args.verbose:
                fmt = lambda value: f"{value:5.1f}" if value is not None else "    -"  # noqa: E731
                print(
                    f"s{run.session_id:<4} run{run.index} {run.kind:<10} {run.current_a:5.1f}A "
                    f"{run.span_s / 60:5.0f}min handle {run.handle_start_c:5.1f} -> last {fmt(run.last_c)} "
                    f"max {fmt(run.max_c)} | fit {fmt(run.fit_c)} (tau {fmt(run.fit_tau_min)}) "
                    f"30min-fit {fmt(run.window_c)} | truth {fmt(run.plateau_c)} | "
                    f"sensor {fmt(run.sensor_ambient_c)} implied {fmt(run.implied_ambient_c)} sag {run.sag_a:+.1f}"
                    f"{f' probe({run.probe_cable})' if run.probe else ''}{' hot' if run.hot else ''}"
                    f"{'' if run.free else ' REGULATED'}{' TRIPPED' if run.tripped else ''}"
                    f"{f' proj {run.projected_c:.1f}±{run.projected_se_c:.2f}' if run.projected_c is not None else ''}"
                )
        runs.extend(session_runs)

    print(f"scoring: {args.params}", end="")
    if walk_forward:
        print(f"; {len(warmup)} early sessions left out with < {args.min_prior_fits} fits behind them", end="")
    if scored_params:
        rises = [p.rise_ref_c for p in scored_params]
        taus = [p.tau_min for p in scored_params]
        print(f"; parameters used ranged tau {min(taus):.2f}-{max(taus):.2f} min, "
              f"rise {min(rises):.1f}-{max(rises):.1f} C", end="")
    print()
    report(runs, ticks, boundaries, params, args.observe_tau, trip_predictions, args.params)
    if args.json:
        with open(args.json, "w") as fh:
            json.dump(
                {
                    "model": params.as_dict(),
                    "scoring": args.params,
                    "warmup_sessions": warmup,
                    "runs": [{k: v for k, v in asdict(run).items() if k != "samples"} for run in runs],
                    "ticks": [asdict(tick) for tick in ticks],
                    "boundaries": [asdict(b) for b in boundaries],
                },
                fh,
                indent=1,
            )
        print(f"wrote {args.json}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())

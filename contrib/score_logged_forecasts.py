#!/usr/bin/env python3
"""Score the forecasts the service actually made against what the handle did.

contrib/backtest_forecast.py replays *today's* code over the history. This
scores the other thing: the derate forecasts the poller logged every 30 s
while charging (forecast_samples), as they ran, with whatever code and
parameters were live that day. It answers "how accurate were the forecasts
that ran?" and "does the replay describe them?".

What the log is, and is not:

- **Poller-logged, not controller-seen.** The amp controller polls
  /api/thermal, which keeps its own parameter cache (web.py) beside the
  poller's (poller.py). Same code and vitals, but the parameters and the
  instant can differ. The controller's own amp_capped / amp_restored events
  carry the forecast it acted on; the "controller agreement" table compares
  them with the nearest logged row, and says how far the two can be trusted
  to be the same thing.
- **The live trajectory forecast looks back 6 minutes** (thermal.predict),
  not over the run so far; the model basis is used only until a current has
  held ~2 minutes. So every decision moment after the first is a trajectory
  forecast — roughly the current handle plus a short-window projection.
- **Code changed over the period**, and there is no version field. Each
  release that added a field to the payload is detected by its first
  appearance (EPOCH_KEYS); results are split by those epochs.

Three scores, from the least to the most model-dependent:

1. **Fixed horizon** (primary). From a logged row at t: the handle at t+h
   predicted by the logged forecast with the logged tau,
   T(t+h) = T_inf - (T_inf - handle) * exp(-h / tau), against the handle
   actually read at t+h, for h = 5, 10, 20 min, wherever the current stayed
   in band. Needs no plateau and works up to the cut on capped, tripped and
   short runs. Blind to anything slower than h, and surviving h minutes is
   itself selected on the forecast (a cap ends the run).
2. **Plateau** (secondary). Against the run's plateau, on free runs only:
   model-basis rows against fit truth (with the last-minutes fallback) and
   last truth; trajectory rows only against last truth, and only when their
   6-min window ends before the last-minutes truth window starts — a
   projection scored against the samples it was fitted on is
   self-agreement. Capped and cut-short runs are scored against their own
   projection for model-basis rows only, for the same reason.
3. **One-sided bound.** On every *warming* run (it ends hotter than the
   handle read at the forecast), regulated, tripped and capped ones
   included: was the forecast below the handle's later maximum in the same
   run by more than BOUND_MARGIN_C? A warming handle approaches its plateau
   from below, so that is an optimistic error no truth model is needed for.
   On a cooling run (a step-down) the later maximum is just the hot start,
   and a forecast below it is right, so those moments are not bounded.

Not scored: capped against uncapped runs (that conditions on the forecast:
capped runs read pessimistic and uncapped ones optimistic by selection), and
will_trip precision — under intervention a call the controller acted on
cannot be checked. Trips are listed as case timelines instead, with the
near misses (runs whose handle reached NEAR_MISS_C) beside them: what each
decision moment forecast for a run that came close.

What the horizon score can and cannot say: at ~2 min the model row and the
first trajectory row are 30 s apart under one tau, so a short-horizon score
there mostly tests the early rise, not the level the run ends at; read it
beside the plateau score. The single-tau shape can be wrong both ways —
too slow early, too fast late — and the horizon errors show which.

Read-only. Point it at a copy of wallmonitor.db, or at the live file.

Example:
    uv run python contrib/score_logged_forecasts.py --db ../wallmonitor.db --json out.json
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import math
import pathlib
import sys
import time
from bisect import bisect_left
from dataclasses import dataclass, field
from statistics import median

from wallmonitor import thermal
from wallmonitor.db import Database

_spec = importlib.util.spec_from_file_location(
    "backtest_forecast", pathlib.Path(__file__).with_name("backtest_forecast.py"))
bt = importlib.util.module_from_spec(_spec)
sys.modules.setdefault(_spec.name, bt)
_spec.loader.exec_module(bt)

HORIZONS_MIN = (5.0, 10.0, 20.0)
MOMENTS_MIN = (10.0, 20.0, 30.0)  # trajectory decision moments, minutes into the run
HANDLE_MATCH_S = 45.0  # a handle reading this close to t+h stands for t+h
EVENT_MATCH_S = 30.0  # a controller event this close to a logged row is the same moment
BOUND_MARGIN_C = 0.5
TRAJECTORY_WINDOW_S = 360.0  # thermal.predict's lookback
LAST_TRUTH_S = 180.0  # backtest's last-minutes truth window
MIN_PRINT_N = 8
NEAR_MISS_C = 62.0  # a run whose handle climbed to this came within 3 C of the trip
FULL_RATE_A = bt.FULL_RATE_A
RESTART_GAP_S = 90.0
# Payload fields whose first appearance dates a release (there is no version
# field), with the commit that introduced each. current_exp and
# sustainable_max_a came in together (6e4a794): their first rows should match.
EPOCH_KEYS = (
    ("forecast.steady_state_se_c", "projection SE"),  # 996e7dd, 2026-08-24
    ("model.idle_offset", "calibrated idle offset"),  # bbefb9c, 2026-08-27
    ("model.current_exp", "fitted current exponent"),  # 6e4a794, 2026-09-14
    ("forecast.sustainable_max_a", "sustainable current"),  # 6e4a794
)


@dataclass
class Moment:
    """One logged forecast picked as a decision moment of a run."""
    label: str  # "model" (last model-basis row) | "first_traj" | "traj_10" ...
    ts: float
    minutes: float  # into the run
    basis: str
    steady_state_c: float
    handle_c: float
    tau_min: float
    horizon_err: dict[str, float] = field(default_factory=dict)  # "5" -> predicted - observed
    plateau_err: dict[str, float] = field(default_factory=dict)  # "fit" / "last" / "proj"
    below_later_max_c: float | None = None  # later max - forecast, when > margin (warming runs only)
    bounded: bool = False  # the run was warming from here, so the one-sided bound applies


@dataclass
class ScoredRun:
    session_id: int
    index: int
    kind: str
    start_ts: float
    span_min: float
    current_a: float
    free: bool
    tripped: bool
    capped_at_end: bool
    probe: bool
    ambient_source: str | None
    ambient_drift_c: float | None  # sensor at the run's end minus at its start
    peak_c: float | None  # hottest reading, on a run that ended hotter than it began (else None)
    epoch: str
    rows: int
    moments: list[Moment]


# ---------------------------------------------------------------------------


def _get(payload: dict, dotted: str):
    node = payload
    for part in dotted.split("."):
        if not isinstance(node, dict) or part not in node:
            return None
        node = node[part]
    return node


def logged_rows(db: Database, t_from: float, t_to: float) -> list[dict]:
    """Every logged forecast in the window, oldest first, with its payload."""
    rows = db._rows(
        """SELECT ts, session_id, basis, steady_state_c, will_trip, minutes_to_trip, handle_c,
                  current_a, tau_min, raw
           FROM forecast_samples WHERE ts >= ? AND ts <= ? ORDER BY ts""",
        (t_from, t_to),
    )
    for row in rows:
        try:
            row["payload"] = json.loads(row.pop("raw") or "{}")
        except ValueError:
            row["payload"] = {}
    return rows


def epochs(rows: list[dict]) -> list[tuple[float, str]]:
    """(first ts, label) for each release, in time order. Fields that first
    appear on the same row came in one release and share one label."""
    found: dict[float, list[str]] = {}
    for key, label in EPOCH_KEYS:
        first = next((row["ts"] for row in rows if _get(row["payload"], key) is not None), None)
        if first is not None:
            found.setdefault(first, []).append(label)
    return [(first, " + ".join(labels)) for first, labels in sorted(found.items())]


def epoch_of(ts: float, marks: list[tuple[float, str]]) -> str:
    label = "initial"
    for first, name in marks:
        if ts >= first:
            label = f"+{name}"
    return label


def predict_at(steady_c: float, handle_c: float, tau_min: float, horizon_min: float) -> float:
    return steady_c - (steady_c - handle_c) * math.exp(-horizon_min / tau_min)


def handle_at(samples: list[tuple[float, float]], ts: float) -> float | None:
    """The handle reading nearest ts, if one is within HANDLE_MATCH_S."""
    times = [s[0] for s in samples]
    i = bisect_left(times, ts)
    best = None
    for j in (i - 1, i):
        if 0 <= j < len(samples) and abs(samples[j][0] - ts) <= HANDLE_MATCH_S:
            if best is None or abs(samples[j][0] - ts) < abs(samples[best][0] - ts):
                best = j
    return samples[best][1] if best is not None else None


def in_run(row: dict, run: bt.Run) -> bool:
    if not (run.start_ts <= row["ts"] <= run.end_ts):
        return False
    current = row.get("current_a")
    return current is not None and abs(current - run.current_a) <= max(2.0, 0.1 * run.current_a)


def pick_moments(rows: list[dict], run: bt.Run) -> list[tuple[str, dict]]:
    """The run's decision moments: its last model-basis row, its first
    trajectory row, and the trajectory rows nearest MOMENTS_MIN."""
    picked: list[tuple[str, dict]] = []
    traj = [r for r in rows if r["basis"] == "trajectory"]
    # The model forecast the run started on: the last model row before the
    # first trajectory one (a later model row is a window reset mid-run).
    first_traj_ts = traj[0]["ts"] if traj else math.inf
    model = [r for r in rows if r["basis"] == "model" and r["ts"] < first_traj_ts]
    if model:
        picked.append(("model", model[-1]))
    if traj:
        picked.append(("first_traj", traj[0]))
        for minutes in MOMENTS_MIN:
            target = run.start_ts + minutes * 60.0
            if run.end_ts < target:
                break
            near = min(traj, key=lambda r: abs(r["ts"] - target))
            if abs(near["ts"] - target) <= 60.0:
                picked.append((f"traj_{minutes:.0f}", near))
    return picked


def score_moment(label: str, row: dict, run: bt.Run, last_truth_c: float | None) -> Moment | None:
    steady, handle, tau = row.get("steady_state_c"), row.get("handle_c"), row.get("tau_min")
    if steady is None or handle is None or not tau:
        return None
    moment = Moment(label, row["ts"], (row["ts"] - run.start_ts) / 60.0, row["basis"], steady, handle, tau)
    for horizon in HORIZONS_MIN:
        target = row["ts"] + horizon * 60.0
        if target > run.end_ts:
            continue
        observed = handle_at(run.samples, target)
        if observed is not None:
            moment.horizon_err[f"{horizon:g}"] = predict_at(steady, handle, tau, horizon) - observed
    is_model = row["basis"] == "model"
    if run.free and not run.tripped:
        if is_model and run.plateau_c is not None:
            moment.plateau_err["fit"] = steady - run.plateau_c
        # A trajectory row is scored on last truth only, and only when its
        # window ends before the last-minutes window begins.
        if last_truth_c is not None and (is_model or row["ts"] <= run.end_ts - LAST_TRUTH_S):
            moment.plateau_err["last"] = steady - last_truth_c
        if is_model and run.plateau_c is None and run.projected_c is not None:
            moment.plateau_err["proj"] = steady - run.projected_c
    later = [temp for ts, temp in run.samples if ts > row["ts"]]
    end = [temp for ts, temp in run.samples if run.end_ts - ts <= LAST_TRUTH_S]
    moment.bounded = bool(later) and median(end) > handle  # warming: the bound applies
    if moment.bounded and max(later) - steady > BOUND_MARGIN_C:
        moment.below_later_max_c = max(later) - steady
    return moment


def warming_peak(run: bt.Run) -> float | None:
    """The run's hottest reading if it warmed — its last minutes above its
    first reading — else None: a step-down that starts hot and cools is not
    a near miss however hot it started."""
    end = [temp for ts, temp in run.samples if run.end_ts - ts <= LAST_TRUTH_S]
    if not end or median(end) <= run.samples[0][1]:
        return None
    return max(temp for _, temp in run.samples)


def last_truth(run: bt.Run, tau_min: float, observe_tau: float) -> float | None:
    """The backtest's --truth last, whatever --truth built the run."""
    if not run.free or run.tripped or run.last_c is None:
        return None
    return run.last_c if run.span_s >= (observe_tau + 2.0) * tau_min * 60.0 else None


def controller_agreement(events: list[dict], rows: list[dict]) -> list[dict]:
    """Each controller event against the last logged row at or before it
    (within EVENT_MATCH_S): did the two see the same forecast?"""
    times = [r["ts"] for r in rows]
    out = []
    for event in events:
        try:
            detail = json.loads(event["detail"]) if event.get("detail") else {}
        except ValueError:
            continue
        if detail.get("steady_state_c") is None:
            continue
        # The row the controller could have been looking at: the last one at
        # or before the event, never one after the cap changed the current.
        i = bisect_left(times, event["ts"] + 1e-6) - 1
        if i < 0 or event["ts"] - rows[i]["ts"] > EVENT_MATCH_S:
            out.append({"ts": event["ts"], "kind": event["kind"], "matched": False})
            continue
        row = rows[i]
        out.append({
            "ts": event["ts"], "kind": event["kind"], "matched": True,
            "diff_c": detail["steady_state_c"] - row["steady_state_c"] if row["steady_state_c"] is not None else None,
            "basis_same": detail.get("basis") == row["basis"],
        })
    return out


def restarts(rows: list[dict]) -> dict[int, dict]:
    """Per session: parameter changes inside it, and logging gaps while it
    charged — signs of a restart or a mid-session refit. Counted only."""
    by_session: dict[int, list[dict]] = {}
    for row in rows:
        if row["session_id"] is not None:
            by_session.setdefault(row["session_id"], []).append(row)
    out = {}
    for sid, group in by_session.items():
        params = {(_get(r["payload"], "model.rise_ref_c"), r["tau_min"]) for r in group}
        gaps = sum(1 for a, b in zip(group, group[1:]) if b["ts"] - a["ts"] > RESTART_GAP_S)
        if len(params) > 1 or gaps:
            out[sid] = {"param_sets": len(params), "gaps": gaps}
    return out


def trip_cases(db: Database, rows: list[dict], t_from: float, t_to: float) -> list[dict]:
    """Every trip (alert 40) in the logged period as a timeline: the first
    sustained will_trip call within 20 min before it, and what the
    controller did."""
    cases = []
    if rows:
        t_from = max(t_from, rows[0]["ts"])  # a trip before logging began has no forecast to look at
    for alert in db.alerts_range(t_from, t_to):
        if alert.get("alert") != "40":
            continue
        trip_ts = alert["first_ts"]
        before = [r for r in rows if trip_ts - 3600 <= r["ts"] <= trip_ts]
        calls = [r for r in before if r["will_trip"] and (r["minutes_to_trip"] or 1e9) <= 20.0]
        sustained = next((r for i, r in enumerate(calls) if i + 1 < len(calls) and calls[i + 1]["ts"] - r["ts"] <= 90), None)
        actions = db.events_range(trip_ts - 3600, trip_ts, kinds=["amp_capped", "amp_restored"])
        cases.append({
            "trip_ts": trip_ts,
            "lead_min": round((trip_ts - sustained["ts"]) / 60.0, 1) if sustained else None,
            "last_forecast_c": before[-1]["steady_state_c"] if before else None,
            "controller_actions": [(round((a["ts"] - trip_ts) / 60.0, 1), a["kind"]) for a in actions],
        })
    return cases



def replay_agreement(run: bt.Run, model_row: dict, replay: thermal.ThermalParams) -> dict:
    """What the live forecast used at a session start against what the
    backtest's walk-forward replay assumed, in three parts: the parameters,
    the ambient (back-solved from the logged model-basis plateau — the
    payload names its source but not its value), and what is left."""
    payload = model_row["payload"]
    rise = _get(payload, "model.rise_ref_c")
    exponent = _get(payload, "model.current_exp") or thermal.DEFAULT_CURRENT_EXP
    current = model_row["current_a"]
    out = {
        "session_id": run.session_id, "ts": model_row["ts"],
        "logged_rise_c": rise, "replay_rise_c": replay.rise_ref_c,
        "logged_tau_min": model_row["tau_min"], "replay_tau_min": replay.tau_min,
        "logged_exp": exponent, "replay_exp": replay.current_exp,
        "source": _get(payload, "forecast.ambient_source"),
    }
    if rise is None or not current:
        return out
    logged_ambient = model_row["steady_state_c"] - rise * (current / thermal.REF_CURRENT_A) ** exponent
    replay_ambient = {"measured": run.sensor_ambient_c, "measured_car": run.sensor_ambient_c,
                      "pre_session": run.idle_ambient_c}.get(out["source"])
    out["logged_ambient_c"] = logged_ambient
    out["replay_ambient_c"] = replay_ambient
    if replay_ambient is not None:
        out["total_diff_c"] = model_row["steady_state_c"] - (replay_ambient + replay.rise_at(current))
    return out


# ---------------------------------------------------------------------------


def _stats(errors: list[float]) -> str:
    if len(errors) < MIN_PRINT_N:
        return f"{len(errors):>5}      (n < {MIN_PRINT_N}: not shown)"
    return bt._stats(errors)


def _ci(pairs: list[tuple[float, float]]) -> str:
    ci = bt.block_bootstrap_ci(pairs)
    return f"[{ci[0]:+.1f}, {ci[1]:+.1f}]" if ci else "-"


def _moment_table(runs: list[ScoredRun], title: str, with_ci: bool) -> None:
    labels = ["model", "first_traj"] + [f"traj_{m:.0f}" for m in MOMENTS_MIN]
    print(f"  {title}")
    print(f"    {'moment':<11} {'score':<10} {bt.STATS_HEADER}" + (f" {'CI':>15}" if with_ci else ""))
    for label in labels:
        moments = [(run, m) for run in runs for m in run.moments if m.label == label]
        if not moments:
            continue
        for score in [f"h{h:g}" for h in HORIZONS_MIN] + ["plat_fit", "plat_last", "plat_proj"]:
            if score.startswith("h"):
                pairs = [(m.ts, m.horizon_err[score[1:]]) for _, m in moments if score[1:] in m.horizon_err]
            else:
                key = score.split("_")[1]
                pairs = [(m.ts, m.plateau_err[key]) for _, m in moments if key in m.plateau_err]
            if not pairs:
                continue
            line = f"    {label:<11} {score:<10} {_stats([e for _, e in pairs])}"
            if with_ci and len(pairs) >= MIN_PRINT_N:
                line += f" {_ci(pairs):>15}"
            print(line)
        bound = [m for _, m in moments if m.bounded]
        under = [m.below_later_max_c for m in bound if m.below_later_max_c is not None]
        print(f"    {label:<11} {'bound':<10} {len(under)}/{len(bound)} below the later max by > {BOUND_MARGIN_C:g} C"
              + (f", median {median(under):.1f} C" if under else ""))


def report(runs: list[ScoredRun], marks: list[tuple[float, str]], agreement: list[dict],
           restart_info: dict[int, dict], cases: list[dict], counts: dict, replay: list[dict]) -> None:
    print("== Logged forecasts")
    print(f"  {counts['rows']} rows in {counts['sessions']} sessions; {counts['assigned']} fall in a steady-current run, "
          f"{counts['dropped']} do not (ramps, transitions) and are dropped")
    print(f"  {len(runs)} runs scored; error = predicted - observed, negative = optimistic")
    print("  epochs (first appearance of a payload field = the day that release went live):")
    for first, label in marks:
        print(f"    {time.strftime('%Y-%m-%d', time.localtime(first))}  {label}")
    print(f"  sessions whose parameters changed mid-session (restart / refit): "
          f"{sum(1 for v in restart_info.values() if v['param_sets'] > 1)}; with a logging gap > "
          f"{RESTART_GAP_S:g} s (pauses included): {sum(1 for v in restart_info.values() if v['gaps'])}")
    matched = [a for a in agreement if a["matched"]]
    print()
    print("== Controller agreement: the forecast each amp event acted on vs the last logged row before it")
    if agreement:
        diffs = [abs(a["diff_c"]) for a in matched if a["diff_c"] is not None]
        print(f"  {len(agreement)} events, {len(matched)} with a logged row within {EVENT_MATCH_S:g} s; "
              f"basis the same in {sum(1 for a in matched if a['basis_same'])}")
        # A different basis means the two caught different sides of a current
        # change (model at the new current vs trajectory at the old): split,
        # or the outliers read as disagreement about one forecast.
        for name, same in (("same basis", True), ("different basis", False)):
            diffs = [abs(a["diff_c"]) for a in matched if a["diff_c"] is not None and a["basis_same"] is same]
            if diffs:
                print(f"  {name:<16} |controller - logged| steady state: n {len(diffs)}, median {median(diffs):.2f} C, "
                      f"p90 {bt._pct(diffs, 0.9):.2f} C, over 1 C {sum(1 for d in diffs if d > 1) / len(diffs):.0%}")
    else:
        print("  no amp events with a forecast in the period")
    print()
    print("== Replay agreement at session starts: what the live forecast used vs the walk-forward replay")
    print("   (live minus replay, model-basis rows only: the replay's trajectory is not the live 6-min window)")
    if replay:
        for key, name in (("rise_c", "rise at 48 A"), ("tau_min", "tau"), ("exp", "current exponent"),
                          ("ambient_c", "ambient")):
            diffs = [r[f"logged_{key}"] - r[f"replay_{key}"] for r in replay
                     if r.get(f"logged_{key}") is not None and r.get(f"replay_{key}") is not None]
            if diffs:
                print(f"  {name:<18} n {len(diffs):>3}  median {median(diffs):+.2f}  "
                      f"p10 {bt._pct(diffs, 0.1):+.2f}  p90 {bt._pct(diffs, 0.9):+.2f}")
        totals = [r["total_diff_c"] for r in replay if r.get("total_diff_c") is not None]
        if totals:
            print(f"  {'plateau, total':<18} n {len(totals):>3}  median {median(totals):+.2f}  "
                  f"p10 {bt._pct(totals, 0.1):+.2f}  p90 {bt._pct(totals, 0.9):+.2f}")
        by_month: dict[str, list[float]] = {}
        for r in replay:
            if r.get("logged_rise_c") is not None:
                by_month.setdefault(time.strftime("%Y-%m", time.localtime(r["ts"])), []).append(
                    r["logged_rise_c"] - r["replay_rise_c"])
        print("  rise, live minus replay, by month: " + ", ".join(
            f"{m} {median(v):+.1f} (n {len(v)})" for m, v in sorted(by_month.items())))
    print()
    print("== Primary cell: full-rate cold starts (>= 45 A)")
    print("   h5/h10/h20 = handle at t+h predicted from the logged forecast and tau vs read; plat_* = against")
    print("   the run's plateau (fit / last minutes / own projection); bound = forecast under the run's later max")
    primary = [r for r in runs if r.kind == "cold_start" and r.current_a >= FULL_RATE_A]
    _moment_table(primary, f"all ({len(primary)} runs)", with_ci=True)
    for lo, hi in bt.SPAN_BANDS_MIN:
        name = f"run {lo:.0f}-{hi:.0f} min" if hi < 1e8 else f"run >= {lo:.0f} min"
        group = [r for r in primary if lo <= r.span_min < hi]
        if group:
            _moment_table(group, f"{name} ({len(group)} runs)", with_ci=False)
    sources = sorted({r.ambient_source or "none" for r in primary})
    if len(sources) > 1:
        for source in sources:
            group = [r for r in primary if (r.ambient_source or "none") == source]
            _moment_table(group, f"ambient {source} ({len(group)} runs)", with_ci=False)
    long_runs = [r for r in primary if r.span_min >= 60 and r.ambient_drift_c is not None]
    if long_runs:
        drifts = [r.ambient_drift_c for r in long_runs]
        print(f"  garage air across runs >= 60 min (end minus start): median {median(drifts):+.1f} C, "
              f"range {min(drifts):+.1f} to {max(drifts):+.1f} C (n {len(drifts)}): compare with the plateau misses")
        print("  above; drift this size explains that much of them (free air, not the air at the handle)")
    print()
    print("== By release epoch, 10-min horizon, split by run kind (the mix of kinds changed between epochs,")
    print("   so a pooled row would mostly measure the mix; the season changed too, so read with that in mind)")
    order = ["initial"] + [f"+{label}" for _, label in marks]
    for label in sorted({r.epoch for r in runs}, key=order.index):
        for kind, name in (("cold_start", "full-rate cold start"), ("step_down", "step-down")):
            group = [r for r in runs if r.epoch == label and r.kind == kind
                     and (kind != "cold_start" or r.current_a >= FULL_RATE_A)]
            for moment in ("model", "traj_10"):
                errors = [m.horizon_err["10"] for r in group for m in r.moments if m.label == moment and "10" in m.horizon_err]
                print(f"  {label:<46} {name:<21} {moment:<8} {_stats(errors)}")
    print()
    print("== All runs, every kind: one-sided bound (forecast under the run's later max by > "
          f"{BOUND_MARGIN_C:g} C)")
    for kind in sorted({r.kind for r in runs}):
        group = [m for r in runs if r.kind == kind for m in r.moments if m.bounded]
        under = [m.below_later_max_c for m in group if m.below_later_max_c is not None]
        print(f"  {kind:<12} {len(under)}/{len(group)} moments on warming runs"
              + (f", median {median(under):.1f} C" if under else ""))
    print()
    print("== Trips in the logged period (alert 40): lead = minutes from a sustained will_trip (mtt <= 20) to the trip")
    for case in cases:
        print(f"  {time.strftime('%Y-%m-%d %H:%M', time.localtime(case['trip_ts']))} lead {case['lead_min']} min, "
              f"last forecast {case['last_forecast_c']}, controller {case['controller_actions'] or 'none'}")
    if not cases:
        print("  none")
    print()
    print(f"== Near misses: warming runs (ending hotter than they began) whose handle climbed to {NEAR_MISS_C:g} C,")
    print("   and what each decision moment forecast")
    near = sorted((r for r in runs if r.peak_c is not None and r.peak_c >= NEAR_MISS_C), key=lambda r: r.start_ts)
    for run in near:
        forecasts = ", ".join(f"{m.label} {m.steady_state_c:.1f}" for m in run.moments)
        state = "free" if run.free else "regulated"
        print(f"  {time.strftime('%Y-%m-%d %H:%M', time.localtime(run.start_ts))} {run.kind:<10} {run.current_a:5.1f}A "
              f"{run.span_min:4.0f}min peak {run.peak_c:.1f} {state}{' capped' if run.capped_at_end else ''} | {forecasts or '-'}")
    if not near:
        print("  none")
    print()
    print("Not estimable here: will_trip precision (the controller acted on its calls), and any capped vs")
    print("uncapped comparison (it conditions on the forecast).")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--db", required=True, help="path to a wallmonitor.db (read-only)")
    parser.add_argument("--lookback-days", type=float, default=180.0)
    parser.add_argument("--observe-tau", type=float, default=3.0)
    parser.add_argument("--no-replay", action="store_true",
                        help="skip the replay comparison (it refits the whole history: minutes on a large one)")
    parser.add_argument("--json", help="also write every scored run and moment here")
    args = parser.parse_args(argv)

    db = Database(args.db)
    now = time.time()
    t_from = now - args.lookback_days * 86400
    rows = logged_rows(db, t_from, now)
    marks = epochs(rows)
    # Truth is defined with today's tau, as in the backtest, so the two share one.
    params = thermal.fit_history(db, now)
    idle_model = thermal.load_idle_offset(db)
    sessions = sorted(
        (s for s in db.sessions_range(t_from, now) if s.get("end_ts") and (s.get("charging_s") or 0) >= thermal.MIN_SEGMENT_S),
        key=lambda s: s["start_ts"],
    )
    if not args.no_replay:
        fit_days = args.lookback_days + bt.LIVE_LOOKBACK_DAYS
        all_fits = thermal.fit_sessions(db, now, lookback_days=fit_days)
        fitted_sessions = [s for s in db.sessions_range(now - fit_days * 86400, now)
                           if s.get("end_ts") and (s.get("charging_s") or 0) >= thermal.MIN_SEGMENT_S]
    replay: list[dict] = []
    by_session: dict[int, list[dict]] = {}
    for row in rows:
        if row["session_id"] is not None:
            by_session.setdefault(row["session_id"], []).append(row)

    runs: list[ScoredRun] = []
    assigned = 0
    capped_events = db.events_range(t_from, now, kinds=["amp_capped"], limit=200_000)
    capped_ts = [e["ts"] for e in capped_events]
    for sess in sessions:
        session_rows = by_session.get(sess["id"])
        if not session_rows:
            continue
        session_runs = bt.build_runs(db, sess, params, args.observe_tau, idle_model, "fit", truth_tau_min=params.tau_min)
        for run in session_runs:
            run_rows = [r for r in session_rows if in_run(r, run)]
            if not run_rows:
                continue
            assigned += len(run_rows)
            truth_last = last_truth(run, params.tau_min, args.observe_tau)
            moments = [m for label, row in pick_moments(run_rows, run)
                       if (m := score_moment(label, row, run, truth_last)) is not None]
            capped = any(run.end_ts - 60 <= ts <= run.end_ts + 120 for ts in capped_ts)
            at_end = thermal._latest_measured_ambient(db, run.end_ts)
            drift = (at_end[0] - run.sensor_ambient_c
                     if at_end is not None and run.sensor_ambient_c is not None else None)
            runs.append(ScoredRun(
                run.session_id, run.index, run.kind, run.start_ts, run.span_s / 60.0, run.current_a,
                run.free, run.tripped, capped, run.probe,
                _get(run_rows[0]["payload"], "forecast.ambient_source"), drift,
                warming_peak(run),
                epoch_of(run_rows[0]["ts"], marks), len(run_rows), moments,
            ))
            model_rows = [r for r in run_rows if r["basis"] == "model" and r["steady_state_c"] is not None]
            if run.index == 0 and model_rows and not args.no_replay:
                replay.append(replay_agreement(run, model_rows[-1],
                                               bt.params_before(all_fits, fitted_sessions, sess["start_ts"])))
    counts = {"rows": len(rows), "sessions": len(by_session), "assigned": assigned,
              "dropped": sum(len(v) for v in by_session.values()) - assigned}
    agreement = controller_agreement(db.events_range(t_from, now, kinds=["amp_capped", "amp_restored"], limit=200_000), rows)
    cases = trip_cases(db, rows, t_from, now)
    restart_info = restarts(rows)
    report(runs, marks, agreement, restart_info, cases, counts, replay)
    if args.json:
        with open(args.json, "w") as fh:
            json.dump({
                "epochs": marks, "counts": counts, "agreement": agreement, "restarts": restart_info,
                "trips": cases, "replay": replay,
                "runs": [{**{k: v for k, v in run.__dict__.items() if k != "moments"},
                          "moments": [m.__dict__ for m in run.moments]} for run in runs],
            }, fh, indent=1)
        print(f"wrote {args.json}", file=sys.stderr)
    return 0


if __name__ == "__main__":
    sys.exit(main())

# Thermal derate forecast & degradation watch

*[← back to the README](../README.md)*

## What the charger does

The Gen 3 raises alert 40 ("high temperature detected") when its plug-handle
sensor hits 65 °C, halving charge current for the rest of the session. The
handle warms along a first-order lag: an exponential approach to a plateau
set by ambient temperature plus a rise that depends on current. Everything
below is built on measuring that lag for *your* install and using it before
the trip happens.

## The model

- **Parameters are fitted per install** (`wallmonitor/thermal.py`) from your
  own recorded charging ramps: the time constant τ and the steady-state rise
  at 48 A. Defaults come from a telemetry-verified alert-40 event on one
  install and are replaced as sessions accumulate. Once fitted, the
  dashboard's model note says so when this install landed far (>30%) from
  those priors: forecasts before the first fit were governed by numbers
  that did not describe this charger, and an install with a τ well under
  the default has a standing cost — the fitter judges a charge's window
  against the default τ, so only charges of ~22 min or more at steady
  current teach the model there.
- **How rise scales with current is fitted too.** Joule heating says rise
  ∝ I², and that is the prior — but a real handle carries heat that does
  not scale with current (the charger's own electronics, cable heat soak),
  so measured plateaus fall off more gently as current drops. On one
  install a 32 A probe settled 4 °C above what I² predicted, and every
  forecast at an off-reference current inherited the error — including
  the current the amp controller was told to restore to. Once the
  free-running fits span ≥ 6 A of current, the exponent *n* in
  rise = rise₄₈ · (I/48)ⁿ is fitted by log-log regression (`current_exp`
  in `/api/thermal`, with its standard error), every fit's `rise_ref_c` is
  re-normalized with it, and the model note says so.
- **The charger is its own thermometer.** Idle, the handle sits ~1–2 °C above
  ambient (an ambient-dependent offset), so ambient can be read without any
  extra sensor. The offset model ships as a seed from one install and is
  **recalibrated to yours automatically** once a stationary ambient sensor
  has overlapped a few days of idle time; without one it stands, labelled,
  with a stated ±1.5 °C uncertainty on every proxy read. A LAN ambient
  sensor or the car's thermometer, when present, take precedence — see
  [Ambient sensing](ambient-sensors.md).

## What gets fitted: segments, not sessions

One plug-in routinely contains several distinct draws hours apart — the
vehicle's own state-of-charge top-offs, scheduled-departure preconditioning,
or a charging schedule (common with time-of-use rates or home batteries). The
charger reports no "scheduled charging" state for any of these
(telemetry-verified: with a vehicle-side schedule armed overnight it idles in
ordinary connected states until the car draws).

So the fitter works per **charging segment**: it finds each segment's opening
ramp wherever it occurs in the session and lets the quality gates decide
what teaches the model. No configuration or "monitoring mode" is needed.

One gate deserves spelling out: the steady-current window must span at
least 1.8× the install's median τ (≈ 20 min at a typical 11 min τ). Shorter
than that the plateau is never observed, and the exponential can explain
the same samples with a lower rise and a faster τ — passing every other
gate with a fine RMSE while under-reading the rise by several degrees. Such
fits are not "noisy"; they are biased low, and a few of them in a drift
baseline manufacture a degradation verdict. The span is judged against the
install's τ, not the fit's own, so a truncated segment cannot vouch for
itself.

The unit of thermal analysis is the **load window** — the stretch where
current actually flows.

## Free-running windows, and the ones the charger wrote

The other way a plateau can be fictitious is that something chose it. The
fitter's steady-current band is 10 % of the reference current, which is wide
enough to hide a substantial reduction: 48.6 A trimmed to 44.7 A never
leaves it. The ramp then flattens *because the current fell*, and the
exponential reads that flattening as the plateau — a lower rise paired with
a faster τ, clearing every other gate with an excellent RMSE.

Who moved the current matters less than that it moved. On one install it was
mostly the monitor's own doing: the optional [amp
controller](amp-control.md) caps on this model's forecast, 285 times in a
month, and the vehicle tapers on its own besides. The charger's *internal*
foldback — the one alert 40 raises, counted by lifetime `thermal_foldbacks`
— had not fired once in the same period. So this is first of all a feedback
loop: the forecast caps the current, the cap contaminates the fit, the fit
feeds the forecast.

The bias is not random either. The controller caps sooner in a hot garage,
so the under-read arrives and leaves with the weather. Measured on that
install: windows whose current sagged fitted a median +33.3 °C rise where
the same charger's steady windows fitted +37.2 °C.

So every fit records `current_sag_a` — how far current fell from the head
of the window to its tail, compared by quarter-medians — and
`free_plateau`, true when that sag stayed inside 1.5 % of the window's
current. On the install above the two populations did not overlap: steady
windows sagged ≤ 0.6 %, regulated ones ≥ 3.9 %.

Regulated fits still describe what the handle actually did, so the
forecast keeps them. The degradation watch cannot use them at all.

## Ambient is a bracket, not a point

A single start-of-window ambient silently assumes the weather held still for
the whole charge, and a baseline recorded in one season would then bias
every comparison that follows. Instead each window's ambient is read at
both ends:

- **At the start**, from the flat idle stretch before the window. When a
  segment starts on a still-warm handle — a stop/resume, a post-derate
  resume — there is no idle stretch, so ambient comes from the previous
  charge's **cool-down tail**, extrapolated to its asymptote at the install's
  fitted τ. That keeps exactly the hardest-working segments from being the
  ones excluded from degradation tracking.
- **At the end**, from the charge's own cool-down tail.

When both ends read, the fit is **de-trended** against the ambient ramp
between them: a garage that warms 3 °C during an afternoon charge (or cools
overnight) is measured and removed instead of masquerading as connector
resistance. Fits that could only read one end fall back to the point
ambient and say so (`ambient_source` on every fit in `/api/thermal`).

## The live forecast

The Live page answers a different question depending on state:

- **While charging** — whether and when the current session will derate,
  from the handle's live trajectory.
- **While idle** — the estimated ambient, and whether a full-rate charge
  started now would trip.
- **When a derate is coming** — the highest vehicle charge-current cap that
  stays under the limit. A steady capped rate charges faster than full rate
  folding back to 50 %; the optional [amp controller](amp-control.md) can
  apply that cap automatically.
- **During cool-down** — after a current cut or a derate, the forecast
  reports the true lower equilibrium the handle is settling toward
  ("recovering", not "tripping").

When a mid-session current change resets the live trajectory window, or
sessions run back-to-back with no idle gap to read ambient from, the
forecast bridges with ambient inferred from the newest steady run still in
the buffer instead of going dark.

Each trajectory projection also reports its own standard error
(`steady_state_se_c`) — wide early in a window, tight near the plateau —
which is what the [amp controller](amp-control.md)'s confidence guard
weighs margins against. Every 30 s tick is recorded, so the session page
can show in hindsight what was predicted against what the handle did. The line is labelled *predicted
plateau (if this current holds)* for a reason: it is the asymptote at the
present current, not where a six-minute top-off will stop — see the faint
model-only ticks before trajectory data exists.

**Field-validated live:** steering the vehicle's charge current down on the
forecast's advice kept a session 0.7 °C under the trip point, and in a
deliberate full-rate test the trajectory forecast predicted the actual
alert-40 raise to within seconds.

`/api/thermal` returns the fitted model, the live forecast, every
per-segment fit, and the drift verdict.

## Measuring the forecast

Every change to the model is judged against the whole recorded history, not
against the incident that prompted it:

```bash
uv run python contrib/backtest_forecast.py --db /path/to/wallmonitor.db
```

The tool splits every session into steady-current runs, takes the plateau
each long-enough run actually reached as truth (an exponential fitted over
the whole run, or with `--truth last` the handle's own final minutes — the
two bracket the answer), and scores two things against it: the live
forecast tick by tick as the current holds, and — at every current change
and session start — the plateau that would have been predicted at the new
current from each ambient on offer under each current law. Errors are
predicted minus actual; negative is optimistic, the direction that trips
the charger.

Each session is scored **walk-forward**: with the parameters the live
service would have had when it started under today's code, fitted from the
newest 40 sessions that had finished by then. That replays today's fitter
over the past, not what the service actually forecast then. (`--params leave-one-out` keeps the older scoring, which
used every other session's fits, later ones included; see
[below](#an-ambient-term-tested-twice-and-rejected) for what that did.)
Every observed truth also carries its **window plateau**, a plain
exponential over only the ~30 minutes the model's fitter sees, so the
closing summary can split each full-rate cold-start error roughly into
*model − window* (mostly the parameters) and *window − truth* (the handle
kept warming after the window, or the garage did). A long run that a single
exponential can't fit takes its last minutes as truth, rather than being
demoted to a proxy, since those are the runs with the most slow warming.
The summary is reported by month, air band and run length, with the
parameters each stratum was scored with, a week-block bootstrap interval
on the bias, and a constant-offset baseline learned from the newest
earlier truths of the same kind: the acceptance criteria below are read
off it.

**The history is not a neutral sample, and the tool has to say so.** The
current and the ambient a run happened at were chosen by the controller
and by the charger, on the strength of this same model, and that
contaminates the truths three ways. The charger trims current as the
handle nears the trip point and then *holds* it there, so a run whose
current sagged has a plateau that is a setpoint, not an equilibrium —
those are excluded and counted (20 of the 52 long-enough runs on one
install). A run whose true plateau lay above the trip point tripped,
folded back and ended before it could become truth — so the clean tables
censor exactly the optimistic errors that matter, and every run that
tripped is listed instead with what each method predicted for it. And
because the controller caps on hot days, *hot* and *low current* arrive
together in the data, so an ambient effect and a current-law error wear
the same signature.

The correction for the censoring is to score every free-running run that
was cut short — capped, tripped, or simply ended after at least one time
constant — against **its own trajectory projection**, with the
projection's standard error reported alongside. The projection needs no
ambient and no current law, so it is an independent reading of where the
run was heading, and the hot-day full-rate population lives almost
entirely in that table.

What it showed, once corrected, on 74 sessions: the first pass — clean
truths only — read the model-basis forecast as optimistic by 3–4 °C, worst
on hot days, and an ambient term fitted to that would have "fixed" it. The
de-censored pass reversed the finding. At full-rate cold starts, hot days
included, the model is **unbiased** (+0.3 °C median from the sensor,
|median| 0.7, none optimistic by more than 2 °C; +0.7 from the idle
proxy over 18 runs). The optimism is a **history effect**: a step-down
right after a hot full-rate run reads 2.8–3.6 °C optimistic from the
sensor, because the cable and connector are still heat-soaked from the
run before, and the previous run's trajectory-implied ambient — which
carries that state — cuts it to 0.7–1.4 °C. That is why caps are worked
from the implied ambient and restores from the sensor, and why the
[degradation watch](#the-confounder-the-fits-cant-remove) reads an
"ambient coefficient" on an install whose hot days are also its
heaviest-charging days. A model with a second, slow time constant for the
cable would carry the effect properly; it needs designed data — probes at
one current with a cold cable and a warm one — not more of the history.

The fitted current exponent beat the I² prior in every de-censored cell
below 48 A, and the whole-run τ ran 1–2 min longer than the 30-minute fit
windows', which is where the mature trajectory's residual 1 °C comes
from.

### An ambient term, tested twice and rejected

The obvious fix for a forecast that runs hot on warm days is a term in the
rise law for air temperature:
`rise(I, a) = rise_ref · (I/48)^n + k · (a − 25)`. It was built in
September on the first, censored pass (k = 0.25 ± 0.13 °C per °C) and
parked when the de-censored pass above found no air effect at full-rate
cold starts.

Re-run on 175 sessions in December, the backtest showed cold starts
optimistic by a median 3.6 °C, worsening by about 0.24 °C per °C of air,
which looked like the term was justified after all. An independent review
of that run took it apart. What it found:

- **The backtest is not walk-forward.** Each session is scored with
  parameters fitted from every other session, later ones included, so
  August through October were scored with a model learned mostly from
  November. A rough walk-forward rescore cut the median cold-start error
  from about −3.5 °C to about −0.6 °C.
- **The truth outlasts the model.** The model learns from roughly the
  first 30 minutes of a run, but truth is a fit to the whole run, which
  keeps creeping up. On the same cold starts, the 30-minute plateau reads a
  median 1.5 °C below the whole-run truth, and 3.4 °C below it beyond
  90 minutes. That is a second, slower warming mode, not air temperature.
- **No air effect at fixed current.** At 45 A and above, the air slope is
  0 to −0.3 °C per °C, inseparable from date (air and date correlate at
  r = −0.79). It even changes sign from month to month.
- **The cut-short runs are biased too.** Their trajectory projection
  under-reads the eventual plateau more on cool days (about 3 °C at 10 °C,
  about 0 at 30 °C), which by itself produces part of the apparent slope.
  So the air effect didn't actually survive the de-censoring.
- **A constant offset beats the term out of sample.** In leave-one-week-out
  scoring at full rate, an offset alone cut the median bias from −2.9 °C to
  −0.1 °C. Adding k · air made it worse (−1.2 °C).

What the data does support is in-session history:

- long runs that keep climbing past 30 minutes;
- warm-cable probes running 3–6 °C hotter than cold-cable ones at the same
  current;
- the forecast optimistic on long, cool-air runs when scored against the
  handle's own final minutes.

The hot regime is barely observed. Of 44 first runs above 28 °C air, only
12 could be scored, and the trips of the first weeks have no sensor
reading.

So the ambient term is not adopted. The candidate model is a second, slower
time constant. Before any model change:

1. The backtest needs walk-forward scoring, and needs to report the
   30-minute plateau beside both truths.
2. The probes need to be paired: cold and warm cable at the same current,
   within 48 h and 3 °C of air, after a fixed pre-heat, held at least an
   hour, about five pairs per current.

A change then has to show:

- median bias within ±1 °C in every air band and every month;
- no more than 30 % of runs optimistic by more than 2 °C;
- better out-of-sample accuracy than a constant offset;
- nothing worse on tripped runs or step-downs.

### What walk-forward scoring showed

Re-scored walk-forward on the same install (December, full-rate cold
starts, with the long runs kept as truth, and the air sensor read as the
live forecast reads it: its newest sample, a median 0.7 °C cooler than the
smoothed median an earlier run used), and checked by the same independent
review:

- **Leave-one-out flattered the warm months.** It scored August to October
  with parameters learned mostly in November. On an earlier run (before
  long runs were kept as truth) that read −3.4 °C before November where
  walk-forward read about 0; leave-one-out has not been rerun since. On
  the final walk-forward run the median is −1.6 °C before November (23
  runs) and −4.0 °C from November (22 runs, 9 of them an hour or more).
  The learned rise at 48 A stepped from about 36 °C to about 31 °C in
  early November. A model trained on the previous, warmer month errs on
  the safe side in a cooling season, so this lag will run the other way
  in a warming one.
- **The deployed forecast does not meet its own criteria.** Over 45 runs
  the median is −2.5 °C, but the 95 % interval (−4.2 to +0.4) includes
  zero, so the failure is in the strata: November, runs over 45 minutes,
  and every air band.
- **The error grows with run length**, and the growth is after the window:

  | Run length | Runs | Error | Model − window | Window − truth |
  |---|---|---|---|---|
  | under 45 min | 23 | −1.2 °C | +0.7 | −1.0 |
  | 45–60 min | 9 | −3.9 °C | −1.8 | −2.0 |
  | an hour or more | 13 | −5.4 °C | +0.7 | −3.9 |

  The error grows the same way within November alone, at one rise of
  about 31 °C: −1.6, −2.1 and −4.2 °C (7, 5 and 9 runs). Model − window
  shows no trend. A constant offset leaves long runs about 2.6 °C
  optimistic. This is consistent with a slow second mode. The garage air
  did not drift enough to explain it: across the 17 logged runs of an
  hour or more, 16 moved within ±1.1 °C between start and end and one
  +3.5 °C, against misses of 2–9 °C. The sensor reads the garage's free
  air, not the air at the handle, and no long run happened in warm air,
  so the cause is still not isolated.
- **The air effect and warm-weather safety are unresolved.** The warmest
  third of runs (air ≥ 20.8 °C) reads about 3 °C optimistic, against about
  1.3 °C for the other two. On an earlier run the air slope within each
  parameter regime was about −0.15 to −0.23 °C per °C, with three hot
  September evenings looking like a sensor problem; air and date move
  together. July, when most trips happened, has no sensor readings and
  cannot be scored.

### What the logged forecasts showed

The backtest replays today's code. `contrib/score_logged_forecasts.py`
scores what actually ran: the forecasts the poller logged every 30 s while
charging, about 20,000 from 8 August to 2 December, with whatever code and
parameters were live that day.

- **For the 80 % of controller actions that can be compared, the log is
  what the controller saw.** Of 504 cap and restore events, 405 have a
  logged row in the 30 s before them on the same basis, and their steady
  states agree to a median 0.1 °C (1 % over 1 °C). 34 differ in basis,
  where the two caught opposite sides of a current change, and 65 have no
  logged row before them. Only the steady state is compared.
- **The replay describes the live parameters from 14 September on.** Before
  that release the live exponent was the I² prior, against a fitted one in
  the replay, and the live rise ran 1.5 °C higher. At session starts the
  live and replay plateaus differ by a median −0.1 °C, but by more than
  1 °C in 46 of 143 starts and more than 2 °C in 14.
- **At the start of a full-rate charge the forecast tracks the next 20
  minutes on the median**: the handle 5, 10 and 20 minutes ahead predicted
  to −0.1, +0.4 and −0.1 °C, though 1 run in 10 misses the 20-minute
  reading by more than 4 °C, and 20 hot starts capped within 4 minutes
  have no score. Against where long runs end up it is 5.4 °C low (12 runs,
  all late September to November).
- **Mid-charge forecasts under-read what comes next.** At 10 and 20
  minutes into a run, the handle 20 minutes ahead was predicted about
  2 °C too low (about half the time by more than 2 °C). In every one of
  17 full-rate runs of an hour or more, the forecasts at 10 and 20 minutes
  sat below a temperature the handle later reached, by a median 4.6–5.4 °C.
  That check needs no model of the plateau: a warming handle approaches
  its plateau from below.
- **The single-tau shape is wrong both ways.** The first trajectory forecast
  (~2 minutes in) over-reads the next 20 minutes by about 3–4 °C, yet is
  the closest of all to where long runs end. Early it projects too high;
  later too low.
- **The step-down forecast's short-horizon bias moved with the 14 September
  release**: the model forecast at a step-down predicted the next 10
  minutes about 4–5 °C too low before it (11 and 8 runs) and about 1 °C
  too high after (13 runs, still 15 % optimistic by more than 2 °C). The
  earlier runs were all August-to-mid-September heat, so season moved too.
  The plateau error at step-downs remains: today's code, replayed, is
  about 4 °C optimistic there. At full-rate cold starts there was no
  comparable change.
- **Near misses were mostly step-downs.** In the warming step-downs that
  climbed to 62–64.6 °C after a full-rate stretch, the model forecast at
  the step had read 52–58 °C: the heat already in the cable, which a
  single time constant does not carry.
- **No trip since logging began.** 45 warming runs came within 3 °C of the
  trip point (22 in August, 17 in September, 6 in October, none since
  16 October). Will-trip precision cannot be measured: the controller
  acted on its own calls.

Next:

1. Long cold probes at 40 A, held 75 minutes (see
   [amp control](amp-control.md#long-cold-probes-measuring-the-slow-mode)),
   with full-rate cold starts truncated to 75 minutes as the comparison.
   Per run: the excess of the last minutes over the window plateau, with
   air drift and the handle's start offset under 1 °C. Abandoned probes are
   analysed truncated rather than dropped.
   `contrib/analyse_long_probes.py` applies this and the first two criteria
   below.
2. Build a second, slower time constant only if all three hold:
   - the 40 A excess is at least 2 °C, with an interval that excludes zero;
   - the 40 A / 48 A ratio is consistent with the current law;
   - the two-mode model, scored walk-forward, brings runs of an hour or
     more from −5.4 °C to within ±1.5 °C, doesn't hurt runs under 45
     minutes, and beats a run-length offset.

   Otherwise, ship the offset or a margin.

   *Amended 2026-12-21, before any probe was analysed.* How the second
   criterion is read, and when either verdict counts:
   - The ratio is taken on the slow mode's warming rate, not the excess:
     the handle's rate net of air over minutes 60–75 from the start of
     charging, less what the single-mode model (the install's τ and rise,
     from each run's own start) leaves of the fast mode. On synthetic
     histories built on I², the excess ratio read low (0.57–0.64 against
     0.68), because the free-τ window fit absorbs a different share of the
     slow mode at each current.
   - "Consistent with the current law" means the ratio's 95 % interval
     overlaps the band between the install's fitted exponent (± 2 SE) and
     the I² prior, **and** lies below 1.0: a slow warming that ignores the
     current must not pass. An interval that misses the band fails.
     Anything else is inconclusive: wait for more probes. A fast-mode
     remainder over a quarter of either group's rate is inconclusive too,
     but that is the install's τ, not the sample: more probes won't move
     it. Once the verdicts are no longer provisional it counts as the law
     not shown, so ship the offset or a margin. The first run past the
     provisional counts decides; a later run does not reopen it.
   - Both verdicts are provisional below 8 qualifying probes, and the
     law's also below 5 full-rate runs with a late rate. A FAIL on the
     excess at 8 probes stands without them. The excess interval is a
     t-interval.
   - A PASS separates a law like heating from one that ignores the
     current. 40 A against 48 A cannot rule out a weaker law, such as a
     linear one. The fitted exponent the band rests on comes partly from
     the probes' own windows.
   - A FAIL on the excess means the model's window does not fall short by
     2 °C, not that the handle stops warming: the free-τ fit absorbs part
     of any slow mode. The tool prints the rise's growth past the window
     beside it.

## Degradation watch

The same per-segment fits feed a trend. Rising heat at unchanged current
means added resistance — a loose lug, a degrading contact — and the Alerts
page charts the fitted-rise trend with a verdict. **The trend is context:
it does not raise an alert or push.** What does push is a one-session check,
below.

### The cool-air check: what does push

The question worth a phone buzz is whether the handle contacts, cable or
charge port have degraded far enough to matter. The limits that define
"matter":

- the contact pins: 90 °C at 40 °C ambient under IEC 62196-1, and 100 °C
  under SAE J3400 (both as summarised in INL's 2025 ChargeX thermal
  evaluation); 105 °C in Tesla's NACS technical specification;
- the grip: 60 °C for a grasped plastic surface (UL 2252, the adapter
  standard; an SAE recommended practice gives the same figure for a coupler
  at 40 °C ambient);
- the charger's own handle-sensor cutoff (alert 40 at 65 °C), with a
  regulation ceiling a little below it.

The handle sensor reads cooler than the pins, so the cutoff is the
firmware's conservative stand-in for those limits. On the reference
install a healthy connection at full rate settles about 38 °C over garage
air, so it reaches the ~62 °C ceiling only in air above about 24 °C. Extra
heat at the handle moves that onset down one for one, and about +10 °C of
it makes throttling routine from spring to autumn. That is the failure
level.

So when the connection runs into the ceiling **while the garage is 14 °C or
less**, one plug-in session is enough to say something is wrong. The air is
a stationary sensor's reading at the moment each sign appears; without such
a sensor there is no verdict. The signs:

- the handle holds 62 °C or more for two minutes of unbroken polling; or
- the amp controller cuts the current for heat (its calibration probes and
  step-ups excepted). The controller acts before the derate forecast would
  warn, and its caps are not pushed, so without this check an overheating
  connection would be throttled silently.

The monitor pushes once per plug-in session at high priority
(`cool_air_heat`), and a restart does not push it again. Alert 40 raised in
air that cool carries the same advice on its own push rather than a second
one; if the hold fired first, both arrive.

The thresholds are fixed, not scaled by an install's fitted rise: an
install that runs much hotter when healthy would need them moved. Above
14 °C a healthy connection can reach the ceiling, so the check is quiet
from roughly late spring to early autumn, and there the charger's own
cutoff is the protection. On the reference install the handle held 62 °C
for two minutes in 46 summer charges, so the hold does fire on real
regulation; none of the charges from August to December did so, or was
capped for heat, with the garage at 14 °C or less.

The check does not see a slow drift until it reaches the failure level,
and nothing in the telemetry sees one sooner. A periodic look at the
handle, cable and charge port covers what it cannot.

### Why the trend does not alert

Over months on one install the trend resolved only ±5–8 °C, because a
garage cools through autumn just as time passes, and its delta moved
by 1.6 °C with how charge current was modelled. That is wider than the
change worth warning about, and its pushes were false alarms: the owner
inspected and found nothing. It stays as context. A rise that keeps
climbing is still worth a look, and the sections below say how to read it.

### What it estimates, and why not a median split

The watch **regresses fitted rise on time** across the whole comparable
history, holding ambient and charge current, and reads the *time*
coefficient. The reported Δ is that slope times the observed span.

It did once compare a recent median against a baseline median, and that
asks the wrong question. "Are the last few fits higher?" is answered for
you by anything that moved with the calendar: a garage that cooled between
the two halves, or a vehicle capped to a lower current whose (48/I)ⁿ
normalization then lifts every recent fit at once. On one install the
split reported **+7.2 °C with a 95 % CI of [5.4, 9.1]** — "statistically
confirmed" — for a connector whose rise, regressed on time with ambient and
current held, was moving +0.01 ± 0.04 °C/day. The confidence was real. It
was confidence in the wrong estimand.

Regression fixes three things at once:

- **Confounders become covariates.** Ambient and charge current are
  adjusted for instead of assumed away, and each one's coefficient is
  reported so you can see what it was worth.
- **Every fit counts.** The estimate uses the whole history rather than
  three fits against a handful, which is where the precision comes from.
- **Unseparable confounds declare themselves.** When a covariate cannot be
  told apart from the calendar — a current cap applied once and kept is
  nearly collinear with time — the collinearity inflates the slope's
  standard error and the verdict declines to confirm. That is the honest
  outcome, and it is reached automatically rather than by a rule someone
  had to anticipate.

A covariate earns a column only when the history actually moved in it
(≥ 3 °C of ambient, ≥ 2 A of current); below that it buys nothing and
spends a degree of freedom. `/api/thermal` reports which columns were used
(`covariates`), each coefficient, the residual scatter, and any covariate
that correlated with time past 0.8 (`collinear_with_time`).

### What counts as drift

A confirmed verdict needs the change to be **material** (≥ 2.5 °C — a confirmed
0.3 °C increase is real but not worth an inspection), **confirmed** — the
slope's 95 % confidence interval, at a small-sample Student-t multiplier,
must clear zero — and **soundly measured** (see the ambient confound
below). The effective threshold is the larger of the floor and what this
install's own scatter demands, and the dashboard shows which one is
binding. A noisy install must show more before the watch confirms; a quiet
one, less.

A change past the floor that fails either of the other two tests is a
**lead**. More sessions either confirm it or dissolve it. Neither verdict
is pushed.

### What it compares

- **Every session in the lookback.** The forecast learns from the newest
  40 sessions; the watch does not. A count window makes the baseline
  whatever happened ~40 charges ago. On one install a single odd week at
  that edge read as +8 °C of "confirmed" drift, while the 80 days since
  the verified anchor were flat (−0.04 °C).
- **Only free-running fits.** Windows the charger was regulating are
  excluded outright — their plateau is a setpoint, not an equilibrium.
  `regulated_n` says how many sat out, and the Alerts page says so too,
  because a verdict resting on four fits should not look like one resting
  on twelve.
- **Only sessions near the install's usual charge current** — the median
  across its whole comparable history, not its newest few fits. The
  regression holds current, so a cap is something to adjust for rather than
  chase, and a stable band cannot be inverted by the occasional
  off-current charge (a monthly calibration probe is exactly such a charge:
  at "newest three", two of them landing together made the *probe* current
  typical and pooled the operating current out of its own comparison).
- **Pooled across a wide current band when the fits are clean.**
  Ambient-bracketed fits join from a wider band, and the regression's own
  current term then *adjusts* them: residual error in the current
  normalization lands on that coefficient instead of masquerading as a
  trend. On the install above, under the I² prior, that coefficient read
  −0.99 °C per amp, which is the whole of the phantom +7.2 °C — and is
  what the fitted exponent now removes at the source. The band is wide enough on purpose to admit a
  [calibration probe](amp-control.md#the-calibration-probe).
- **Never only stale sessions.** If none of the newest few free-running
  charges make it into the comparison, the install has moved to a current
  the band excludes and the watch reports nothing rather than a verdict
  about a way it no longer charges.
  As charges at the new current accumulate they become the median and the
  band follows them.

### How sure it is

The verdict **carries its own uncertainty**: per-side spread (MAD) and a
small-sample Student-t ~95 % confidence interval on the delta, with a
separate `confident` flag. The threshold is a tripwire; the dashboard
distinguishes "statistically confirmed" from "a lead from a four-fit
baseline".

### What it compares against

A baseline is only as meaningful as the hardware behind it. The
**verified-baseline anchor** (button on the Alerts page, or
`POST /api/thermal/baseline-anchor`) excludes all fits recorded before a
hardware inspection: from then on the comparison means "vs verified
healthy", not "vs the first charges the monitor happened to see".

### The confounder the fits can't remove

The premise of `rise_ref` is that subtracting ambient leaves a number that
depends on the connector and not on the weather. The watch checks that
premise instead of assuming it: the regression's **ambient coefficient**
is how much rise still moves per degree of garage air after the
subtraction. A healthy install reads flat.

An install reading materially non-zero (≥ 0.3 °C/°C, resolved well enough
to be sure of the sign) has something in the measurement that the model
does not carry, and the watch says so and **caps its verdict at a lead**
until the cause is found. Adjusting for a confounder is not the same as
understanding it.

The **rise-vs-ambient scatter** on the same page shows the shape:

- a cloud **sloping upward with ambient** exposes an environment effect
  the model does not carry. Heat soak was the first suspect, and on one
  install it was ruled out ([below](#what-the-air-slope-turned-out-not-to-be));
- a cloud **sloping downward** is the signature of a handle held at a
  fixed temperature by something — most often charger regulation that the
  free-plateau gate did not catch, since a hotter garage means the trim
  starts sooner;
- an **elevated-but-flat** cloud is the genuine added-resistance signature.

### What the air slope turned out not to be

By December 2026, one install's watch had sat at a lead for months, with
rise climbing about +0.33 °C per °C of garage air. That was measured
within single weeks at full current, so it was not the calendar.

It is not the same quantity as the forecast's "no air effect at fixed
current" ([An ambient term, tested twice and
rejected](#an-ambient-term-tested-twice-and-rejected)). That slope is the
whole-run plateau of cold starts, pooled across months, where air and date
move together and cannot be told apart. This one is the watch's
window-plateau rise, compared only within single weeks. Whether the two
differ because of what they measure, or because one of them is the
artefact, is not settled.

Each candidate explanation was tested against its own data:

- **Not the sensor's siting.** At idle, the handle tracks the sensor day to
  day: the idle offset against air is −0.014 °C/°C on daily means, and the
  monthly means sit at 1.6–1.8 °C from 28 °C air down to 8 °C. The fitted
  idle slope (−0.124) is mostly the handle lagging diurnal swings, so it
  bites only on proxy-tier fits.
- **Not heat soak.** Hours since the previous charge, the previous
  charges' I² dose, and the garage's last 6/24/72 h of air all leave the
  slope where it is.
- **Probably not the fit's window.** On runs over an hour, the window
  plateau's shortfall from the end of the run moves −0.05 to −0.12 per °C.
  That could account for up to about +0.1 of the slope; it is not
  resolved.
- **Not storms, rain, sun or wind.** Joined to a nearby weather station's
  hourly reports and to the household PV output as a sunshine meter, no
  weather measure explains it. Removing every rain- or thunder-day charge
  makes it larger. Too few charges fell near thunder to say whether a
  storm itself moves a reading.
- **Not the car,** as far as its logs show. Drive history, state of charge
  and the car's own thermometers all failed; battery conditioning isn't
  logged, so it remains untested.
- **Not a door left open.** Neither air choppiness nor humidity swings during
  the window explain anything.

Copper's temperature coefficient, net of radiation, predicts about 0 to
+0.13, and the fit's window perhaps up to +0.1 more, so at least 0.1 and
more likely 0.2 or more is still unexplained. Two shapes matter for any rule
built on it:

- **The hot end.** Every charge in air of 30 °C or more read below the line,
  one by 11 °C, so a straight line in air is the wrong shape there.
- **The specification dependence.** The watch's delta moved between −0.2
  and −1.8 °C depending on how current was modelled.

### Leads left open

The same search turned up two leads, and a variant of one, that it could
neither explain nor tell from chance:

- **Barometric pressure,** about −0.16 °C per hPa within weeks. That is
  roughly ten times what thinner air could do, and four charges carry most
  of it.
- **Pressure a day earlier,** which predicted better than concurrent
  pressure. It is a variant of the first lead, not an independent one.
- **Grid voltage,** about +0.6 °C/V. This one turned up while looking for
  something else.

They are recorded, not pursued. Searching further on the same charges
would mostly turn up more patterns of the same kind, with no way to tell
them from chance. A fresh-data retest would need a year or more of
full-current charges at one or two a week.

The consequence, stated plainly: while the cause is unknown, an install
with a slope like this one (0.33, past the 0.3 confound threshold) keeps
the watch's verdict capped at a lead. Finding the cause is what would lift
that cap, but the watch's resolution on such an install (±5–8 °C over months on this one) is
coarser than the change worth warning about, so the retest is not worth
its year. Garage pressure is logged where the sensor reports it, and grid
voltage always, so the question stays open at no cost.

### What the watch cannot do, and what to charge to fix it

Everything above measures a plateau the charger allowed. On an install
where full-rate charging always ends in foldback, the only free-running
windows are the low-current ones, and the watch is judging a handful of
fits at a current the install rarely uses.

The fix is a **fixed-condition probe**: once a month, charge at a current
low enough to run unregulated end to end (well under whatever first trims
it), for at least 3 τ. That yields a plateau nobody imposed, at a
repeatable operating point, and comparing those month over month is a
degradation test with no extrapolation in it at all. A single such charge
is worth more to this watch than several at full rate. It also breaks the
collinearity between charge current and the calendar, which is the one
thing that stops the regression from separating a cap from a trend.

The [amp controller](amp-control.md#the-calibration-probe) automates it —
`--probe-amps 32` — because the component that moves charge current is the
one that can hold it still on purpose. Without the controller, setting the
vehicle's charge limit by hand once a month does the same job. A [probe
plan](amp-control.md#a-probe-plan) — two currents, each with a cold cable
and a warm one — is the designed experiment the
[backtest](#measuring-the-forecast) asked for.

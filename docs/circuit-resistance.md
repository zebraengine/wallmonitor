# Circuit resistance

wallmonitor measures the electrical resistance between the Wall Connector
and the utility transformer once per charge, from data the charger already
reports, with no extra hardware. A termination that loosens anywhere on that
path (a breaker, panel or subpanel lugs, feeder or branch wiring, and most
likely the charger's own supply terminals) adds resistance, and that
resistance is what makes it heat. The handle's temperature sensor can't see heat at a panel; this
measurement sees the resistance behind it.

## How it's measured

When a charge starts, the vehicle ramps its current from about 0 A to the
charging rate over roughly half a minute, and the charger reports its grid
voltage every few seconds while it does. The voltage sags in proportion to the
current:

```
V = V_open - Z × I
```

`Z` is the resistance of everything between the charger's voltage sense
point and the transformer: most likely the charger's supply terminals (the
sense point is inside the unit), the branch circuit and its breaker, any
feeder and subpanel in between (with the terminations at both panels), the
service conductors and the transformer itself. Fitting a line to the
voltage and current pairs of one ramp (a dozen or so) gives `Z`.

Utility voltage mostly wanders over minutes, more slowly than a ramp lasts,
so each ramp is its own reference. No meter at the panel is needed.

A ramp is fitted only when it holds at least 5 samples spanning at least
10 A of current. Every contactor close is a ramp, so a session that pauses
and resumes contributes several.

A household load switching on mid-ramp (a compressor starting, say) shifts
the voltage and bends the line, and **most such ramps are not caught**. In
simulation, a 1 V step halfway up a ramp reads 145 mΩ on a true 113 mΩ, with
a scatter about the line (0.23 V) no different from a clean ramp's. The
trend drops only ramps scattered more than twice the install's typical
scatter in volts, which catches gross cases (on one install, none of 499
ramps). What protects the trend from the rest is that it compares medians
per charge and asks for a consistent change over two weeks of charges.

The gate is on scatter in volts rather than on R² on purpose. R² grows with
the size of the sag, so on a small ramp only the ramps that noise happened
to steepen pass an R² gate, and the survivors read high. On one install,
ramps of 10–20 A read a median of 111 mΩ ungated and 119 mΩ under
R² ≥ 0.95, against 113 mΩ for full-current ramps.

### What it doesn't see, and what it can't say

- **The handle and the cable** are downstream of the voltage sense point.
  The [degradation watch](thermal-model.md#degradation-watch) covers those
  through heat rise. The two are complementary.
- **Neutral and ground terminations.** A 240 V charger draws no neutral
  current, so a loose neutral or ground adds nothing to `Z`.
- **Where.** `Z` is one number for the whole path. It says *that*
  resistance changed, not *where*. A utility-side change (a transformer
  swap, service work) moves it too.
- **The absolute value is uncalibrated.** The sense point is inferred, not
  documented, and `V_open` is the fitted intercept rather than a measured
  open-circuit voltage: the charger's reading shifts by up to a volt as the
  contactor closes at near-zero current. Treat the absolute figure as good
  to perhaps ±15–20 %. The trend compares the install against itself, so
  that offset cancels.
- **Three-phase installs are untested.** The fit runs on them, but what
  `grid_v` means there, and whether a fault on one phase shows in it, is
  not established. The description below is for split-phase.

## The trend

The Alerts page charts one point per charge: the median of the charge's
ramps. Ramps from one charge share their conditions, so counting them
separately would overstate how sure the trend is. Only charges at the
install's usual current are compared, held against ambient where a sensor
allows, and only since the verified-baseline anchor, the same anchor the
heat-rise watch uses.

### What counts as a rise

A **rise** is called by a **step check**: the charges of the 14 days up to
the latest charge against the first 30 days of charges after the anchor,
"verified healthy". The window ends at the latest charge rather than today,
so a rise stays on the page while the car is away.
It is called when:

- the step reaches the materiality floor;
- its interval of ±3 standard errors clears zero;
- there are at least 5 charges in the last 14 days;
- and the same holds on the history as it stood one and two charges
  earlier.

The **floor** is the resistance that dissipates 7 W at one termination at
the install's usual current: about 3 mΩ at 48 A, 27 mΩ at 16 A. A fault is
worth an inspection for the heat it makes. The floor is not a share of the
circuit's resistance: a failing termination adds the same milliohms at the
end of a 5 m run or a 50 m feeder, so a long run must not raise the bar.

The baseline is frozen, not rolling: the page fits ramps back to the
anchor however long ago it was set. A rolling baseline lets a fault that
persists migrate into it and quietly un-flag itself. **Without an anchor**
the baseline is the first 30 days of the last year of history, which does
roll forward, so set one after an inspection.

### The slope is context, not a verdict

A **slope** over the whole history is reported too. A slope or step past
the floor that isn't confirmed is a **lead**. The slope alone never calls a
rise. Any seasonal misfit bends a long slope, for example a basement or
buried run that follows a temperature the air sensor doesn't see.

A falling trend is reported, but it is not a fault.

### Holding the season

Copper's and aluminium's resistance both rise about 0.4 % per °C, so the
checks hold resistance against ambient. That needs an
[ambient sensor](ambient-sensors.md) covering at least 80 % of the charges
across at least 4 °C. Three limits apply:

- **The correction is partial.** The sensor tracks the conductors near it.
  Conductors elsewhere follow other temperatures, and buried ones lag the
  seasons by weeks.
- **Without a sensor, the verdict stops at lead.** A spring warming into
  summer clears the floor on its own, so the page says so rather than
  calling it a fault.
- **A negative ambient coefficient** is unphysical, but a real change that
  overlaps the season can produce one. Then a rise is called only if it
  holds at both ends of the physically possible range: no ambient effect,
  and the whole circuit following air temperature.

The step check fits its ambient coefficient on the baseline and the recent
charges only. That keeps a fault in the history between them from biasing
it. The cost: when the last two weeks sit a season away from the baseline,
the step leans on that coefficient and its interval widens. The page says
how big a change it can currently confirm. It fails towards "can't tell"
rather than towards a wrong verdict, and it sharpens as the season comes
back round.

### The usual current

The usual current is the upper quartile of the peak currents of the 20 most
recent charges. Ramps within 15 % of it are compared. Using the upper
quartile keeps the usual current at full rate while an amp controller caps
some hot-weather charges. It is asymmetric: it moves up once one charge in
four runs higher, so an install that mostly charges low but often at full
rate is compared at full rate, and its low charges sit out. A different current is a different operating
point, and the controller picks lower currents when the handle is hot,
which would tie them to the season.

If the charging current drops for good, the usual current moves once four
in five recent charges agree, and the comparison restarts at the new
current.

### How often it is wrong

The page re-runs the checks on every view, so a healthy install will
sometimes show a lead, and can show a false rise. We simulated a year of
daily charging on 60 flat installs per row (scatter ±3 mΩ per charge, with
an ambient sensor):

| Flat install | Days reading "rising" | Installs with at least one "rising" day |
|---|---|---|
| independent noise between charges | 0.1 % | 4 of 60 |
| plus slowly wandering day-to-day conditions | 0.6 % | 14 of 60 |
| plus a buried run lagging the air by 30 days | 2 % | 17 of 60 |
| plus a buried run lagging the air by 60 days | 4 % | 18 of 60 |

The size of the wandering and of the buried run's effect are assumptions,
not measurements. On the same simulated installs:

- a sudden 6 mΩ fault was called after a median of 24 days, and was still
  called 65 days later in 27 of 30 runs (12 of 30 at 20 days, while the
  step window was still part healthy);
- a gradual 8 mΩ drift over six months was called after a median of
  166 days.

Treat a rise as a reason to inspect, not as proof. Treat a quiet page as no
evidence of a large change, not as proof of health.

The verdict is shown on the page only. It does not raise a notification yet.

## Why terminations, and aluminium in particular

Resistance in a healthy circuit is almost all conductor length, and it
barely changes. What changes over years is the terminations: a lug that
loosens, a conductor that oxidises under its screw. Aluminium terminations,
common on feeders and service cable, are more prone to loosening, especially
with older alloys or lugs that weren't torqued to spec; lugs must be rated
for aluminium (marked AL/CU). On a split-phase install fed through an
aluminium feeder to a subpanel, that is at least four aluminium terminations
in this path: both hot conductors, at each panel.

## What one install shows

A single 48 A split-phase install, fed through a long feeder to a garage
subpanel, over about four months since a verified-baseline anchor set in a
summer heat wave:

- **Resistance:** 113 mΩ median, ±3.0 mΩ from charge to charge, from 141
  charges (350 full-current ramps). The floor is 2.9 mΩ (7 W at 48.8 A).
- **Step check:** the last 14 days against the baseline weeks read −1.9 mΩ,
  ±3 SE −10.3 to +6.5 mΩ. The interval is wide because the last two weeks
  were 16.6 °C colder than the baseline weeks. For now this install can
  only confirm a change of about 8–9 mΩ; that should tighten towards the
  floor as next summer approaches.
- **Slope:** −1.3 mΩ over 120 days, ±3 SE −6.6 to +4.1 mΩ. Flat.
- **Ambient:** held against garage air at +0.09 ± 0.07 mΩ per °C. That is
  positive, as conductors predict, but not significant. It is well under
  the ~0.45 mΩ per °C the whole 113 mΩ would give if it all sat at garage
  temperature. That is consistent with much of the path running outside the
  garage, and with air temperature being a noisy stand-in for conductor
  temperature.
- **Without the ambient term,** the slope reads −3.5 mΩ, and its 3-SE
  interval excludes zero. Over July to November, time and air temperature
  fell together, so the season is the likely cause, but this data alone
  can't separate the two.

For comparison, the heat-rise watch on the same install confirms a change of
about 5 °C on a 33 °C rise. A 3 mΩ change in resistance is about 7 W of new
heat at one termination: a large change in that termination, not a few per
cent of the circuit's resistance.

## API

`GET /api/circuit` returns every ramp fit (`ts`, `z_mohm`, `z_se_mohm`,
`r2`, `resid_v`, `points`, `span_a`, `peak_a`, `v_open`, `session_id`,
`ambient_c`, `ambient_source`), the `trend`, and `baseline_anchor_ts`. The
`trend` is `null` until at least 10 comparable charges span 14 days.

The trend carries:

- the `step` check (`mohm`, `ci_mohm` at `se_mult` standard errors,
  `recent_n`, `baseline_n`, `ambient_gap_c`);
- the slope (`delta_mohm`, `delta_ci_mohm` at `slope_se_mult` standard
  errors, `slope_threshold_mohm`);
- `last_charge_ts`, where the step window ends;
- `floor_w`, `floor_mohm` and `typical_peak_a`;
- `rising`, `lead`, `confirmed_now` (confirmed on the latest history only),
  `uncontrolled` (why a verdict is capped) and `ambient_bounded`;
- the ambient coefficient;
- counts of ramps that sat out (`off_peak_n`, `scatter_rejected_n`);
- the per-charge `points` it compared.

The first request fits the whole history: about 5 s for 183 sessions on a
4-core Intel N100 with 8 GB RAM and NVMe storage. Finished sessions are
cached after that, so later requests refit only the open one.

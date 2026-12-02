# Circuit resistance

wallmonitor measures the electrical resistance between the Wall Connector
and the utility transformer once per charge, from data the charger already
reports, with no extra hardware. A loosening termination at the breaker, the
panel lugs or anywhere along the branch wiring adds resistance, and it shows
here directly, in ohms, before it shows as heat.

## How it's measured

When a charge starts, the vehicle ramps its current from about 0 A to the
charging rate over roughly half a minute, and the charger samples its grid
voltage every 2 s while it does. The voltage sags in proportion to the
current:

```
V = V_open - Z × I
```

`Z` is the resistance of everything between the charger's voltage sense
point and the transformer: branch circuit, breaker, panel bus and
terminations, service conductors, and the transformer itself. Fitting a line
to the ~16 voltage and current pairs of one ramp gives `Z`.

Utility voltage wanders over minutes, far more slowly than a ramp lasts, so
each ramp is its own reference. No meter at the panel is needed.

A ramp is fitted only when it holds at least 5 samples spanning at least
10 A of current, and the line fits it with R² ≥ 0.95. A household load
switching on mid-ramp (a compressor starting, say) bends the line and fails
that gate. Every contactor close is a ramp, so a session that pauses and
resumes contributes several.

What it does **not** see: the handle and the cable are downstream of the
voltage sense point. The [degradation watch](thermal-model.md#degradation-watch)
covers those through heat rise. The two are complementary.

## The trend

The Alerts page charts each ramp's resistance and regresses it on time:

- **Against ambient**, when an [ambient sensor](ambient-sensors.md) covered
  at least 80 % of the ramps across at least 4 °C. Copper's resistance rises
  about 0.4 % per °C, so without this term the seasons read as a trend.
- **At the install's typical current only.** The trend compares ramps that
  reach at least 85 % of the install's typical peak current. Smaller ramps
  read systematically higher, and the car and the amp controller choose when
  those happen, so mixing them in would let the charge mix steer the slope.
  They are still fitted and counted, but they sit out.
- **Since the verified-baseline anchor**, the same one the heat-rise watch
  uses, so the comparison means "against verified healthy".

A **rise** is called when the 95 % interval on the change over the span
clears 5 % of the install's median resistance. A **lead** is an estimate past
that floor whose interval isn't yet clear of it. A **falling** trend is
reported but is not a fault; it is usually the season.

The verdict is shown on the page only. It does not raise a notification yet.

## What one install shows

A single 48 A split-phase install over about four months:

- 113 mΩ median, ±4.3 mΩ from ramp to ramp, from 350 full-current ramps.
- Change over 120 days: −0.7 mΩ, 95 % CI −3.3 to +2.0 mΩ. Flat.
- Held against garage air: +0.135 ± 0.051 mΩ per °C, the positive sign
  copper predicts. An earlier pass over the same ramps without the ambient
  term read a significant decline of −3.7 mΩ: the garage was cooling into
  winter.
- Ramp size matters: ramps peaking near 14 A read a median of 119 mΩ,
  against 113 mΩ for ramps near 49 A. That is why the trend compares
  full-current ramps only.

For comparison, the heat-rise watch on the same install resolves about
±5 °C on a 33 °C rise, around 15 %. Resistance resolves about 2 % over the
same period.

## API

`GET /api/circuit` returns every ramp fit (`ts`, `z_mohm`, `z_se_mohm`,
`r2`, `points`, `span_a`, `peak_a`, `v_open`, `session_id`, `ambient_c`,
`ambient_source`), the `trend` (or `null` until at least 10 comparable ramps
span 14 days), and `baseline_anchor_ts`.

The first request fits the whole history: about 5 s for 183 sessions on a
4-core Intel N100 with 8 GB RAM and NVMe storage. Finished sessions are
cached after that, so later requests refit only the open one.

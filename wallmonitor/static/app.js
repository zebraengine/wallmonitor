/* Wall Connector Monitor — single-file frontend. No external dependencies.
   All timestamps arrive as UTC epoch seconds and are rendered in the browser's
   local timezone by one shared formatter, so every view agrees on the clock. */
"use strict";

/* ---------------- utilities ---------------- */

const $ = (sel, root) => (root || document).querySelector(sel);

function el(tag, attrs, ...children) {
  const node = document.createElement(tag);
  if (attrs) {
    for (const [key, value] of Object.entries(attrs)) {
      if (key === "class") node.className = value;
      else if (key.startsWith("on")) node.addEventListener(key.slice(2), value);
      else node.setAttribute(key, value);
    }
  }
  for (const child of children.flat()) {
    if (child == null) continue;
    node.append(child.nodeType ? child : document.createTextNode(String(child)));
  }
  return node;
}

const pad = (num) => String(num).padStart(2, "0");
function fmtDT(ts) {
  if (ts == null) return "—";
  const date = new Date(ts * 1000);
  return `${date.getFullYear()}-${pad(date.getMonth() + 1)}-${pad(date.getDate())} ` +
         `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}
function fmtT(ts) {
  const date = new Date(ts * 1000);
  return `${pad(date.getHours())}:${pad(date.getMinutes())}:${pad(date.getSeconds())}`;
}
function fmtDur(seconds) {
  if (seconds == null) return "—";
  seconds = Math.round(seconds);
  const hours = Math.floor(seconds / 3600), mins = Math.floor((seconds % 3600) / 60), secs = seconds % 60;
  if (hours) return `${hours}h ${pad(mins)}m`;
  if (mins) return `${mins}m ${pad(secs)}s`;
  return `${secs}s`;
}
function fmtNum(value, digits = 1) {
  if (value == null || Number.isNaN(value)) return "—";
  return Number(value).toLocaleString(undefined, { maximumFractionDigits: digits, minimumFractionDigits: 0 });
}
function cToF(celsius) {
  return (celsius * 9) / 5 + 32;
}

async function getJSON(url) {
  const res = await fetch(url);
  if (!res.ok) throw new Error(`${url}: HTTP ${res.status}`);
  return res.json();
}

const CSSVAR = (name) => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
const COLORS = () => ({
  s1: CSSVAR("--series-1"), s2: CSSVAR("--series-2"), s3: CSSVAR("--series-3"), s5: CSSVAR("--series-5"),
});

// Tesla doesn't document evse_state. Labels below are verified against this
// monitor's own telemetry on firmware 26.18.0 (cross-tab of a week of samples
// vs vehicle_connected/contactor_closed, ~132k samples):
//   1  — vehicle_connected false in all 35,785 samples; every unplug lands
//        here. Verified.
//   4  — vehicle_connected true in all 31,009 samples, contactor always open.
//        Pilot swings ±12 V (J1772 state B: vehicle present, not ready), vs
//        state 9's low pilot levels — consistent with the car asleep, hence
//        "idle", but the asleep reading itself is inference. Verified as
//        connected-not-charging.
//   9  — contactor open at ~0 W in all 53,148 samples. Verified. (Community
//        lists 9 as "Charging" and 11 as "Charging paused", i.e. swapped.)
//   11 — contactor closed, full power, in all 12,021 samples. Verified.
// Contradicted community labels: 7 ("Error") appeared only as a benign 5-6 s
// plug-in transient (1 → 7 → 11, charging started normally) — same handshake
// slot where 2 and 3 also occur; too few samples to verify a meaning, but not
// an error state. 5 ("Scheduled charging") never appeared even with a
// vehicle-side scheduled charge armed overnight — the charger just sat in
// 9/4; the schedule lives in the car. 8 never appeared even during a real
// thermal derate (the charger stayed in 11 and signaled via alert 40 only).
// evse_not_ready_reasons are likewise undocumented; observed correlations:
// [4,8] when no vehicle, narrowing to [4] during the plug-in handshake, then
// [1] whenever a vehicle is connected (including while charging) — meanings
// unverified, so the UI shows the raw codes.
const EVSE_STATES = {
  0: "Booting", 1: "Standby — no vehicle", 2: "Vehicle detected", 3: "Ready",
  4: "Connected, idle", 5: "Scheduled charging", 6: "Negotiating", 7: "Plug-in transition",
  8: "Charging (de-rated)", 9: "Connected, not charging", 10: "Charging finished", 11: "Charging",
};
const EVSE_VERIFIED = new Set([1, 4, 9, 11]);
const evseLabel = (state) => state == null ? "—" : `${EVSE_STATES[state] || "State"} (${state})`;

// kind -> [human label, severity chip class]. Unknown kinds render as their
// raw name in muted — new server-side kinds degrade visibly, never crash.
const EVENT_META = {
  session_start: ["Session started", "good"],
  session_end: ["Session ended", "muted"],
  charging_start: ["Charging started", "good"],
  charging_stop: ["Charging stopped", "muted"],
  alert_raised: ["Alert raised", "critical"],
  alert_cleared: ["Alert cleared", "good"],
  evse_state_change: ["EVSE state change", "muted"],
  evse_not_ready_change: ["Not-ready reasons changed", "muted"],
  charger_reboot: ["Charger rebooted", "serious"],
  poll_error: ["Charger unreachable", "critical"],
  poll_recovered: ["Charger reachable again", "good"],
  wifi_disconnected: ["Wi-Fi disconnected", "serious"],
  wifi_reconnected: ["Wi-Fi reconnected", "good"],
  internet_lost: ["Internet connectivity lost", "warning"],
  internet_restored: ["Internet connectivity restored", "good"],
  firmware_changed: ["Firmware version changed", "warning"],
  monitor_start: ["Monitor started", "muted"],
  monitor_stop: ["Monitor stopped", "muted"],
  monitor_gap: ["Monitoring gap — service was off", "warning"],
  thermal_drift: ["Handle heat rise increasing vs baseline", "serious"],
  thermal_drift_cleared: ["Handle heat rise back to baseline", "good"],
  derate_warning: ["Derate predicted — lower charge current", "serious"],
  derate_warning_cleared: ["Derate no longer predicted", "good"],
  amp_capped: ["Charge current capped (auto)", "warning"],
  amp_restored: ["Charge current stepped up (auto)", "good"],
  amp_adjust_failed: ["Charge-current change failed", "serious"],
};
const eventLabel = (kind) => (EVENT_META[kind] || [kind, "muted"])[0];
const eventSeverity = (kind) => (EVENT_META[kind] || [kind, "muted"])[1];

/* ---------------- alert decoding ---------------- */

// Loaded once from /api/alert-codes. Tesla doesn't document the numeric codes
// the charger reports in current_alerts, so only verified entries are labeled;
// everything else renders honestly as an undocumented code.
let alertCodes = null;
async function loadAlertCodes() {
  if (alertCodes) return alertCodes;
  try { alertCodes = await getJSON("/api/alert-codes"); } catch { alertCodes = { codes: {}, categories: [] }; }
  return alertCodes;
}

const UNDOCUMENTED_HINT =
  "undocumented code — open the Tesla app while this alert is active to see its name, then add it to alert_codes.json";

function alertDisplay(alertStr, source) {
  const alertText = String(alertStr);
  const known = alertCodes && alertCodes.codes && alertCodes.codes[alertText];
  if (known) {
    return {
      label: known.label,
      sub: `code ${alertText} — ${known.description}${known.verified ? "" : " (community-reported, unverified)"}`,
    };
  }
  const numeric = /^\d+$/.test(alertText);
  if (numeric) return { label: `Alert code ${alertText}`, sub: UNDOCUMENTED_HINT };
  // Monitor/wifi alerts (and any string alerts) are already human-readable.
  return { label: alertText, sub: source === "device" ? UNDOCUMENTED_HINT : null };
}

/* ------------- unified vitals sample (DB row or SSE message) ------------- */

// 255 (0xFF) is the device's "sensor read invalid" sentinel for temperatures.
const realTemp = (value) => (value != null && value >= 255 ? null : value);

// Forecast ticks arrive every 30 s while charging; a break longer than this
// means charging stopped, and the dashed forecast line must not bridge it.
const FORECAST_GAP_S = 300;

// Community-observed (not Tesla-published) circuit-board temperature at which
// the Gen 3 begins throttling charge current. Shown as a reference line so
// headroom is visible; ambient-driven foldback in hot installs is the usual
// cause of a real event. See the Alerts page notes.
const PCBA_THROTTLE_C = 95;
// Handle temperature that raises alert 40 and halves charge current
// (observed on firmware 26.18.0 — see alert_codes.json).
const HANDLE_TRIP_C = 65;
// Handle temperature below which an active alert 40 clears.
const HANDLE_CLEAR_C = 60;

// The two sample normalizers: /api/vitals rows and SSE vitals frames use
// different key names (db columns vs raw device JSON); both funnel into one
// shape so every chart and tile reads the same fields regardless of origin.
function fromDbRow(row) {
  return {
    ts: row.ts, power: row.total_power_w, maxPower: row.max_power_w,
    iv: row.vehicle_current_a,
    ia: row.current_a_a, ib: row.current_b_a, ic: row.current_c_a,
    va: row.voltage_a_v, vb: row.voltage_b_v, vc: row.voltage_c_v,
    gridV: row.grid_v, gridHz: row.grid_hz,
    tPcba: realTemp(row.pcba_temp_c), tHandle: realTemp(row.handle_temp_c), tMcu: realTemp(row.mcu_temp_c),
    energy: row.session_energy_wh, connected: !!row.vehicle_connected,
    charging: !!row.contactor_closed, evse: row.evse_state, sessionId: row.session_id,
    pilotHigh: row.pilot_high_v, pilotLow: row.pilot_low_v, prox: row.prox_v,
    relayK1: row.relay_k1_v, relayK2: row.relay_k2_v,
  };
}
function fromSse(msg) {
  const data = msg.data || {};
  return {
    ts: msg.ts, power: msg.total_power_w,
    iv: data.vehicle_current_a,
    ia: data.currentA_a, ib: data.currentB_a, ic: data.currentC_a,
    va: data.voltageA_v, vb: data.voltageB_v, vc: data.voltageC_v,
    gridV: data.grid_v, gridHz: data.grid_hz,
    tPcba: realTemp(data.pcba_temp_c), tHandle: realTemp(data.handle_temp_c), tMcu: realTemp(data.mcu_temp_c),
    energy: data.session_energy_wh, connected: !!data.vehicle_connected,
    charging: !!data.contactor_closed, evse: data.evse_state, sessionId: msg.session_id,
    sessionS: data.session_s, alerts: data.current_alerts || [],
    notReady: data.evse_not_ready_reasons || [],
    pilotHigh: data.pilot_high_v, pilotLow: data.pilot_low_v, prox: data.prox_v,
    relayK1: data.relay_k1_v ?? data.relay_coil_v, relayK2: data.relay_k2_v,
  };
}

/* ---------------- chart engine (SVG, crosshair tooltip) ---------------- */

const SVGNS = "http://www.w3.org/2000/svg";
function svg(tag, attrs) {
  const node = document.createElementNS(SVGNS, tag);
  for (const [key, value] of Object.entries(attrs || {})) node.setAttribute(key, value);
  return node;
}

function niceTicks(min, max, count) {
  if (!(isFinite(min) && isFinite(max))) return { ticks: [0, 1], min: 0, max: 1 };
  if (min === max) { min -= 1; max += 1; }
  const span = max - min;
  const step0 = span / Math.max(1, count);
  const mag = Math.pow(10, Math.floor(Math.log10(step0)));
  const step = [1, 2, 2.5, 5, 10].map((mult) => mult * mag).find((candidate) => span / candidate <= count + 0.5) || 10 * mag;
  const lo = Math.floor(min / step) * step;
  const hi = Math.ceil(max / step) * step;
  const ticks = [];
  for (let value = lo; value <= hi + step / 2; value += step) ticks.push(Math.round(value * 1e6) / 1e6);
  return { ticks, min: lo, max: hi };
}

function timeTickFormat(ts, spanS) {
  if (spanS > 36 * 3600) {
    const date = new Date(ts * 1000);
    return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`;
  }
  const date = new Date(ts * 1000);
  return spanS <= 900 ? fmtT(ts) : `${pad(date.getHours())}:${pad(date.getMinutes())}`;
}

/* scatterChart(box, {series: [{name, color, points: [[x, y, title?]]}],
   xLabel, height, digits, zeroBase}) — numeric x axis (not time), one dot per point.
   Used where the relationship between two measured quantities is the story
   (e.g. fitted heat rise vs window ambient), not their history. */
// scatterChart(box, {series: [{name, color, points: [[x, y, meta]]}], xLabel,
// height?, digits?, zeroBase?, tip(meta, dataset) -> Node[]}) — numeric x axis, nearest-
// dot tooltip (custom content via opts.tip). Rebuilt from scratch per call.
function scatterChart(box, opts) {
  box.style.minHeight = `${opts.height || 210}px`;
  box.textContent = "";
  box.classList.add("chart-box");
  const series = (opts.series || []).map((dataset) => (
    { ...dataset, points: dataset.points.filter((point) => point[0] != null && point[1] != null && isFinite(point[0]) && isFinite(point[1])) }
  ));
  const height = opts.height || 210;
  const width = Math.max(320, box.clientWidth || 800);
  const margin = { left: 48, right: 14, top: 12, bottom: 34 };
  const pw = width - margin.left - margin.right, ph = height - margin.top - margin.bottom;
  const allPts = series.flatMap((dataset) => dataset.points);
  if (allPts.length < 2) {
    box.append(el("div", { class: "empty" }, "Not enough fits yet — each completed charge adds a point"));
    return;
  }
  const xt = niceTicks(Math.min(...allPts.map((p) => p[0])), Math.max(...allPts.map((p) => p[0])), 6);
  const yLo = Math.min(...allPts.map((p) => p[1]));
  const yt = niceTicks(opts.zeroBase ? Math.min(0, yLo) : yLo, Math.max(...allPts.map((p) => p[1])), 4);
  const xOf = (value) => margin.left + ((value - xt.min) / (xt.max - xt.min || 1)) * pw;
  const yOf = (value) => margin.top + ph - ((value - yt.min) / (yt.max - yt.min || 1)) * ph;
  const root = svg("svg", { viewBox: `0 0 ${width} ${height}`, width, height });
  for (const value of yt.ticks) {
    root.append(svg("line", { x1: margin.left, x2: width - margin.right, y1: yOf(value), y2: yOf(value), stroke: "var(--grid)", "stroke-width": 1 }));
    const label = svg("text", { x: margin.left - 6, y: yOf(value) + 3.5, "text-anchor": "end", class: "axis-text" });
    label.textContent = fmtNum(value, 0);
    root.append(label);
  }
  for (const value of xt.ticks) {
    const label = svg("text", { x: xOf(value), y: height - 18, "text-anchor": "middle", class: "axis-text" });
    label.textContent = fmtNum(value, 0);
    root.append(label);
  }
  if (opts.xLabel) {
    const label = svg("text", { x: margin.left + pw / 2, y: height - 4, "text-anchor": "middle", class: "axis-text" });
    label.textContent = opts.xLabel;
    root.append(label);
  }
  root.append(svg("line", { x1: margin.left, x2: width - margin.right, y1: margin.top + ph, y2: margin.top + ph, stroke: "var(--baseline)", "stroke-width": 1 }));
  const dotInfo = [];
  for (const dataset of series) {
    for (const point of dataset.points) {
      const cx = xOf(point[0]), cy = yOf(point[1]);
      const dot = svg("circle", { cx: cx.toFixed(1), cy: cy.toFixed(1), r: 4.5, fill: dataset.color, "fill-opacity": 0.85 });
      root.append(dot);
      dotInfo.push({ cx, cy, dot, dataset, point });
    }
  }
  box.append(root);

  // Instant styled tooltip on the nearest dot (the SVG-native <title> is
  // slow to appear and can't explain what a reading means). opts.tip(meta,
  // dataset) supplies the content nodes; without it, x/y values are shown.
  const tip = el("div", { class: "tooltip" });
  box.append(tip);
  const hit = svg("rect", { x: 0, y: 0, width, height, fill: "transparent" });
  root.append(hit);
  const resetDots = () => dotInfo.forEach((info) => { info.dot.setAttribute("r", 4.5); info.dot.setAttribute("fill-opacity", 0.85); });
  function onMove(ev) {
    const rect = root.getBoundingClientRect();
    const px = ((ev.clientX - rect.left) / rect.width) * width;
    const py = ((ev.clientY - rect.top) / rect.height) * height;
    let best = null, bestDist = Infinity;
    for (const info of dotInfo) {
      const dist = Math.hypot(info.cx - px, info.cy - py);
      if (dist < bestDist) { bestDist = dist; best = info; }
    }
    if (!best || bestDist > 28) {
      tip.style.display = "none";
      resetDots();
      return;
    }
    resetDots();
    best.dot.setAttribute("r", 6.5);
    best.dot.setAttribute("fill-opacity", 1);
    tip.textContent = "";
    const nodes = opts.tip
      ? opts.tip(best.point[2], best.dataset)
      : [el("div", { class: "tt-row" }, el("span", { class: "tt-val" }, `${fmtNum(best.point[0], 1)}, ${fmtNum(best.point[1], 1)}`))];
    for (const node of nodes) tip.append(node);
    tip.style.display = "block";
    const boxWidth = box.clientWidth, boxHeight = box.clientHeight;
    const leftPx = (best.cx / width) * boxWidth;
    const topPx = (best.cy / height) * boxHeight;
    tip.style.left = `${Math.min(boxWidth - 240, Math.max(0, leftPx + 14))}px`;
    tip.style.top = `${Math.max(4, Math.min(boxHeight - 120, topPx - 30))}px`;
  }
  hit.addEventListener("pointermove", onMove);
  hit.addEventListener("pointerleave", () => { tip.style.display = "none"; resetDots(); });

  if (series.length > 1) {
    const legend = el("div", { class: "note" });
    for (const dataset of series) {
      const swatch = el("span", {}, "● ");
      swatch.style.color = dataset.color;
      legend.append(swatch, `${dataset.name} (${dataset.points.length})  `);
    }
    box.append(legend);
  }
}

/* lineChart(box, {series, height, unit, digits, area, zeroBase, xFrom, xTo}) */
// lineChart(box, {series: [{name, color, points: [[ts, value]], dash?}],
// unit?, digits?, height?, area? (single series only), zeroBase?, xFrom?,
// xTo?, refLines?: [{value, label, below?}]}) — time-series lines with a
// shared crosshair tooltip and auto legend (≥ 2 series). Null/non-finite
// values are dropped per series (the path connects across them unless the
// series sets `gap`, seconds, beyond which the line breaks). Every call
// is a full teardown + redraw; there is no incremental update path, which is
// what makes 2 s live refreshes safe to reason about.
function lineChart(box, opts) {
  // Reserve the chart's height before clearing so a live re-render never
  // collapses the page and yanks the scroll position around.
  box.style.minHeight = `${opts.height || 210}px`;
  box.textContent = "";
  box.classList.add("chart-box");
  const series = (opts.series || []).map((dataset) => (
    { ...dataset, points: dataset.points.filter((point) => point[1] != null && isFinite(point[1])) }
  ));
  const height = opts.height || 210;
  const width = Math.max(320, box.clientWidth || 800);
  const margin = { left: 48, right: 14, top: 12, bottom: 24 };
  const pw = width - margin.left - margin.right, ph = height - margin.top - margin.bottom;

  const allPts = series.flatMap((dataset) => dataset.points);
  if (!allPts.length) {
    box.append(el("div", { class: "empty" }, "No data in this range"));
    return;
  }
  const xFrom = opts.xFrom ?? Math.min(...allPts.map((point) => point[0]));
  const xTo = opts.xTo ?? Math.max(...allPts.map((point) => point[0]));
  const spanS = Math.max(1, xTo - xFrom);
  let yMin = Math.min(...allPts.map((point) => point[1]));
  let yMax = Math.max(...allPts.map((point) => point[1]));
  if (opts.zeroBase) yMin = Math.min(0, yMin);
  // Reference lines (e.g. a thermal-foldback threshold) are drawn in-frame so
  // the headroom between the live value and the limit is visible at a glance.
  const refLines = opts.refLines || [];
  for (const refLine of refLines) {
    if (refLine.value > yMax) yMax = refLine.value;
    if (refLine.value < yMin) yMin = refLine.value;
  }
  const yt = niceTicks(yMin, yMax, 4);
  const xOf = (ts) => margin.left + ((ts - xFrom) / spanS) * pw;
  const yOf = (value) => margin.top + ph - ((value - yt.min) / (yt.max - yt.min || 1)) * ph;

  const root = svg("svg", { viewBox: `0 0 ${width} ${height}`, width, height });

  // Label precision follows the tick step, so ticks never collapse into
  // duplicate rounded values (e.g. 0.5 steps labelled "1, 1, 0, -1, -1").
  const yStep = yt.ticks.length > 1 ? yt.ticks[1] - yt.ticks[0] : 1;
  const tickDigits = Math.max(0, Math.min(3, -Math.floor(Math.log10(yStep) + 1e-9)));
  for (const value of yt.ticks) {
    root.append(svg("line", { x1: margin.left, x2: width - margin.right, y1: yOf(value), y2: yOf(value), stroke: "var(--grid)", "stroke-width": 1 }));
    const label = svg("text", { x: margin.left - 6, y: yOf(value) + 3.5, "text-anchor": "end", class: "axis-text" });
    label.textContent = fmtNum(value, tickDigits);
    label.classList.add("axis-text");
    root.append(label);
  }
  root.append(svg("line", { x1: margin.left, x2: width - margin.right, y1: margin.top + ph, y2: margin.top + ph, stroke: "var(--baseline)", "stroke-width": 1 }));

  const nXTicks = Math.max(2, Math.min(6, Math.floor(pw / 110)));
  for (let i = 0; i <= nXTicks; i++) {
    const ts = xFrom + (spanS * i) / nXTicks;
    const label = svg("text", { x: xOf(ts), y: height - 6, "text-anchor": i === 0 ? "start" : i === nXTicks ? "end" : "middle", class: "axis-text" });
    label.textContent = timeTickFormat(ts, spanS);
    root.append(label);
  }

  for (const dataset of series) {
    if (!dataset.points.length) continue;
    // A series with `gap` (seconds) is drawn as separate runs wherever two
    // consecutive points are further apart than that — the forecast only
    // exists while charging, and bridging a multi-hour idle stretch with
    // one straight segment invents a slope nobody predicted.
    const pathData = dataset.points.map((point, idx) => {
      const broken = idx && dataset.gap && point[0] - dataset.points[idx - 1][0] > dataset.gap;
      return `${idx && !broken ? "L" : "M"}${xOf(point[0]).toFixed(1)},${yOf(point[1]).toFixed(1)}`;
    }).join("");
    if (opts.area && series.length === 1) {
      const areaPath = pathData + `L${xOf(dataset.points[dataset.points.length - 1][0]).toFixed(1)},${yOf(yt.min).toFixed(1)}` +
        `L${xOf(dataset.points[0][0]).toFixed(1)},${yOf(yt.min).toFixed(1)}Z`;
      root.append(svg("path", { d: areaPath, fill: dataset.color, "fill-opacity": 0.1, stroke: "none" }));
    }
    const stroke = { d: pathData, fill: "none", stroke: dataset.color, "stroke-width": dataset.width || 2, "stroke-linejoin": "round", "stroke-linecap": "round" };
    if (dataset.dash) stroke["stroke-dasharray"] = dataset.dash;
    if (dataset.opacity != null) stroke["stroke-opacity"] = dataset.opacity;
    root.append(svg("path", stroke));
  }

  // Reference/threshold lines sit above the data, below the crosshair: a thin
  // warning-toned solid line with a right-anchored label.
  for (const refLine of refLines) {
    const y = yOf(refLine.value);
    if (y < margin.top || y > margin.top + ph) continue;
    root.append(svg("line", {
      x1: margin.left, x2: width - margin.right, y1: y, y2: y,
      stroke: "var(--status-warning)", "stroke-width": 1, "stroke-opacity": 0.7,
    }));
    const refLabel = svg("text", { x: width - margin.right, y: refLine.below ? y + 12 : y - 4, "text-anchor": "end", class: "axis-text" });
    refLabel.textContent = refLine.label;
    refLabel.setAttribute("fill", "var(--status-warning)");
    root.append(refLabel);
  }

  // Vertical rules (e.g. the now-line separating measured past from
  // projected future) — same layer as refLines: above data, below crosshair.
  // Labels are placed left to right and dropped where they would overprint
  // the previous one: rules that land days apart on a months-wide axis sit
  // a few pixels apart, and stacked labels read as neither. Every rule is
  // still drawn, and the hover tooltip names the one under the cursor.
  const vlines = (opts.vlines || [])
    .map((vline) => ({ ...vline, x: xOf(vline.ts) }))
    .filter((vline) => vline.x >= margin.left && vline.x <= width - margin.right)
    .sort((lineA, lineB) => lineA.x - lineB.x);
  let labelEnd = -Infinity;
  for (const vline of vlines) {
    root.append(svg("line", {
      x1: vline.x, x2: vline.x, y1: margin.top, y2: margin.top + ph,
      stroke: "var(--baseline)", "stroke-width": 1, "stroke-dasharray": "4 3",
    }));
    if (!vline.label) continue;
    const vlabel = svg("text", { x: vline.x + 4, y: margin.top + 10, class: "axis-text" });
    vlabel.textContent = vline.label;
    root.append(vlabel);
    // Measured when the box is in the document; estimated from the 11px
    // axis font otherwise.
    let textW = 0;
    try { textW = vlabel.getComputedTextLength(); } catch { textW = 0; }
    if (!textW) textW = vline.label.length * 6.2;
    // Past the plot's right edge, hang the label left of its rule instead.
    let start = vline.x + 4;
    if (start + textW > width - margin.right) {
      start = vline.x - 4 - textW;
      vlabel.setAttribute("x", vline.x - 4);
      vlabel.setAttribute("text-anchor", "end");
    }
    if (start < labelEnd + 8 || start < margin.left) {
      vlabel.remove();
      continue;
    }
    labelEnd = start + textW;
  }

  const cross = svg("line", { x1: 0, x2: 0, y1: margin.top, y2: margin.top + ph, stroke: "var(--baseline)", "stroke-width": 1, visibility: "hidden" });
  root.append(cross);
  const dots = series.map((dataset) => {
    const dot = svg("circle", { r: 4, fill: dataset.color, stroke: "var(--surface-1)", "stroke-width": 2, visibility: "hidden" });
    root.append(dot);
    return dot;
  });

  box.append(root);

  const tip = el("div", { class: "tooltip" });
  box.append(tip);

  const tsUnion = [...new Set(allPts.map((point) => point[0]))].sort((tsA, tsB) => tsA - tsB);
  const hit = svg("rect", { x: margin.left, y: margin.top, width: pw, height: ph, fill: "transparent" });
  root.append(hit);

  function nearest(arr, target) {
    let lo = 0, hi = arr.length - 1;
    while (hi - lo > 1) { const mid = (hi + lo) >> 1; (arr[mid] < target ? (lo = mid) : (hi = mid)); }
    return target - arr[lo] < arr[hi] - target ? arr[lo] : arr[hi];
  }

  function onMove(ev) {
    const rect = root.getBoundingClientRect();
    const px = ((ev.clientX - rect.left) / rect.width) * width;
    const ts = nearest(tsUnion, xFrom + ((px - margin.left) / pw) * spanS);
    const xPos = xOf(ts);
    cross.setAttribute("x1", xPos); cross.setAttribute("x2", xPos);
    cross.setAttribute("visibility", "visible");
    tip.textContent = "";
    const timeRow = el("div", { class: "tt-time" }, fmtDT(ts));
    tip.append(timeRow);
    for (const vline of vlines) {
      if (vline.label && Math.abs(vline.x - px) <= 6) {
        tip.append(el("div", { class: "tt-time" }, `${vline.label} · ${fmtDT(vline.ts)}`));
      }
    }
    series.forEach((dataset, idx) => {
      let best = null;
      for (const point of dataset.points) {
        if (best === null || Math.abs(point[0] - ts) < Math.abs(best[0] - ts)) best = point;
      }
      if (!best || Math.abs(best[0] - ts) > spanS / 8) { dots[idx].setAttribute("visibility", "hidden"); return; }
      dots[idx].setAttribute("cx", xOf(best[0])); dots[idx].setAttribute("cy", yOf(best[1]));
      dots[idx].setAttribute("visibility", "visible");
      const row = el("div", { class: "tt-row" });
      const swatch = el("span", { class: "swatch" }); swatch.style.background = dataset.color;
      row.append(swatch, el("span", { class: "tt-name" }, dataset.name),
        el("span", { class: "tt-val" }, `${fmtNum(best[1], opts.digits ?? 1)}${opts.unit ? " " + opts.unit : ""}`));
      tip.append(row);
    });
    tip.style.display = "block";
    const boxWidth = box.clientWidth;
    const leftPct = (xPos / width) * boxWidth;
    tip.style.left = `${Math.min(boxWidth - 150, Math.max(0, leftPct + 12))}px`;
    tip.style.top = "8px";
  }
  hit.addEventListener("pointermove", onMove);
  hit.addEventListener("pointerleave", () => {
    tip.style.display = "none";
    cross.setAttribute("visibility", "hidden");
    dots.forEach((dot) => dot.setAttribute("visibility", "hidden"));
  });

  if (series.length >= 2) {
    const legend = el("div", { class: "legend" });
    for (const dataset of series) {
      const swatch = el("span", { class: "swatch" }); swatch.style.background = dataset.color;
      legend.append(el("span", { class: "lkey" }, swatch, dataset.name));
    }
    box.append(legend);
  }
}

/* barChart(box, {bars: [{label, value}], unit, digits, height}) — columns with
   rounded caps, square baseline, per-bar hover tooltip. */
// barChart(box, {bars: [{label, value}], unit?, digits?, height?, seriesName?})
function barChart(box, opts) {
  box.style.minHeight = `${opts.height || 220}px`;
  box.textContent = "";
  box.classList.add("chart-box");
  const bars = opts.bars || [];
  if (!bars.length) {
    box.append(el("div", { class: "empty" }, "No data in this range yet — the chart fills in as history accumulates"));
    return;
  }
  const height = opts.height || 220;
  const width = Math.max(320, box.clientWidth || 800);
  const margin = { left: 48, right: 14, top: 12, bottom: 24 };
  const pw = width - margin.left - margin.right, ph = height - margin.top - margin.bottom;
  const yt = niceTicks(0, Math.max(...bars.map((bar) => bar.value), 0.001), 4);
  const yOf = (value) => margin.top + ph - (value / (yt.max || 1)) * ph;
  const root = svg("svg", { viewBox: `0 0 ${width} ${height}`, width, height });

  const yStep = yt.ticks.length > 1 ? yt.ticks[1] - yt.ticks[0] : 1;
  const tickDigits = Math.max(0, Math.min(3, -Math.floor(Math.log10(yStep) + 1e-9)));
  for (const value of yt.ticks) {
    if (value < 0) continue;
    root.append(svg("line", { x1: margin.left, x2: width - margin.right, y1: yOf(value), y2: yOf(value), stroke: "var(--grid)", "stroke-width": 1 }));
    const lbl = svg("text", { x: margin.left - 6, y: yOf(value) + 3.5, "text-anchor": "end", class: "axis-text" });
    lbl.textContent = fmtNum(value, tickDigits);
    root.append(lbl);
  }
  root.append(svg("line", { x1: margin.left, x2: width - margin.right, y1: margin.top + ph, y2: margin.top + ph, stroke: "var(--baseline)", "stroke-width": 1 }));

  const slot = pw / bars.length;
  const barWidth = Math.min(24, Math.max(3, slot - 2));
  const color = COLORS().s1;
  const tip = el("div", { class: "tooltip" });
  const baseY = margin.top + ph;
  const labelEvery = Math.max(1, Math.ceil(bars.length / Math.floor(pw / 60)));

  bars.forEach((bar, idx) => {
    const xPos = margin.left + slot * idx + (slot - barWidth) / 2;
    const topY = yOf(bar.value);
    const barHeight = Math.max(0, baseY - topY);
    const cornerRadius = Math.min(4, barWidth / 2, barHeight);
    const pathData = barHeight <= 0
      ? ""
      : `M${xPos},${baseY} L${xPos},${topY + cornerRadius} Q${xPos},${topY} ${xPos + cornerRadius},${topY} L${xPos + barWidth - cornerRadius},${topY} ` +
        `Q${xPos + barWidth},${topY} ${xPos + barWidth},${topY + cornerRadius} L${xPos + barWidth},${baseY} Z`;
    const rect = pathData ? svg("path", { d: pathData, fill: color }) : null;
    if (rect) root.append(rect);
    if (idx % labelEvery === 0) {
      const xLabel = svg("text", { x: xPos + barWidth / 2, y: height - 6, "text-anchor": "middle", class: "axis-text" });
      xLabel.textContent = bar.label;
      root.append(xLabel);
    }
    // Hit target spans the full slot height, wider than the mark.
    const hit = svg("rect", { x: margin.left + slot * idx, y: margin.top, width: slot, height: ph, fill: "transparent" });
    hit.addEventListener("pointermove", () => {
      if (rect) rect.setAttribute("fill-opacity", "0.8");
      tip.textContent = "";
      tip.append(el("div", { class: "tt-time" }, bar.label));
      const row = el("div", { class: "tt-row" });
      const swatch = el("span", { class: "swatch" }); swatch.style.background = color;
      row.append(swatch, el("span", { class: "tt-name" }, opts.seriesName || ""),
        el("span", { class: "tt-val" }, `${fmtNum(bar.value, opts.digits ?? 1)}${opts.unit ? " " + opts.unit : ""}`));
      tip.append(row);
      tip.style.display = "block";
      const boxWidth = box.clientWidth;
      tip.style.left = `${Math.min(boxWidth - 150, Math.max(0, ((xPos + barWidth / 2) / width) * boxWidth + 10))}px`;
      tip.style.top = "8px";
    });
    hit.addEventListener("pointerleave", () => {
      if (rect) rect.removeAttribute("fill-opacity");
      tip.style.display = "none";
    });
    root.append(hit);
  });

  box.append(root, tip);
}

/* timeBrush(box, {samples, range, win, onChange}) — an overview strip of the
   session's power with a draggable selection window. Drag the handles to
   resize, drag the middle to pan, drag on empty track to select fresh.
   onChange(win|null) fires as the user drags; null = full range. */
// timeBrush(box, {samples, range: [t0, t1], win, onChange(win|null)}) — the
// draggable zoom strip under session-detail charts: drag a new window, move
// or resize the existing one, or clear it (onChange(null) = full range).
function timeBrush(box, opts) {
  const HEIGHT = 64;
  box.textContent = "";
  box.classList.add("chart-box");
  box.style.minHeight = `${HEIGHT}px`;
  const width = Math.max(320, box.clientWidth || 800);
  const margin = { left: 48, right: 14 };
  const pw = width - margin.left - margin.right;
  const [tFrom, tTo] = opts.range;
  const span = Math.max(1, tTo - tFrom);
  const xOf = (ts) => margin.left + ((ts - tFrom) / span) * pw;
  const tsOf = (xPos) => tFrom + ((xPos - margin.left) / pw) * span;
  const clampT = (ts) => Math.min(tTo, Math.max(tFrom, ts));
  const MIN_WIN = Math.min(15, span / 4);
  const color = COLORS().s1;

  const root = svg("svg", { viewBox: `0 0 ${width} ${HEIGHT}`, width, height: HEIGHT, style: "touch-action:none" });
  root.append(svg("rect", { x: margin.left, y: 4, width: pw, height: HEIGHT - 8, fill: "transparent", stroke: "var(--grid)", "stroke-width": 1 }));

  // overview: total power as a compact area
  const pts = (opts.samples || []).map((sample) => [sample.ts, sample.power])
    .filter((point) => point[1] != null && isFinite(point[1]));
  if (pts.length > 1) {
    const vMax = Math.max(...pts.map((point) => point[1]), 1);
    const yOf = (value) => (HEIGHT - 10) - (Math.max(0, value) / vMax) * (HEIGHT - 18);
    const pathData = pts.map((point, idx) =>
      `${idx ? "L" : "M"}${xOf(point[0]).toFixed(1)},${yOf(point[1]).toFixed(1)}`).join("");
    root.append(svg("path", {
      d: pathData + `L${xOf(pts[pts.length - 1][0]).toFixed(1)},${HEIGHT - 10}L${xOf(pts[0][0]).toFixed(1)},${HEIGHT - 10}Z`,
      fill: color, "fill-opacity": 0.12, stroke: "none",
    }));
    root.append(svg("path", { d: pathData, fill: "none", stroke: color, "stroke-width": 1.5, "stroke-linejoin": "round" }));
  }

  // selection window
  const winRect = svg("rect", { y: 4, height: HEIGHT - 8, fill: color, "fill-opacity": 0.14, stroke: color, "stroke-width": 1.5, rx: 3 });
  const handleLeft = svg("rect", { y: HEIGHT / 2 - 12, width: 7, height: 24, rx: 3, fill: color, style: "cursor:ew-resize" });
  const handleRight = svg("rect", { y: HEIGHT / 2 - 12, width: 7, height: 24, rx: 3, fill: color, style: "cursor:ew-resize" });
  root.append(winRect, handleLeft, handleRight);

  let win = opts.win ? [...opts.win] : null;
  function draw() {
    const [winStart, winEnd] = win || [tFrom, tTo];
    const xStart = xOf(winStart), xEnd = xOf(winEnd);
    winRect.setAttribute("x", xStart);
    winRect.setAttribute("width", Math.max(1, xEnd - xStart));
    winRect.setAttribute("stroke-opacity", win ? 1 : 0.35);
    winRect.setAttribute("fill-opacity", win ? 0.14 : 0.04);
    winRect.style.cursor = win ? "grab" : "crosshair";
    handleLeft.setAttribute("x", xStart - 3.5);
    handleRight.setAttribute("x", xEnd - 3.5);
    handleLeft.style.display = handleRight.style.display = win ? "" : "none";
  }
  draw();

  let mode = null, grabT = 0, winAtGrab = null;
  function pxT(ev) {
    const rect = root.getBoundingClientRect();
    return tsOf(((ev.clientX - rect.left) / rect.width) * width);
  }
  root.addEventListener("pointerdown", (ev) => {
    const ts = pxT(ev);
    root.setPointerCapture(ev.pointerId);
    if (win && ev.target === handleLeft) mode = "l";
    else if (win && ev.target === handleRight) mode = "r";
    else if (win && ts > win[0] && ts < win[1]) { mode = "move"; grabT = ts; winAtGrab = [...win]; }
    else { mode = "new"; grabT = clampT(ts); win = [grabT, grabT]; }
    ev.preventDefault();
  });
  root.addEventListener("pointermove", (ev) => {
    if (!mode) return;
    const ts = clampT(pxT(ev));
    if (mode === "l") win[0] = Math.min(ts, win[1] - MIN_WIN);
    else if (mode === "r") win[1] = Math.max(ts, win[0] + MIN_WIN);
    else if (mode === "move") {
      const dt = ts - grabT;
      const winSpan = winAtGrab[1] - winAtGrab[0];
      let newStart = winAtGrab[0] + dt;
      newStart = Math.min(Math.max(newStart, tFrom), tTo - winSpan);
      win = [newStart, newStart + winSpan];
    } else if (mode === "new") {
      win = grabT < ts ? [grabT, ts] : [ts, grabT];
    }
    draw();
  });
  root.addEventListener("pointerup", () => {
    if (!mode) return;
    if (mode === "new" && win && win[1] - win[0] < MIN_WIN) win = null; // a click clears
    mode = null;
    draw();
    opts.onChange(win ? [...win] : null);
  });

  box.append(root);
}

function chartCard(title, sub) {
  const box = el("div", { class: "chart-box" });
  const card = el("div", { class: "chart-card" },
    el("div", { class: "chart-title" }, title),
    sub ? el("div", { class: "chart-sub" }, sub) : null,
    box);
  return { card, box };
}

function statTile(label, value, unit, sub) {
  // Always render the sub element so callers can patch it after the fact.
  return el("div", { class: "card" },
    el("div", { class: "tile-label" }, label),
    el("div", { class: "tile-value" }, value, unit ? el("span", { class: "unit" }, unit) : null),
    el("div", { class: "tile-sub" }, sub ?? ""));
}

function presetRow(presets, activeKey, onPick) {
  const row = el("div", { class: "filters" }, el("span", { class: "flabel" }, "Range"));
  for (const preset of presets) {
    row.append(el("button", { class: "chip" + (preset.key === activeKey ? " active" : ""), onclick: () => onPick(preset.key) }, preset.label));
  }
  return row;
}

/* ---------------- live connection state ---------------- */

const live = {
  es: null,
  listeners: new Set(),
  lastMsgTs: 0,
  status: null,
};

// One process-wide EventSource; views register a listener in live.listeners
// and remove it in their cleanup. Reconnection is the browser's native
// EventSource retry — the server sends no event ids, so views re-seed
// history over the JSON API on mount rather than expecting replay.
function connectSSE() {
  if (live.es) return;
  const es = new EventSource("/api/stream");
  live.es = es;
  es.onmessage = (ev) => {
    let msg;
    try { msg = JSON.parse(ev.data); } catch { return; }
    live.lastMsgTs = Date.now() / 1000;
    for (const fn of live.listeners) fn(msg);
    if (msg.type === "event" || (msg.type === "vitals" && msg.data && (msg.data.current_alerts || []).length)) refreshStatus();
  };
  es.onerror = () => setConnDot(false, "stream reconnecting…");
}

// Device identity in the header: the --label if one was given, else the
// serial tail, so several instances side by side stay attributable — and
// the tab title carries it too, for the same reason.
function renderDeviceChip(poller) {
  const chip = $("#device-chip");
  const serial = poller.device_serial || "";
  const name = poller.label || (serial ? `serial …${serial.slice(-6)}` : "");
  if (!name) { chip.hidden = true; document.title = "Wall Connector Monitor"; return; }
  chip.hidden = false;
  chip.textContent = name;
  chip.title = serial ? `Pinned to serial ${serial}` : "Which charger this instance watches";
  chip.classList.toggle("bad", Boolean(poller.serial_mismatch));
  document.title = `${poller.label || name} · Wall Connector Monitor`;
}

// Sibling instances (--peer): one chip per other charger, linking straight
// to its dashboard, with this page's current view carried along so hopping
// between chargers keeps you on the same tab.
function renderPeers(peers) {
  const nav = $("#peer-switch");
  nav.textContent = "";
  if (!peers.length) { nav.hidden = true; return; }
  nav.hidden = false;
  nav.append(el("span", { class: "peers-label" }, "also:"));
  for (const peer of peers) {
    nav.append(el("a", { class: "chip", href: peer.url + "/" + (location.hash || ""), title: `Open ${peer.label}` }, peer.label));
  }
}

function setConnDot(ok, text) {
  const dot = $("#conn-dot"), textEl = $("#conn-text");
  dot.className = "dot " + (ok ? "ok" : "bad");
  textEl.textContent = text;
}

async function refreshStatus() {
  try {
    const st = await getJSON("/api/status");
    live.status = st;
    const poller = st.poller || {};
    renderDeviceChip(poller);
    renderPeers(poller.peers || []);
    const stale = st.vitals ? (st.server_ts - st.vitals.ts) : null;
    if (poller.offline) setConnDot(false, `charger unreachable (${poller.last_poll_error || "no response"})`);
    else if (poller.serial_mismatch) setConnDot(false, `wrong charger at ${poller.host} — recording paused`);
    else if (st.vitals) setConnDot(true, `charger online — last sample ${stale < 2 ? "now" : fmtDur(stale) + " ago"}`);
    else setConnDot(false, "no data yet");
    renderBanner(st.active_alerts || []);
    const counts = st.counts || {};
    $("#foot-info").textContent =
      `${fmtNum(counts.vitals_samples, 0)} vitals samples · ${fmtNum(counts.sessions, 0)} sessions · ` +
      `${fmtNum(counts.events, 0)} events recorded` + (poller.host ? ` · watching ${poller.host}` : "");
  } catch {
    setConnDot(false, "monitor unreachable");
  }
}

function renderBanner(alerts) {
  const holder = $("#alert-banner");
  holder.textContent = "";
  for (const alertItem of alerts) {
    const sev = alertItem.source === "device" ? "critical" : alertItem.source === "wifi" ? "serious" : "critical";
    const disp = alertDisplay(alertItem.alert, alertItem.source);
    const label = el("span", {}, disp.label);
    if (disp.sub) label.title = disp.sub;
    holder.append(el("div", { class: "banner " + sev },
      el("span", { class: "icon" }, "⚠"),
      label,
      el("span", { class: "when" }, `active since ${fmtDT(alertItem.first_ts)}`)));
  }
}

/* ---------------- views ---------------- */

let cleanup = null;

async function viewLive(root) {
  const colors = COLORS();
  const tiles = el("div", { class: "cards" });
  const sessionCard = el("div", {});
  const thermalCard = el("div", {});
  const fcast = chartCard("Derate forecast — live", "Waiting for data…");
  const power = chartCard("Power", "Total power drawn by the vehicle — live");
  const currents = chartCard("Phase currents", "Per-phase current at the charger — live");
  root.append(tiles, sessionCard, thermalCard, fcast.card, power.card, currents.card);

  // Seed the buffer from the DB — the last 15 minutes normally, or the whole
  // session so far when a charge is in progress, so the session-pinned window
  // (below) has its full history even after a reload mid-charge.
  const now = Date.now() / 1000;
  let seedFrom = now - 900;
  try {
    const st = live.status || (live.status = await getJSON("/api/status"));
    const sess = st.active_session;
    if (sess && sess.start_ts && st.vitals && st.vitals.contactor_closed) {
      seedFrom = Math.min(seedFrom, sess.start_ts - 60);
    }
  } catch { /* no status yet — fall back to the rolling window */ }
  let buf = [];
  try {
    const points = Math.min(5000, Math.ceil(now - seedFrom));
    const hist = await getJSON(`/api/vitals?from=${seedFrom}&to=${now}&points=${points}`);
    buf = hist.samples.map(fromDbRow);
  } catch { /* fresh DB */ }

  // Measured ambient for the same window. The stationary sensor outranks the
  // car bridge here for the same reason it does in the thermal model.
  const ambientRows = (rows) => {
    const fixed = rows.filter((sample) => sample.source !== "car");
    return (fixed.length ? fixed : rows).map((sample) => [sample.ts, sample.temp_c]);
  };
  let abuf = [];
  try {
    const amb = await getJSON(`/api/ambient?from=${seedFrom}&to=${now}`);
    abuf = ambientRows(amb.samples || []);
  } catch { /* no ambient feed yet */ }
  // Forecast snapshots: one point per 30 s poller tick, seeded from the
  // recorded history (so the prediction line survives tab switches and
  // reloads) and then extended live by SSE thermal frames, with the 60 s
  // /api/thermal poll as fallback. The prediction is session-scoped: it seeds
  // only while a charge is running and is dropped when the charge ends.
  // insufficient-basis ticks are recorded for fidelity but carry no
  // chartable plateau — filter them exactly as pushThermal does, so every
  // tbuf entry has a steady value the chart and sub-line rely on.
  const tickFromRow = (row) => ({
    ts: row.ts, steady: row.steady_state_c, willTrip: row.will_trip,
    mtt: row.minutes_to_trip, basis: row.basis, suggested: row.suggested_max_a,
    rmse: row.fit_rmse_c, trip: row.trip_c, tau: row.tau_min, tripTs: row.trip_ts,
  });
  let tbuf = [];
  async function seedForecasts(from) {
    const fc = await getJSON(`/api/forecasts?from=${from}&to=${Date.now() / 1000}`);
    const rows = (fc.samples || []).filter((row) => row.steady_state_c != null).map(tickFromRow);
    // Keep any live SSE ticks that arrived while the fetch was in flight.
    const lastTs = rows.length ? rows[rows.length - 1].ts : -Infinity;
    tbuf = rows.concat(tbuf.filter((point) => point.ts > lastTs + 1));
  }
  try {
    if (buf.length && buf[buf.length - 1].charging) await seedForecasts(seedFrom);
  } catch { /* server predates forecast recording */ }

  // While a charge runs, the forecast chart pins its window to the start of
  // the current charging stretch so the whole charge — measured lines and
  // every prediction tick — stays on screen instead of scrolling off. The
  // stretch is read from the buffer itself rather than the session record:
  // a session spans plug-in to unplug, so an overnight top-off burst would
  // otherwise pin the window back to the previous evening. A short grace
  // keeps the pin through momentary contactor pauses (current ramps, brief
  // vehicle pauses); once the charge is really over — grace expired with no
  // charging sample — the view returns to the rolling 15-minute window.
  const PIN_GRACE_S = 180;
  function sessionAnchorTs() {
    const last = buf.length ? buf[buf.length - 1] : null;
    if (!last) return null;
    let anchor = null;
    let newer = last.ts;
    for (let i = buf.length - 1; i >= 0; i--) {
      const sample = buf[i];
      // A hole in the samples longer than the grace also ends the stretch —
      // without this, a buffer holding two bursts hours apart (or an SSE
      // dropout) would let the walk jump the gap and over-extend the anchor.
      if (newer - sample.ts > PIN_GRACE_S) break;
      newer = sample.ts;
      if (sample.charging) { anchor = sample.ts; continue; }
      // Walking back from the newest charging sample found so far (or from
      // the tail while still looking): a non-charging gap longer than the
      // grace ends the stretch.
      if ((anchor ?? last.ts) - sample.ts > PIN_GRACE_S) break;
    }
    return anchor;
  }
  function bufferCutoff() {
    const rolling = Date.now() / 1000 - 960;
    const pinned = sessionAnchorTs();
    return pinned != null ? Math.min(pinned - 60, rolling) : rolling;
  }

  function renderTiles(sample) {
    tiles.textContent = "";
    const st = live.status || {};
    tiles.append(
      statTile("Power", fmtNum((sample.power ?? 0) / 1000, 2), "kW", sample.charging ? "charging" : sample.connected ? "connected, not charging" : "idle"),
      statTile("Vehicle current", fmtNum(sample.iv ?? (sample.ia != null ? Math.max(sample.ia, sample.ib ?? 0, sample.ic ?? 0) : null), 1), "A"),
      statTile("Grid", `${fmtNum(sample.gridV, 1)}`, "V", `${fmtNum(sample.gridHz, 3)} Hz`),
      statTile("Session energy", fmtNum((sample.energy ?? 0) / 1000, 2), "kWh", sample.sessionId ? `session #${sample.sessionId}` : "no session"),
      statTile("Plug handle temp", fmtNum(sample.tHandle, 1), "°C",
        `circuit board ${fmtNum(sample.tPcba, 1)} °C · processor ${fmtNum(sample.tMcu, 1)} °C`),
      statTile("EVSE state", "", null, ""),
    );
    const evseTile = tiles.lastChild;
    evseTile.querySelector(".tile-value").textContent = evseLabel(sample.evse);
    evseTile.querySelector(".tile-value").style.fontSize = "16px";
    let notReady = sample.notReady;
    if (notReady == null && st.vitals && st.vitals.raw) {
      try { notReady = JSON.parse(st.vitals.raw).evse_not_ready_reasons || []; } catch { notReady = []; }
    }
    // This firmware reports evse_not_ready_reasons [1] persistently — on
    // every connected sample, including while actively charging — so the
    // codes only carry meaning when no power is flowing. Suppress them during
    // charging rather than caption "Charging" with "not-ready reasons".
    const showNotReady = !sample.charging && notReady && notReady.length;
    evseTile.querySelector(".tile-sub").textContent =
      (showNotReady ? `not-ready reason codes: ${notReady.join(", ")} — ` : "") +
      (EVSE_VERIFIED.has(sample.evse)
        ? "label verified from this charger's own telemetry; (n) is the charger's raw value"
        : "label is community-reported, unverified — Tesla doesn't document these codes; (n) is the charger's raw value");
    if (st.version) {
      tiles.append(statTile("Firmware", "", null, ""));
      const tile = tiles.lastChild;
      tile.querySelector(".tile-value").textContent = st.version.firmware_version || "—";
      tile.querySelector(".tile-value").style.fontSize = "15px";
      tile.querySelector(".tile-sub").textContent = `S/N ${st.version.serial_number || "?"}`;
    }
  }

  function renderSessionCard(sample) {
    sessionCard.textContent = "";
    if (!sample.sessionId) return;
    const started = buf.find((entry) => entry.sessionId === sample.sessionId);
    const startTs = (live.status && live.status.active_session && live.status.active_session.start_ts) || (started && started.ts);
    sessionCard.append(el("div", { class: "chart-card" },
      el("div", { class: "chart-title" }, `Live charging session #${sample.sessionId}`),
      el("dl", { class: "kv" },
        el("dt", {}, "Plugged in"), el("dd", {}, startTs ? `${fmtDT(startTs)} (${fmtDur(sample.ts - startTs)} ago)` : "—"),
        el("dt", {}, "Energy this session"), el("dd", {}, `${fmtNum((sample.energy ?? 0) / 1000, 2)} kWh`),
        el("dt", {}, "State"), el("dd", {}, evseLabel(sample.evse)),
        el("dt", {}, "Device alerts"), el("dd", {},
          (sample.alerts && sample.alerts.length) ? sample.alerts.map((alertId) => alertDisplay(alertId, "device").label).join(", ") : "none")),
      el("div", { class: "note" }, "Full history for this session appears under Sessions once it ends — or open it live: "),
      el("a", { href: `#/sessions/${sample.sessionId}` }, "open session detail")));
  }

  function renderCharts() {
    const xTo = Date.now() / 1000;
    const xFrom = xTo - 900;
    const pts = buf.filter((sample) => sample.ts >= xFrom);
    lineChart(power.box, {
      series: [{ name: "Power (W)", color: colors.s1, points: pts.map((sample) => [sample.ts, sample.power]) }],
      unit: "W", digits: 0, area: true, zeroBase: true, xFrom, xTo, height: 230,
    });
    lineChart(currents.box, {
      series: [
        { name: "Phase A", color: colors.s1, points: pts.map((sample) => [sample.ts, sample.ia]) },
        { name: "Phase B", color: colors.s2, points: pts.map((sample) => [sample.ts, sample.ib]) },
        { name: "Phase C", color: colors.s3, points: pts.map((sample) => [sample.ts, sample.ic]) },
      ],
      unit: "A", digits: 1, zeroBase: true, xFrom, xTo, height: 200,
    });
  }

  function renderThermal(data) {
    thermalCard.textContent = "";
    const forecast = data.forecast, model = data.model || {};
    let chip = null;
    const lines = [];
    if (data.state === "charging" && forecast && forecast.will_trip != null) {
      if (forecast.will_trip && forecast.minutes_to_trip <= 0.5) {
        chip = chipFor("critical", "at the derate threshold now");
      } else if (forecast.will_trip) {
        chip = chipFor("warning", `derate expected ≈ ${fmtT(forecast.trip_ts).slice(0, 5)} (in ~${fmtNum(forecast.minutes_to_trip, 0)} min)`);
        lines.push(`Handle is at ${fmtNum(data.handle_c, 1)} °C and heading to ~${fmtNum(forecast.steady_state_c, 1)} °C — ` +
          `alert 40 raises at ${fmtNum(model.trip_c, 0)} °C and halves the charge current for the rest of the session.`);
        if (forecast.suggested_max_a) {
          lines.push(`Capping the vehicle's charge current at ~${fmtNum(forecast.suggested_max_a, 0)} A now would stay under the limit — ` +
            `a faster charge overall than riding it into the 50% foldback.`);
        }
      } else {
        chip = chipFor("good", "no derate expected");
        lines.push(`Handle is at ${fmtNum(data.handle_c, 1)} °C, settling near ~${fmtNum(forecast.steady_state_c, 1)} °C — ` +
          `below the ${fmtNum(model.trip_c, 0)} °C alert-40 threshold.`);
        if (forecast.sustainable_max_a && forecast.sustainable_max_a < model.ref_current_a) {
          lines.push(`At today's ambient the highest rate that stays under it is ~${fmtNum(forecast.sustainable_max_a, 0)} A.`);
        }
      }
      lines.push(forecast.basis === "trajectory"
        ? "Based on the handle's temperature trajectory over the last few minutes."
        : forecast.ambient_source === "recent_trajectory"
          ? "Based on ambient inferred from the last steady stretch of charging — switches to the live trajectory once the current holds steady for a couple of minutes."
          : "Based on pre-session ambient and charge current — refines as the session warms up.");
    } else if (data.state === "charging") {
      lines.push(forecast && forecast.reason === "current_changed"
        ? "Charge current changed a moment ago — the forecast rebuilds after a couple of minutes at the new rate."
        : "Charging just started — the forecast needs a few minutes of steady data.");
    } else if (data.state === "idle" && forecast) {
      const amb = `${fmtNum(data.ambient_c, 1)} °C (${fmtNum(cToF(data.ambient_c), 0)} °F)`;
      const ambLabel = data.ambient_source === "measured"
        ? "Garage ambient (sensor)"
        : data.ambient_source === "measured_car"
          ? "Garage ambient (car sensor)"
          : `Ambient at the charger ≈ (from the idle handle, ±${fmtNum(data.ambient_se_c || 1.5, 1)} °C)`;
      if (forecast.will_trip) {
        chip = chipFor("warning", "hot enough to derate");
        lines.push(`${ambLabel} ${amb}. A full-rate (${fmtNum(model.ref_current_a, 0)} A) charge started now ` +
          `would hit the ${fmtNum(model.trip_c, 0)} °C handle limit in ~${fmtNum(forecast.minutes_to_trip, 0)} min and drop to half current.`);
        if (forecast.suggested_max_a) {
          lines.push(`Setting the vehicle to ~${fmtNum(forecast.suggested_max_a, 0)} A before plugging in would avoid the derate ` +
            `and beat a full-rate start that folds back to ${fmtNum(model.ref_current_a / 2, 0)} A.`);
        }
      } else {
        chip = chipFor("good", "full-rate charging safe");
        lines.push(`${ambLabel} ${amb}. A full-rate (${fmtNum(model.ref_current_a, 0)} A) charge would settle ` +
          `near ~${fmtNum(forecast.steady_state_c, 1)} °C, below the ${fmtNum(model.trip_c, 0)} °C limit — derates start above ` +
          `~${fmtNum(forecast.safe_ambient_max_c, 0)} °C (${fmtNum(cToF(forecast.safe_ambient_max_c), 0)} °F) ambient.`);
      }
      if (data.ambient_stable === false) lines.push("Handle is still cooling from recent charging, so the ambient estimate reads high.");
    } else if (data.state === "connected") {
      lines.push("Vehicle connected but not charging — the forecast resumes when current flows.");
    } else {
      lines.push("No recent samples to forecast from.");
    }
    // Degradation watch: same fits, watched over time. Rising heat at the
    // same current means added resistance somewhere in the current path.
    const drift = data.drift;
    let driftLine = null;
    // The trend is a modelled slope with ambient and charge current held,
    // not a difference of medians — so the number quoted is what the rise
    // did over the window at fixed conditions, and the covariate that would
    // otherwise have explained it is named when it is doing real work.
    const ambientConfounded = drift && (drift.compromised_by || []).includes("ambient");
    if (drift && drift.lead) {
      driftLine = el("div", { class: "note" },
        chipFor("warning", "heat rise: lead"),
        ` Fitted rise trends +${fmtNum(drift.slope_c_per_day * 30, 1)} °C/month at fixed ambient and current ` +
        `(+${fmtNum(drift.baseline_rise_c, 1)} → +${fmtNum(drift.recent_rise_c, 1)} °C over ${fmtNum(drift.span_days, 0)} days, ` +
        `Δ ${fmtNum(drift.delta_c, 1)} °C) — past the ${fmtNum(drift.floor_c, 1)} °C floor but ` +
        (ambientConfounded
          ? `this install's rise still moves ${fmtNum(drift.ambient_coef_c_per_c, 2)} °C per °C of ambient after the ` +
            "subtraction, so the fits are measuring something besides connector resistance. Not an alert; find that first."
          : `within this install's session-to-session scatter, which needs Δ ≥ ${fmtNum(drift.threshold_c, 1)} °C to ` +
            "confirm. Not an alert; worth a look at the handle and pins."));
    } else if (drift && drift.drifting) {
      driftLine = el("div", { class: "note" },
        chipFor("serious", "heat rise increasing"),
        ` Fitted rise trends +${fmtNum(drift.slope_c_per_day * 30, 1)} °C/month at fixed ambient and current ` +
        `(+${fmtNum(drift.baseline_rise_c, 1)} → +${fmtNum(drift.recent_rise_c, 1)} °C over ${fmtNum(drift.span_days, 0)} days, ` +
        `Δ ${fmtNum(drift.delta_c, 1)} °C). More heat at the same current and ambient means added resistance — ` +
        "inspect the handle and charge-port pins, and have the terminal torque checked." +
        (drift.off_current_n ? ` (${drift.off_current_n} session${drift.off_current_n === 1 ? "" : "s"} away from the usual ` +
        `~${fmtNum(drift.typical_current_a, 0)} A excluded from the comparison.)` : ""));
    }
    // The defaults come from one verified install. Once this install has
    // fits of its own, say plainly when they landed far from those priors:
    // the forecast before the first fit was governed by numbers that did
    // not describe this charger, and a fast tau has a standing cost — the
    // fitter's identifiability gate is floored at the default tau, so short
    // charges on such an install never teach the model.
    const dev = model.prior_deviation;
    let priorNote = "";
    if (model.fitted && dev && dev.notable) {
      const parts = [];
      if (Math.abs(dev.tau_frac) > 0.3) parts.push(`τ ${fmtNum(model.tau_min, 1)} min vs the ${fmtNum(dev.default_tau_min, 0)} min default`);
      if (Math.abs(dev.rise_frac) > 0.3) parts.push(`rise +${fmtNum(model.rise_ref_c, 0)} °C vs the +${fmtNum(dev.default_rise_ref_c, 0)} °C default`);
      priorNote = ` This install differs from the built-in priors (${parts.join("; ")}) — forecasts before its first ` +
        `fitted session were rough` +
        (dev.tau_frac < -0.3 ? `, and with a τ this fast only charges of ≥ ${fmtNum(1.8 * dev.default_tau_min, 0)} min ` +
          "at steady current teach the model." : ".");
    }
    // The handle-proxy ambient rests on the idle-offset model; say whose
    // it is. Calibrated from this install's own sensor history, or the
    // built-in seed from one install — and, without a sensor, how far a
    // proxy read may sit from the truth.
    const io = model.idle_offset;
    const idleNote = !io ? "" : io.source === "calibrated"
      ? ` Idle-offset model calibrated to this install (${fmtNum(io.ref_c, 2)} °C at ${fmtNum(io.ambient_ref_c, 0)} °C from ` +
        `${io.segments} idle segments over ${io.days} days, ±${fmtNum(io.ambient_se_c, 1)} °C).`
      : ` Idle-offset model is the built-in seed from one install (±${fmtNum(io.ambient_se_c, 1)} °C on handle-derived ambient); ` +
        "a stationary sensor posting to /api/ambient calibrates it here automatically.";
    // The current law is a prior (I²) until this install's own fits span
    // enough current to measure it; say which one every forecast rests on.
    const expNote = model.current_exp_fits > 0
      ? ` Heat rise scales as I^${fmtNum(model.current_exp, 2)} here (fitted across ${model.current_exp_fits} free-running ` +
        "sessions; the I² prior over-reads how much lower currents cool the handle)."
      : "";
    const modelNote = `Model: τ ≈ ${fmtNum(model.tau_min, 1)} min, +${fmtNum(model.rise_ref_c, 0)} °C at ${fmtNum(model.ref_current_a, 0)} A — ` +
      (model.fitted ? `fitted from ${model.tau_fits} recorded session ramp${model.tau_fits === 1 ? "" : "s"}.` + priorNote + expNote
                : "defaults from one verified install, used until this charger has fits of its own; refits automatically as sessions accumulate.") +
      (drift && !drift.drifting && !drift.lead ? ` Heat rise stable across ${drift.n} free-running fitted sessions` +
        `${drift.off_current_n ? ` (${drift.off_current_n} off-current session${drift.off_current_n === 1 ? "" : "s"} excluded)` : ""}.` : "") +
      idleNote;
    thermalCard.append(el("div", { class: "chart-card" },
      el("div", { class: "chart-title" }, "Thermal derate forecast", chip ? " " : null, chip),
      ...lines.map((text) => el("div", { class: "note" }, text)),
      driftLine,
      el("div", { class: "chart-sub" }, modelNote)));
  }

  function pushThermal(data) {
    // One point per forecast tick, whether it arrived by stream or by poll.
    if (data.state !== "charging" || !data.forecast || data.forecast.steady_state_c == null) return;
    const ts = data.ts || data.server_ts;
    if (tbuf.length && ts - tbuf[tbuf.length - 1].ts < 1) return;
    const forecast = data.forecast, model = data.model || {};
    tbuf.push({
      ts, steady: forecast.steady_state_c, willTrip: forecast.will_trip,
      mtt: forecast.minutes_to_trip, basis: forecast.basis, suggested: forecast.suggested_max_a,
      rmse: model.fit_rmse_c, trip: model.trip_c, tau: model.tau_min, tripTs: forecast.trip_ts,
    });
    const cutoff = bufferCutoff();
    while (tbuf.length && tbuf[0].ts < cutoff) tbuf.shift();
  }

  // How far past "now" the projection curve extends. 20 min matches the
  // controller's lead-time horizon, so by the time a predicted trip is
  // actionable its intercept with the trip line is on screen.
  const FORECAST_FUTURE_S = 1200;

  function renderForecast() {
    const now = Date.now() / 1000;
    const pinned = sessionAnchorTs();
    const xFrom = pinned != null ? Math.min(pinned - 60, now - 900) : now - 900;
    const latest = tbuf[tbuf.length - 1];
    // Project forward only with a live forecast AND a live handle sample to
    // anchor the curve on — otherwise the future region would extrapolate
    // from stale data and the chart falls back to its measured-only layout.
    const anchor = buf.length ? buf[buf.length - 1] : null;
    const projecting = Boolean(
      latest && now - latest.ts <= 180 && latest.steady != null && latest.tau > 0 &&
      anchor && anchor.tHandle != null && now - anchor.ts <= 120
    );
    // A pinned multi-hour session accumulates thousands of 2 s handle samples;
    // temperatures move on minutes, so thin the drawn line instead of pushing
    // an ever-growing polyline through the SVG on every tick.
    const thin = (points) => {
      const stride = Math.ceil(points.length / 1200);
      return stride > 1
        ? points.filter((_, index) => index % stride === 0 || index === points.length - 1)
        : points;
    };
    const series = [
      { name: "Plug handle", color: colors.s2, points: thin(buf.filter((sample) => sample.ts >= xFrom).map((sample) => [sample.ts, sample.tHandle])) },
      { name: "Projected plateau (if this current holds)", color: colors.s5, dash: "6 4", gap: FORECAST_GAP_S, points: tbuf.map((point) => [point.ts, point.steady]) },
      { name: "Garage ambient", color: colors.s3, points: thin(abuf.filter((point) => point[0] >= xFrom)) },
    ];
    if (projecting) {
      // The model's own forward path from the newest measured sample:
      // T(t) = plateau − (plateau − T_now)·e^(−t/τ). Where this curve meets
      // the 65 °C line IS the predicted trip moment — the intercept is the
      // whole point of extending the axis into the future.
      const tauS = latest.tau * 60;
      const pts = [];
      for (let dt = 0; dt <= FORECAST_FUTURE_S; dt += 30) {
        pts.push([now + dt, latest.steady - (latest.steady - anchor.tHandle) * Math.exp(-dt / tauS)]);
      }
      series.push({ name: "Projected path", color: colors.s5, dash: "2 4", points: pts });
    }
    lineChart(fcast.box, {
      series,
      unit: "°C", digits: 1, zeroBase: true, xFrom, xTo: projecting ? now + FORECAST_FUTURE_S : now, height: 210,
      refLines: [
        { value: HANDLE_TRIP_C, label: `${HANDLE_TRIP_C}°C handle → alert 40 derate` },
        { value: HANDLE_CLEAR_C, label: `${HANDLE_CLEAR_C}°C → clears`, below: true },
      ],
      vlines: projecting ? [{ ts: now, label: "now" }] : [],
    });
    // The sub line spells out the same arithmetic the amp controller's
    // confidence guard runs: margin to trip, measured in fit-noise units.
    const sub = fcast.card.querySelector(".chart-sub");
    if (!latest || now - latest.ts > 180) {
      sub.textContent = "The dashed plateau appears while charging — recomputed every 30 s from the handle's live trajectory. Solid lines are measured.";
    } else if (latest.willTrip) {
      sub.textContent = `Projected to reach ${fmtNum(latest.trip ?? HANDLE_TRIP_C, 0)} °C in ~${fmtNum(latest.mtt, 0)} min` +
        (latest.tripTs ? ` (≈ ${fmtT(latest.tripTs).slice(0, 5)})` : "") +
        (latest.suggested ? ` — capping at ≤ ${fmtNum(latest.suggested, 0)} A avoids the derate.` : ".");
    } else {
      const trip = latest.trip ?? HANDLE_TRIP_C;
      const margin = trip - latest.steady;
      const sigma = latest.rmse > 0 ? margin / latest.rmse : null;
      // A plateau below the live handle means the projection points DOWN —
      // typically right after the amp controller cut current. Name it, so a
      // descending dashed curve reads as recovery rather than a glitch.
      const recovering = anchor && anchor.tHandle != null && latest.steady < anchor.tHandle - 0.3;
      sub.textContent = `${latest.basis} basis · ${recovering ? "recovering, settling toward" : "plateau"} ~${fmtNum(latest.steady, 1)} °C · margin to trip ${fmtNum(margin, 1)} °C` +
        (sigma != null ? ` = ${fmtNum(sigma, 0)}× the model's fit noise` +
          (sigma < 2 ? " — inside the controller's 2× guard band, treated as trip risk" : "") : "") + ".";
    }
  }

  async function loadThermal() {
    try {
      const data = await getJSON("/api/thermal");
      renderThermal(data);
      pushThermal(data);
    } catch { /* keep last card */ }
    try {
      const from = abuf.length ? abuf[abuf.length - 1][0] + 0.001 : Date.now() / 1000 - 900;
      const amb = await getJSON(`/api/ambient?from=${from}`);
      abuf.push(...ambientRows(amb.samples || []).filter((point) => !abuf.length || point[0] > abuf[abuf.length - 1][0]));
      const cutoff = bufferCutoff();
      while (abuf.length && abuf[0][0] < cutoff) abuf.shift();
    } catch { /* no ambient feed yet */ }
    renderForecast();
  }
  loadThermal();
  const thermalTimer = setInterval(loadThermal, 60000);

  if (buf.length) { renderTiles(buf[buf.length - 1]); renderSessionCard(buf[buf.length - 1]); }
  renderCharts();
  renderForecast();

  let lastCharging = null;
  const onMsg = (msg) => {
    if (msg.type === "thermal") { pushThermal(msg); renderForecast(); return; }
    if (msg.type !== "vitals") return;
    const sample = fromSse(msg);
    buf.push(sample);
    const cutoff = bufferCutoff();
    while (buf.length && buf[0].ts < cutoff) buf.shift();
    // Refresh the forecast immediately when charging starts or stops rather
    // than waiting out the poll interval — and scope the prediction to the
    // session: rebuild its recorded ticks on a (re)start, drop them the
    // moment the charge ends so a finished session shows measured lines only.
    if (lastCharging !== null && sample.charging !== lastCharging) {
      if (sample.charging) seedForecasts(sessionAnchorTs() ?? Date.now() / 1000 - 900).then(renderForecast, () => {});
      else tbuf.length = 0;
      loadThermal();
    }
    lastCharging = sample.charging;
    renderTiles(sample);
    renderSessionCard(sample);
    renderCharts();
    renderForecast();
  };
  live.listeners.add(onMsg);
  return () => { live.listeners.delete(onMsg); clearInterval(thermalTimer); };
}

const RANGE_PRESETS = [
  { key: "1h", label: "Last hour", seconds: 3600 },
  { key: "6h", label: "6 hours", seconds: 6 * 3600 },
  { key: "24h", label: "24 hours", seconds: 24 * 3600 },
  { key: "7d", label: "7 days", seconds: 7 * 24 * 3600 },
  { key: "30d", label: "30 days", seconds: 30 * 24 * 3600 },
  { key: "90d", label: "90 days", seconds: 90 * 24 * 3600 },
];
const rangeSeconds = (key) => (RANGE_PRESETS.find((preset) => preset.key === key) || RANGE_PRESETS[3]).seconds;

async function viewSessions(root, rangeKey = "30d") {
  const now = Date.now() / 1000;
  const from = now - rangeSeconds(rangeKey);
  root.append(el("h2", {}, "Charging sessions"));
  root.append(presetRow(RANGE_PRESETS.slice(2), rangeKey, (key) => { render("sessions", key); }));

  const data = await getJSON(`/api/sessions?from=${from}&to=${now}`);
  const wrap = el("div", { class: "tbl-wrap" });
  if (!data.sessions.length) {
    wrap.append(el("div", { class: "empty" }, "No sessions recorded in this range yet. Plug in a vehicle and it will appear here."));
  } else {
    const tbl = el("table", {},
      el("thead", {}, el("tr", {},
        el("th", {}, "#"), el("th", {}, "Plugged in"), el("th", {}, "Unplugged"),
        el("th", { class: "num" }, "Duration"), el("th", { class: "num" }, "Charging time"),
        el("th", { class: "num" }, "Energy (kWh)"), el("th", { class: "num" }, "Peak power (kW)"),
        el("th", { class: "num" }, "Samples"), el("th", {}, "Status"))));
    const tbody = el("tbody", {});
    for (const session of data.sessions) {
      const ongoing = session.end_ts == null;
      const row = el("tr", { class: "clickable", onclick: () => { location.hash = `#/sessions/${session.id}`; } },
        el("td", {}, `#${session.id}`),
        el("td", {}, fmtDT(session.start_ts)),
        el("td", {}, ongoing ? "ongoing" : fmtDT(session.end_ts)),
        el("td", { class: "num" }, fmtDur((ongoing ? now : session.end_ts) - session.start_ts)),
        el("td", { class: "num" }, fmtDur(session.charging_s)),
        el("td", { class: "num" }, fmtNum((session.energy_wh ?? 0) / 1000, 2)),
        el("td", { class: "num" }, fmtNum((session.max_power_w ?? 0) / 1000, 2)),
        el("td", { class: "num" }, fmtNum(session.sample_count, 0)),
        el("td", {}, chipFor(ongoing ? "good" : "muted", ongoing ? "live" : (session.end_reason || "ended").replaceAll("_", " "))));
      tbody.append(row);
    }
    tbl.append(tbody);
    wrap.append(tbl);
  }
  root.append(wrap);
  root.append(el("div", { class: "note" }, "Click a session to review its full recorded telemetry."));
}

function chipFor(sev, text) {
  return el("span", { class: `schip ${sev}` }, el("span", { class: "sdot" }), text);
}

async function viewEnergy(root, rangeKey = "30d") {
  const now = Date.now() / 1000;
  const from = now - rangeSeconds(rangeKey);
  root.append(el("h2", {}, "Charger lifetime"));

  const st = live.status || await getJSON("/api/status");
  const lifetime = st.lifetime;
  const tiles = el("div", { class: "cards" });
  if (lifetime) {
    tiles.append(
      statTile("Energy delivered", fmtNum(lifetime.energy_wh / 1e6, 2), "MWh", "over the charger's whole life"),
      statTile("Charge sessions", fmtNum(lifetime.charge_starts, 0), null, `${fmtNum(lifetime.connector_cycles, 0)} plug-in cycles`),
      statTile("Time charging", fmtNum(lifetime.charging_time_s / 3600, 0), "h", `uptime ${fmtNum(lifetime.uptime_s / 86400, 0)} days`),
      statTile("Thermal foldbacks", fmtNum(lifetime.thermal_foldbacks, 0), null, "times charging was slowed by heat"),
      statTile("Lifetime alerts", fmtNum(lifetime.alert_count, 0), null),
      statTile("Contactor cycles", fmtNum(lifetime.contactor_cycles, 0), null, `${fmtNum(lifetime.contactor_cycles_loaded, 0)} under load`),
    );
  } else {
    tiles.append(el("div", { class: "card" }, el("div", { class: "empty" }, "No lifetime data recorded yet.")));
  }
  root.append(tiles);

  root.append(el("h2", {}, "Energy per day"));
  root.append(presetRow(RANGE_PRESETS.slice(3), rangeKey, (key) => render("energy", key)));
  const daily = chartCard("Daily energy delivered",
    "From the charger's cumulative counter, sampled every minute — days before monitoring began can't be reconstructed");
  root.append(daily.card);

  const data = await getJSON(`/api/lifetime?from=${from}&to=${now}`);
  const byDay = new Map();
  for (const sample of data.samples) {
    if (sample.energy_wh == null) continue;
    const key = fmtDT(sample.ts).slice(0, 10);
    const cur = byDay.get(key);
    if (!cur) byDay.set(key, { min: sample.energy_wh, max: sample.energy_wh });
    else { cur.min = Math.min(cur.min, sample.energy_wh); cur.max = Math.max(cur.max, sample.energy_wh); }
  }
  const bars = [...byDay.entries()].map(([day, range]) => ({ label: day.slice(5), value: (range.max - range.min) / 1000 }));
  barChart(daily.box, { bars, unit: "kWh", digits: 1, seriesName: "Energy", height: 240 });
  const total = bars.reduce((sum, bar) => sum + bar.value, 0);
  if (bars.length) {
    root.append(el("div", { class: "note" },
      `${fmtNum(total, 1)} kWh across ${bars.length} recorded day${bars.length > 1 ? "s" : ""} ` +
      `(avg ${fmtNum(total / bars.length, 1)} kWh/day)`));
  }
}

async function viewSessionDetail(root, id) {
  const colors = COLORS();
  // The skeleton is built once; live refreshes fetch first and then update
  // content in place, so the page never blanks or flashes mid-update.
  const heading = el("h2", {}, `Session #${id}`);
  const tiles = el("div", { class: "cards" });
  const power = chartCard("Power", "Total power over the session");
  const cur = chartCard("Phase currents", "Per-phase current");
  const volt = chartCard("Phase voltages", "Per-phase voltage");
  const temp = chartCard("Temperatures",
    `Plug handle, charger circuit board (PCBA), and processor (MCU). At ${HANDLE_TRIP_C}°C on the handle, alert 40 raises ` +
    `and current is halved (observed on this firmware); the ≈${PCBA_THROTTLE_C}°C line is the community-observed PCBA throttle point. ` +
    `The dashed line is the plateau the forecast predicted at each 30 s tick — where the handle would settle if that current held, ` +
    `not where a short top-off will stop. Faint dots are the model-only estimate before the handle has produced trajectory data; ` +
    `watch the firm line converge onto the measured curve as the fit gets data.`);
  const pilot = chartCard("Pilot & proximity", "J1772 handshake signals — flaky values here often precede charging errors");
  const relay = chartCard("Relay voltages", "Contactor coil drive");
  const eventsWrap = el("div", {});
  const brush = chartCard("Time window",
    "Drag across the strip to zoom every chart and the event list into that window — drag the edges to resize, the middle to pan, click once to reset");
  const brushInfo = el("div", { class: "note" });
  brush.card.append(brushInfo);
  root.append(
    heading,
    el("div", { class: "filters" }, el("a", { class: "chip", href: "#/sessions" }, "← all sessions")),
    tiles,
    brush.card,
    power.card, el("div", { class: "grid-2" }, cur.card, volt.card), temp.card,
    el("div", { class: "grid-2" }, pilot.card, relay.card),
    el("h2", {}, "Events during this session"),
    eventsWrap);

  let ongoing = false;
  // Time-window state: win = [t0, t1] or null (full session). Windowing is
  // pure view filtering — nothing is deleted — and a windowed view re-fetches
  // that range at high resolution for a deeper dive than the whole-session
  // downsample can show.
  let win = null;
  let fullSamples = [];
  let fullEvents = [];
  let fullForecasts = [];
  let sessionRange = [0, 1];
  let winSeq = 0;
  let winTimer = null;

  function renderCharts(samples, xFrom, xTo) {
    lineChart(power.box, {
      series: [{ name: "Power (W)", color: colors.s1, points: samples.map((sample) => [sample.ts, sample.power]) }],
      unit: "W", digits: 0, area: true, zeroBase: true, xFrom, xTo, height: 240,
    });
    lineChart(cur.box, {
      series: [
        { name: "Phase A", color: colors.s1, points: samples.map((sample) => [sample.ts, sample.ia]) },
        { name: "Phase B", color: colors.s2, points: samples.map((sample) => [sample.ts, sample.ib]) },
        { name: "Phase C", color: colors.s3, points: samples.map((sample) => [sample.ts, sample.ic]) },
      ], unit: "A", digits: 1, zeroBase: true, xFrom, xTo, height: 190,
    });
    lineChart(volt.box, {
      series: [
        { name: "Phase A", color: colors.s1, points: samples.map((sample) => [sample.ts, sample.va]) },
        { name: "Phase B", color: colors.s2, points: samples.map((sample) => [sample.ts, sample.vb]) },
        { name: "Phase C", color: colors.s3, points: samples.map((sample) => [sample.ts, sample.vc]) },
      ], unit: "V", digits: 1, xFrom, xTo, height: 190,
    });
    // The recorded forecast history: what the model believed the handle
    // would plateau at, at each 30 s tick. Early guesses run high on thin
    // trajectory data and converge as the fit firms up — that convergence
    // is the point of drawing it against the measured curve.
    // Two series by basis. Before the handle has produced a few minutes of
    // trajectory, the forecaster answers from the model alone (ambient +
    // rise at the present current) — the honest asymptote, but it ramps up
    // from ambient as current ramps and reads like a spike on short
    // top-offs. Those early ticks are drawn faint; the trajectory-based
    // ticks are the line to read. The boundary tick is shared so the two
    // runs join instead of leaving a hole.
    const inWindow = fullForecasts.filter((row) => row.ts >= xFrom && row.ts <= xTo);
    const earlyPts = [], firmPts = [];
    inWindow.forEach((row, idx) => {
      const firm = row.basis === "trajectory";
      const point = [row.ts, row.steady_state_c];
      (firm ? firmPts : earlyPts).push(point);
      const next = inWindow[idx + 1];
      if (!firm && next && next.basis === "trajectory" && next.ts - row.ts <= FORECAST_GAP_S) firmPts.push(point);
    });
    const tempSeries = [
      { name: "Circuit board (PCBA)", color: colors.s1, points: samples.map((sample) => [sample.ts, sample.tPcba]) },
      { name: "Plug handle", color: colors.s2, points: samples.map((sample) => [sample.ts, sample.tHandle]) },
      { name: "Processor (MCU)", color: colors.s3, points: samples.map((sample) => [sample.ts, sample.tMcu]) },
    ];
    if (earlyPts.length) {
      tempSeries.push({ name: "Early estimate (model only, no trajectory yet)", color: colors.s5, dash: "2 4",
        width: 1.5, opacity: 0.45, gap: FORECAST_GAP_S, points: earlyPts });
    }
    if (firmPts.length) {
      tempSeries.push({ name: "Predicted plateau (if this current holds)", color: colors.s5, dash: "6 4",
        gap: FORECAST_GAP_S, points: firmPts });
    }
    lineChart(temp.box, {
      series: tempSeries, unit: "°C", digits: 1, zeroBase: true, xFrom, xTo, height: 190,
      refLines: [
        { value: HANDLE_TRIP_C, label: `${HANDLE_TRIP_C}°C handle → alert 40 derate` },
        { value: PCBA_THROTTLE_C, label: `≈${PCBA_THROTTLE_C}°C PCBA throttle (approx.)` },
      ],
    });
    lineChart(pilot.box, {
      series: [
        { name: "Pilot high", color: colors.s1, points: samples.map((sample) => [sample.ts, sample.pilotHigh]) },
        { name: "Pilot low", color: colors.s2, points: samples.map((sample) => [sample.ts, sample.pilotLow]) },
        { name: "Proximity", color: colors.s3, points: samples.map((sample) => [sample.ts, sample.prox]) },
      ], unit: "V", digits: 1, xFrom, xTo, height: 190,
    });
    lineChart(relay.box, {
      series: [
        { name: "Relay K1", color: colors.s1, points: samples.map((sample) => [sample.ts, sample.relayK1]) },
        { name: "Relay K2", color: colors.s2, points: samples.map((sample) => [sample.ts, sample.relayK2]) },
      ], unit: "V", digits: 1, zeroBase: true, xFrom, xTo, height: 190,
    });
  }

  function renderEvents() {
    const evs = win ? fullEvents.filter((event) => event.ts >= win[0] && event.ts <= win[1]) : fullEvents;
    eventsWrap.replaceChildren(eventsTable(evs));
  }

  function updateBrushInfo() {
    brushInfo.textContent = win
      ? `Window: ${fmtDT(win[0])} → ${fmtT(win[1])} (${fmtDur(win[1] - win[0])}) — full-resolution data for this range`
      : "Showing the full session";
  }

  function renderBrush() {
    timeBrush(brush.box, { samples: fullSamples, range: sessionRange, win, onChange: onBrushChange });
    updateBrushInfo();
  }

  async function applyWindow() {
    const seq = ++winSeq;
    if (!win) {
      renderCharts(fullSamples, sessionRange[0], sessionRange[1]);
      renderEvents();
      return;
    }
    // Immediate feedback from data already in hand…
    renderCharts(fullSamples.filter((sample) => sample.ts >= win[0] && sample.ts <= win[1]), win[0], win[1]);
    renderEvents();
    // …then upgrade to full-resolution samples for the window.
    try {
      const data = await getJSON(`/api/vitals?from=${win[0]}&to=${win[1]}&points=1500`);
      if (seq !== winSeq || !win) return;
      renderCharts(data.samples.map(fromDbRow), win[0], win[1]);
    } catch { /* keep the client-filtered render */ }
  }

  function onBrushChange(newWin) {
    win = newWin;
    updateBrushInfo();
    clearTimeout(winTimer);
    winTimer = setTimeout(applyWindow, 200);
  }

  async function refresh() {
    const data = await getJSON(`/api/sessions/${id}`); // fetch completes before any DOM change
    const session = data.session;
    ongoing = session.end_ts == null;
    const now = Date.now() / 1000;
    const samples = data.samples.map(fromDbRow);

    heading.replaceChildren(`Session #${session.id} `, ongoing ? chipFor("good", "live") : chipFor("muted", "ended"));

    const energyKwh = (session.energy_wh ?? (samples.length ? samples[samples.length - 1].energy : 0) ?? 0) / 1000;
    const maxP = session.max_power_w ?? Math.max(0, ...samples.map((sample) => sample.power || 0));
    // The plug-in time can predate monitoring (derived from the charger's own
    // session timer); charts still start at the first observed sample.
    const firstSeen = samples.length ? samples[0].ts : session.start_ts;
    const backdated = firstSeen - session.start_ts > 120;
    tiles.replaceChildren(
      statTile("Plugged in", fmtDT(session.start_ts).slice(11), null,
        fmtDT(session.start_ts).slice(0, 10) + (backdated ? ` — from charger's timer; monitoring since ${fmtT(firstSeen)}` : "")),
      ongoing
        ? statTile("Status", "Plugged in", null, "session in progress")
        : statTile("Unplugged", fmtDT(session.end_ts).slice(11), null, fmtDT(session.end_ts).slice(0, 10)),
      statTile("Duration", fmtDur((ongoing ? now : session.end_ts) - session.start_ts), null,
        session.charging_s != null ? `charging ${fmtDur(session.charging_s)}` : "charging time totals when the session ends"),
      statTile("Energy", fmtNum(energyKwh, 2), "kWh"),
      statTile("Peak power", fmtNum(maxP / 1000, 2), "kW", session.avg_power_w != null ? `avg ${fmtNum(session.avg_power_w / 1000, 2)} kW` : null),
      statTile("Samples", fmtNum(session.sample_count ?? samples.length, 0), null, "full fidelity retained"));

    fullSamples = samples;
    fullEvents = data.events;
    fullForecasts = (data.forecasts || []).filter((row) => row.steady_state_c != null);
    sessionRange = [backdated ? firstSeen : session.start_ts, ongoing ? now : session.end_ts];
    renderBrush();
    await applyWindow();
  }

  await refresh();

  if (ongoing) {
    // Refresh in place at most every 5s while live; stop once the session ends.
    let timer = null;
    const throttled = (msg) => {
      if (msg.type !== "vitals" && msg.type !== "event") return;
      if (timer) return;
      timer = setTimeout(async () => {
        timer = null;
        try { await refresh(); } catch { /* transient fetch failure; next tick retries */ }
        if (!ongoing) { live.listeners.delete(throttled); }
      }, 5000);
    };
    live.listeners.add(throttled);
    return () => { live.listeners.delete(throttled); if (timer) clearTimeout(timer); };
  }
}

function eventsTable(events) {
  const wrap = el("div", { class: "tbl-wrap" });
  if (!events || !events.length) {
    wrap.append(el("div", { class: "empty" }, "No events in this range."));
    return wrap;
  }
  const tbl = el("table", {},
    el("thead", {}, el("tr", {},
      el("th", {}, "Time (local)"), el("th", {}, "Event"), el("th", {}, "Detail"))));
  const tbody = el("tbody", {});
  for (const ev of events) {
    let detail = "";
    if (ev.detail) {
      try {
        const detailObj = JSON.parse(ev.detail);
        if (ev.kind === "evse_state_change") detail = `${evseLabel(detailObj.from)} → ${evseLabel(detailObj.to)}`;
        else if (ev.kind === "derate_warning")
          detail = `~${fmtNum(detailObj.minutes_to_trip, 0)} min to 65 °C at ${fmtNum(detailObj.current_a, 0)} A` +
            (detailObj.suggested_max_a ? ` — cap vehicle charge current at ${fmtNum(detailObj.suggested_max_a, 0)} A to keep charging` : "");
        else if (ev.kind === "amp_capped" || ev.kind === "amp_restored")
          detail = `${detailObj.from_a != null ? fmtNum(detailObj.from_a, 0) : "?"} → ${fmtNum(detailObj.to_a, 0)} A` +
            (detailObj.minutes_to_trip != null ? ` — forecast had ~${fmtNum(detailObj.minutes_to_trip, 0)} min to 65 °C` :
              detailObj.steady_state_c != null ? ` — plateau read ~${fmtNum(detailObj.steady_state_c, 1)} °C` : "");
        else if (ev.kind === "amp_adjust_failed")
          detail = `could not ${detailObj.attempted} to ${fmtNum(detailObj.to_a, 0)} A — ${detailObj.error || "BLE bridge unreachable"}`;
        else if (ev.kind === "monitor_gap") detail = `no data since ${fmtDT(detailObj.offline_since)} (${fmtDur(detailObj.gap_s)})`;
        else if (ev.kind === "evse_not_ready_change")
          detail = `codes [${(detailObj.from || []).join(", ")}] → [${(detailObj.to || []).join(", ")}] (undocumented)`;
        else if ((ev.kind === "alert_raised" || ev.kind === "alert_cleared") && detailObj.alert != null) {
          const disp = alertDisplay(detailObj.alert, "device");
          detail = disp.sub ? `${disp.label} · ${disp.sub}` : disp.label;
        }
        else if (ev.kind === "session_start" && detailObj.backdated_s)
          detail = `session_id: ${detailObj.session_id} · start backdated ${fmtDur(detailObj.backdated_s)} from the charger's session timer`;
        else detail = Object.entries(detailObj).map(([key, value]) => `${key}: ${value}`).join(" · ");
      } catch { detail = String(ev.detail); }
    }
    tbody.append(el("tr", {},
      el("td", {}, fmtDT(ev.ts)),
      el("td", {}, chipFor(eventSeverity(ev.kind), eventLabel(ev.kind))),
      el("td", {}, el("code", { class: "mono" }, detail))));
  }
  tbl.append(tbody);
  wrap.append(tbl);
  return wrap;
}

async function viewWifi(root, rangeKey = "24h") {
  const colors = COLORS();
  const now = Date.now() / 1000;
  const from = now - rangeSeconds(rangeKey);
  root.append(el("h2", {}, "Wi-Fi health"));
  root.append(presetRow(RANGE_PRESETS.slice(0, 4), rangeKey, (key) => render("wifi", key)));

  const [data, evData] = await Promise.all([
    getJSON(`/api/wifi?from=${from}&to=${now}`),
    getJSON(`/api/events?from=${from}&to=${now}&kinds=wifi_disconnected,wifi_reconnected,internet_lost,internet_restored,poll_error,poll_recovered`),
  ]);
  const st = live.status || await getJSON("/api/status");
  const wifi = st.wifi;

  const tiles = el("div", { class: "cards" });
  if (wifi) {
    tiles.append(
      statTile("Charger Wi-Fi", "", null, ""),
      statTile("Internet (charger → Tesla)", "", null, ""),
      statTile("Signal", fmtNum(wifi.signal_strength, 0), "%", `RSSI ${fmtNum(wifi.rssi, 0)} dBm · SNR ${fmtNum(wifi.snr, 0)} dB`),
      statTile("Network", "", null, ""));
    const [wifiTile, netTile, , netInfo] = tiles.children;
    wifiTile.querySelector(".tile-value").replaceChildren(chipFor(wifi.connected ? "good" : "critical", wifi.connected ? "connected" : "disconnected"));
    wifiTile.querySelector(".tile-sub").textContent = `as of ${fmtDT(wifi.ts)}`;
    netTile.querySelector(".tile-value").replaceChildren(chipFor(wifi.internet ? "good" : "warning", wifi.internet ? "reachable" : "unreachable"));
    netTile.querySelector(".tile-sub").textContent = "the charger's own cloud link — the monitor never uses it";
    netInfo.querySelector(".tile-value").textContent = wifi.ssid || "—";
    netInfo.querySelector(".tile-value").style.fontSize = "16px";
    netInfo.querySelector(".tile-sub").textContent = `${wifi.infra_ip || "?"} · ${wifi.mac || "?"}`;
  } else {
    tiles.append(el("div", { class: "card" }, el("div", { class: "empty" }, "No Wi-Fi data recorded yet.")));
  }
  root.append(tiles);

  const pts = data.samples;
  const rssi = chartCard("RSSI", "Received signal strength, dBm — higher (less negative) is better");
  const snr = chartCard("Signal-to-noise ratio", "dB — above ~20 dB is healthy");
  const sig = chartCard("Signal strength", "Charger-reported quality, %");
  root.append(el("div", { class: "grid-3" }, rssi.card, snr.card, sig.card));
  lineChart(rssi.box, { series: [{ name: "RSSI", color: colors.s1, points: pts.map((sample) => [sample.ts, sample.rssi]) }], unit: "dBm", digits: 0, xFrom: from, xTo: now, height: 170 });
  lineChart(snr.box, { series: [{ name: "SNR", color: colors.s1, points: pts.map((sample) => [sample.ts, sample.snr]) }], unit: "dB", digits: 0, xFrom: from, xTo: now, height: 170 });
  lineChart(sig.box, { series: [{ name: "Signal", color: colors.s1, points: pts.map((sample) => [sample.ts, sample.signal_strength]) }], unit: "%", digits: 0, zeroBase: true, xFrom: from, xTo: now, height: 170 });

  root.append(el("h2", {}, "Connectivity events"));
  root.append(eventsTable(evData.events));
}

async function viewAlerts(root, rangeKey = "7d") {
  const colors = COLORS();
  const now = Date.now() / 1000;
  const from = now - rangeSeconds(rangeKey);
  root.append(el("h2", {}, "Alerts"));
  const [data, thermalData, calEvents] = await Promise.all([
    getJSON(`/api/alerts?from=${from}&to=${now}`),
    getJSON("/api/thermal").catch(() => null),
    getJSON(`/api/events?from=${now - 120 * 86400}&to=${now}&kinds=idle_offset_calibrated`).catch(() => null),
    loadAlertCodes(),
  ]);

  const activeWrap = el("div", { class: "cards" });
  if (!data.active.length) {
    activeWrap.append(el("div", { class: "card" },
      el("div", { class: "tile-label" }, "Active alerts"),
      el("div", { class: "tile-value" }, chipFor("good", "none")),
      el("div", { class: "tile-sub" }, "the charger reports no active alerts")));
  } else {
    for (const alertItem of data.active) {
      const disp = alertDisplay(alertItem.alert, alertItem.source);
      // Verified descriptions can run to a paragraph; inline only the first
      // sentence (the official alert text) and keep the full description in
      // the hover tooltip, like the banner and history table. The card spans
      // the grid row so a lone active alert doesn't render as a tall column.
      const firstSentence = disp.sub ? disp.sub.split(". ")[0] : null;
      const card = el("div", { class: "card wide" },
        el("div", { class: "tile-label" }, `${alertItem.source} alert`),
        el("div", { class: "tile-value" }, chipFor(alertItem.source === "wifi" ? "serious" : "critical", disp.label)),
        el("div", { class: "tile-sub" },
          `since ${fmtDT(alertItem.first_ts)} (${fmtDur(now - alertItem.first_ts)})` + (firstSentence ? ` · ${firstSentence}` : "")));
      if (disp.sub) card.title = disp.sub;
      activeWrap.append(card);
    }
  }
  root.append(activeWrap);

  // Degradation watch: fitted heat rise per charging segment at reference
  // current. Prediction uses the rolling median, which would silently follow
  // a slow increase; this trend is where a contact/wiring problem shows.
  const fits = ((thermalData && thermalData.session_fits) || []).filter((fit) => fit.rise_ref_c != null);
  if (fits.length >= 2) {
    const drift = thermalData.drift;
    const rise = chartCard("Handle heat rise per charging segment",
      `Fitted steady-state rise above ambient, normalized to ${fmtNum(thermalData.model.ref_current_a, 0)} A. ` +
      "A sustained climb at the same current means added resistance in the current path — inspect before it becomes heat.");
    root.append(rise.card);
    // An adopted idle-offset calibration reinterprets every proxy-tier fit
    // at once; mark it, so a step here carries its explanation instead of
    // reading as the connector changing.
    const calMarks = ((calEvents && calEvents.events) || []).map((ev) => ({ ts: ev.ts, label: "idle-offset recalibrated" }));
    lineChart(rise.box, {
      series: [{ name: "Rise (°C)", color: colors.s1, points: fits.map((fit) => [fit.start_ts, fit.rise_ref_c]) }],
      unit: "°C", digits: 1, zeroBase: true, height: 180, vlines: calMarks,
    });
    if (drift) {
      // The verdict carries its own uncertainty — a slope from a handful of
      // fits is a lead, not a conviction, and the note must show which.
      const [ciLo, ciHi] = drift.delta_ci95_c || [null, null];
      const sureness = ciLo == null ? "" :
        ` · 95% CI ${fmtNum(ciLo, 1)}..${fmtNum(ciHi, 1)} °C from n=${drift.n}`;
      const pooled = drift.cross_current_n
        ? ` (${drift.cross_current_n} ambient-bracketed fit${drift.cross_current_n > 1 ? "s" : ""} pooled from other charge currents)`
        : "";
      // The alert threshold is the larger of the materiality floor and
      // what this install's own scatter needs to clear zero — so the same
      // delta is an alert on a quiet install and a lead on a noisy one.
      const thresholdNote = `alert threshold Δ ≥ ${fmtNum(drift.threshold_c, 1)} °C` +
        (drift.threshold_c > drift.floor_c + 0.05
          ? ` (the ${fmtNum(drift.floor_c, 1)} °C floor, raised to what this install's scatter needs to confirm)`
          : ` (the ${fmtNum(drift.floor_c, 1)} °C floor)`);
      const summary = `+${fmtNum(drift.baseline_rise_c, 1)} → +${fmtNum(drift.recent_rise_c, 1)} °C over ` +
        `${fmtNum(drift.span_days, 0)} days (${fmtNum(drift.slope_c_per_day * 30, 2)} °C/month)`;
      rise.card.append(el("div", { class: "note" },
        (drift.drifting
          ? `Confirmed: ${summary} (Δ ${fmtNum(drift.delta_c, 1)} °C; ${thresholdNote}) — a monitor alert is active`
          : drift.lead
            ? `Lead: ${summary} (Δ ${fmtNum(drift.delta_c, 1)} °C, past the floor but not yet confirmed; ${thresholdNote}) — ` +
              "no alert; more sessions will settle it"
            : `Stable: ${summary} (${thresholdNote})`) + sureness + pooled + "."));
      // What the trend was actually held against, and what it could not be
      // held against. A slope is only as meaningful as its controls, so the
      // covariates are named rather than left implicit — and an install
      // whose rise still tracks ambient is told so plainly, because that is
      // the finding, not a footnote to it.
      const covs = drift.covariates || [];
      rise.card.append(el("div", { class: "note" },
        `Estimated by regressing fitted rise on time` +
        (covs.length ? ` while holding ${covs.join(" and ")}` : ", with no covariate varying enough to hold") +
        `; residual scatter ±${fmtNum(drift.resid_sd_c, 1)} °C on ${drift.dof} degrees of freedom` +
        (drift.current_coef_c_per_a != null
          ? `. Charge current carries ${fmtNum(drift.current_coef_c_per_a, 2)} °C per amp here — the residual ` +
            "error in the I² normalization, absorbed rather than left to masquerade as a trend"
          : "") + "."));
      if (drift.ambient_coef_c_per_c != null) {
        const confounded = (drift.compromised_by || []).includes("ambient");
        rise.card.append(el("div", { class: "note" },
          `Rise vs ambient: ${fmtNum(drift.ambient_coef_c_per_c, 2)} ± ${fmtNum(drift.ambient_coef_se, 2)} °C per °C. ` +
          (confounded
            ? "Subtracting ambient was supposed to leave a number that depends on the connector and not the weather; " +
              "here it did not, so something the model does not carry — multi-day heat soak, a charger regulating to a " +
              "fixed handle temperature, a badly sited sensor — is inside the measurement. The trend above is adjusted " +
              "for it, but this install can raise a lead and never an alert until it is found."
            : "Flat enough that the ambient subtraction is doing its job.")));
      }
      // Regulated windows are the fits the charger wrote itself: current
      // trimmed back as the handle warmed, so the plateau is a setpoint and
      // its "rise" tracks how close the handle got to the limit. Excluding
      // them is what makes the rest comparable; saying how many were
      // excluded is what keeps a thin verdict from looking well-fed.
      if (drift.regulated_n) {
        rise.card.append(el("div", { class: "note" },
          `${drift.regulated_n} further fit${drift.regulated_n === 1 ? " was" : "s were"} excluded: the charger trimmed ` +
          "charge current back inside the ramp window, so the plateau it reached was one the charger held, not the " +
          "connector's own. A charge at a current low enough to run unregulated end to end is worth more to this watch " +
          "than several at full rate."));
      }
    }
    // Ambient bracketing: fits that read ambient at both ends of the load
    // window are de-trended for weather that moved during the charge — the
    // difference between "the garage warmed 3 °C" and "the connector is
    // going bad". Start-only fits carry that ambiguity; say so.
    const bracketed = fits.filter((fit) => fit.ambient_drift_c != null);
    if (bracketed.length) {
      const maxDrift = bracketed.reduce(
        (acc, fit) => Math.abs(fit.ambient_drift_c) > Math.abs(acc) ? fit.ambient_drift_c : acc, 0);
      rise.card.append(el("div", { class: "note" },
        `Ambient bracketing: ${bracketed.length} of ${fits.length} fits read ambient at both ends of ` +
        `their load window and are corrected for in-window ambient drift ` +
        `(largest ${maxDrift > 0 ? "+" : ""}${fmtNum(maxDrift, 1)} °C); the rest assume it held still.`));
    }
    // Verified-baseline anchor: without one, "baseline" only means "the
    // first charges the monitor happened to see". After a hardware
    // inspection, anchoring here makes the comparison mean "vs verified
    // healthy" — the claim the alert text is actually making.
    const anchorTs = thermalData.baseline_anchor_ts;
    const anchorRow = el("div", { class: "filters" },
      el("span", { class: "flabel" }, "Baseline"),
      el("span", { class: "note" }, anchorTs
        ? `anchored at ${fmtDT(anchorTs)} — fits before it sit out the drift comparison. `
        : "all recorded fits (hardware never verified). After an inspection, anchor here so the " +
          "baseline means “verified healthy”. "));
    const anchorBtn = el("button", { class: "chip", onclick: async () => {
      const verb = anchorTs ? "Clear the verified-baseline anchor?" :
        "Anchor the baseline now? Only fits recorded from this moment on will form the drift baseline. " +
        "Do this right after the hardware has been inspected and verified (or fixed).";
      if (!window.confirm(verb)) return;
      await fetch("/api/thermal/baseline-anchor", { method: anchorTs ? "DELETE" : "POST",
        headers: { "Content-Type": "application/json" },
        body: anchorTs ? undefined : JSON.stringify({}) });
      render("alerts", rangeKey);
    } }, anchorTs ? "Clear anchor" : "Mark hardware verified — anchor baseline now");
    anchorRow.append(anchorBtn);
    rise.card.append(anchorRow);

    // Rise vs ambient: the confounder detector. Healthy hardware with a
    // complete thermal model shows a flat cloud — the fitted rise should not
    // care what the garage temperature was, because ambient is already
    // subtracted out. A cloud that still slopes upward with ambient means
    // the model is missing an environment term (heat-soaked cable/structure
    // in an uninsulated garage, not the weather at fit time); a flat cloud
    // sitting higher than the old fits at the same ambient is hardware.
    const scatter = chartCard("Heat rise vs ambient",
      "Each completed charge adds a point: fitted rise (48 A-normalized) against the ambient measured for " +
      "that load window. Flat cloud = model complete, ambient truly removed. Upward slope = residual " +
      "environment effect (e.g. multi-day heat soak) still masquerading as rise. Elevated-but-flat = " +
      "genuine added resistance. Hover a point for its session.");
    root.append(scatter.card);
    const fitPoint = (fit) => {
      const ambient = fit.ambient_end_c != null ? (fit.ambient_c + fit.ambient_end_c) / 2 : fit.ambient_c;
      return [ambient, fit.rise_ref_c, { ...fit, window_ambient: ambient }];
    };
    const typicalRise = thermalData.model.rise_ref_c;
    const ttRow = (name, value) => {
      const row = el("div", { class: "tt-row" });
      row.append(el("span", { class: "tt-name" }, name), el("span", { class: "tt-val" }, value));
      return row;
    };
    scatterChart(scatter.box, {
      xLabel: "window ambient, °C",
      series: [
        { name: "ambient-bracketed", color: colors.s1,
          points: fits.filter((fit) => fit.ambient_drift_c != null && fit.ambient_c != null).map(fitPoint) },
        { name: "start-only ambient", color: colors.s3,
          points: fits.filter((fit) => fit.ambient_drift_c == null && fit.ambient_c != null).map(fitPoint) },
      ],
      height: 210, zeroBase: true,
      tip: (fit) => {
        const nodes = [el("div", { class: "tt-time" }, `Session ${fit.session_id} · ${fmtDT(fit.start_ts)}`)];
        nodes.push(ttRow("heat rise", `+${fmtNum(fit.rise_ref_c, 1)} °C @ 48 A`));
        nodes.push(ttRow("window ambient", `${fmtNum(fit.window_ambient, 1)} °C (${fmtNum(cToF(fit.window_ambient), 0)} °F)`));
        nodes.push(ttRow("charge current", `${fmtNum(fit.current_a, 1)} A`));
        const srcNames = { measured: "garage sensor", measured_car: "car sensor",
          cooldown_tail: "cool-down tail", pre_idle: "pre-charge idle" };
        nodes.push(ttRow("ambient read", fit.ambient_drift_c != null
          ? `both ends (drifted ${fit.ambient_drift_c > 0 ? "+" : ""}${fmtNum(fit.ambient_drift_c, 1)} °C, corrected)`
          : `${srcNames[fit.ambient_source] || "pre-charge idle"} only`));
        // What the number means: this charge made the handle settle this far
        // above the garage air (scaled to 48 A) — compared against what this
        // install typically does. Position on the x-axis is context, not
        // cause: ambient is already subtracted, so a healthy install reads
        // about the same rise at any garage temperature.
        const delta = fit.rise_ref_c - typicalRise;
        nodes.push(el("div", { class: "tt-note" },
          Math.abs(delta) < 1.5
            ? `In line with this install's typical +${fmtNum(typicalRise, 0)} °C rise — the connector made a normal amount of heat for this current.`
            : delta > 0
              ? `Ran ${fmtNum(delta, 1)} °C hotter than this install's typical +${fmtNum(typicalRise, 0)} °C — extra heat at the connector beyond what garage temperature explains.`
              : `Ran ${fmtNum(-delta, 1)} °C cooler than this install's typical +${fmtNum(typicalRise, 0)} °C rise.`));
        return nodes;
      },
    });
  }

  // Circuit resistance per charge: the electrical counterpart of the heat-rise
  // watch, measured upstream of the charger where the heat-rise watch can't
  // see. Fetched on its own, so a cold first fit (seconds on a long history)
  // never holds up the rest of the page.
  const circuitCard = chartCard("Circuit resistance per charge",
    "Resistance from the charger back to the utility transformer, read from how far the voltage sags as each " +
    "charge ramps up. A loosening termination anywhere upstream (breakers, panel and subpanel lugs, feeder and " +
    "branch wiring) adds resistance here directly; the handle's temperature sensor can't see heat at those. The " +
    "handle and cable sit downstream of the measurement; the heat-rise chart covers them.");
  root.append(circuitCard.card);
  circuitCard.box.append(el("div", { class: "empty" }, "Fitting start-of-charge ramps…"));
  getJSON("/api/circuit").then((circ) => {
    const circFits = circ.fits || [];
    if (!circFits.length) {
      circuitCard.box.textContent = "";
      circuitCard.box.append(el("div", { class: "empty" },
        "No start-of-charge ramps fitted yet: each charge adds one once its current has ramped up."));
      return;
    }
    const trend = circ.trend;
    // Plot what the trend compares: one median per session, since the
    // verified-baseline anchor, at the install's typical charge current. Not
    // zero-based: a few milliohms on a hundred is the whole story.
    const shown = trend ? trend.points.map((point) => [point.ts, point.z_mohm])
      : circFits.map((fit) => [fit.ts, fit.z_mohm]);
    lineChart(circuitCard.box, {
      series: [{ name: trend ? "Session median (mΩ)" : "Resistance (mΩ)", color: colors.s1, points: shown }],
      unit: "mΩ", digits: 1, zeroBase: false, height: 180,
    });
    if (!trend) {
      circuitCard.card.append(el("div", { class: "note" },
        `${circFits.length} ramp${circFits.length === 1 ? "" : "s"} fitted. The trend needs at least 10 ` +
        `charges at the install's usual current spanning 14 days` +
        `${circ.baseline_anchor_ts ? " since the verified-baseline anchor" : ""}.`));
      return;
    }
    const [ciLo, ciHi] = trend.delta_ci_mohm;
    // A rise is called by the step check only (the newest two weeks against
    // the first weeks after the baseline); the slope is context. The floor
    // is the resistance that makes floor_w at the usual current.
    const floorNote = `${fmtNum(trend.floor_mohm, 1)} mΩ, ${fmtNum(trend.floor_w, 0)} W at one termination at ` +
      `${fmtNum(trend.typical_peak_a, 0)} A`;
    const step = trend.step;
    const stepHalf = step ? (step.ci_mohm[1] - step.ci_mohm[0]) / 2 : null;
    const stepNote = step
      ? `last ${fmtNum(step.days, 0)} days ${step.mohm >= 0 ? "+" : ""}${fmtNum(step.mohm, 1)} mΩ against the ` +
        `first weeks after the baseline (±${fmtNum(step.se_mult, 0)} SE ${fmtNum(step.ci_mohm[0], 1)}..` +
        `${fmtNum(step.ci_mohm[1], 1)})`
      : `the step check needs at least 5 charges in the last 14 days`;
    const awayDays = circ.server_ts && trend.last_charge_ts ? (circ.server_ts - trend.last_charge_ts) / 86400 : 0;
    const awayNote = awayDays >= 2 ? ` (to the last charge, ${fmtNum(awayDays, 0)} days ago)` : "";
    const summary = `${fmtNum(trend.median_mohm, 1)} mΩ median over ${trend.n} charges; ${stepNote}${awayNote}; ` +
      `overall ${fmtNum(trend.slope_mohm_per_month, 2)} mΩ/month (Δ ${fmtNum(trend.delta_mohm, 1)} mΩ over ` +
      `${fmtNum(trend.span_days, 0)} days, ±${fmtNum(trend.slope_se_mult, 0)} SE ${fmtNum(ciLo, 1)}..` +
      `${fmtNum(ciHi, 1)}); floor ${floorNote}`;
    const why = (trend.uncontrolled || []).includes("no_ambient")
      ? "Not held against ambient, so a season can look like this; it can't be confirmed without an ambient sensor."
      : trend.confirmed_now
        ? "Confirmed on the latest charge only; it must hold over the last three to be called."
        : "More charges will settle it.";
    circuitCard.card.append(el("div", { class: "note" },
      trend.rising
        ? `Rising: ${summary}. Inspect the terminations from the charger back to the main panel.`
        : trend.lead
          ? `Lead: ${summary}. Past the floor but not confirmed. ${why}`
          : ciHi < 0 && !(trend.covariates || []).length
            ? `Falling: ${summary}. Not a fault: without an ambient term this is most often the season, since ` +
              "conductor resistance falls as it cools."
            : ciHi < 0
              ? `Falling: ${summary}. Not a fault, but worth a look if it continues: a utility-side change ` +
                "(a transformer swap, service work) moves this too."
              : `Stable: ${summary}.`));
    if (step && stepHalf > 2 * trend.floor_mohm) {
      // Typical when the baseline was set in another season: the step then
      // leans on the ambient correction and says less until the season
      // comes round, rather than guessing.
      const gap = step.ambient_gap_c;
      circuitCard.card.append(el("div", { class: "note" },
        `For now the step check can only confirm a change of about ${fmtNum(stepHalf, 0)} mΩ` +
        (Math.abs(gap) >= 5
          ? `: the last two weeks were ${fmtNum(Math.abs(gap), 0)} °C ${gap < 0 ? "colder" : "warmer"} than the ` +
            "baseline weeks, so the comparison leans on the ambient correction. It sharpens as the season " +
            "comes back towards the baseline's."
          : ", because there are few charges in the last two weeks or they scatter widely.")));
    }
    circuitCard.card.append(el("div", { class: "note" },
      `Charge-to-charge scatter ±${fmtNum(trend.resid_sd_mohm, 1)} mΩ, from ${trend.ramps} ramps.` +
      (trend.ambient_coef_mohm_per_c != null
        ? (trend.ambient_bounded
          ? " The fitted ambient term came out negative, which conductors don't do (a change overlapping the " +
            "season can cause it), so the verdict was checked with no ambient effect and with the whole circuit " +
            "following air temperature."
          : "") +
          ` Held against ambient: ${fmtNum(trend.ambient_coef_mohm_per_c, 2)} ± ` +
          `${fmtNum(trend.ambient_coef_se, 2)} mΩ per °C. Conductor resistance rises about 0.4% per °C, so a ` +
          "small positive value is expected; without this term the seasons would read as a trend. The sensor " +
          "only tracks the conductors near it, so the correction is partial on a long or buried run."
        : " Not yet held against ambient: that needs a sensor covering most charges across at least 4 °C.") +
      (trend.off_peak_n
        ? ` ${trend.off_peak_n} ramp${trend.off_peak_n === 1 ? "" : "s"} away from the usual ` +
          `${fmtNum(trend.typical_peak_a, 0)} A sit out: a different current is a different operating point.`
        : "") +
      (trend.scatter_rejected_n
        ? ` ${trend.scatter_rejected_n} ramp${trend.scatter_rejected_n === 1 ? "" : "s"} too scattered about ` +
          "the line to trust (most often a household load switching mid-ramp) sit out."
        : "") +
      " Intervals are nominal: charges share slow conditions, and a run buried or in a basement follows a " +
      "temperature the sensor doesn't see, so an occasional false lead or rise is possible. " +
      "See docs/circuit-resistance.md for what this can't see."));
  }).catch(() => {
    circuitCard.box.textContent = "";
    circuitCard.box.append(el("div", { class: "empty" }, "Circuit resistance is unavailable right now."));
  });

  root.append(el("h2", {}, "Alert history"));
  root.append(presetRow(RANGE_PRESETS.slice(2), rangeKey, (key) => render("alerts", key)));
  const wrap = el("div", { class: "tbl-wrap" });
  if (!data.history.length) {
    wrap.append(el("div", { class: "empty" }, "No alerts recorded in this range."));
  } else {
    const tbl = el("table", {},
      el("thead", {}, el("tr", {},
        el("th", {}, "Alert"), el("th", {}, "Source"), el("th", {}, "First seen"),
        el("th", {}, "Cleared"), el("th", { class: "num" }, "Duration"), el("th", {}, "Status"))));
    const tbody = el("tbody", {});
    for (const alertItem of data.history) {
      const disp = alertDisplay(alertItem.alert, alertItem.source);
      const cell = el("td", {}, disp.label);
      if (disp.sub) cell.title = disp.sub;
      tbody.append(el("tr", {},
        cell, el("td", {}, alertItem.source),
        el("td", {}, fmtDT(alertItem.first_ts)),
        el("td", {}, alertItem.cleared_ts ? fmtDT(alertItem.cleared_ts) : "—"),
        el("td", { class: "num" }, fmtDur((alertItem.cleared_ts ?? now) - alertItem.first_ts)),
        el("td", {}, alertItem.active ? chipFor("critical", "active") : chipFor("good", "cleared"))));
    }
    tbl.append(tbody);
    wrap.append(tbl);
  }
  root.append(wrap);

  // The official fault-category table is static reference material; it lives
  // on its own page so the timeline below stays one short scroll away.
  root.append(el("div", { class: "note" },
    el("a", { href: "#/alerts/reference" }, "Alert reference — official fault categories →"),
    " Tesla's LED blink patterns and what each fault means."));

  root.append(el("h2", {}, "Event timeline"),
    el("div", { class: "note" },
      "Every recorded state change with its exact local timestamp — use this to reconstruct the operating conditions around an error, " +
      "then open the matching session for the telemetry at that moment."));

  // The timeline grows without bound, so it gets its own range, category
  // filters, and incremental paging — independent of the page-level range
  // so narrowing the timeline doesn't refetch the alert history above.
  const EVENT_GROUPS = [
    { key: "charging", label: "Charging & sessions",
      kinds: ["session_start", "session_end", "charging_start", "charging_stop"] },
    { key: "evse", label: "EVSE state",
      kinds: ["evse_state_change", "evse_not_ready_change"] },
    { key: "alerts", label: "Alerts & thermal",
      kinds: ["alert_raised", "alert_cleared", "thermal_drift", "thermal_drift_cleared",
              "derate_warning", "derate_warning_cleared", "charger_reboot",
              "amp_capped", "amp_restored", "amp_adjust_failed"] },
    { key: "conn", label: "Connectivity",
      kinds: ["poll_error", "poll_recovered", "wifi_disconnected", "wifi_reconnected",
              "internet_lost", "internet_restored"] },
    { key: "monitor", label: "Monitor",
      kinds: ["monitor_start", "monitor_stop", "monitor_gap", "firmware_changed"] },
  ];
  const TL_PAGE = 100;
  const tl = { rangeKey, groups: new Set(EVENT_GROUPS.map((group) => group.key)), events: [], shown: TL_PAGE };
  const tlControls = el("div", {});
  const tlInfo = el("div", { class: "note" });
  const tlBody = el("div", {});
  const tlPager = el("div", { class: "filters" });
  root.append(tlControls, tlInfo, tlBody, tlPager);

  function tlVisibleEvents() {
    // With every category on, pass everything through — including any event
    // kind added later that no group lists yet.
    if (tl.groups.size === EVENT_GROUPS.length) return tl.events;
    const kinds = new Set(EVENT_GROUPS.filter((group) => tl.groups.has(group.key))
      .flatMap((group) => group.kinds));
    return tl.events.filter((event) => kinds.has(event.kind));
  }

  function tlRender() {
    const evs = tlVisibleEvents();
    const visible = evs.slice(0, tl.shown);
    tlBody.replaceChildren(eventsTable(visible));
    const filtered = tl.groups.size < EVENT_GROUPS.length;
    tlInfo.textContent =
      `${evs.length}${tl.events.length >= 2000 ? "+" : ""} event${evs.length === 1 ? "" : "s"} in range` +
      (filtered ? ` (filtered from ${tl.events.length})` : "") +
      (visible.length < evs.length ? ` — showing the newest ${visible.length}` : "") +
      (tl.events.length >= 2000 ? " · range capped at the most recent 2000; narrow the range for older events" : "");
    tlPager.replaceChildren();
    if (visible.length < evs.length) {
      tlPager.append(
        el("button", { class: "chip", onclick: () => { tl.shown += TL_PAGE; tlRender(); } },
          `Show ${Math.min(TL_PAGE, evs.length - visible.length)} more`),
        el("button", { class: "chip", onclick: () => { tl.shown = evs.length; tlRender(); } },
          `Show all ${evs.length}`));
    }
  }

  function tlControlsRender() {
    const rangeRow = presetRow(RANGE_PRESETS, tl.rangeKey, (key) => {
      tl.rangeKey = key;
      tl.shown = TL_PAGE;
      tlFetch();
    });
    const filterRow = el("div", { class: "filters" }, el("span", { class: "flabel" }, "Show"));
    for (const group of EVENT_GROUPS) {
      filterRow.append(el("button", {
        class: "chip" + (tl.groups.has(group.key) ? " active" : ""),
        onclick: () => {
          if (tl.groups.has(group.key)) tl.groups.delete(group.key);
          else tl.groups.add(group.key);
          tl.shown = TL_PAGE;
          tlControlsRender();
          tlRender();
        },
      }, group.label));
    }
    tlControls.replaceChildren(rangeRow, filterRow);
  }

  async function tlFetch() {
    tlControlsRender();
    tlInfo.textContent = "Loading events…";
    try {
      const nowTs = Date.now() / 1000;
      const data = await getJSON(`/api/events?from=${nowTs - rangeSeconds(tl.rangeKey)}&to=${nowTs}`);
      tl.events = data.events; // newest first from the API
    } catch {
      tlInfo.textContent = "Could not load events.";
      return;
    }
    tlRender();
  }

  await tlFetch();
}

/* ---------------- router ---------------- */

let lastViewKey = "";

async function viewAlertReference(root) {
  // Official fault categories (from Tesla's Gen 3 manual) as a reference —
  // the numeric API codes themselves are undocumented by Tesla, so an
  // unmapped code can be cross-read against the charger's LED blink pattern.
  await loadAlertCodes(); // deep links can land here before the boot fetch resolves
  root.append(el("div", { class: "note" }, el("a", { href: "#/alerts" }, "← Alerts & events")));
  root.append(el("h2", {}, "Alert reference — official fault categories"),
    el("div", { class: "note" },
      "Tesla documents Wall Connector faults by LED blink pattern, not by the numeric codes the local API reports. " +
      "If an undocumented code appears here, check the charger's LED and the Tesla app (it names active alerts), " +
      "then teach the monitor by adding the code to alert_codes.json."));
  const cats = (alertCodes && alertCodes.categories) || [];
  if (!cats.length) {
    root.append(el("div", { class: "empty" }, "No fault-category reference data available."));
    return;
  }
  const rtbl = el("table", {},
    el("thead", {}, el("tr", {}, el("th", {}, "LED"), el("th", {}, "Fault"), el("th", {}, "Meaning / action"))));
  const rbody = el("tbody", {});
  for (const category of cats) {
    rbody.append(el("tr", {},
      el("td", {}, category.led),
      el("td", {}, category.label),
      el("td", { style: "white-space:normal" }, category.description)));
  }
  rtbl.append(rbody);
  root.append(el("div", { class: "tbl-wrap" }, rtbl));
}

async function render(view, arg) {
  if (cleanup) { try { cleanup(); } catch { /* noop */ } cleanup = null; }
  // Re-rendering the same view (live session refresh) must not move the
  // reader: hold the page height during the rebuild and restore the scroll
  // position afterwards, so the browser never clamps the scroll to the top.
  const viewKey = `${view}:${arg ?? ""}`;
  const sameView = viewKey === lastViewKey;
  lastViewKey = viewKey;
  const scrollY = window.scrollY;
  const root = $("#view");
  root.style.minHeight = sameView ? `${root.offsetHeight}px` : "";
  root.textContent = "";
  const tabFor = view === "session" ? "sessions" : view === "alertref" ? "alerts" : view;
  document.querySelectorAll(".tabs a").forEach((tab) => {
    tab.classList.toggle("active", tab.dataset.view === tabFor);
  });
  try {
    if (view === "live") cleanup = await viewLive(root);
    else if (view === "sessions") await viewSessions(root, arg);
    else if (view === "session") cleanup = await viewSessionDetail(root, arg);
    else if (view === "energy") await viewEnergy(root, arg);
    else if (view === "wifi") await viewWifi(root, arg);
    else if (view === "alerts") await viewAlerts(root, arg);
    else if (view === "alertref") await viewAlertReference(root);
  } catch (ex) {
    root.append(el("div", { class: "empty" }, `Failed to load: ${ex.message}`));
  }
  if (sameView) window.scrollTo(0, scrollY);
  root.style.minHeight = "";
}

// Hash router: #/view, plus two sub-routes (#/sessions/{id} and
// #/alerts/reference) that keep their parent tab highlighted. Anything
// unrecognized falls through to Live.
function route() {
  const hash = location.hash || "#/live";
  const parts = hash.replace(/^#\//, "").split("/");
  if (parts[0] === "sessions" && parts[1]) render("session", parts[1]);
  else if (parts[0] === "alerts" && parts[1] === "reference") render("alertref");
  else if (["live", "sessions", "energy", "wifi", "alerts"].includes(parts[0])) render(parts[0]);
  else render("live");
}

/* ---------------- boot ---------------- */

function tickClock() {
  const now = new Date();
  $("#clock").textContent = fmtDT(now.getTime() / 1000);
}

function tzNote() {
  const offMin = -new Date().getTimezoneOffset();
  const sign = offMin >= 0 ? "+" : "-";
  const abs = Math.abs(offMin);
  const tz = Intl.DateTimeFormat().resolvedOptions().timeZone || "local";
  $("#tz-note").textContent =
    `All timestamps are shown in ${tz} (UTC${sign}${pad(Math.floor(abs / 60))}:${pad(abs % 60)}); ` +
    "recorded internally as UTC from a single host clock.";
}

/* ---------------- local browser notifications ----------------
 * Actionable warnings only, fired from the SSE stream while the dashboard
 * is open in any tab. Entirely local: the Notification API here involves no
 * push service and no traffic beyond this page — matching the project's
 * nothing-phones-home rule. (For warnings with the dashboard closed, point
 * WM_NOTIFY_URL at a LAN endpoint instead.)
 */
const NOTIFY_KEY = "wm-notify";
const NOTIFY_BUILDERS = {
  derate_warning: (d) => ["Thermal derate predicted",
    `~${fmtNum((d || {}).minutes_to_trip, 0)} min until the handle hits 65 °C and charging folds back to 50%. ` +
    ((d || {}).suggested_max_a
      ? `Set the vehicle's charge current to ≤${fmtNum(d.suggested_max_a, 0)} A to keep a sustained rate.`
      : "Reduce the vehicle's charge current.")],
  alert_raised: (d) => {
    const disp = alertDisplay(String((d || {}).alert), "device");
    return ["Wall Connector alert", disp.sub ? `${disp.label} — ${disp.sub}` : disp.label];
  },
  thermal_drift: (d) => ["Heat rise climbing vs baseline",
    `Recent sessions run +${fmtNum((d || {}).recent_rise_c, 1)} °C vs a +${fmtNum((d || {}).baseline_rise_c, 1)} °C baseline ` +
    "at the same current — inspect the handle and charge-port pins, and have the terminal torque checked."],
  poll_error: () => ["Charger unreachable",
    "Repeated polls failed — check the breaker, Wi-Fi, or the charger itself."],
};

function initNotifications() {
  const btn = $("#notif-btn");
  if (!btn || !("Notification" in window)) return;
  btn.hidden = false;
  // Browsers only grant notification permission on secure origins (HTTPS or
  // localhost). Served over plain http:// on a LAN IP — the normal deploy —
  // the permission prompt silently auto-denies, so a clickable toggle would
  // be a lie. Say so instead, and point at the paths that do work.
  if (!window.isSecureContext) {
    btn.disabled = true;
    btn.textContent = "\u{1F515} warnings need HTTPS";
    btn.title =
      "Browsers only allow notifications on HTTPS or localhost. Options: open the dashboard " +
      "through an SSH tunnel (ssh -L 8480:localhost:8480 <host>, then http://localhost:8480), " +
      "serve it behind HTTPS, or use the WM_NOTIFY_URL webhook — server-side delivery that " +
      "doesn't involve the browser at all.";
    return;
  }
  const enabled = () => localStorage.getItem(NOTIFY_KEY) === "1" && Notification.permission === "granted";
  const paint = () => {
    if (Notification.permission === "denied") {
      btn.textContent = "\u{1F515} warnings blocked";
      btn.title = "Notifications are blocked for this site in the browser's settings — " +
        "re-allow them there, then click again.";
      btn.classList.remove("active");
      return;
    }
    btn.textContent = enabled() ? "\u{1F514} warnings on" : "\u{1F515} warnings off";
    btn.classList.toggle("active", enabled());
  };
  btn.onclick = async () => {
    if (enabled()) localStorage.setItem(NOTIFY_KEY, "0");
    else if ((await Notification.requestPermission()) === "granted") localStorage.setItem(NOTIFY_KEY, "1");
    paint();
  };
  paint();
  live.listeners.add((msg) => {
    if (msg.type !== "event" || !enabled()) return;
    const build = NOTIFY_BUILDERS[msg.kind];
    if (!build) return;
    // The dashboard in front of the user already shows it; notify when the
    // tab is hidden or unfocused (other window, phone in a pocket).
    if (document.visibilityState === "visible" && document.hasFocus()) return;
    try {
      const [title, body] = build(msg.detail);
      new Notification(title, { body, tag: `wm-${msg.kind}` });
    } catch { /* denied or unsupported at fire time — nothing to do */ }
  });
}

window.addEventListener("hashchange", route);
connectSSE();
initNotifications();
loadAlertCodes().finally(refreshStatus);
setInterval(refreshStatus, 10000);
setInterval(tickClock, 1000);
tickClock();
tzNote();
route();

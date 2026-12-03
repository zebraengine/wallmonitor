"""Polling engine: reads the Wall Connector and records everything.

Safety model (the "highest fidelity the device can safely operate" part):
- Requests are strictly sequential — never more than one in flight. The Gen 3
  Wall Connector runs a small embedded web server that degrades under
  concurrent or very aggressive polling.
- Vitals cadence adapts: tight (default 2s) while a vehicle is attached,
  relaxed (default 5s) while idle. Lower-value endpoints (wifi, lifetime,
  version) poll far less often.
- Consecutive failures back off exponentially up to a cap, so a struggling or
  rebooting device is left alone instead of hammered.

Timekeeping: every stored record and event carries the host's UTC epoch time
captured when the response arrived. One clock for samples, sessions, alerts
and events, so timelines line up exactly. The charger's own uptime_s is also
stored with each sample so device-side time can be cross-referenced.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any

import aiohttp

from tesla_wall_connector import WallConnector
from tesla_wall_connector.exceptions import WallConnectorError
from tesla_wall_connector.wifi_status import WifiStatus

from . import thermal
from .config import Config
from .db import Database

log = logging.getLogger("wallmonitor.poller")

IDENTITY_ALERT = "Different charger at this address"
SERIAL_SETTING = "device_serial"


class EventBus:
    """Fan-out of live updates to SSE subscribers."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue] = set()

    def subscribe(self) -> asyncio.Queue:
        """New bounded queue receiving every published message from now on.
        The bound (500) is the contract: a subscriber that stops draining
        gets dropped by publish() rather than allowed to grow unbounded."""
        queue: asyncio.Queue = asyncio.Queue(maxsize=500)
        self._subscribers.add(queue)
        return queue

    def unsubscribe(self, queue: asyncio.Queue) -> None:
        self._subscribers.discard(queue)

    def publish(self, message: dict) -> None:
        """Fan one message out to every subscriber, never blocking."""
        for queue in list(self._subscribers):
            try:
                queue.put_nowait(message)
            except asyncio.QueueFull:
                # Slow consumer: drop it rather than stall the poller.
                self._subscribers.discard(queue)


def _total_power(raw: dict, split_phase: bool) -> float | None:
    """Instantaneous vehicle power (W) from one vitals body: grid_v ×
    vehicle_current for a North American split-phase install, else the sum
    of per-phase V×I. None when fields are missing (device still booting)."""
    try:
        if split_phase:
            return round(raw["grid_v"] * raw["vehicle_current_a"], 1)
        return round(
            raw["voltageA_v"] * raw["currentA_a"]
            + raw["voltageB_v"] * raw["currentB_a"]
            + raw["voltageC_v"] * raw["currentC_a"],
            1,
        )
    except (KeyError, TypeError):
        return None


class Poller:
    """The single owner of all Wall Connector I/O.

    One asyncio task polls the four device endpoints on their own cadences,
    stores every response, derives events/alerts by diffing against the
    previous sample, runs the in-line derate forecast, and publishes live
    frames on the EventBus. The web layer never talks to the charger — it
    reads the DB and this object's status() — so dashboard load can never
    add device load.

    Threading model: everything here runs on the event loop; the only
    blocking work (SQLite) hops to a worker thread via asyncio.to_thread,
    which is safe because Database serializes access internally.
    """

    def __init__(self, cfg: Config, db: Database, bus: EventBus, session: aiohttp.ClientSession):
        self.cfg = cfg
        self.db = db
        self.bus = bus
        self._http = session
        self.wc = WallConnector(host=cfg.host, timeout=cfg.request_timeout, session=session)
        self._verify_resumed = False
        # per-endpoint scheduling state: next due time and current backoff interval
        self._due: dict[str, float] = {"vitals": 0.0, "wifi": 0.0, "lifetime": 0.0, "version": 0.0}
        # Device identity. The serial pinned on first contact is the charger
        # this database belongs to; until this run has confirmed the device
        # at --host carries it, nothing is recorded (see _poll).
        self.device_serial: str | None = None
        self.serial_mismatch: str | None = None
        self._identity_checked = False
        self._fail_streak: dict[str, int] = dict.fromkeys(self._due, 0)
        # device state tracking
        self._prev_vitals: dict | None = None
        self._prev_wifi: dict | None = None
        self._session_id: int | None = None
        self._active_alerts: set[str] = set()
        self._offline = False
        self._had_success = False
        # Thermal params for the in-poller derate forecast: fitted lazily,
        # refreshed whenever a session closes (the only time fits change).
        self._params: thermal.ThermalParams | None = None
        self._cool: dict | None = None  # cool-air heat sentinel state for the open session
        self._next_forecast_ts = 0.0
        self._derate_active = False
        self._alert_labels: dict | None = None
        self.last_poll_ok_ts: float | None = None
        self.last_poll_error: str | None = None
        self.started_ts = time.time()
        self._stop = asyncio.Event()

    # ---------- lifecycle ----------

    async def start(self) -> None:
        """Reconcile persisted state with reality, then launch the poll task."""
        now = time.time()
        await asyncio.to_thread(self._startup_reconcile, now)
        self._task = asyncio.create_task(self._run(), name="wallmonitor-poller")

    # A hole longer than this since the last recorded activity is reported as
    # a monitoring gap (covers hard reboots that never wrote monitor_stop).
    GAP_THRESHOLD_S = 120.0

    def _startup_reconcile(self, now: float) -> None:
        """Runs once (in a thread) before the first poll: record any
        monitoring gap plus monitor_start, adopt a session the previous run
        left open (its legitimacy is verified against the charger's own
        session timer on the first sample), and re-latch alerts that were
        active when the last run exited so they clear on real edges."""
        last = self.db.last_activity_ts()
        if last is not None and now - last > self.GAP_THRESHOLD_S:
            self.db.add_event(
                now,
                "monitor_gap",
                {"offline_since": last, "gap_s": round(now - last, 1)},
            )
        self.db.add_event(now, "monitor_start", {"host": self.cfg.host})
        # A session left open by a previous run: keep it only if the vehicle is
        # still connected once we get our first sample; remember it for now.
        self._session_id = self.db.open_session_id()
        self._verify_resumed = self._session_id is not None
        self.device_serial = self.db.get_setting(SERIAL_SETTING)
        if self.db.clear_alert(now, thermal.DRIFT_ALERT, "monitor"):
            # Latched by a version that still alerted on the heat-rise trend.
            self.db.add_event(now, "thermal_drift_cleared", {"reason": "the trend is context only"})
        for alert in self.db.active_alerts():
            if alert["source"] == "device":
                self._active_alerts.add(alert["alert"])
            elif alert["alert"] == thermal.DERATE_ALERT:
                self._derate_active = True
            elif alert["alert"] == IDENTITY_ALERT:
                # Re-latch so the first matching serial this run clears it.
                self.serial_mismatch = "?"

    async def stop(self) -> None:
        """Signal the loop, wait for it to finish, record monitor_stop."""
        self._stop.set()
        task = getattr(self, "_task", None)
        if task:
            await task
        await asyncio.to_thread(self.db.add_event, time.time(), "monitor_stop", None)

    async def _run(self) -> None:
        """The scheduler loop. Each endpoint has a next-due timestamp; every
        iteration polls at most one (most overdue first), then sleeps until
        the earliest due time, capped at 1 s so stop() stays responsive."""
        handlers = {
            "vitals": self._handle_vitals,
            "wifi": self._handle_wifi,
            "lifetime": self._handle_lifetime,
            "version": self._handle_version,
        }
        while not self._stop.is_set():
            now = time.time()
            # Strictly sequential: at most one endpoint polled per iteration.
            # Most-overdue first, so a tight vitals cadence can't starve the
            # slower endpoints.
            due_now = [ep for ep, due_ts in self._due.items() if now >= due_ts]
            if due_now:
                endpoint = min(due_now, key=lambda ep: self._due[ep])
                # Identity before data: until this run has read the serial,
                # the only endpoint worth polling is version.
                if not self._identity_checked:
                    endpoint = "version"
                await self._poll(endpoint, handlers[endpoint])
            next_due = min(self._due.values())
            delay = max(0.05, min(next_due - time.time(), 1.0))
            try:
                await asyncio.wait_for(self._stop.wait(), timeout=delay)
            except TimeoutError:
                pass

    # ---------- polling core ----------

    def _base_interval(self, endpoint: str) -> float:
        """Healthy poll interval for an endpoint; vitals is the only one
        that adapts (tight while a vehicle is attached)."""
        if endpoint == "vitals":
            active = bool(self._prev_vitals and self._prev_vitals.get("vehicle_connected"))
            return self.cfg.vitals_interval_active if active else self.cfg.vitals_interval_idle
        if endpoint == "wifi":
            return self.cfg.wifi_interval
        if endpoint == "lifetime":
            return self.cfg.lifetime_interval
        return self.cfg.version_interval

    async def _poll(self, endpoint: str, handler) -> None:
        """One request → handler cycle. Success resets that endpoint's
        backoff and clears any 'unreachable' alert (recovery, or first
        success of a run whose predecessor died offline). A handler
        exception is logged with the raw body but never kills the loop —
        one malformed response must not stop recording."""
        try:
            raw = await self.wc.api.async_request(endpoint if endpoint != "wifi" else "wifi_status")
        except (WallConnectorError, aiohttp.ClientError, OSError, asyncio.CancelledError) as ex:
            if isinstance(ex, asyncio.CancelledError):
                raise
            await self._on_poll_error(endpoint, ex)
            return
        ts = time.time()
        self.last_poll_ok_ts = ts
        self._fail_streak[endpoint] = 0
        self._due[endpoint] = ts + self._base_interval(endpoint)
        if self._offline:
            self._offline = False
            self.last_poll_error = None
            await asyncio.to_thread(self.db.clear_alert, ts, "Wall Connector unreachable", "monitor")
            await asyncio.to_thread(self.db.add_event, ts, "poll_recovered", {"endpoint": endpoint})
            self.bus.publish({"type": "event", "ts": ts, "kind": "poll_recovered", "detail": {"endpoint": endpoint}})
        elif not self._had_success:
            # First success of this run: clear any unreachable alert left
            # active by a previous run that never recovered before exiting.
            await asyncio.to_thread(self.db.clear_alert, ts, "Wall Connector unreachable", "monitor")
        self._had_success = True
        if endpoint != "version" and (not self._identity_checked or self.serial_mismatch):
            # Unverified or wrong device: poll (so recovery is noticed) but
            # record nothing — blending another charger's telemetry into
            # this database's per-install history is the one unrecoverable
            # failure, so it is the one we refuse outright.
            return
        try:
            await handler(ts, raw)
        except Exception:
            log.exception("handler for %s failed; raw=%s", endpoint, json.dumps(raw)[:500])

    async def _on_poll_error(self, endpoint: str, ex: Exception) -> None:
        """Back the failing endpoint off exponentially (factor^streak, capped)
        and, on the third consecutive vitals failure, declare the device
        offline: raise the alert, record the event, notify. Three failures
        ≈ seconds of outage — early enough to matter, late enough that one
        dropped packet doesn't page anyone."""
        ts = time.time()
        streak = self._fail_streak[endpoint] = self._fail_streak[endpoint] + 1
        # Until identity is verified the version probe carries the run, so it
        # retries on the vitals cadence (not its own six-hour one) and its
        # failures are what count as "unreachable".
        liveness = "vitals" if self._identity_checked else "version"
        base = self._base_interval(endpoint if self._identity_checked else "vitals")
        backoff = min(base * (self.cfg.backoff_factor ** min(streak, 8)), self.cfg.backoff_max)
        self._due[endpoint] = ts + backoff
        self.last_poll_error = f"{type(ex).__name__}: {ex}"
        log.warning("poll %s failed (streak %d, retry in %.0fs): %s", endpoint, streak, backoff, ex)
        # Declare the device offline after 3 consecutive liveness failures.
        if endpoint == liveness and streak == 3 and not self._offline:
            self._offline = True
            await asyncio.to_thread(self.db.raise_alert, ts, "Wall Connector unreachable", "monitor")
            await asyncio.to_thread(self.db.add_event, ts, "poll_error", {"endpoint": endpoint, "error": str(ex)})
            self.bus.publish(
                {"type": "event", "ts": ts, "kind": "poll_error", "detail": {"endpoint": endpoint, "error": str(ex)}}
            )
            await self._notify(
                "poll_error",
                "Charger unreachable",
                "Repeated polls failed — check the breaker, Wi-Fi, or the charger itself.",
                {"endpoint": endpoint, "error": str(ex)},
            )

    # ---------- handlers ----------

    async def _handle_vitals(self, ts: float, raw: dict) -> None:
        """The heart of the monitor: store one vitals sample and derive
        everything stateful by diffing against the previous one.

        Events that originate here: charger_reboot (uptime went backwards),
        session_start/session_end (vehicle_connected edges, with backdating
        from the charger's session timer), charging_start/charging_stop
        (contactor edges), evse_state_change, evse_not_ready_change, and
        alert_raised/alert_cleared (current_alerts set-diff). Order at the
        end matters: store the sample, run the derate forecast (which may
        publish a thermal frame), then publish the vitals frame."""
        prev = self._prev_vitals
        power = _total_power(raw, self.cfg.split_phase)

        # Charger reboot detection: uptime went backwards.
        if prev is not None and isinstance(raw.get("uptime_s"), (int, float)) and isinstance(
            prev.get("uptime_s"), (int, float)
        ) and raw["uptime_s"] < prev["uptime_s"] - 5:
            await self._event(ts, "charger_reboot", {"uptime_before": prev["uptime_s"], "uptime_after": raw["uptime_s"]})

        connected = bool(raw.get("vehicle_connected"))
        was_connected = bool(prev.get("vehicle_connected")) if prev is not None else None

        # A session resumed across a monitor restart might actually be a
        # different plug-in (car left and returned while we were down). The
        # charger's session timer exposes that: if the implied start disagrees
        # with the stored one by a lot, split into a new session.
        if connected and self._session_id is not None and self._verify_resumed:
            self._verify_resumed = False
            session_s = raw.get("session_s")
            if isinstance(session_s, (int, float)) and 0 <= session_s < 30 * 86400:
                implied_start = ts - session_s
                row = await asyncio.to_thread(self.db.session, self._session_id)
                if row and implied_start - row["start_ts"] > 600:
                    stale = self._session_id
                    await asyncio.to_thread(self.db.close_session, stale, implied_start, "ended_during_monitor_gap")
                    await self._event(ts, "session_end", {"session_id": stale, "reason": "ended_during_monitor_gap"})
                    self._session_id = await asyncio.to_thread(self.db.start_session, implied_start)
                    await self._event(
                        ts, "session_start", {"session_id": self._session_id, "backdated_s": round(session_s, 1)}
                    )
        elif self._verify_resumed:
            self._verify_resumed = False

        # Session lifecycle. The charger reports session_s (seconds since
        # plug-in), so a session already in progress when monitoring starts
        # gets its true start time instead of "when we first saw it".
        if connected and self._session_id is None:
            session_s = raw.get("session_s")
            if isinstance(session_s, (int, float)) and 0 <= session_s < 30 * 86400:
                start_ts = ts - session_s
            else:
                start_ts = ts
            self._session_id = await asyncio.to_thread(self.db.start_session, start_ts)
            detail = {"session_id": self._session_id}
            if start_ts < ts - 60:
                detail["backdated_s"] = round(ts - start_ts, 1)
            await self._event(ts, "session_start", detail)
        elif not connected and self._session_id is not None:
            sid = self._session_id
            self._session_id = None
            reason = "vehicle_disconnected" if was_connected else "not_connected_on_startup"
            await asyncio.to_thread(self.db.close_session, sid, ts, reason)
            await self._event(ts, "session_end", {"session_id": sid, "reason": reason})
            await self.refresh_thermal_fits(ts)

        # Contactor transitions (actual charging on/off)
        if prev is not None and bool(raw.get("contactor_closed")) != bool(prev.get("contactor_closed")):
            kind = "charging_start" if raw.get("contactor_closed") else "charging_stop"
            await self._event(ts, kind, {"session_id": self._session_id})

        # EVSE state transitions
        if prev is not None and raw.get("evse_state") != prev.get("evse_state"):
            await self._event(
                ts, "evse_state_change", {"from": prev.get("evse_state"), "to": raw.get("evse_state")}
            )

        # Not-ready reason changes (newer firmware; undocumented codes)
        reasons_now = sorted(raw.get("evse_not_ready_reasons") or [])
        reasons_prev = sorted(prev.get("evse_not_ready_reasons") or []) if prev is not None else None
        if reasons_prev is not None and reasons_now != reasons_prev:
            await self._event(ts, "evse_not_ready_change", {"from": reasons_prev, "to": reasons_now})

        # Device alert diffing
        alerts_now = {str(alert_id) for alert_id in raw.get("current_alerts") or []}
        for alert in alerts_now - self._active_alerts:
            await asyncio.to_thread(self.db.raise_alert, ts, alert, "device")
            await self._event(ts, "alert_raised", {"alert": alert})
            body = f"{self._alert_label(alert)} — see the Alerts page for details."
            if alert == thermal.TRIP_ALERT:
                air = await self._stationary_air(ts - thermal.MEASURED_AMBIENT_FRESH_S, ts + 1.0)
                if air is not None and air <= thermal.COOL_AIR_C:
                    body += (f" The garage is {air:.1f} °C: a healthy connection does not get this hot in air "
                             "this cool. Inspect the handle, cable and charge-port pins.")
            await self._notify("alert_raised", "Wall Connector alert", body, {"alert": alert})
        for alert in self._active_alerts - alerts_now:
            await asyncio.to_thread(self.db.clear_alert, ts, alert, "device")
            await self._event(ts, "alert_cleared", {"alert": alert})
        self._active_alerts = alerts_now

        row_id = await asyncio.to_thread(self.db.insert_vitals, ts, raw, self._session_id, power)
        await self._check_derate_forecast(ts, raw)
        await self._check_cool_air_heat(ts, raw)
        self._prev_vitals = raw
        self.bus.publish(
            {
                "type": "vitals",
                "ts": ts,
                "id": row_id,
                "session_id": self._session_id,
                "total_power_w": power,
                "data": raw,
            }
        )

    async def _handle_wifi(self, ts: float, raw: dict) -> None:
        """Store a Wi-Fi sample; derive connect/disconnect and internet
        lost/restored events (plus the Wi-Fi alert) from edges."""
        prev = self._prev_wifi
        if prev is not None:
            if bool(raw.get("wifi_connected")) != bool(prev.get("wifi_connected")):
                kind = "wifi_reconnected" if raw.get("wifi_connected") else "wifi_disconnected"
                await self._event(ts, kind, {"ssid": raw.get("wifi_ssid")})
                if kind == "wifi_disconnected":
                    await asyncio.to_thread(self.db.raise_alert, ts, "Charger Wi-Fi disconnected", "wifi")
                else:
                    await asyncio.to_thread(self.db.clear_alert, ts, "Charger Wi-Fi disconnected", "wifi")
            if bool(raw.get("internet")) != bool(prev.get("internet")):
                await self._event(ts, "internet_restored" if raw.get("internet") else "internet_lost", None)
        # The device reports the SSID base64-encoded on most firmware; store
        # the decoded form in the column (the raw JSON keeps the original).
        try:
            ssid = WifiStatus(raw).wifi_ssid
        except KeyError:
            ssid = None
        await asyncio.to_thread(self.db.insert_wifi, ts, raw, ssid)
        self._prev_wifi = raw
        self.bus.publish({"type": "wifi", "ts": ts, "data": {**raw, "wifi_ssid_decoded": ssid}})

    async def _handle_lifetime(self, ts: float, raw: dict) -> None:
        await asyncio.to_thread(self.db.insert_lifetime, ts, raw)
        self.bus.publish({"type": "lifetime", "ts": ts, "data": raw})

    async def _handle_version(self, ts: float, raw: dict) -> None:
        """Verify device identity, then store version info only when it
        changed (it's polled every 6 h but almost never differs), and event
        on firmware changes."""
        await self._check_identity(ts, raw.get("serial_number"))
        if self.serial_mismatch:
            return
        latest = await asyncio.to_thread(self.db.latest_version)
        if latest is not None and latest.get("firmware_version") != raw.get("firmware_version"):
            await self._event(
                ts,
                "firmware_changed",
                {"from": latest.get("firmware_version"), "to": raw.get("firmware_version")},
            )
        if latest is None or json.loads(latest["raw"]) != raw:
            await asyncio.to_thread(self.db.insert_version, ts, raw)

    async def _check_identity(self, ts: float, serial: str | None) -> None:
        """Pin the serial on first contact; afterwards insist on it.

        The database's thermal model, degradation trend and session history
        describe one physical charger. If a different one answers at --host
        (DHCP reshuffle, a second unit, a typo) we alarm and stop recording
        until the right device is back, rather than quietly fit a chimera."""
        self._identity_checked = True
        if not serial:
            return  # firmware that doesn't report one: nothing to pin against
        if self.device_serial is None:
            self.device_serial = serial
            await asyncio.to_thread(self.db.set_setting, SERIAL_SETTING, serial)
            await self._event(ts, "device_pinned", {"serial": serial, "host": self.cfg.host})
            return
        if serial != self.device_serial:
            if self.serial_mismatch != serial:
                self.serial_mismatch = serial
                log.error("serial mismatch at %s: expected %s, found %s — recording suspended",
                          self.cfg.host, self.device_serial, serial)
                await asyncio.to_thread(self.db.raise_alert, ts, IDENTITY_ALERT, "monitor")
                await self._event(ts, "device_mismatch",
                                  {"expected": self.device_serial, "found": serial, "host": self.cfg.host})
                await self._notify(
                    "device_mismatch", IDENTITY_ALERT,
                    f"{self.cfg.host} now answers as serial …{serial[-6:]}, but this database "
                    f"belongs to …{self.device_serial[-6:]}. Recording is paused until the "
                    "right charger is back at this address (or --host is corrected).",
                    {"expected": self.device_serial, "found": serial},
                )
            # Re-check soon rather than in six hours.
            self._due["version"] = ts + max(30.0, self.cfg.vitals_interval_idle * 6)
            return
        if self.serial_mismatch:
            self.serial_mismatch = None
            await asyncio.to_thread(self.db.clear_alert, ts, IDENTITY_ALERT, "monitor")
            await self._event(ts, "device_restored", {"serial": serial, "host": self.cfg.host})

    def invalidate_thermal(self) -> None:
        """Drop the cached forecast params so the next tick refits under a
        newly adopted idle-offset model (proxy-tier fits reinterpret)."""
        self._params = None

    async def refresh_thermal_fits(self, ts: float) -> None:
        """Refit history for the in-poller derate forecast, when a session
        completes (the only time fits change).

        The heat-rise trend computed from these fits (thermal.detect_drift)
        is dashboard context only. It no longer raises an alert or pushes: on
        a real install it resolved only about 5-8 C, wider than the change
        worth warning about, and its pushes were false alarms
        (docs/thermal-model.md). The degradation check that does push is the
        cool-air check, _check_cool_air_heat."""
        await self._clear_legacy_drift_alert(ts)
        try:
            fits = await asyncio.to_thread(thermal.fit_sessions, self.db, ts)
            self._params = await asyncio.to_thread(thermal.fit_history, self.db, ts, fits=fits)
        except Exception:
            log.exception("thermal refit failed")

    async def _clear_legacy_drift_alert(self, ts: float) -> None:
        """A drift alert latched by a version that still alerted on the trend
        would otherwise stand forever; clear it (at startup, and on refit)."""
        cleared = await asyncio.to_thread(self.db.clear_alert, ts, thermal.DRIFT_ALERT, "monitor")
        if cleared:
            await self._event(ts, "thermal_drift_cleared", {"reason": "the trend is context only"})

    async def _stationary_air(self, t_from: float, t_to: float) -> float | None:
        """Median garage air from a stationary sensor over a window, or None.
        The handle-derived proxy is the very thing under suspicion, and a
        car's thermometer reads high after a drive, so neither counts."""
        got = await asyncio.to_thread(thermal._measured_ambient, self.db, t_from, t_to)
        return got[0] if got is not None and got[1] == "measured" else None

    @staticmethod
    def _heat_cap(detail: object) -> tuple[float, float] | None:
        """(from_a, to_a) if an amp_capped event is a cut for heat. The
        controller also logs step-ups and probe starts under that kind;
        those, and anything malformed, are not heat caps. A cut that abandons
        a probe, or ends one below the probe current, is a heat cap."""
        if not isinstance(detail, dict) or detail.get("probe"):
            return None
        from_a, to_a = detail.get("from_a"), detail.get("to_a")
        if not isinstance(from_a, (int, float)) or not isinstance(to_a, (int, float)) or to_a >= from_a:
            return None
        if "calibration probe" in str(detail.get("reason") or ""):  # a probe start (older ones lack the key)
            return None
        return float(from_a), float(to_a)

    async def _check_cool_air_heat(self, ts: float, raw: dict) -> None:
        """Push once per plug-in session when the connection runs into the
        heat ceiling while the garage is cool (thermal.COOL_AIR_C).

        Two signs count, each judged against a stationary sensor's air at
        the time it happens: the handle held at the regulation ceiling, or a
        heat cap from the amp controller (not one of its probes). The
        controller acts before the derate forecast would warn, and its caps
        are never pushed, so without this a connection overheating in winter
        would be throttled silently. Alert 40 in cool air gets the same
        context on its own push (_handle_vitals) rather than a second one."""
        sid = self._session_id
        if sid is None:
            self._cool = None
            return
        cool = self._cool
        if cool is None or cool["session_id"] != sid:
            start = await asyncio.to_thread(self.db.session_start_ts, sid)
            start = ts if start is None else start
            # A restart mid-session must not push again.
            sent = await asyncio.to_thread(self.db.events_range, start, ts + 1.0, ["cool_air_heat"])
            cool = self._cool = {
                "session_id": sid, "done": bool(sent), "hot_since": None, "last_hot": None,
                "cap_cursor": start, "next_check": 0.0, "air_c": None,
            }
        if cool["done"]:
            return
        reason = air = None
        if ts >= cool["next_check"]:
            cool["next_check"] = ts + 30.0
            cool["air_c"] = await self._stationary_air(ts - thermal.MEASURED_AMBIENT_FRESH_S, ts + 1.0)
            caps = await asyncio.to_thread(self.db.events_range, cool["cap_cursor"], ts + 1.0, ["amp_capped"])
            # Caps are stamped on receipt, so one can land just behind this
            # query; overlap the next one. Re-reading a cap is harmless: each
            # is judged against its own air, and the push is once per session.
            cool["cap_cursor"] = ts - 5.0
            for event in sorted(caps, key=lambda e: e["ts"]):
                try:
                    cap = self._heat_cap(json.loads(event["detail"]) if event.get("detail") else None)
                except ValueError:
                    cap = None
                if cap is None:
                    continue
                cap_air = await self._stationary_air(event["ts"] - thermal.MEASURED_AMBIENT_FRESH_S, event["ts"] + 60.0)
                if cap_air is not None and cap_air <= thermal.COOL_AIR_C:
                    reason, air = f"the amp controller cut the current for heat ({cap[0]:g} → {cap[1]:g} A)", cap_air
                    break
        charging = bool(raw.get("contactor_closed")) and (raw.get("vehicle_current_a") or 0) >= 6
        handle = raw.get("handle_temp_c")
        if charging and handle is not None and thermal.CEILING_HANDLE_C <= handle < 255:
            # A gap in polling breaks the hold: unseen samples may have dipped.
            if cool["last_hot"] is None or ts - cool["last_hot"] > thermal.CEILING_GAP_S:
                cool["hot_since"] = ts
            cool["last_hot"] = ts
            held = ts - cool["hot_since"]
            if (reason is None and held >= thermal.CEILING_HOLD_S and cool["air_c"] is not None
                    and cool["air_c"] <= thermal.COOL_AIR_C):
                reason, air = f"the handle has held {handle:.0f} °C for {held / 60:.0f} minutes", cool["air_c"]
        else:
            cool["hot_since"] = cool["last_hot"] = None
        if reason is None:
            return
        cool["done"] = True
        detail = {"session_id": sid, "air_c": air, "reason": reason, "handle_c": handle,
                  "current_a": raw.get("vehicle_current_a")}
        await self._event(ts, "cool_air_heat", detail)
        await self._notify(
            "cool_air_heat",
            "Connector running hot in cool weather",
            f"The garage is {air:.1f} °C, yet {reason}. A healthy connection gets this hot only in much "
            "warmer air. Inspect the handle, cable and charge-port pins for discoloration, looseness or debris.",
            detail,
        )

    async def _check_derate_forecast(self, ts: float, raw: dict) -> None:
        """While charging: warn while the user can still act — a capped
        current sustains, a tripped one folds back to 50% for the session."""
        charging = bool(raw.get("contactor_closed")) and (raw.get("vehicle_current_a") or 0) >= 6
        if not charging:
            await self._clear_derate(ts)
            return
        if ts < self._next_forecast_ts:
            return
        self._next_forecast_ts = ts + 30.0
        try:
            if self._params is None:
                fits = await asyncio.to_thread(thermal.fit_sessions, self.db, ts)
                self._params = await asyncio.to_thread(thermal.fit_history, self.db, ts, fits=fits)
            out = await asyncio.to_thread(thermal.predict, self.db, ts, self._params)
        except Exception:
            log.exception("derate forecast check failed")
            return
        if out.get("state") != "charging":
            return
        # Every computed forecast is recorded and streamed, not just alert
        # edges — these are the values the amp controller acts on, and the
        # recorded history is what re-seeds the live chart across reloads.
        self.bus.publish({"type": "thermal", **out})
        await asyncio.to_thread(self.db.insert_forecast, ts, out, self._session_id)
        forecast = out.get("forecast") or {}
        will_trip = forecast.get("will_trip")
        minutes = forecast.get("minutes_to_trip")
        if will_trip is True and minutes is not None and minutes <= thermal.DERATE_WARN_MIN:
            _, newly = await asyncio.to_thread(self.db.raise_alert, ts, thermal.DERATE_ALERT, "monitor")
            if newly:
                self._derate_active = True
                detail = {
                    "minutes_to_trip": minutes,
                    "steady_state_c": forecast.get("steady_state_c"),
                    "suggested_max_a": forecast.get("suggested_max_a"),
                    "basis": forecast.get("basis"),
                    "current_a": raw.get("vehicle_current_a"),
                }
                await self._event(ts, "derate_warning", detail)
                cap = forecast.get("suggested_max_a")
                action = (
                    f"Set the vehicle's charge current to ≤{cap:.0f} A to keep a sustained rate."
                    if cap
                    else "Reduce the vehicle's charge current."
                )
                await self._notify(
                    "derate_warning",
                    "Thermal derate predicted",
                    f"~{max(round(minutes), 1)} min until the handle hits 65 °C and charging folds "
                    f"back to 50%. {action}",
                    detail,
                )
        elif will_trip is False:
            # will_trip None (insufficient data) is unknown, not safe — leave
            # an active warning standing until the forecast actually recovers.
            await self._clear_derate(ts)

    async def _clear_derate(self, ts: float) -> None:
        """Clear the derate warning once (edge-triggered via _derate_active)."""
        if not self._derate_active:
            return
        self._derate_active = False
        cleared = await asyncio.to_thread(self.db.clear_alert, ts, thermal.DERATE_ALERT, "monitor")
        if cleared:
            await self._event(ts, "derate_warning_cleared", None)

    def _alert_label(self, code: str) -> str:
        if self._alert_labels is None:
            try:
                from importlib import resources

                data = json.loads(
                    resources.files("wallmonitor").joinpath("alert_codes.json").read_text()
                )
                self._alert_labels = data.get("codes", {})
            except Exception:
                self._alert_labels = {}
        entry = self._alert_labels.get(str(code))
        return entry["label"] if entry else f"code {code} (undocumented)"

    # ntfy rendering per warning kind: how loudly the phone should interrupt,
    # and the tag emoji shown before the title.
    NTFY_PRIORITY = {
        "derate_warning": "urgent",  # actionable *now* — lower the amps
        "alert_raised": "high",
        "cool_air_heat": "high",  # one session at the heat ceiling in cool air
        "poll_error": "default",
    }
    NTFY_TAGS = {
        "derate_warning": "zap,warning",
        "alert_raised": "rotating_light",
        "cool_air_heat": "thermometer,wrench",
        "poll_error": "electric_plug,x",
    }

    async def _notify(self, kind: str, title: str, body: str, detail: dict | None) -> None:
        """POST an actionable warning to the configured LAN webhook.

        Fire-and-forget: notification failures must never disturb polling,
        and with no URL configured this is a no-op. Local-only by design —
        the monitor itself never talks to anything beyond the charger and
        this user-chosen LAN endpoint.

        Format "json" posts one JSON object (for Home Assistant, Node-RED,
        custom receivers); "ntfy" posts plain text with ntfy's publish
        headers so notify_url can be a self-hosted ntfy topic directly.
        """
        if self.cfg.label:
            title = f"[{self.cfg.label}] {title}"
        url = self.cfg.notify_url
        if not url:
            return
        try:
            if self.cfg.notify_format == "ntfy":
                headers = {
                    "X-Title": title,
                    "X-Priority": self.NTFY_PRIORITY.get(kind, "default"),
                    "X-Tags": self.NTFY_TAGS.get(kind, "warning"),
                }
                async with self._http.post(
                    url, data=body.encode(), headers=headers, timeout=aiohttp.ClientTimeout(total=5)
                ) as resp:
                    await resp.read()
            else:
                payload = {"ts": time.time(), "kind": kind, "title": title, "body": body, "detail": detail}
                async with self._http.post(
                    url, json=payload, timeout=aiohttp.ClientTimeout(total=5)
                ) as resp:
                    await resp.read()
        except Exception as ex:
            log.debug("notify webhook failed: %s", ex)

    async def _event(self, ts: float, kind: str, detail: dict | None) -> None:
        """Record an event and publish it live — the one path every poller
        event takes, so the DB and the SSE stream can never disagree."""
        await asyncio.to_thread(self.db.add_event, ts, kind, detail)
        self.bus.publish({"type": "event", "ts": ts, "kind": kind, "detail": detail})

    # ---------- status ----------

    def status(self) -> dict[str, Any]:
        """Live poller state for /api/status (the header's online dot and
        the footer's "watching …" line)."""
        return {
            "host": self.cfg.host,
            "label": self.cfg.label,
            "peers": [{"label": label, "url": url} for label, url in self.cfg.peers],
            "retain_raw_days": self.cfg.retain_raw_days,
            "device_serial": self.device_serial,
            "serial_mismatch": self.serial_mismatch,
            "offline": self._offline,
            "last_poll_ok_ts": self.last_poll_ok_ts,
            "last_poll_error": self.last_poll_error,
            "started_ts": self.started_ts,
            "session_id": self._session_id,
            "intervals": {
                "vitals_active": self.cfg.vitals_interval_active,
                "vitals_idle": self.cfg.vitals_interval_idle,
                "wifi": self.cfg.wifi_interval,
                "lifetime": self.cfg.lifetime_interval,
            },
        }

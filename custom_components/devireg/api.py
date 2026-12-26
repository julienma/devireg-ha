"""High-level client for a DEVIreg Smart house.

One house shares a single key pair (created when pairing with the app) and
contains one or more thermostats, each reached over its own SDG tunnel.
"""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, tzinfo
import logging
import random
import time
from typing import Any

from . import dominion, schedule
from .dominion import Code, ControlMode, ControlState
from .sdg import (
    ConnectionClosed,
    ConnectionRefused,
    Grid,
    PeerSilent,
    SDGError,
    generate_private_key,
)
from .sdg.grid import PROTOCOL_DOMINION

_LOGGER = logging.getLogger(__name__)

# Reconnection delay: doubles from MIN up to MAX, with jitter so thermostats
# do not retry in lockstep. A thermostat briefly away from the grid (code 1)
# costs one grid request per try, and in practice comes back within a minute
# or so, hence the short cap.
RECONNECT_MIN = 10
RECONNECT_MAX = 30
RECONNECT_JITTER = 0.2
# First connections at startup, one thermostat after the other
STARTUP_SPACING = 1
WATCHDOG_INTERVAL = 5
# A thermostat clock off by more than this (seconds) runs its schedule at the wrong time
CLOCK_DRIFT_WARNING = 120
# Seconds after connecting before warning, unless the thermostat has already
# said its clock is valid: one that just restarted answers whether its clock
# is set only once the counters are polled
CLOCK_SETTLE = 60
# Heating-time counters (energy) are not pushed: ask for them this often
COUNTERS_INTERVAL = 300
COUNTERS = (
    Code.LOG_ENERGY_CONSUMPTION_7DAYS,
    Code.LOG_ENERGY_CONSUMPTION_30DAYS,
    Code.SYSTEM_RUNTIME_INFO_RELAY_ON_TIME,
    # Connectivity, for the diagnostics: tells Wi-Fi drops, cloud drops and
    # restarts apart when a thermostat keeps going offline
    Code.WIFI_DISCONNECT_COUNT,
    Code.WIFI_ERROR_CODE,
    Code.MDG_SERVER_DISCONNECT_COUNT,
    Code.MDG_ERROR_CODE,
    Code.SYSTEM_MDG_CONNECT_ERROR,
    Code.SYSTEM_RUNTIME_INFO_SYSTEM_RESETS,
    Code.SYSTEM_RUNTIME_INFO_SYSTEM_RUNTIME,
    # Shares used out of 10, and the clock: its offset from UTC, and whether
    # the thermostat has set it yet (not right after a restart)
    Code.MDG_PAIRING_COUNT,
    Code.SYSTEM_TIME_OFFSET,
    Code.SYSTEM_TIME_ISVALID,
    # The vacation period: pushed on connection, polled in case the app
    # changes it without the thermostat pushing it
    Code.SCHEDULER_AWAY,
    Code.SCHEDULER_AWAY_ISPLANNED,
    # The weekly schedule: the thermostat does not push it when the app changes it
    Code.SCHEDULER_WEEK,
    Code.SCHEDULER_WEEK_2,
)
SCHEDULE_ARRAYS = (Code.SCHEDULER_WEEK, Code.SCHEDULER_WEEK_2)
SCHEDULE_SIZES = {Code.SCHEDULER_WEEK: 7 * 4, Code.SCHEDULER_WEEK_2: 7 * 6}
PING_AFTER = 15
STALE_AFTER = 30
# Thermostats push about twice a second: silences longer than this are counted, to
# learn how soon a silent connection can be called lost
LONG_SILENCE = 10
# A mode change waits this long at most for the thermostat to report the
# requested state (usually well under a second through the cloud relay)
STATE_CONFIRM_TIMEOUT = 5
# A schedule write waits this long at most for the thermostat to answer its
# read-back before the next write to the same thermostat goes
SCHEDULE_CONFIRM_TIMEOUT = 5
# Asked back with every vacation command
VACATION_READ_BACK = (
    Code.SCHEDULER_AWAY,
    Code.SCHEDULER_AWAY_ISPLANNED,
    Code.SCHEDULER_CONTROL_INFO,
)


class DeviRegError(Exception):
    """Base error for the DEVIreg client."""


class CannotConnect(DeviRegError):
    """The SDG grid could not be reached."""


class AppClosedConnection(CannotConnect):
    """The DEVIsmart app did not send the house after pairing.

    It either closed the connection or could no longer be called.
    """


class InvalidOtp(DeviRegError):
    """The one-time pairing code was rejected or expired."""


class RefusedError(DeviRegError):
    """A request that makes no sense in the current mode: the user's mistake.

    key names the translated message (translations, "exceptions").
    """

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key


# Modes as the DEVIsmart app presents them
MODE_SCHEDULE = "schedule"
MODE_MANUAL = "manual"
MODE_OVERRIDE = "override"
MODE_VACATION = "vacation"
MODE_PAUSE = "pause"
MODE_OFF = "off"
# Requests that are not modes: end the current pause, vacation or override
# (the thermostat returns to its base mode, or to the override a pause was
# started from), and leave Off
MODE_NONE = "none"
MODE_ON = "on"

STATE_TO_MODE = {
    ControlState.MANUAL: MODE_MANUAL,
    ControlState.AT_HOME: MODE_SCHEDULE,
    ControlState.AWAY: MODE_SCHEDULE,
    ControlState.VACATION: MODE_VACATION,
    ControlState.PAUSE: MODE_PAUSE,
    ControlState.OFF: MODE_OFF,
    ControlState.AT_HOME_OVERRIDE: MODE_OVERRIDE,
}

# The durable mode under pauses, vacations and off: the weekly schedule on
# (overrides included) or off (manual). The thermostat returns to it by itself
# when a pause, a vacation or off ends (after a pause started from an override,
# to that override if its period is not over).
STATE_TO_BASE = {
    ControlState.MANUAL: MODE_MANUAL,
    ControlState.AT_HOME: MODE_SCHEDULE,
    ControlState.AWAY: MODE_SCHEDULE,
    ControlState.AT_HOME_OVERRIDE: MODE_SCHEDULE,
}

# Period of the weekly schedule, for states that plainly follow it. In an
# override, a pause or manual mode the thermostat does not report it.
PERIOD_COMFORT = "comfort"
PERIOD_ECONOMY = "economy"
STATE_TO_PERIOD = {
    ControlState.AT_HOME: PERIOD_COMFORT,
    ControlState.AWAY: PERIOD_ECONOMY,
}

# Which setpoint drives the room temperature in each state
STATE_SETPOINT = {
    ControlState.MANUAL: Code.SCHEDULER_SETPOINT_MANUAL,
    ControlState.AT_HOME: Code.SCHEDULER_SETPOINT_COMFORT,
    ControlState.AWAY: Code.SCHEDULER_SETPOINT_ECONOMY,
    ControlState.VACATION: Code.SCHEDULER_SETPOINT_AWAY,
    ControlState.PAUSE: Code.SCHEDULER_SETPOINT_FROST_PROTECTION,
    ControlState.AT_HOME_OVERRIDE: Code.SCHEDULER_SETPOINT_TEMPORARY,
}


# Setting a temperature from the card would change a durable setting there:
# refused, the message points to the setting's own entity
REFUSED_TEMPERATURE = {
    ControlState.OFF: "temperature_while_off",
    ControlState.PAUSE: "temperature_in_pause",
    ControlState.VACATION: "temperature_in_vacation",
}


def _command(command: ControlMode) -> bytes:
    return dominion.write_byte(Code.SCHEDULER_CONTROL_MODE, command)


def _leave(state: ControlState) -> bytes:
    """End a pause, a vacation, off or an override; nothing for plain states."""
    if state is ControlState.VACATION:
        return dominion.write_away_cleared() + dominion.write_bool(
            Code.SCHEDULER_AWAY_ISPLANNED, False
        )
    if state is ControlState.PAUSE:
        return _command(ControlMode.FROST_PROTECTION_OFF)
    if state is ControlState.OFF:
        return _command(ControlMode.OFF_STATE_OFF)
    if state is ControlState.AT_HOME_OVERRIDE:
        return _command(ControlMode.TEMPORARY_HOME_OFF)
    return b""


def _enter(mode: str) -> bytes:
    if mode == MODE_MANUAL:
        return _command(ControlMode.WEEKLY_SCHEDULE_OFF)
    if mode == MODE_SCHEDULE:
        return _command(ControlMode.WEEKLY_SCHEDULE_ON)
    if mode == MODE_VACATION:
        return dominion.write_away_cleared() + dominion.write_bool(
            Code.SCHEDULER_AWAY_ISPLANNED, True
        )
    if mode == MODE_PAUSE:
        return _command(ControlMode.FROST_PROTECTION_ON)
    if mode == MODE_OFF:
        return _command(ControlMode.OFF_STATE_ON)
    raise ValueError(mode)


def mode_commands(
    state: ControlState | None, base: str | None, mode: str, comfort: float | None
) -> bytes:
    """What to send to go from state (over base mode) to the requested mode.

    Like the app, None only ends a pause, vacation or override and turning on
    only leaves Off: the thermostat returns by itself to its base mode (or to
    the override a pause was started from, if its period is not over). An
    explicit mode ends the current layer, then forces the mode. Presets are
    refused while Off. The override ("comfort until the next period") uses the
    comfort setpoint, written after the override command: the other way round
    the thermostat's screen shows the period setpoint and saves it as the
    override as soon as someone looks at it.
    """
    if state is None or state not in STATE_TO_MODE:
        raise DeviRegError("The thermostat cannot change mode right now")
    if mode == MODE_ON:
        return _leave(state) if state is ControlState.OFF else b""
    if mode == MODE_NONE:
        if state in (ControlState.PAUSE, ControlState.VACATION, ControlState.AT_HOME_OVERRIDE):
            return _leave(state)
        return b""
    if state is ControlState.OFF and mode in (MODE_OVERRIDE, MODE_VACATION, MODE_PAUSE):
        raise RefusedError("preset_while_off")
    if mode == MODE_OVERRIDE:
        out = b""
        if state in (ControlState.PAUSE, ControlState.VACATION):
            out += _leave(state)
        if base == MODE_MANUAL:
            # The override only exists on the schedule
            out += _command(ControlMode.WEEKLY_SCHEDULE_ON)
        out += _command(ControlMode.TEMPORARY_HOME_ON)
        if comfort is not None:
            out += dominion.write_decimal(Code.SCHEDULER_SETPOINT_TEMPORARY, comfort)
        return out
    if STATE_TO_MODE[state] == mode:
        return b""
    if mode == MODE_PAUSE and state is ControlState.AT_HOME_OVERRIDE:
        # Like the app, the pause alone: after it the thermostat returns to the
        # override, or ends it itself if its period is over
        return _enter(mode)
    if state is ControlState.PAUSE and base == MODE_SCHEDULE:
        # An override may be waiting under the pause and come back when it
        # ends: end it too, as the app's "use the schedule" does (5, 7, 0)
        return _leave(state) + _leave(ControlState.AT_HOME_OVERRIDE) + _enter(mode)
    return _leave(state) + _enter(mode)


def mode_reached(mode: str, before: ControlState, state: ControlState | None) -> bool:
    """Whether the thermostat's state shows the requested mode, from state before.

    The state read back with the commands is the old one, and leaving a pause or
    a vacation for another mode goes through the base mode first: only the
    requested state confirms. None and turning on confirm on any other state.
    """
    if state is None:
        return False
    if mode == MODE_NONE:
        return state is not before
    if mode == MODE_ON:
        return state is not ControlState.OFF
    return STATE_TO_MODE.get(state) == mode


@dataclass
class Room:
    """A thermostat as listed in the shared house configuration."""

    peer_id: str
    name: str


@dataclass
class PairingResult:
    """Everything needed to talk to the house later."""

    private_key: str
    house_name: str
    rooms: list[Room]


def _log_config_failure(grid: Grid) -> None:
    """Summarise why fetching the house failed, for bug reports."""
    calls = ", ".join(f"{peer[:8]}… ({protocol})" for peer, protocol in grid.incoming_calls)
    _LOGGER.warning(
        "Fetching the house failed. Attempts: %s. Calls from the app: %s",
        "; ".join(grid.config_errors) or "none",
        calls or "none",
    )


async def pair(
    otp: str,
    user_name: str,
    servers: list[tuple[str, int]] | None = None,
    private_key: bytes | None = None,
) -> PairingResult:
    """Pair with the DEVIsmart app using a 'Share house' one-time code.

    Pass the same private_key when retrying with a new code, like the app
    expects from one client. A new key is made when none is given.
    """
    if private_key is None:
        private_key = generate_private_key()
    grid = Grid(private_key, servers)
    try:
        await grid.connect()
    except (OSError, TimeoutError, SDGError) as err:
        raise CannotConnect(str(err)) from err
    try:
        try:
            phone_id = await grid.pair_remote(otp)
        except ValueError as err:
            raise InvalidOtp(str(err)) from err
        except (TimeoutError, SDGError) as err:
            # A wrong or expired code shows up as a refusal or a timeout
            raise InvalidOtp(str(err)) from err
        try:
            config = await grid.fetch_house_config(phone_id, user_name)
        except (ConnectionClosed, ConnectionRefused, PeerSilent) as err:
            _log_config_failure(grid)
            raise AppClosedConnection(
                f"The DEVIsmart app did not send the house: {err}"
            ) from err
        except (OSError, TimeoutError, SDGError) as err:
            _log_config_failure(grid)
            raise CannotConnect(f"Could not receive the house from the app: {err}") from err
    finally:
        await grid.close()

    rooms = [
        Room(peer_id=room["peerId"].strip().lower(), name=room.get("roomName", ""))
        for room in config.get("rooms") or []
        if room.get("peerId")
    ]
    if not rooms:
        raise DeviRegError("The shared house has no DEVIreg Smart thermostats")
    return PairingResult(
        private_key=private_key.hex(),
        house_name=config.get("houseName") or "DEVIreg",
        rooms=rooms,
    )


class Thermostat:
    """Live state of one thermostat, kept up to date over its tunnel."""

    def __init__(self, house: DeviRegHouse, room: Room) -> None:
        self._house = house
        self.peer_id = room.peer_id
        self.name = room.name
        self.values: dict[Code, Any] = {}
        self.connected = False
        self.last_error: str | None = None
        self.messages_received = 0
        self._unknown_codes: set[int] = set()
        self._clock_drift: float | None = None
        self._connected_at = 0.0
        self._clock_warned = False
        self._tunnel = None
        self._task: asyncio.Task | None = None
        self._stopping = False
        self._last_packet = 0.0
        self._got_data = False
        # When the current outage started
        self._offline_since: float | None = None
        # Connection statistics, for the diagnostics
        self._outages = 0
        self._total_downtime = 0.0
        self._last_outage: float | None = None
        self._last_outage_error: str | None = None
        # Silences the thermostat came back from, connections closed for their
        # silence, and commands sent on a connection that said nothing more
        self._longest_silence = 0.0
        self._long_silences = 0
        self._silent_drops = 0
        self._unanswered = 0
        self._commands_lost = 0
        # Base mode last seen on this connection, for pauses, vacations and off
        # (see base_mode)
        self._last_base: str | None = None
        # Mode changes waiting for their state (see _send_and_confirm): (mode, state
        # before, future)
        self._state_waiters: list[tuple[str, ControlState, asyncio.Future[None]]] = []
        # Schedule writes go one at a time, each once the thermostat has answered
        # the previous one: that answer would otherwise undo a write made meanwhile
        self._schedule_lock = asyncio.Lock()
        # Arrays of the write waiting for its answer, and the future it waits on
        self._schedule_pending: tuple[dict[Code, Any], asyncio.Future[None]] | None = None

    # Values

    def get(self, code: Code) -> Any:
        return self.values.get(code)

    @property
    def control_state(self) -> ControlState | None:
        value = self.values.get(Code.SCHEDULER_CONTROL_INFO)
        try:
            return ControlState(value) if value is not None else None
        except ValueError:
            return None

    @property
    def mode(self) -> str | None:
        state = self.control_state
        return STATE_TO_MODE.get(state) if state is not None else None

    @property
    def base_mode(self) -> str | None:
        """MODE_MANUAL or MODE_SCHEDULE: where a pause, vacation or off returns to.

        During one of those, the last base mode seen on this connection. Else
        (connected during one of those) the thermostat's stored copy of its
        mode, when it was written at that transition (its state is the current
        one): a copy left from an older transition is ignored, and vacations do
        not rewrite it. Then the schedule.
        """
        state = self.control_state
        if state is None:
            return None
        if (base := STATE_TO_BASE.get(state)) is not None:
            return base
        if self._last_base is not None:
            return self._last_base
        stored = self.values.get(Code.NVM_SCHEDULER_MODE)
        if stored is not None and stored["state"] == state:
            return MODE_MANUAL if stored["manual"] else MODE_SCHEDULE
        return MODE_SCHEDULE

    @property
    def schedule_period(self) -> str | None:
        """comfort or economy while following the schedule, else None."""
        return STATE_TO_PERIOD.get(self.control_state)

    @property
    def schedule(self) -> schedule.Week | None:
        """The weekly comfort periods, once both arrays have been received."""
        arrays = [self.values.get(code) for code in SCHEDULE_ARRAYS]
        if any(
            array is None or len(array) != SCHEDULE_SIZES[code]
            for code, array in zip(SCHEDULE_ARRAYS, arrays, strict=True)
        ):
            return None
        return schedule.decode_week(*arrays)

    def vacation_period(
        self, now: datetime | None = None
    ) -> tuple[datetime | None, datetime | None]:
        """(start, end) of the vacation planned or under way, else (None, None).

        After a cancel or the end the thermostat writes a period back, still
        marked planned: the past one, or the original one of a vacation
        cancelled under way (its end still ahead). A start in the past only
        counts while the thermostat is in vacation, and an immediate vacation
        has no end; a period whose end is past is none. A vacation paused or
        turned off meanwhile is hidden too, which is accepted.
        """
        period = self.values.get(Code.SCHEDULER_AWAY)
        if not self.values.get(Code.SCHEDULER_AWAY_ISPLANNED) or period is None:
            return None, None
        start, end = (self._house.from_local(date) for date in period)
        now = now or datetime.now(UTC)
        if start is not None and start <= now and self.control_state is not ControlState.VACATION:
            return None, None
        if end is not None and end <= now:
            return None, None
        return start, end

    @property
    def target_temperature(self) -> float | None:
        code = STATE_SETPOINT.get(self.control_state)
        return self.values.get(code) if code else None

    @property
    def heater_power(self) -> int | None:
        """Heater power in W from the installer setup; None for an external relay."""
        wizard = self.values.get(Code.SYSTEM_WIZARD_INFO)
        return wizard["output_power"] if wizard else None

    def measured(self, code: Code) -> float | None:
        """A measured temperature to a tenth of a degree.

        Thermostats report hundredths; those are noise, and would record a new
        state in Home Assistant at nearly every push. Raw values stay in
        `values` (diagnostics).
        """
        value = self.values.get(code)
        if value is None:
            return None
        # Half up on the reported hundredths: round() on floats breaks ties
        # unevenly (21.45 -> 21.4 but 21.35 -> 21.4)
        return (round(value * 100) + 5) // 10 / 10

    @property
    def regulated_temperature(self) -> float | None:
        """The reading the thermostat regulates on, as shown on its display."""
        wizard = self.values.get(Code.SYSTEM_WIZARD_INFO)
        room = self.measured(Code.HEATING_TEMPERATURE_ROOM)
        floor = self.measured(Code.HEATING_TEMPERATURE_FLOOR)
        if wizard and wizard["regulation_type"] == dominion.REGULATION_FLOOR and floor is not None:
            return floor
        return room if room is not None else floor

    def energy_kwh(self, on_time_code: Code) -> float | None:
        """Energy estimated like the app does: heater on-time times heater power."""
        seconds = self.values.get(on_time_code)
        power = self.heater_power
        if seconds is None or not power:
            return None
        return round(seconds * power / 3_600_000, 3)

    @property
    def firmware(self) -> str | None:
        version = self.values.get(Code.GLOBAL_SOFTWAREREVISION)
        build = self.values.get(Code.GLOBAL_SOFTWAREBUILDREVISION)
        if version is None:
            return None
        return f"{version}.{build & 0xFFFF}" if build is not None else version

    # Connection

    def start(self, delay: float = 0) -> None:
        self._task = asyncio.get_running_loop().create_task(self._run(delay))

    async def stop(self) -> None:
        self._stopping = True
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._close()

    def _close(self) -> None:
        if not self._stopping:
            self._commands_lost += self._unanswered
        self._unanswered = 0
        if self._tunnel:
            self._tunnel.close()
            self._tunnel = None
        # A drift, or a clock validity, from before the outage says nothing
        # about the clock now (the thermostat may have restarted)
        self._clock_drift = None
        self.values.pop(Code.SYSTEM_TIME_ISVALID, None)
        # The base mode may change while disconnected (the app, the screen);
        # the stored copy pushed at the next connection says it then
        self._last_base = None
        self._wake_state_waiters(None, everyone=True)
        if self.connected:
            self.connected = False
            self._house.notify(self)

    async def _run(self, start_delay: float) -> None:
        await asyncio.sleep(start_delay)
        delay = RECONNECT_MIN
        while not self._stopping:
            self._got_data = False
            try:
                await self._session()
            except asyncio.CancelledError:
                raise
            except Exception as err:  # noqa: BLE001
                self.last_error = f"{type(err).__name__}: {err}"
                if self._got_data:
                    # The session worked: this is a new outage, retry soon
                    delay = RECONNECT_MIN
                self._log_unavailable()
            self._close()
            await asyncio.sleep(delay * random.uniform(1 - RECONNECT_JITTER, 1 + RECONNECT_JITTER))
            delay = min(delay * 2, RECONNECT_MAX)

    def connection_stats(self) -> dict[str, Any]:
        """Outages since Home Assistant started, in seconds."""
        current = (
            time.monotonic() - self._offline_since if self._offline_since is not None else None
        )
        return {
            "outages": self._outages,
            "current_outage_s": round(current, 1) if current is not None else None,
            "last_outage_s": round(self._last_outage, 1) if self._last_outage is not None else None,
            "total_downtime_s": round(self._total_downtime + (current or 0), 1),
            "last_outage_error": self._last_outage_error,
            "longest_silence_s": round(self._longest_silence, 1),
            "long_silences": self._long_silences,
            "silent_drops": self._silent_drops,
            "commands_lost": self._commands_lost,
        }

    def _log_unavailable(self) -> None:
        """Log once per outage at info, as HA asks; every try only at debug."""
        self._last_outage_error = self.last_error
        if self._offline_since is None:
            self._offline_since = time.monotonic()
            self._outages += 1
            _LOGGER.info("Thermostat %s is unavailable: %s", self.name, self.last_error)
        else:
            _LOGGER.debug("Thermostat %s still unavailable: %s", self.name, self.last_error)

    async def _session(self) -> None:
        grid = await self._house.get_grid()
        self._tunnel = await grid.connect_to_peer(bytes.fromhex(self.peer_id), PROTOCOL_DOMINION)
        self._last_packet = time.monotonic()
        loop = asyncio.get_running_loop()
        helpers = [loop.create_task(self._watchdog()), loop.create_task(self._poll_counters())]
        try:
            while True:
                data = await self._tunnel.recv()
                if not self._got_data:
                    # The first message carries one garbage byte, a known quirk
                    data = data[1:]
                    self._got_data = True
                    # Back only once it talks: a tunnel the thermostat closes
                    # at once is not a thermostat coming back
                    self._mark_connected()
                else:
                    self._note_silence(time.monotonic() - self._last_packet)
                self._handle(data)
        finally:
            for task in helpers:
                task.cancel()

    def _note_silence(self, silence: float) -> None:
        self._longest_silence = max(self._longest_silence, silence)
        if silence > LONG_SILENCE:
            self._long_silences += 1

    def _mark_connected(self) -> None:
        self.connected = True
        self._connected_at = time.monotonic()
        self.last_error = None
        if self._offline_since is None:
            _LOGGER.info("Connected to thermostat %s", self.name)
        else:
            outage = time.monotonic() - self._offline_since
            self._total_downtime += outage
            self._last_outage = outage
            _LOGGER.info("Thermostat %s is available again after %ds", self.name, outage)
            self._offline_since = None
        self._house.notify(self)

    async def _poll_counters(self) -> None:
        while (tunnel := self._tunnel) is not None:
            try:
                await tunnel.send(b"".join(dominion.read_request(code) for code in COUNTERS))
            except (OSError, SDGError) as err:
                # The receive loop notices the broken tunnel and reconnects
                _LOGGER.debug("Thermostat %s counter request failed: %s", self.name, err)
                return
            await asyncio.sleep(COUNTERS_INTERVAL)

    async def _watchdog(self) -> None:
        while True:
            await asyncio.sleep(WATCHDOG_INTERVAL)
            idle = time.monotonic() - self._last_packet
            tunnel = self._tunnel
            if tunnel is None:
                return
            if idle > STALE_AFTER:
                # Closing the tunnel ends the receive loop, which reconnects
                _LOGGER.debug("Thermostat %s silent for %ds, reconnecting", self.name, idle)
                if self._got_data:
                    # One that never talked did not go silent: each retry of the
                    # same outage would count again
                    self._silent_drops += 1
                tunnel.close()
                return
            if idle > PING_AFTER:
                try:
                    await tunnel.send(dominion.read_request(Code.HEATING_TEMPERATURE_FLOOR))
                except (OSError, SDGError) as err:
                    _LOGGER.debug("Thermostat %s ping failed: %s", self.name, err)
                    tunnel.close()
                    return

    def _handle(self, data: bytes) -> None:
        self._last_packet = time.monotonic()
        self._unanswered = 0
        self.messages_received += 1
        changed = False
        got_state = False
        for msg_class, code, payload in dominion.iter_packets(data):
            try:
                known = Code(code)
            except ValueError:
                self._log_once(
                    code,
                    f"unknown code {code} (class {msg_class})",
                    dominion.loggable_payload(msg_class, code, payload),
                )
                continue
            if known is Code.SYSTEM_TIME:
                # Pushed every second: measure the drift, do not update entities
                self._check_clock(payload)
                continue
            if known in dominion.IGNORED:
                continue
            if known not in dominion.CODE_INFO:
                # Named but not used
                self._log_once(
                    code,
                    f"{known.name}, not decoded",
                    dominion.loggable_payload(msg_class, code, payload),
                )
                continue
            kind = dominion.CODE_INFO[known][1]
            try:
                value = dominion.decode_value(kind, payload)
            except (IndexError, ValueError):
                _LOGGER.debug("Bad payload for %s: %s", known.name, payload.hex())
                continue
            if self.values.get(known) != value:
                self.values[known] = value
                changed = True
            if known in SCHEDULE_ARRAYS:
                self._schedule_answered(known, value)
            if known is Code.SCHEDULER_CONTROL_INFO:
                got_state = True
        # Only a state sent in this message: values keep the last state of a
        # previous connection until the thermostat sends its current one
        if got_state and (base := STATE_TO_BASE.get(self.control_state)) is not None:
            self._last_base = base
        if changed:
            # Thermostats also push their clock and other codes every second;
            # only log messages that changed something
            _LOGGER.debug("Thermostat %s sent %s", self.name, dominion.loggable(data))
            self._house.notify(self)
        if got_state:
            self._wake_state_waiters(self.control_state)

    def _schedule_answered(self, code: Code, value: Any) -> None:
        """Wake the schedule write once the thermostat reports both its arrays."""
        if self._schedule_pending is None:
            return
        waiting, answered = self._schedule_pending
        if waiting.get(code) == value:
            waiting.pop(code)
        if not waiting and not answered.done():
            answered.set_result(None)

    def _wake_state_waiters(self, state: ControlState | None, *, everyone: bool = False) -> None:
        """Wake the mode changes this state confirms (all of them on disconnection)."""
        waiting = []
        for mode, before, waiter in self._state_waiters:
            if everyone or mode_reached(mode, before, state):
                if not waiter.done():
                    waiter.set_result(None)
            else:
                waiting.append((mode, before, waiter))
        self._state_waiters = waiting

    def _log_once(self, code: int, what: str, shown: str) -> None:
        """Log a code we do not decode once: visible for protocol work, without the noise."""
        if code not in self._unknown_codes:
            self._unknown_codes.add(code)
            _LOGGER.debug("Thermostat %s sent %s: %s", self.name, what, shown)

    def _check_clock(self, payload: bytes) -> None:
        try:
            clock = dominion.decode_value(dominion.DATETIME, payload)
        except (IndexError, ValueError):
            return
        self._clock_drift = drift = (clock - datetime.now(UTC)).total_seconds()
        valid = self.values.get(Code.SYSTEM_TIME_ISVALID)
        if valid is None and time.monotonic() - self._connected_at < CLOCK_SETTLE:
            # Not answered yet this session: give it time to say its clock is unset
            return
        if valid is False or clock.year < 2020:
            # Not set yet (just restarted, reads 2000 until it gets the time):
            # not worth the one warning of the run
            return
        if abs(drift) > CLOCK_DRIFT_WARNING and not self._clock_warned:
            # Once per run: its weekly schedule runs at the wrong time
            self._clock_warned = True
            _LOGGER.warning(
                "Thermostat %s clock is %d min %s; its schedule runs %s",
                self.name,
                round(abs(drift) / 60),
                "ahead" if drift > 0 else "behind",
                "early" if drift > 0 else "late",
            )

    def clock_stats(self) -> dict[str, Any]:
        """The thermostat's clock against ours, for the diagnostics."""
        offset = self.values.get(Code.SYSTEM_TIME_OFFSET)
        return {
            "drift_s": round(self._clock_drift) if self._clock_drift is not None else None,
            "utc_offset_min": offset,
        }

    # Commands

    async def _send(self, data: bytes, read_back: tuple[Code, ...] = ()) -> None:
        """Send a command, asking in the same message for the values it changed.

        The answers update the entities without waiting for the thermostat to
        push them. SCHEDULER_CONTROL_INFO is answered before mode commands
        apply, with the old state (see _send_and_confirm, which waits for the new one).
        """
        if not self._tunnel or not self.connected:
            raise DeviRegError(f"{self.name} is not connected")
        # Counted before the send: its answer can be handled while send() awaits,
        # and counting after would mark an answered command as unanswered
        self._unanswered += 1
        try:
            await self._tunnel.send(
                data + b"".join(dominion.read_request(code) for code in read_back)
            )
        except (OSError, SDGError) as err:
            # Not sent: not a command lost with the connection
            self._unanswered = max(0, self._unanswered - 1)
            # The receive loop notices the broken tunnel and reconnects
            raise DeviRegError(f"{self.name} did not get the command: {err}") from err

    async def set_value(self, code: Code, value: float | bool) -> None:
        kind = dominion.CODE_INFO[code][1]
        if kind == dominion.DECIMAL:
            data = dominion.write_decimal(code, float(value))
        elif kind == dominion.BOOL:
            data = dominion.write_bool(code, bool(value))
        else:
            data = dominion.write_byte(code, int(value))
        await self._send(data, (code,))

    async def set_target_temperature(self, temperature: float) -> None:
        """Change the setpoint used by the current mode (an override on the schedule)."""
        state = self.control_state
        if state is None or state not in STATE_TO_MODE:
            raise DeviRegError(f"{self.name} cannot change its temperature right now")
        if (refused := REFUSED_TEMPERATURE.get(state)) is not None:
            raise RefusedError(refused)
        if state in (ControlState.AT_HOME, ControlState.AWAY):
            # Hold this temperature until the next period (an override): the
            # app changes the period's setpoint for every day instead.
            # Override first, then its setpoint, the order the app uses for its
            # own overrides: the other way round, the thermostat's screen shows
            # the period setpoint and saves it as the override as soon as
            # someone looks at the setpoint on the thermostat.
            code = Code.SCHEDULER_SETPOINT_TEMPORARY
            data = dominion.write_byte(
                Code.SCHEDULER_CONTROL_MODE, ControlMode.TEMPORARY_HOME_ON
            ) + dominion.write_decimal(code, temperature)
        else:
            code = STATE_SETPOINT.get(state, Code.SCHEDULER_SETPOINT_MANUAL)
            data = dominion.write_decimal(code, temperature)
        await self._send(data, (code, Code.SCHEDULER_CONTROL_INFO))

    async def set_mode(self, mode: str) -> None:
        """Change mode the way the app does (see mode_commands)."""
        state = self.control_state
        if state is None or state not in STATE_TO_MODE:
            raise DeviRegError(f"{self.name} cannot change mode right now")
        comfort = self.values.get(Code.SCHEDULER_SETPOINT_COMFORT)
        out = mode_commands(state, self.base_mode, mode, comfort)
        if not out:
            return
        read_back: tuple[Code, ...] = (Code.SCHEDULER_CONTROL_INFO, Code.SCHEDULER_AWAY_ISPLANNED)
        if mode == MODE_OVERRIDE and comfort is not None:
            read_back += (Code.SCHEDULER_SETPOINT_TEMPORARY,)
        if mode == MODE_VACATION or state is ControlState.VACATION:
            # The period is cleared: else a period planned before stays shown
            # (see vacation_period) until the thermostat pushes it or the next poll
            read_back += (Code.SCHEDULER_AWAY,)
        await self._send_and_confirm(out, read_back, mode, state)

    async def _send_and_confirm(
        self, out: bytes, read_back: tuple[Code, ...], mode: str, before: ControlState
    ) -> None:
        """Send, then wait for the state that shows mode (see mode_reached).

        The state is pushed by the thermostat once it has handled the commands
        (the read-back answers before, with the old state): what follows (a
        temperature, an automation's next step) then sees the new mode. Late
        answers are not an error.
        """
        confirmed: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        waiter = (mode, before, confirmed)
        self._state_waiters.append(waiter)
        try:
            await self._send(out, read_back)
            await asyncio.wait((confirmed,), timeout=STATE_CONFIRM_TIMEOUT)
            if not confirmed.done():
                # Ignored or slow commands would otherwise only show as a wait
                _LOGGER.debug(
                    "%s did not report mode %s within %s s (state %s)",
                    self.name,
                    mode,
                    STATE_CONFIRM_TIMEOUT,
                    self.control_state,
                )
        finally:
            if waiter in self._state_waiters:
                self._state_waiters.remove(waiter)
            confirmed.cancel()

    async def set_vacation(self, start: datetime, end: datetime) -> bool:
        """Plan a vacation from start to end, like the app's "Planifier la période".

        The thermostat starts and ends it by itself, back to its base mode.
        One that is Off is left alone (False): it is already as low as it
        goes. Waits for the vacation state when the vacation starts now.
        """
        # Values outlive the connection: an Off seen before an outage must not
        # hide a thermostat that did not get the vacation
        if not self.connected:
            raise DeviRegError(f"{self.name} is not connected")
        state = self.control_state
        if state is None or state not in STATE_TO_MODE:
            raise DeviRegError(f"{self.name} cannot plan a vacation right now")
        if state is ControlState.OFF:
            # Logged: otherwise a whole-house vacation that skipped a room leaves no trace
            _LOGGER.info("%s is off: no vacation planned", self.name)
            return False
        out = dominion.write_away(
            self._house.to_local(start), self._house.to_local(end)
        ) + dominion.write_bool(Code.SCHEDULER_AWAY_ISPLANNED, True)
        # Decided on Home Assistant's clock: a thermostat whose clock is behind
        # starts the vacation when its own clock reaches the start (the wait
        # then only logs at debug)
        if start <= datetime.now(UTC):
            # Like preset away (mode_commands): end a pause or an override
            # first, and an override waiting under a pause on the schedule
            if state is ControlState.PAUSE and self.base_mode == MODE_SCHEDULE:
                out = _leave(state) + _leave(ControlState.AT_HOME_OVERRIDE) + out
            elif state in (ControlState.PAUSE, ControlState.AT_HOME_OVERRIDE):
                out = _leave(state) + out
            await self._send_and_confirm(out, VACATION_READ_BACK, MODE_VACATION, state)
        else:
            await self._send(out, VACATION_READ_BACK)
        return True

    async def cancel_vacation(self) -> None:
        """Clear the vacation period, planned or under way (like the app)."""
        state = self.control_state
        if state is None or state not in STATE_TO_MODE:
            raise DeviRegError(f"{self.name} cannot cancel a vacation right now")
        out = _leave(ControlState.VACATION)
        if state is ControlState.VACATION:
            await self._send_and_confirm(out, VACATION_READ_BACK, MODE_NONE, state)
        else:
            await self._send(out, VACATION_READ_BACK)

    async def set_schedule(self, days: schedule.Week) -> None:
        """Change the days given of the weekly schedule; the others keep their bytes.

        Each day must pass schedule.validate_day. The schedule must have been
        received, even for a whole week: one rule, as the action states it.
        Writes to one thermostat go one at a time, each after the
        thermostat's answer to the previous one.
        """
        async with self._schedule_lock:
            await self._write_schedule(days)

    async def _write_schedule(self, days: schedule.Week) -> None:
        if self.schedule is None:
            # The action refuses this before writing anything (schedule_not_received)
            raise DeviRegError(f"{self.name} has not sent its schedule yet")
        week_1, week_2 = schedule.replace_days(
            self.values[Code.SCHEDULER_WEEK], self.values[Code.SCHEDULER_WEEK_2], days
        )
        # Shown at once; the thermostat's answer confirms them
        previous = {code: self.values.get(code) for code in SCHEDULE_ARRAYS}
        sent = {Code.SCHEDULER_WEEK: week_1, Code.SCHEDULER_WEEK_2: week_2}
        self.values.update(sent)
        answered: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        self._schedule_pending = (dict(sent), answered)
        try:
            await self._send(
                dominion.write_array(Code.SCHEDULER_WEEK, week_1)
                + dominion.write_array(Code.SCHEDULER_WEEK_2, week_2),
                SCHEDULE_ARRAYS,
            )
        except DeviRegError:
            # Not sent: back to the thermostat's arrays, unless a later call changed them
            if all(self.values.get(code) == value for code, value in sent.items()):
                for code, value in previous.items():
                    if value is None:
                        self.values.pop(code, None)
                    else:
                        self.values[code] = value
            self._schedule_pending = None
            raise
        # The read-back answer matches these arrays and so notifies nothing
        self._house.notify(self)
        try:
            await asyncio.wait((answered,), timeout=SCHEDULE_CONFIRM_TIMEOUT)
        finally:
            self._schedule_pending = None
        if not answered.done():
            # Not an error: the 5-minute poll reads the arrays again
            _LOGGER.debug(
                "%s did not answer the schedule write within %s s",
                self.name,
                SCHEDULE_CONFIRM_TIMEOUT,
            )


class DeviRegHouse:
    """A shared house: one grid connection plus a tunnel per thermostat."""

    def __init__(
        self,
        private_key: str,
        rooms: list[Room],
        servers: list[tuple[str, int]] | None = None,
        time_zone: Callable[[], tzinfo] = lambda: UTC,
    ) -> None:
        self._private_key = bytes.fromhex(private_key)
        self._servers = servers
        # The thermostats' zone (the house's), asked on each use: it can change
        self._time_zone = time_zone
        self._grid: Grid | None = None
        # The grid connection attempt in progress, shared by every caller
        self._connecting: asyncio.Task[Grid] | None = None
        self._grid_connections = 0
        self._listeners: list[Callable[[Thermostat], None]] = []
        self.thermostats = {room.peer_id: Thermostat(self, room) for room in rooms}

    def to_local(self, value: datetime) -> datetime:
        """A vacation date as the thermostats keep it: local time, no zone."""
        return value.astimezone(self._time_zone()).replace(tzinfo=None)

    def from_local(self, value: datetime | None) -> datetime | None:
        """A vacation date read from a thermostat, back with the house's zone."""
        return value.replace(tzinfo=self._time_zone()) if value is not None else None

    async def start(self) -> None:
        """Connect to the grid, then start every thermostat connection."""
        try:
            await self.get_grid()
        except (OSError, TimeoutError, SDGError) as err:
            raise CannotConnect(str(err)) from err
        except asyncio.CancelledError:
            # Setup gave up: the shielded attempt must not leave a grid open behind
            await self.stop()
            raise
        for index, thermostat in enumerate(self.thermostats.values()):
            thermostat.start(index * STARTUP_SPACING)

    async def stop(self) -> None:
        await asyncio.gather(*(t.stop() for t in self.thermostats.values()))
        if self._connecting and not self._connecting.done():
            self._connecting.cancel()
            # Let it close its half-open connection (or finish) before closing the grid
            await asyncio.wait([self._connecting])
        if self._grid:
            await self._grid.close()
            self._grid = None

    async def get_grid(self) -> Grid:
        """The live grid connection, opening one if needed.

        Thermostats asking while a connection attempt runs wait for that same
        attempt and share its result. When the grid is unreachable they all
        get the error at once and go back to their own retry delay, instead
        of each sweeping every server in turn.
        """
        if self._grid is not None and self._grid.connected:
            return self._grid
        if self._connecting is None or self._connecting.done():
            self._connecting = asyncio.get_running_loop().create_task(self._connect_grid())
            # Its error is read even if every caller was cancelled meanwhile
            self._connecting.add_done_callback(
                lambda task: task.cancelled() or task.exception()
            )
        # A caller being cancelled (thermostat stopping) must not cancel the others' attempt
        return await asyncio.shield(self._connecting)

    async def _connect_grid(self) -> Grid:
        grid = Grid(self._private_key, self._servers)
        await grid.connect()
        self._grid = grid
        self._grid_connections += 1
        return grid

    def grid_stats(self) -> dict[str, Any]:
        """Grid connections since Home Assistant started, for the diagnostics."""
        server = self._grid.server if self.grid_connected else None
        return {
            "connected": self.grid_connected,
            "server": f"{server[0]}:{server[1]}" if server else None,
            "connections": self._grid_connections,
        }

    @property
    def grid_connected(self) -> bool:
        return self._grid is not None and self._grid.connected

    def add_listener(self, callback: Callable[[Thermostat], None]) -> Callable[[], None]:
        self._listeners.append(callback)
        return lambda: self._listeners.remove(callback)

    def notify(self, thermostat: Thermostat) -> None:
        for callback in list(self._listeners):
            try:
                callback(thermostat)
            except Exception:
                # A listener bug must never take down the thermostat connection
                _LOGGER.exception("Error in DEVIreg update listener")

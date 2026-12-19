"""DEVIreg Smart application protocol ("dominion-1.0").

Messages are small typed values: 1 byte class, 2 bytes code (LE), 1 byte
length, payload. Outgoing messages carry an extra leading byte: 0 to write a
value, 1 to request it. Codes come from the openHAB DEVIreg binding.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime
from enum import IntEnum
from typing import Any


class MsgClass(IntEnum):
    DEVICEGLOBAL = 0
    TESTANDPRODUCTION = 1
    WIFI = 2
    MDG = 3
    SOFTWAREUPDATE = 4
    DOMINION_SYSTEM = 5
    DOMINION_HEATING = 6
    DOMINION_SCHEDULER = 7
    DOMINION_LOGS = 8


class Code(IntEnum):
    GLOBAL_SOFTWAREBUILDREVISION = 8
    GLOBAL_SERIALNUMBER = 22
    GLOBAL_HARDWAREREVISION = 34
    GLOBAL_SOFTWAREREVISION = 35
    WIFI_CONNECTED_STRENGTH = 29804
    MDG_CONNECTED_TO_SERVER = 29825
    MDG_CONNECTION_COUNT = 30470
    SYSTEM_RUNTIME_INFO_RELAY_COUNT = 29232
    SYSTEM_RUNTIME_INFO_RELAY_ON_TIME = 29233
    SYSTEM_WIZARD_INFO = 29239
    SYSTEM_HEATING_INFO = 29240
    SYSTEM_ALARM_INFO = 29241
    SYSTEM_WINDOW_OPEN = 29242
    SYSTEM_INFO_FLOOR_SENSOR_CONNECTED = 29243
    SYSTEM_INFO_FORECAST_ENABLED = 29244
    SYSTEM_INFO_BREAKOUT = 29245
    SYSTEM_INFO_WINDOW_OPEN_DETECTION = 29246
    SYSTEM_UI_BRIGTHNESS = 29247
    SYSTEM_ROOM_NAME = 29250
    SYSTEM_HOUSE_NAME = 29251
    # Stored copy of the mode, written on some transitions only (see decode_value)
    NVM_SCHEDULER_MODE = 29260
    SYSTEM_UI_SAFETY_LOCK = 29268
    HEATING_TEMPERATURE_FLOOR = 29298
    HEATING_TEMPERATURE_ROOM = 29299
    HEATING_LOW_TEMPERATURE_WARNING = 29300
    SCHEDULER_CONTROL_INFO = 29328
    SCHEDULER_CONTROL_MODE = 29329
    SCHEDULER_SETPOINT_COMFORT = 29330
    SCHEDULER_SETPOINT_ECONOMY = 29331
    SCHEDULER_SETPOINT_MANUAL = 29332
    SCHEDULER_SETPOINT_AWAY = 29333
    SCHEDULER_SETPOINT_FROST_PROTECTION = 29334
    SCHEDULER_SETPOINT_FLOOR_COMFORT = 29335
    SCHEDULER_SETPOINT_FLOOR_COMFORT_ENABLED = 29336
    SCHEDULER_SETPOINT_MAX_FLOOR = 29337
    SCHEDULER_SETPOINT_TEMPORARY = 29338
    SCHEDULER_AWAY_ISPLANNED = 29339
    SCHEDULER_AWAY = 29340
    # Weekly schedule: comfort periods 1-2, then 3-5, of each day (see schedule.py)
    SCHEDULER_WEEK = 29341
    SCHEDULER_WEEK_2 = 29342
    LOG_ENERGY_CONSUMPTION_TOTAL = 29377
    LOG_ENERGY_CONSUMPTION_30DAYS = 29378
    LOG_ENERGY_CONSUMPTION_7DAYS = 29379
    # Named after the openHAB DEVIreg binding (Sonic-Amiga). Connectivity and
    # clock, read for the diagnostics:
    WIFI_ERROR_CODE = 1009
    MDG_ERROR_CODE = 1010
    SYSTEM_RUNTIME_INFO_SYSTEM_RUNTIME = 29234
    SYSTEM_RUNTIME_INFO_SYSTEM_RESETS = 29235
    SYSTEM_TIME_ISVALID = 29236
    SYSTEM_TIME = 29237
    SYSTEM_TIME_OFFSET = 29238
    SYSTEM_MDG_CONNECT_ERROR = 29273
    WIFI_DISCONNECT_COUNT = 29802
    MDG_PAIRING_COUNT = 29828
    MDG_SERVER_DISCONNECT_COUNT = 30473
    # Pushed by thermostats but not used, named for readable debug logs
    NVM_RUNTIME_STATS = 29264
    SYSTEM_MDG_CONNECT_PROGRESS = 29271
    HEATING_TEMPERATURE_TOP = 29296
    HEATING_TEMPERATURE_BOTTOM = 29297
    TESTANDPRODUCTION_UNCOMPENSATED_ROOM = 29705


class ControlState(IntEnum):
    """Value of SCHEDULER_CONTROL_INFO: what the thermostat is doing."""

    CONFIGURING = 0
    MANUAL = 1
    AT_HOME = 2
    AWAY = 3
    VACATION = 4
    FATAL = 5
    PAUSE = 6
    OFF = 7
    AT_HOME_OVERRIDE = 8


class ControlMode(IntEnum):
    """Commands written to SCHEDULER_CONTROL_MODE."""

    WEEKLY_SCHEDULE_ON = 0
    WEEKLY_SCHEDULE_OFF = 1
    OFF_STATE_ON = 2
    OFF_STATE_OFF = 3
    FROST_PROTECTION_ON = 4
    FROST_PROTECTION_OFF = 5
    TEMPORARY_HOME_ON = 6
    TEMPORARY_HOME_OFF = 7


class Alarm(IntEnum):
    """Bits of SYSTEM_ALARM_INFO."""

    DISCONNECTED = 1 << 0
    SHORT_CIRCUITED = 1 << 1
    OVERHEAT = 1 << 2
    UNRECOVERABLE = 1 << 3


# Value types
DECIMAL = "decimal"
BOOL = "bool"
BYTE = "byte"
SHORT = "short"
UINT = "uint"
VERSION = "version"
STRING = "string"
WIZARD = "wizard"
# Unsigned little-endian integer of whatever width the thermostat sends: the
# exact width of some counters is not documented
COUNT = "count"
# Seconds, minutes, hours, day | weekday << 5, month, year - 2000, in UTC
DATETIME = "datetime"
# Vacation period (SCHEDULER_AWAY): an array, its length (14) then start and
# end, each a valid flag (0: no date) and a date in the DATETIME layout. Sent
# and stored with the length byte: a write without it is stored shifted by one
# byte. The dates are the thermostat's local time, not UTC: it starts and ends
# the vacation when its local clock reaches them (the app writes UTC, so its
# planned vacations run early by the UTC offset; seen on 2026-12-17)
INTERVAL = "interval"
DATE_SIZE = 7
PERIOD_SIZE = 2 * DATE_SIZE
# An array: its length, then that many bytes (the weekly schedule)
ARRAY = "array"
# NVM_SCHEDULER_MODE, 4 bytes, observed (no other client decodes it): base mode
# (0 schedule, 1 manual), state, previous state, unknown (always 1 so far).
# Written on thermostat start, off and pause on/off, and pushed then and on
# every connection; not on a return to the schedule nor on period changes,
# so it is only current when its state is the current state.
SCHEDULER_MODE = "scheduler_mode"

# regulationType values
REGULATION_ROOM = 0
REGULATION_FLOOR = 1
REGULATION_ROOM_AND_FLOOR = 2

# outputPower is stored in units of 25 W; 255 means an external relay
POWER_SCALE = 25
EXTERNAL_RELAY = 255

CODE_INFO: dict[Code, tuple[MsgClass, str]] = {
    Code.GLOBAL_SOFTWAREBUILDREVISION: (MsgClass.DEVICEGLOBAL, SHORT),
    Code.GLOBAL_SERIALNUMBER: (MsgClass.DEVICEGLOBAL, UINT),
    Code.GLOBAL_HARDWAREREVISION: (MsgClass.DEVICEGLOBAL, VERSION),
    Code.GLOBAL_SOFTWAREREVISION: (MsgClass.DEVICEGLOBAL, VERSION),
    Code.WIFI_CONNECTED_STRENGTH: (MsgClass.WIFI, SHORT),
    Code.MDG_CONNECTED_TO_SERVER: (MsgClass.MDG, BOOL),
    Code.MDG_CONNECTION_COUNT: (MsgClass.MDG, BYTE),
    Code.SYSTEM_RUNTIME_INFO_RELAY_COUNT: (MsgClass.DOMINION_SYSTEM, UINT),
    Code.SYSTEM_RUNTIME_INFO_RELAY_ON_TIME: (MsgClass.DOMINION_SYSTEM, UINT),
    Code.SYSTEM_WIZARD_INFO: (MsgClass.DOMINION_SYSTEM, WIZARD),
    Code.NVM_SCHEDULER_MODE: (MsgClass.DOMINION_SYSTEM, SCHEDULER_MODE),
    Code.SYSTEM_HEATING_INFO: (MsgClass.DOMINION_SYSTEM, BOOL),
    Code.SYSTEM_ALARM_INFO: (MsgClass.DOMINION_SYSTEM, BYTE),
    Code.SYSTEM_WINDOW_OPEN: (MsgClass.DOMINION_SYSTEM, BOOL),
    Code.SYSTEM_INFO_FLOOR_SENSOR_CONNECTED: (MsgClass.DOMINION_SYSTEM, BOOL),
    Code.SYSTEM_INFO_FORECAST_ENABLED: (MsgClass.DOMINION_SYSTEM, BOOL),
    Code.SYSTEM_INFO_BREAKOUT: (MsgClass.DOMINION_SYSTEM, BOOL),
    Code.SYSTEM_INFO_WINDOW_OPEN_DETECTION: (MsgClass.DOMINION_SYSTEM, BOOL),
    Code.SYSTEM_UI_BRIGTHNESS: (MsgClass.DOMINION_SYSTEM, BYTE),
    Code.SYSTEM_ROOM_NAME: (MsgClass.DOMINION_SYSTEM, STRING),
    Code.SYSTEM_HOUSE_NAME: (MsgClass.DOMINION_SYSTEM, STRING),
    Code.SYSTEM_UI_SAFETY_LOCK: (MsgClass.DOMINION_SYSTEM, BOOL),
    Code.HEATING_TEMPERATURE_FLOOR: (MsgClass.DOMINION_HEATING, DECIMAL),
    Code.HEATING_TEMPERATURE_ROOM: (MsgClass.DOMINION_HEATING, DECIMAL),
    Code.HEATING_LOW_TEMPERATURE_WARNING: (MsgClass.DOMINION_HEATING, DECIMAL),
    Code.SCHEDULER_CONTROL_INFO: (MsgClass.DOMINION_SCHEDULER, BYTE),
    Code.SCHEDULER_CONTROL_MODE: (MsgClass.DOMINION_SCHEDULER, BYTE),
    Code.SCHEDULER_SETPOINT_COMFORT: (MsgClass.DOMINION_SCHEDULER, DECIMAL),
    Code.SCHEDULER_SETPOINT_ECONOMY: (MsgClass.DOMINION_SCHEDULER, DECIMAL),
    Code.SCHEDULER_SETPOINT_MANUAL: (MsgClass.DOMINION_SCHEDULER, DECIMAL),
    Code.SCHEDULER_SETPOINT_AWAY: (MsgClass.DOMINION_SCHEDULER, DECIMAL),
    Code.SCHEDULER_SETPOINT_FROST_PROTECTION: (MsgClass.DOMINION_SCHEDULER, DECIMAL),
    Code.SCHEDULER_SETPOINT_FLOOR_COMFORT: (MsgClass.DOMINION_SCHEDULER, DECIMAL),
    Code.SCHEDULER_SETPOINT_FLOOR_COMFORT_ENABLED: (MsgClass.DOMINION_SCHEDULER, BOOL),
    Code.SCHEDULER_SETPOINT_MAX_FLOOR: (MsgClass.DOMINION_SCHEDULER, DECIMAL),
    Code.SCHEDULER_SETPOINT_TEMPORARY: (MsgClass.DOMINION_SCHEDULER, DECIMAL),
    Code.SCHEDULER_AWAY_ISPLANNED: (MsgClass.DOMINION_SCHEDULER, BOOL),
    Code.SCHEDULER_AWAY: (MsgClass.DOMINION_SCHEDULER, INTERVAL),
    Code.SCHEDULER_WEEK: (MsgClass.DOMINION_SCHEDULER, ARRAY),
    Code.SCHEDULER_WEEK_2: (MsgClass.DOMINION_SCHEDULER, ARRAY),
    Code.LOG_ENERGY_CONSUMPTION_TOTAL: (MsgClass.DOMINION_LOGS, UINT),
    Code.LOG_ENERGY_CONSUMPTION_30DAYS: (MsgClass.DOMINION_LOGS, UINT),
    Code.LOG_ENERGY_CONSUMPTION_7DAYS: (MsgClass.DOMINION_LOGS, UINT),
    Code.WIFI_ERROR_CODE: (MsgClass.WIFI, SHORT),
    Code.WIFI_DISCONNECT_COUNT: (MsgClass.WIFI, COUNT),
    Code.MDG_ERROR_CODE: (MsgClass.MDG, SHORT),
    Code.MDG_PAIRING_COUNT: (MsgClass.MDG, COUNT),
    Code.MDG_SERVER_DISCONNECT_COUNT: (MsgClass.MDG, COUNT),
    Code.SYSTEM_RUNTIME_INFO_SYSTEM_RUNTIME: (MsgClass.DOMINION_SYSTEM, COUNT),
    Code.SYSTEM_RUNTIME_INFO_SYSTEM_RESETS: (MsgClass.DOMINION_SYSTEM, COUNT),
    Code.SYSTEM_MDG_CONNECT_ERROR: (MsgClass.DOMINION_SYSTEM, COUNT),
    Code.SYSTEM_TIME_OFFSET: (MsgClass.DOMINION_SYSTEM, SHORT),
    Code.SYSTEM_TIME_ISVALID: (MsgClass.DOMINION_SYSTEM, BOOL),
}

# Pushed but not decoded: thermostats that keep failing to reconnect to the
# Danfoss server push MDG_CONNECTED_TO_SERVER at 0 every ~7.6 s while the relay
# tunnel still works, and nothing uses it
IGNORED: frozenset[Code] = frozenset({Code.MDG_CONNECTED_TO_SERVER})

HEADER_SIZE = 4


def iter_packets(data: bytes) -> Iterator[tuple[int, int, bytes]]:
    """Split received data into (class, code, payload); many may be merged."""
    pos = 0
    while len(data) - pos >= HEADER_SIZE:
        msg_class = data[pos]
        code = int.from_bytes(data[pos + 1 : pos + 3], "little")
        length = data[pos + 3]
        end = pos + HEADER_SIZE + length
        if end > len(data):
            break  # Malformed tail; drop it
        yield msg_class, code, data[pos + HEADER_SIZE : end]
        pos = end


# Thermostats push their saved Wi-Fi networks and passwords, and their
# pairings, in these classes: kept out of debug logs, which get shared
_PRIVATE_CLASSES = frozenset({MsgClass.WIFI, MsgClass.MDG})


def loggable_payload(msg_class: int, code: int, payload: bytes) -> str:
    """A payload for the debug log: hidden if it may hold a password or a peer key."""
    if msg_class in _PRIVATE_CLASSES and code not in CODE_INFO:
        return f"[{len(payload)} bytes hidden]"
    return payload.hex()


def loggable(data: bytes) -> str:
    """Received data for the debug log, as hex, with private payloads hidden."""
    parts = []
    pos = 0
    for msg_class, code, payload in iter_packets(data):
        parts.append(data[pos : pos + HEADER_SIZE].hex())
        parts.append(loggable_payload(msg_class, code, payload))
        pos += HEADER_SIZE + len(payload)
    if pos < len(data):
        parts.append(f"[{len(data) - pos} trailing bytes hidden]")
    return "".join(parts)


def decode_value(kind: str, payload: bytes) -> Any:
    """Decode a payload of a known type."""
    if kind == DECIMAL:
        raw = int.from_bytes(payload[:2], "little", signed=True)
        return None if raw == -0x8000 else raw / 100
    if kind == BOOL:
        return payload[0] != 0
    if kind == BYTE:
        return payload[0]
    if kind == SHORT:
        return int.from_bytes(payload[:2], "little", signed=True)
    if kind == UINT:
        return int.from_bytes(payload[:4], "little")
    if kind == VERSION:
        raw = int.from_bytes(payload[:2], "little")
        return f"{raw >> 8}.{raw & 0xFF}"
    if kind == STRING:
        length = payload[0]
        text = payload[1 : 1 + length].split(b"\x00", 1)[0]
        return text.decode(errors="replace")
    if kind == COUNT:
        if not payload:
            raise ValueError("Empty counter")
        return int.from_bytes(payload, "little")
    if kind == DATETIME:
        second, minute, hour, day, month, year = payload[:6]
        return datetime(
            year + 2000, month, day & 31, hour & 63, minute, second, tzinfo=UTC
        )
    if kind == INTERVAL:
        # An array: its length (14), then two dates. Another layout would be
        # read misaligned
        if len(payload) != 1 + PERIOD_SIZE or payload[0] != PERIOD_SIZE:
            raise ValueError("Unexpected vacation period layout")
        return _decode_date(payload[1 : 1 + DATE_SIZE]), _decode_date(payload[1 + DATE_SIZE :])
    if kind == ARRAY:
        # Another length would be read misaligned
        if not payload or payload[0] != len(payload) - 1:
            raise ValueError("Unexpected array layout")
        return bytes(payload[1:])
    if kind == WIZARD:
        # Installer setup, sent as an array: length byte, then sensor type,
        # regulation type, flooring type, room type, output power.
        power = payload[5]
        return {
            "sensor_type": payload[1],
            "regulation_type": payload[2],
            "flooring_type": payload[3],
            "room_type": payload[4],
            "output_power": None if power == EXTERNAL_RELAY else power * POWER_SCALE,
        }
    if kind == SCHEDULER_MODE:
        return {"manual": payload[0] == 1, "state": payload[1], "previous": payload[2]}
    raise ValueError(kind)


def _decode_date(raw: bytes) -> datetime | None:
    """A vacation date: the thermostat's local time, so no time zone."""
    return decode_value(DATETIME, raw[1:]).replace(tzinfo=None) if raw[0] else None


# Message class of named codes that are not decoded (written only, or only named)
_CLASS_ONLY: dict[Code, MsgClass] = {
    Code.SYSTEM_TIME: MsgClass.DOMINION_SYSTEM,
    Code.NVM_RUNTIME_STATS: MsgClass.DOMINION_SYSTEM,
    Code.SYSTEM_MDG_CONNECT_PROGRESS: MsgClass.DOMINION_SYSTEM,
    Code.HEATING_TEMPERATURE_TOP: MsgClass.DOMINION_HEATING,
    Code.HEATING_TEMPERATURE_BOTTOM: MsgClass.DOMINION_HEATING,
    Code.TESTANDPRODUCTION_UNCOMPENSATED_ROOM: MsgClass.TESTANDPRODUCTION,
}


def message_class(code: Code) -> MsgClass:
    """The class a request for this code must carry; no default, so none is guessed."""
    return CODE_INFO[code][0] if code in CODE_INFO else _CLASS_ONLY[code]


def _header(code: Code, payload: bytes) -> bytes:
    return bytes([message_class(code)]) + code.to_bytes(2, "little") + bytes([len(payload)]) + payload


def read_request(code: Code) -> bytes:
    """Ask the thermostat to report a value."""
    return b"\x01" + _header(code, b"")


def write(code: Code, payload: bytes) -> bytes:
    """Set a value on the thermostat."""
    return b"\x00" + _header(code, payload)


def write_decimal(code: Code, value: float) -> bytes:
    return write(code, round(value * 100).to_bytes(2, "little", signed=True))


def write_bool(code: Code, value: bool) -> bytes:
    return write(code, b"\x01" if value else b"\x00")


def write_byte(code: Code, value: int) -> bytes:
    return write(code, bytes([value & 0xFF]))


def write_array(code: Code, data: bytes) -> bytes:
    """Set an array value: its length, then its bytes, as the thermostat sends it."""
    return write(code, bytes([len(data)]) + data)


def encode_date(value: datetime | None) -> bytes:
    """A vacation date as the thermostat stores it: valid flag, then its local time."""
    if value is None:
        return bytes(DATE_SIZE)
    if value.tzinfo is not None:
        # Written as is, an aware date would be read in the thermostat's zone
        raise ValueError("Vacation dates are the thermostat's local time, without a time zone")
    return bytes(
        [
            1,
            value.second,
            value.minute,
            value.hour,
            value.isoweekday() << 5 | value.day,
            value.month,
            value.year - 2000,
        ]
    )


def encode_period(start: datetime | None, end: datetime | None) -> bytes:
    """A vacation period as the thermostat sends it: an array of 14 bytes."""
    return bytes([PERIOD_SIZE]) + encode_date(start) + encode_date(end)


def write_away(start: datetime | None, end: datetime | None) -> bytes:
    """Set the vacation period; no dates clears it."""
    return write(Code.SCHEDULER_AWAY, encode_period(start, end))


def write_away_cleared() -> bytes:
    """Clear the vacation period (two 'invalid date' entries)."""
    return write_away(None, None)

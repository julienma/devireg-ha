"""Codes documented by the openHAB DEVIreg binding (Sonic-Amiga), decoded or at least named."""

from __future__ import annotations

from datetime import UTC, datetime

from custom_components.devireg import dominion
from custom_components.devireg.dominion import Code, MsgClass


def test_thermostat_clock_is_decoded_as_utc() -> None:
    # Seen on hardware every second (debug log, 2026-12-02 00:34 local time)
    payload = bytes.fromhex("102217410c1a")
    assert dominion.decode_value(dominion.DATETIME, payload) == datetime(
        2026, 12, 1, 23, 34, 16, tzinfo=UTC
    )


def test_counters_of_any_width_are_decoded() -> None:
    assert dominion.decode_value(dominion.COUNT, (513).to_bytes(2, "little")) == 513
    assert dominion.decode_value(dominion.COUNT, (70000).to_bytes(4, "little")) == 70000


def test_connectivity_codes_are_decoded_with_their_class() -> None:
    for code, msg_class in (
        (Code.WIFI_DISCONNECT_COUNT, MsgClass.WIFI),
        (Code.WIFI_ERROR_CODE, MsgClass.WIFI),
        (Code.MDG_SERVER_DISCONNECT_COUNT, MsgClass.MDG),
        (Code.MDG_ERROR_CODE, MsgClass.MDG),
        (Code.MDG_PAIRING_COUNT, MsgClass.MDG),
        (Code.SYSTEM_RUNTIME_INFO_SYSTEM_RESETS, MsgClass.DOMINION_SYSTEM),
        (Code.SYSTEM_RUNTIME_INFO_SYSTEM_RUNTIME, MsgClass.DOMINION_SYSTEM),
        (Code.SYSTEM_MDG_CONNECT_ERROR, MsgClass.DOMINION_SYSTEM),
        (Code.SYSTEM_TIME_OFFSET, MsgClass.DOMINION_SYSTEM),
    ):
        assert dominion.CODE_INFO[code][0] == msg_class, code.name
        # A read request carries the class, so the thermostat knows what we ask for
        assert dominion.read_request(code)[1] == msg_class, code.name


def test_codes_seen_on_hardware_have_names() -> None:
    for value, name in (
        (29237, "SYSTEM_TIME"),
        (29264, "NVM_RUNTIME_STATS"),
        (29271, "SYSTEM_MDG_CONNECT_PROGRESS"),
        (29296, "HEATING_TEMPERATURE_TOP"),
        (29297, "HEATING_TEMPERATURE_BOTTOM"),
        (29705, "TESTANDPRODUCTION_UNCOMPENSATED_ROOM"),
    ):
        assert Code(value).name == name


def test_error_codes_are_signed_shorts() -> None:
    """The binding types them as 16-bit shorts: -1 must not read as 65535."""
    for code in (Code.WIFI_ERROR_CODE, Code.MDG_ERROR_CODE):
        kind = dominion.CODE_INFO[code][1]
        assert dominion.decode_value(kind, b"\xff\xff") == -1, code.name


def test_every_named_code_has_its_message_class() -> None:
    """A request carries the class: no named code may fall back to a default one."""
    for code in Code:
        assert dominion.message_class(code) in MsgClass, code.name
    assert dominion.read_request(Code.SYSTEM_TIME)[1] == MsgClass.DOMINION_SYSTEM
    assert dominion.read_request(Code.HEATING_TEMPERATURE_TOP)[1] == MsgClass.DOMINION_HEATING
    assert (
        dominion.read_request(Code.TESTANDPRODUCTION_UNCOMPENSATED_ROOM)[1]
        == MsgClass.TESTANDPRODUCTION
    )
    assert dominion.write_away_cleared()[1] == MsgClass.DOMINION_SCHEDULER


def test_scheduler_mode_copy_is_decoded() -> None:
    """NVM_SCHEDULER_MODE: base mode (1 = manual), state, previous state, unknown."""
    assert dominion.CODE_INFO[Code.NVM_SCHEDULER_MODE] == (
        dominion.MsgClass.DOMINION_SYSTEM,
        dominion.SCHEDULER_MODE,
    )
    # Seen on hardware: paused from manual mode
    assert dominion.decode_value(dominion.SCHEDULER_MODE, bytes.fromhex("01060101")) == {
        "manual": True,
        "state": 6,
        "previous": 1,
    }
    # Seen on hardware: off from the economy period of the schedule
    assert dominion.decode_value(dominion.SCHEDULER_MODE, bytes.fromhex("00070301")) == {
        "manual": False,
        "state": 7,
        "previous": 3,
    }


def test_the_low_temperature_warning_goes_from_0_to_10() -> None:
    """The app's range; a thermostat set to 3 °C was outside the old 5-35 range."""
    from custom_components.devireg.number import NUMBERS

    warning = next(d for d in NUMBERS if d.key == "low_temperature_warning")
    assert (warning.native_min_value, warning.native_max_value, warning.native_step) == (0, 10, 0.5)
    frost = next(d for d in NUMBERS if d.key == "frost_protection_temperature")
    assert frost.native_min_value == 5

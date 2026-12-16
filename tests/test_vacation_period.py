"""The thermostat's vacation period: codec, reading and commands."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.devireg import api, dominion
from custom_components.devireg.api import DeviRegHouse, Room
from custom_components.devireg.dominion import Code, ControlState
from custom_components.devireg.sdg import generate_private_key

# Thursday: isoweekday 4
CHRISTMAS_EVE = datetime(2026, 12, 24, 17, 30, 5, tzinfo=UTC)


def test_a_date_is_a_valid_flag_then_the_utc_clock_format() -> None:
    assert dominion.encode_date(CHRISTMAS_EVE) == bytes([1, 5, 30, 17, 4 << 5 | 24, 12, 26])


def test_a_local_date_is_written_in_utc() -> None:
    paris = datetime(2026, 12, 24, 18, 30, 5, tzinfo=ZoneInfo("Europe/Paris"))
    assert dominion.encode_date(paris) == dominion.encode_date(CHRISTMAS_EVE)


def test_no_date_is_seven_zero_bytes() -> None:
    assert dominion.encode_date(None) == bytes(7)


def test_a_period_round_trips() -> None:
    end = datetime(2027, 1, 3, 4, 0, tzinfo=UTC)
    raw = dominion.encode_date(CHRISTMAS_EVE) + dominion.encode_date(end)
    assert dominion.decode_value(dominion.INTERVAL, raw) == (CHRISTMAS_EVE, end)


def test_an_immediate_vacation_has_a_start_and_no_end() -> None:
    raw = dominion.encode_date(CHRISTMAS_EVE) + bytes(7)
    assert dominion.decode_value(dominion.INTERVAL, raw) == (CHRISTMAS_EVE, None)


def test_an_empty_period() -> None:
    assert dominion.decode_value(dominion.INTERVAL, bytes(14)) == (None, None)
    assert dominion.write_away_cleared() == dominion.write(Code.SCHEDULER_AWAY, bytes(14))


def test_a_short_period_is_rejected() -> None:
    with pytest.raises(ValueError):
        dominion.decode_value(dominion.INTERVAL, bytes(13))


def test_writing_a_period() -> None:
    end = datetime(2027, 1, 3, 4, 0, tzinfo=UTC)
    assert dominion.write_away(CHRISTMAS_EVE, end) == dominion.write(
        Code.SCHEDULER_AWAY, dominion.encode_date(CHRISTMAS_EVE) + dominion.encode_date(end)
    )


def test_the_period_is_requested_in_the_scheduler_class() -> None:
    # 29340 = 0x729C
    assert dominion.read_request(Code.SCHEDULER_AWAY) == bytes([1, 7, 0x9C, 0x72, 0])


NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


def _thermostat(period=None, planned=None, state=ControlState.AT_HOME):
    house = DeviRegHouse(generate_private_key().hex(), [Room("ab" * 32, "Bathroom")])
    thermostat = house.thermostats["ab" * 32]
    thermostat.values[Code.SCHEDULER_CONTROL_INFO] = state
    if period is not None:
        thermostat.values[Code.SCHEDULER_AWAY] = period
    if planned is not None:
        thermostat.values[Code.SCHEDULER_AWAY_ISPLANNED] = planned
    return thermostat


def test_a_planned_vacation() -> None:
    period = (NOW + timedelta(days=1), NOW + timedelta(days=8))
    assert _thermostat(period, True).vacation_period(NOW) == period


def test_a_vacation_under_way() -> None:
    period = (NOW - timedelta(days=1), NOW + timedelta(days=8))
    assert _thermostat(period, True).vacation_period(NOW) == period


def test_an_immediate_vacation_has_no_end() -> None:
    thermostat = _thermostat((NOW, None), True, ControlState.VACATION)
    assert thermostat.vacation_period(NOW) == (NOW, None)


def test_a_period_with_no_end_outside_a_vacation_is_no_vacation() -> None:
    """An immediate vacation written back after it ends would never get past."""
    assert _thermostat((NOW, None), True).vacation_period(NOW) == (None, None)


def test_a_past_period_left_by_the_thermostat_is_no_vacation() -> None:
    """After a cancel or the end, the thermostat writes the past period back, planned."""
    period = (NOW - timedelta(days=8), NOW - timedelta(days=1))
    assert _thermostat(period, True).vacation_period(NOW) == (None, None)


def test_a_period_not_planned_is_no_vacation() -> None:
    period = (NOW + timedelta(days=1), NOW + timedelta(days=8))
    assert _thermostat(period, False).vacation_period(NOW) == (None, None)


def test_nothing_known_yet() -> None:
    assert _thermostat().vacation_period(NOW) == (None, None)


def test_the_period_is_polled_with_the_counters() -> None:
    """Pushed on connection; polled in case the app changes it without a push."""
    assert Code.SCHEDULER_AWAY in api.COUNTERS
    assert Code.SCHEDULER_AWAY_ISPLANNED in api.COUNTERS

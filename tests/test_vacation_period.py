"""The thermostat's vacation period: codec, reading and commands."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from custom_components.devireg import dominion
from custom_components.devireg.dominion import Code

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

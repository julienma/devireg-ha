"""The thermostat's vacation period: codec, reading and commands."""

from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from custom_components.devireg import api, dominion
from custom_components.devireg.api import DeviRegError, DeviRegHouse, Room
from custom_components.devireg.dominion import Code, ControlMode, ControlState
from custom_components.devireg.sdg import generate_private_key

from .test_protocol import _packet
from .test_readback import thermostat_in

# The thermostat's local time, so no zone. Thursday: isoweekday 4
CHRISTMAS_EVE = datetime(2026, 12, 24, 17, 30, 5)
PARIS = ZoneInfo("Europe/Paris")


def test_a_date_is_a_valid_flag_then_the_clock_format() -> None:
    assert dominion.encode_date(CHRISTMAS_EVE) == bytes([1, 5, 30, 17, 4 << 5 | 24, 12, 26])


def test_no_date_is_seven_zero_bytes() -> None:
    assert dominion.encode_date(None) == bytes(7)


def test_a_period_round_trips() -> None:
    end = datetime(2027, 1, 3, 4, 0)
    raw = dominion.encode_period(CHRISTMAS_EVE, end)
    assert dominion.decode_value(dominion.INTERVAL, raw) == (CHRISTMAS_EVE, end)


def test_an_immediate_vacation_has_a_start_and_no_end() -> None:
    raw = dominion.encode_period(CHRISTMAS_EVE, None)
    assert dominion.decode_value(dominion.INTERVAL, raw) == (CHRISTMAS_EVE, None)


def test_an_empty_period() -> None:
    assert dominion.decode_value(dominion.INTERVAL, bytes([14]) + bytes(14)) == (None, None)
    assert dominion.write_away_cleared() == dominion.write(
        Code.SCHEDULER_AWAY, bytes([14]) + bytes(14)
    )


def test_a_date_with_a_time_zone_is_rejected() -> None:
    """Written as is, it would be read in the thermostat's zone."""
    with pytest.raises(ValueError, match="local time"):
        dominion.encode_date(datetime(2026, 12, 24, 17, 30, tzinfo=UTC))


def test_a_short_period_is_rejected() -> None:
    with pytest.raises(ValueError):
        dominion.decode_value(dominion.INTERVAL, bytes([14]) + bytes(13))


def test_a_longer_period_is_rejected_rather_than_misread() -> None:
    with pytest.raises(ValueError):
        dominion.decode_value(dominion.INTERVAL, bytes([14]) + bytes(15))


def test_a_period_without_its_length_byte_is_rejected_rather_than_misread() -> None:
    # What a thermostat sent back after 0.1.9.0 wrote the period without the
    # length byte: the dates shifted by one
    raw = bytes.fromhex("01003207910c1a01003707910c1a00")
    with pytest.raises(ValueError):
        dominion.decode_value(dominion.INTERVAL, raw)


def test_a_period_planned_in_the_app_reads_back_as_written() -> None:
    # Pushed by Entrée on 2026-12-17 after planning 12:00-20:00 Paris time in
    # the app, which writes UTC: the thermostat then ran it 11:00-19:00 Paris
    raw = bytes.fromhex("0e0100000b910c1a01000013910c1a")
    assert dominion.decode_value(dominion.INTERVAL, raw) == (
        datetime(2026, 12, 17, 11, 0),
        datetime(2026, 12, 17, 19, 0),
    )


def test_the_start_of_an_immediate_vacation_is_a_day_at_midnight() -> None:
    # Pushed after an immediate vacation from the app: the date it started, at
    # 00:00 UTC, and no end
    raw = bytes.fromhex("0e01000000910c1a00000000e00000")
    assert dominion.decode_value(dominion.INTERVAL, raw) == (datetime(2026, 12, 17, 0, 0), None)


def test_writing_a_period() -> None:
    end = datetime(2027, 1, 3, 4, 0)
    assert dominion.write_away(CHRISTMAS_EVE, end) == dominion.write(
        Code.SCHEDULER_AWAY,
        bytes([14]) + dominion.encode_date(CHRISTMAS_EVE) + dominion.encode_date(end),
    )


def test_the_period_is_requested_in_the_scheduler_class() -> None:
    # 29340 = 0x729C
    assert dominion.read_request(Code.SCHEDULER_AWAY) == bytes([1, 7, 0x9C, 0x72, 0])


NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


def _away(start: datetime, end: datetime) -> bytes:
    """The period a house in UTC writes."""
    return dominion.write_away(start.replace(tzinfo=None), end.replace(tzinfo=None))


def _thermostat(period=None, planned=None, state=ControlState.AT_HOME, time_zone=UTC):
    house = DeviRegHouse(
        generate_private_key().hex(), [Room("ab" * 32, "Bathroom")], time_zone=lambda: time_zone
    )
    thermostat = house.thermostats["ab" * 32]
    thermostat.values[Code.SCHEDULER_CONTROL_INFO] = state
    if period is not None:
        # Kept as the thermostat sends it: its local time
        thermostat.values[Code.SCHEDULER_AWAY] = tuple(
            date.astimezone(time_zone).replace(tzinfo=None) if date else None for date in period
        )
    if planned is not None:
        thermostat.values[Code.SCHEDULER_AWAY_ISPLANNED] = planned
    return thermostat


def test_a_planned_vacation() -> None:
    period = (NOW + timedelta(days=1), NOW + timedelta(days=8))
    assert _thermostat(period, True).vacation_period(NOW) == period


def test_a_vacation_under_way() -> None:
    period = (NOW - timedelta(days=1), NOW + timedelta(days=8))
    assert _thermostat(period, True, ControlState.VACATION).vacation_period(NOW) == period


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


def test_a_cancelled_vacation_under_way_is_no_vacation() -> None:
    """The thermostat may write the original period back, planned, on a cancel."""
    period = (NOW - timedelta(days=1), NOW + timedelta(days=8))
    assert _thermostat(period, True).vacation_period(NOW) == (None, None)


def test_a_vacation_under_way_with_an_end() -> None:
    period = (NOW - timedelta(days=1), NOW + timedelta(days=8))
    assert _thermostat(period, True, ControlState.VACATION).vacation_period(NOW) == period


def test_a_period_not_planned_is_no_vacation() -> None:
    period = (NOW + timedelta(days=1), NOW + timedelta(days=8))
    assert _thermostat(period, False).vacation_period(NOW) == (None, None)


def test_nothing_known_yet() -> None:
    assert _thermostat().vacation_period(NOW) == (None, None)


def test_a_period_is_read_in_the_house_s_zone() -> None:
    period = (NOW + timedelta(days=1), NOW + timedelta(days=8))
    start, end = _thermostat(period, True, time_zone=PARIS).vacation_period(NOW)
    assert (start, end) == period
    assert start.tzinfo is PARIS


def test_the_house_writes_its_local_time() -> None:
    house = DeviRegHouse(generate_private_key().hex(), [], time_zone=lambda: PARIS)
    # 17:00 UTC is 18:00 in Paris in winter
    assert house.to_local(datetime(2026, 12, 24, 17, 0, tzinfo=UTC)) == datetime(2026, 12, 24, 18, 0)


def test_the_period_is_polled_with_the_counters() -> None:
    """Pushed on connection; polled in case the app changes it without a push."""
    assert Code.SCHEDULER_AWAY in api.COUNTERS
    assert Code.SCHEDULER_AWAY_ISPLANNED in api.COUNTERS


VACATION_READ_BACK_REQUESTS = (
    dominion.read_request(Code.SCHEDULER_AWAY)
    + dominion.read_request(Code.SCHEDULER_AWAY_ISPLANNED)
    + dominion.read_request(Code.SCHEDULER_CONTROL_INFO)
)


def _writes(fake) -> list[bytes]:
    """Messages that change something (reads start with 1)."""
    return [m for m in fake.received if m[:1] == b"\x00"]


def _soon(**delta) -> datetime:
    return datetime.now(UTC).replace(microsecond=0) + timedelta(**delta)


async def test_a_planned_vacation_writes_the_period_then_planned(socket_enabled) -> None:
    start, end = _soon(days=1), _soon(days=8)
    async with thermostat_in(ControlState.AT_HOME) as (thermostat, fake):
        assert await thermostat.set_vacation(start, end) is True
        out = _away(start, end) + dominion.write_bool(
            Code.SCHEDULER_AWAY_ISPLANNED, True
        )
        assert await fake.message_starting_with(out) == out + VACATION_READ_BACK_REQUESTS


async def test_a_vacation_starting_now_waits_for_the_vacation_state(
    socket_enabled, monkeypatch
) -> None:
    monkeypatch.setattr(api, "STATE_CONFIRM_TIMEOUT", 5)
    start, end = _soon(), _soon(days=8)
    async with thermostat_in(ControlState.AT_HOME) as (thermostat, fake):
        change = asyncio.create_task(thermostat.set_vacation(start, end))
        await fake.message_starting_with(_away(start, end))
        await asyncio.sleep(0.1)
        assert not change.done()
        await fake.push(_packet(Code.SCHEDULER_CONTROL_INFO, bytes([ControlState.VACATION])))
        async with asyncio.timeout(1):
            assert await change is True


async def test_a_vacation_starting_now_ends_a_pause_first(socket_enabled, monkeypatch) -> None:
    """Like preset away: the pause, and an override waiting under it, end first."""
    monkeypatch.setattr(api, "STATE_CONFIRM_TIMEOUT", 0.1)
    start, end = _soon(), _soon(days=8)
    async with thermostat_in(ControlState.PAUSE) as (thermostat, fake):
        await thermostat.set_vacation(start, end)
        leave = dominion.write_byte(
            Code.SCHEDULER_CONTROL_MODE, ControlMode.FROST_PROTECTION_OFF
        ) + dominion.write_byte(Code.SCHEDULER_CONTROL_MODE, ControlMode.TEMPORARY_HOME_OFF)
        assert await fake.message_starting_with(leave + _away(start, end))


async def test_a_future_vacation_leaves_a_pause_alone(socket_enabled) -> None:
    start, end = _soon(days=1), _soon(days=8)
    async with thermostat_in(ControlState.PAUSE) as (thermostat, fake):
        await thermostat.set_vacation(start, end)
        assert await fake.message_starting_with(_away(start, end))


async def test_an_off_thermostat_gets_no_vacation(socket_enabled) -> None:
    """Already as low as it goes; a whole-house vacation must not fail for it."""
    async with thermostat_in(ControlState.OFF) as (thermostat, fake):
        assert await thermostat.set_vacation(_soon(days=1), _soon(days=8)) is False
        await asyncio.sleep(0.1)
        assert _writes(fake) == []


async def test_cancelling_clears_the_period_and_planned(socket_enabled) -> None:
    async with thermostat_in(ControlState.AT_HOME) as (thermostat, fake):
        await thermostat.cancel_vacation()
        out = dominion.write_away_cleared() + dominion.write_bool(
            Code.SCHEDULER_AWAY_ISPLANNED, False
        )
        assert await fake.message_starting_with(out) == out + VACATION_READ_BACK_REQUESTS


async def test_cancelling_a_vacation_under_way_waits_for_it_to_end(
    socket_enabled, monkeypatch
) -> None:
    monkeypatch.setattr(api, "STATE_CONFIRM_TIMEOUT", 5)
    async with thermostat_in(ControlState.VACATION) as (thermostat, fake):
        change = asyncio.create_task(thermostat.cancel_vacation())
        await fake.message_starting_with(dominion.write_away_cleared())
        await asyncio.sleep(0.1)
        assert not change.done()
        await fake.push(_packet(Code.SCHEDULER_CONTROL_INFO, bytes([ControlState.AT_HOME])))
        async with asyncio.timeout(1):
            await change


async def test_preset_away_reads_back_the_period(socket_enabled, monkeypatch) -> None:
    """Else a period planned before stays shown during the immediate vacation."""
    monkeypatch.setattr(api, "STATE_CONFIRM_TIMEOUT", 0.1)
    async with thermostat_in(ControlState.AT_HOME) as (thermostat, fake):
        await thermostat.set_mode(api.MODE_VACATION)
        out = dominion.write_away_cleared() + dominion.write_bool(
            Code.SCHEDULER_AWAY_ISPLANNED, True
        )
        assert await fake.message_starting_with(out) == (
            out
            + dominion.read_request(Code.SCHEDULER_CONTROL_INFO)
            + dominion.read_request(Code.SCHEDULER_AWAY_ISPLANNED)
            + dominion.read_request(Code.SCHEDULER_AWAY)
        )


async def test_a_vacation_starting_now_ends_an_override_first(socket_enabled, monkeypatch) -> None:
    monkeypatch.setattr(api, "STATE_CONFIRM_TIMEOUT", 0.1)
    start, end = _soon(), _soon(days=8)
    async with thermostat_in(ControlState.AT_HOME_OVERRIDE) as (thermostat, fake):
        await thermostat.set_vacation(start, end)
        leave = dominion.write_byte(Code.SCHEDULER_CONTROL_MODE, ControlMode.TEMPORARY_HOME_OFF)
        assert await fake.message_starting_with(leave + _away(start, end))


async def test_a_vacation_starting_now_ends_a_pause_on_a_manual_base(
    socket_enabled, monkeypatch
) -> None:
    """No override waits under a pause on a manual base: only the pause ends."""
    monkeypatch.setattr(api, "STATE_CONFIRM_TIMEOUT", 0.1)
    start, end = _soon(), _soon(days=8)
    manual = _packet(Code.NVM_SCHEDULER_MODE, bytes([1, ControlState.PAUSE, ControlState.MANUAL, 1]))
    async with thermostat_in(ControlState.PAUSE, manual) as (thermostat, fake):
        await thermostat.set_vacation(start, end)
        leave = dominion.write_byte(Code.SCHEDULER_CONTROL_MODE, ControlMode.FROST_PROTECTION_OFF)
        assert await fake.message_starting_with(leave + _away(start, end))


async def test_a_thermostat_that_is_not_connected_gets_no_vacation() -> None:
    with pytest.raises(DeviRegError):
        await _thermostat().set_vacation(_soon(days=1), _soon(days=8))

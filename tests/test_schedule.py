"""The weekly schedule: codec, thermostat, sensor, action and card."""

from __future__ import annotations

import asyncio
from datetime import datetime
from zoneinfo import ZoneInfo

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.setup import async_setup_component
from homeassistant.util import dt as dt_util
import pytest

from custom_components.devireg import api, dominion, schedule
from custom_components.devireg.api import DeviRegHouse, Room
from custom_components.devireg.const import DOMAIN
from custom_components.devireg.dominion import Code, ControlState
from custom_components.devireg.sdg import generate_private_key

from .fake_sdg import FakeGrid, FakeThermostat
from .test_climate import _writes, house_with
from .test_protocol import _packet

# Read from the house on 2026-12-18 (the arrays without their length byte)
ENTREE_WEEK_1 = bytes.fromhex("c488d097c488d097c4c8d097c488d097c488d0978797000087970000")
SDB_WEEK_1 = bytes.fromhex("c688d1d5" * 5 + "878ad1d5" * 2)
EMPTY_WEEK_1 = bytes(28)
EMPTY_WEEK_2 = bytes(42)
PARIS = ZoneInfo("Europe/Paris")


def _week_packets(week_1: bytes, week_2: bytes = EMPTY_WEEK_2) -> bytes:
    """The two arrays as the thermostat sends them."""
    return _packet(Code.SCHEDULER_WEEK, bytes([len(week_1)]) + week_1) + _packet(
        Code.SCHEDULER_WEEK_2, bytes([len(week_2)]) + week_2
    )


def test_the_schedule_arrays_are_decoded_without_their_length() -> None:
    packets = list(dominion.iter_packets(_week_packets(ENTREE_WEEK_1)))
    values = {code: dominion.decode_value(dominion.CODE_INFO[code][1], payload) for _, code, payload in packets}
    assert values[Code.SCHEDULER_WEEK] == ENTREE_WEEK_1
    assert values[Code.SCHEDULER_WEEK_2] == EMPTY_WEEK_2


def test_an_array_whose_length_does_not_match_is_rejected() -> None:
    with pytest.raises(ValueError):
        dominion.decode_value(dominion.ARRAY, bytes([28]) + bytes(27))


def test_an_array_is_written_with_its_length() -> None:
    assert dominion.write_array(Code.SCHEDULER_WEEK, ENTREE_WEEK_1) == (
        b"\x00\x07\x9d\x72\x1d\x1c" + ENTREE_WEEK_1
    )


def test_the_house_s_schedules_decode() -> None:
    entree = schedule.week_to_attribute(schedule.decode_week(ENTREE_WEEK_1, EMPTY_WEEK_2))
    assert entree["mon"] == [["04:30", "08:00"], ["16:30", "23:00"]]
    assert entree["wed"] == [["04:30", "08:30"], ["16:30", "23:00"]]
    assert entree["sat"] == entree["sun"] == [["07:00", "23:00"]]
    sdb = schedule.week_to_attribute(schedule.decode_week(SDB_WEEK_1, EMPTY_WEEK_2))
    assert sdb["fri"] == [["06:30", "08:00"], ["17:30", "21:30"]]
    assert sdb["sun"] == [["07:00", "10:00"], ["17:30", "21:30"]]
    assert schedule.decode_week(EMPTY_WEEK_1, EMPTY_WEEK_2) == {day: [] for day in schedule.DAYS}


def test_the_house_s_schedules_encode_back_to_the_same_bytes() -> None:
    for week_1 in (ENTREE_WEEK_1, SDB_WEEK_1, EMPTY_WEEK_1):
        assert schedule.encode_week(schedule.decode_week(week_1, EMPTY_WEEK_2)) == (week_1, EMPTY_WEEK_2)


def test_five_periods_fill_both_arrays() -> None:
    day = [(0, 60), (120, 180), (240, 300), (360, 420), (1380, 1440)]
    week_1, week_2 = schedule.encode_week({"mon": day})
    assert len(week_1) == 28 and len(week_2) == 42
    assert schedule.decode_week(week_1, week_2)["mon"] == day


@pytest.mark.parametrize(
    "periods",
    [
        [(0, 60)] * 6,  # six periods
        [(120, 60)],  # end before start
        [(0, 120), (60, 180)],  # overlap
    ],
)
def test_a_day_that_cannot_be_stored_is_refused(periods) -> None:
    with pytest.raises(ValueError):
        schedule.validate_day("mon", periods)


@pytest.mark.parametrize("text", ["06:10", "25:00", "24:15", "six"])
def test_a_time_off_the_quarter_hour_is_refused(text) -> None:
    with pytest.raises(ValueError):
        schedule.parse_time(text)


def _entree() -> schedule.Week:
    return schedule.decode_week(ENTREE_WEEK_1, EMPTY_WEEK_2)


def test_next_change_within_the_day() -> None:
    # Thursday 2026-12-17, 10:00: economy until 16:30
    when = datetime(2026, 12, 17, 10, 0, tzinfo=PARIS)
    assert not schedule.in_comfort(_entree(), when)
    assert schedule.next_change(_entree(), when) == datetime(2026, 12, 17, 16, 30, tzinfo=PARIS)


def test_next_change_over_the_week_end() -> None:
    # Sunday 2026-12-20, 23:30: economy until Monday 04:30
    when = datetime(2026, 12, 20, 23, 30, tzinfo=PARIS)
    assert schedule.next_change(_entree(), when) == datetime(2026, 12, 21, 4, 30, tzinfo=PARIS)


def test_an_empty_week_never_changes() -> None:
    empty = schedule.decode_week(EMPTY_WEEK_1, EMPTY_WEEK_2)
    assert schedule.next_change(empty, datetime(2026, 12, 17, 10, 0, tzinfo=PARIS)) is None


def test_next_change_takes_the_earliest_period_whatever_the_order() -> None:
    # Thursday 05:00, periods stored evening first: the morning one is next
    week = {"thu": [(17 * 60, 22 * 60), (6 * 60, 8 * 60)]}
    when = datetime(2026, 12, 17, 5, 0, tzinfo=PARIS)
    assert schedule.next_change(week, when) == datetime(2026, 12, 17, 6, 0, tzinfo=PARIS)


def test_writing_one_day_keeps_the_other_days_bytes() -> None:
    # Tuesday holds a byte the codec cannot read: it must survive a write of Monday
    week_1 = bytearray(ENTREE_WEEK_1)
    week_1[4] = 0x7F
    new_1, new_2 = schedule.replace_days(bytes(week_1), EMPTY_WEEK_2, {"mon": [(360, 480)]})
    assert new_1[4:] == bytes(week_1[4:])
    assert new_1[:4] == schedule.encode_day([(360, 480)])[:4]
    assert new_2 == EMPTY_WEEK_2


def test_next_change_keeps_the_wall_clock_over_daylight_saving() -> None:
    # Saturday 2027-03-27 23:00, the night clocks go forward: Sunday's 07:00 stays 07:00
    when = datetime(2027, 3, 27, 23, 0, tzinfo=PARIS)
    change = schedule.next_change(_entree(), when)
    assert (change.day, change.hour, change.minute) == (28, 7, 0)


def test_next_change_is_never_past_in_the_hour_repeated_when_clocks_go_back() -> None:
    # Sunday 2026-10-25, 02:05 the second time (UTC+1): the 02:15 edge seen at
    # 02:15 UTC+2 is already past; the next change must still be ahead
    week = {"sun": [(2 * 60 + 15, 6 * 60)]}
    when = datetime(2026, 10, 25, 2, 5, tzinfo=PARIS, fold=1)
    change = schedule.next_change(week, when)
    assert change is not None
    assert change.timestamp() > when.timestamp()


async def _house(thermostat: FakeThermostat):
    grid = FakeGrid(thermostat)
    house = DeviRegHouse(
        generate_private_key().hex(), [Room(thermostat.peer_id, "Bathroom")], await grid.start()
    )
    await house.start()
    return house, grid, house.thermostats[thermostat.peer_id]


async def _until(predicate) -> None:
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.02)


async def test_the_schedule_is_known_once_both_arrays_arrive(socket_enabled) -> None:
    fake = FakeThermostat(_packet(Code.SCHEDULER_CONTROL_INFO, b"\x02") + _week_packets(ENTREE_WEEK_1))
    house, grid, thermostat = await _house(fake)
    try:
        await _until(lambda: thermostat.schedule is not None)
        assert thermostat.schedule["mon"] == [(270, 480), (990, 1380)]
    finally:
        await house.stop()
        await grid.stop()


async def test_the_schedule_is_polled_with_the_counters(socket_enabled, monkeypatch) -> None:
    monkeypatch.setattr(api, "COUNTERS_INTERVAL", 0.1)
    fake = FakeThermostat(b"")
    house, grid, _thermostat = await _house(fake)
    asks = dominion.read_request(Code.SCHEDULER_WEEK) + dominion.read_request(Code.SCHEDULER_WEEK_2)
    try:
        await _until(lambda: sum(asks in m for m in fake.received) >= 2)
    finally:
        await house.stop()
        await grid.stop()


async def test_set_schedule_writes_both_arrays_then_reads_them_back(socket_enabled) -> None:
    fake = FakeThermostat(_packet(Code.SCHEDULER_CONTROL_INFO, b"\x02") + _week_packets(EMPTY_WEEK_1))
    house, grid, thermostat = await _house(fake)
    try:
        await _until(lambda: thermostat.schedule is not None and thermostat.connected)
        week = schedule.decode_week(ENTREE_WEEK_1, EMPTY_WEEK_2)
        await thermostat.set_schedule(week)
        write = dominion.write_array(Code.SCHEDULER_WEEK, ENTREE_WEEK_1) + dominion.write_array(
            Code.SCHEDULER_WEEK_2, EMPTY_WEEK_2
        )
        assert await fake.message_starting_with(write) == write + dominion.read_request(
            Code.SCHEDULER_WEEK
        ) + dominion.read_request(Code.SCHEDULER_WEEK_2)
    finally:
        await house.stop()
        await grid.stop()


def _write(days: schedule.Week) -> bytes:
    week_1, week_2 = schedule.encode_week(days)
    return dominion.write_array(Code.SCHEDULER_WEEK, week_1) + dominion.write_array(
        Code.SCHEDULER_WEEK_2, week_2
    )


async def test_a_second_write_keeps_the_first_one_s_days(socket_enabled) -> None:
    fake = FakeThermostat(_packet(Code.SCHEDULER_CONTROL_INFO, b"\x02") + _week_packets(EMPTY_WEEK_1))
    house, grid, thermostat = await _house(fake)
    try:
        await _until(lambda: thermostat.schedule is not None and thermostat.connected)
        await thermostat.set_schedule({"mon": [(360, 480)]})
        await thermostat.set_schedule({"tue": [(420, 540)]})
        assert await fake.message_starting_with(_write({"mon": [(360, 480)], "tue": [(420, 540)]}))
    finally:
        await house.stop()
        await grid.stop()


async def test_quick_writes_wait_for_the_previous_one_s_answer(socket_enabled) -> None:
    """The answer to a write must not undo the next one (an automation writing day after day)."""
    fake = FakeThermostat(_packet(Code.SCHEDULER_CONTROL_INFO, b"\x02") + _week_packets(EMPTY_WEEK_1))
    fake.answer_schedule_reads = False
    house, grid, thermostat = await _house(fake)
    monday = {"mon": [(360, 480)]}
    tuesday = {"tue": [(420, 540)]}
    try:
        await _until(lambda: thermostat.schedule is not None and thermostat.connected)
        first = asyncio.create_task(thermostat.set_schedule(monday))
        await fake.message_starting_with(_write(monday))
        second = asyncio.create_task(thermostat.set_schedule(tuesday))
        await asyncio.sleep(0.2)
        # The second waits for the thermostat's answer to the first
        assert not any(m.startswith(_write(monday | tuesday)) for m in fake.received)
        await fake.push(_week_packets(*schedule.encode_week(monday)))
        await first
        await fake.message_starting_with(_write(monday | tuesday))
        await fake.push(_week_packets(*schedule.encode_week(monday | tuesday)))
        await second
        fake.answer_schedule_reads = True
        await thermostat.set_schedule({"wed": [(480, 600)]})
        assert await fake.message_starting_with(_write(monday | tuesday | {"wed": [(480, 600)]}))
    finally:
        await house.stop()
        await grid.stop()


async def test_a_write_the_thermostat_does_not_answer_still_returns(
    socket_enabled, monkeypatch
) -> None:
    monkeypatch.setattr(api, "SCHEDULE_CONFIRM_TIMEOUT", 0.1)
    fake = FakeThermostat(_packet(Code.SCHEDULER_CONTROL_INFO, b"\x02") + _week_packets(EMPTY_WEEK_1))
    fake.answer_schedule_reads = False
    house, grid, thermostat = await _house(fake)
    try:
        await _until(lambda: thermostat.schedule is not None and thermostat.connected)
        await thermostat.set_schedule({"mon": [(360, 480)]})
        await thermostat.set_schedule({"tue": [(420, 540)]})
        assert thermostat.schedule["mon"] == [(360, 480)]
        assert await fake.message_starting_with(_write({"mon": [(360, 480)], "tue": [(420, 540)]}))
    finally:
        await house.stop()
        await grid.stop()


async def test_even_a_whole_week_waits_for_the_schedule(socket_enabled) -> None:
    """One rule for every write: the thermostat must have sent its schedule."""
    fake = FakeThermostat(_packet(Code.SCHEDULER_CONTROL_INFO, b"\x02"))
    house, grid, thermostat = await _house(fake)
    try:
        await _until(lambda: thermostat.connected)
        with pytest.raises(api.DeviRegError):
            await thermostat.set_schedule({day: [(360, 480)] for day in schedule.DAYS})
        assert not any(m.startswith(dominion.write_array(Code.SCHEDULER_WEEK, b"")[:4]) for m in fake.received)
    finally:
        await house.stop()
        await grid.stop()


def test_an_unquoted_yaml_time_is_read_as_minutes() -> None:
    """Home Assistant's YAML reads an unquoted 17:00 as 1020 (base 60)."""
    assert schedule.parse_time(1020) == 17 * 60
    assert schedule.parse_time(1440) == 24 * 60
    for value in (1021, 1441, -15, True):
        with pytest.raises(ValueError):
            schedule.parse_time(value)


def test_a_time_with_zero_seconds_is_read() -> None:
    assert schedule.parse_time("06:30:00") == 390
    with pytest.raises(ValueError):
        schedule.parse_time("06:30:10")


async def test_the_schedule_sensor_shows_the_week(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.AT_HOME, _week_packets(ENTREE_WEEK_1)):
        async with asyncio.timeout(5):
            while (s := hass.states.get("sensor.bathroom_schedule")) is None or s.state == "unavailable":
                await hass.async_block_till_done()
                await asyncio.sleep(0.02)
        expected = "comfort" if schedule.in_comfort(_entree(), dt_util.now()) else "economy"
        assert s.state == expected
        assert s.attributes["schedule"]["mon"] == [["04:30", "08:00"], ["16:30", "23:00"]]
        assert s.attributes["next_change"] == schedule.next_change(_entree(), dt_util.now()).isoformat()


async def test_the_schedule_sensor_waits_for_the_schedule(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.AT_HOME):
        await hass.async_block_till_done()
        assert hass.states.get("sensor.bathroom_schedule").state == "unavailable"


async def _set_schedule(hass: HomeAssistant, data: dict) -> None:
    await hass.services.async_call(DOMAIN, "set_schedule", data, blocking=True)


def _wait_for_schedule(hass: HomeAssistant):
    async def wait() -> None:
        async with asyncio.timeout(5):
            while (s := hass.states.get("sensor.bathroom_schedule")) is None or s.state == "unavailable":
                await hass.async_block_till_done()
                await asyncio.sleep(0.02)

    return wait()


async def test_set_schedule_changes_only_the_days_given(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.AT_HOME, _week_packets(ENTREE_WEEK_1)) as fake:
        await _wait_for_schedule(hass)
        await _set_schedule(
            hass, {"entity_id": "climate.bathroom", "schedule": {"monday": [["06:00", "08:00"]], "sun": []}}
        )
        expected = dict(_entree(), mon=[(360, 480)], sun=[])
        week_1, week_2 = schedule.encode_week(expected)
        write = dominion.write_array(Code.SCHEDULER_WEEK, week_1) + dominion.write_array(
            Code.SCHEDULER_WEEK_2, week_2
        )
        assert await fake.message_starting_with(write)


async def test_the_card_s_target_the_schedule_sensor_works(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.AT_HOME, _week_packets(EMPTY_WEEK_1)) as fake:
        await _wait_for_schedule(hass)
        await _set_schedule(
            hass, {"entity_id": ["sensor.bathroom_schedule"], "schedule": {"mon": [["06:00", "07:00"]]}}
        )
        week_1, _ = schedule.encode_week({"mon": [(360, 420)]})
        assert await fake.message_starting_with(dominion.write_array(Code.SCHEDULER_WEEK, week_1))


async def test_set_schedule_needs_a_target(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.AT_HOME, _week_packets(ENTREE_WEEK_1)) as fake:
        await _wait_for_schedule(hass)
        with pytest.raises(ServiceValidationError) as error:
            await _set_schedule(hass, {"schedule": {"mon": []}})
        assert error.value.translation_key == "schedule_needs_target"
        await asyncio.sleep(0.1)
        assert _writes(fake) == []


@pytest.mark.parametrize(
    "days",
    [
        {"mon": [["06:10", "08:00"]]},
        {"mon": [["08:00", "06:00"]]},
        {"mon": [["06:00", "09:00"], ["08:00", "10:00"]]},
        {"funday": []},
    ],
)
async def test_an_invalid_schedule_writes_nothing(hass: HomeAssistant, socket_enabled, days) -> None:
    async with house_with(hass, ControlState.AT_HOME, _week_packets(ENTREE_WEEK_1)) as fake:
        await _wait_for_schedule(hass)
        with pytest.raises(ServiceValidationError) as error:
            await _set_schedule(hass, {"entity_id": "climate.bathroom", "schedule": days})
        assert error.value.translation_key == "invalid_schedule"
        await asyncio.sleep(0.1)
        assert _writes(fake) == []


async def test_a_schedule_not_received_yet_writes_nothing(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.AT_HOME) as fake:
        with pytest.raises(ServiceValidationError) as error:
            await _set_schedule(hass, {"entity_id": "climate.bathroom", "schedule": {"mon": []}})
        assert error.value.translation_key == "schedule_not_received"
        assert error.value.translation_placeholders == {"names": "Bathroom"}
        await asyncio.sleep(0.1)
        assert _writes(fake) == []


async def test_a_thermostat_that_did_not_get_it_is_named(
    hass: HomeAssistant, socket_enabled, monkeypatch
) -> None:
    async with house_with(hass, ControlState.AT_HOME, _week_packets(ENTREE_WEEK_1)):
        await _wait_for_schedule(hass)
        thermostat = hass.config_entries.async_entries(DOMAIN)[0].runtime_data.house.thermostats

        async def fail(_week) -> None:
            raise api.DeviRegError("lost")

        (only,) = thermostat.values()
        monkeypatch.setattr(only, "set_schedule", fail)
        with pytest.raises(HomeAssistantError) as error:
            await _set_schedule(hass, {"entity_id": "climate.bathroom", "schedule": {"mon": []}})
        assert error.value.translation_key == "schedule_not_sent"
        assert error.value.translation_placeholders == {"names": "Bathroom"}


async def test_the_card_is_served(hass: HomeAssistant, hass_client, socket_enabled) -> None:
    assert await async_setup_component(hass, "http", {})
    async with house_with(hass, ControlState.AT_HOME):
        client = await hass_client()
        response = await client.get("/devireg/devireg-schedule-card.js")
        assert response.status == 200
        assert "devireg-schedule-card" in await response.text()

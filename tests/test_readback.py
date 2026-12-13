"""Every command asks the thermostat to report back what it changed."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
import logging

import pytest

from custom_components.devireg import api, dominion
from custom_components.devireg.api import (
    MODE_MANUAL,
    MODE_NONE,
    MODE_OVERRIDE,
    DeviRegError,
    DeviRegHouse,
    RefusedError,
    Room,
)
from custom_components.devireg.dominion import Code, ControlMode, ControlState
from custom_components.devireg.sdg import generate_private_key

from .fake_sdg import FakeGrid, FakeThermostat
from .test_protocol import _packet

read = dominion.read_request


@asynccontextmanager
async def thermostat_in(state: ControlState, extra: bytes = b""):
    """A connected thermostat in the given control state, and its fake."""
    fake = FakeThermostat(_packet(Code.SCHEDULER_CONTROL_INFO, bytes([state])) + extra)
    grid = FakeGrid(fake)
    house = DeviRegHouse(
        generate_private_key().hex(), [Room(fake.peer_id, "Bathroom")], await grid.start()
    )
    try:
        await house.start()
        thermostat = house.thermostats[fake.peer_id]
        async with asyncio.timeout(5):
            while thermostat.control_state is None:
                await asyncio.sleep(0.01)
        yield thermostat, fake
    finally:
        await house.stop()
        await grid.stop()


async def test_a_setting_is_read_back(socket_enabled) -> None:
    async with thermostat_in(ControlState.AT_HOME) as (thermostat, fake):
        await thermostat.set_value(Code.SCHEDULER_SETPOINT_COMFORT, 21)
        write = dominion.write_decimal(Code.SCHEDULER_SETPOINT_COMFORT, 21)
        assert await fake.message_starting_with(write) == write + read(
            Code.SCHEDULER_SETPOINT_COMFORT
        )


async def test_a_temporary_override_reads_back_its_setpoint_and_the_state(socket_enabled) -> None:
    async with thermostat_in(ControlState.AT_HOME) as (thermostat, fake):
        await thermostat.set_target_temperature(20)
        # Override first, then its setpoint, like the app: the other way round the
        # thermostat's own screen shows the period setpoint, and saves that one
        # as the override when someone looks at the setpoint on the thermostat
        write = dominion.write_byte(
            Code.SCHEDULER_CONTROL_MODE, ControlMode.TEMPORARY_HOME_ON
        ) + dominion.write_decimal(Code.SCHEDULER_SETPOINT_TEMPORARY, 20)
        assert await fake.message_starting_with(write) == write + read(
            Code.SCHEDULER_SETPOINT_TEMPORARY
        ) + read(Code.SCHEDULER_CONTROL_INFO)


COMFORT_21 = _packet(Code.SCHEDULER_SETPOINT_COMFORT, (2100).to_bytes(2, "little"))


async def test_an_override_preset_writes_the_comfort_setpoint_after_the_mode(
    socket_enabled,
) -> None:
    """Like the app's 'Chez vous ?': comfort until the next period."""
    async with thermostat_in(ControlState.AWAY, COMFORT_21) as (thermostat, fake):
        await thermostat.set_mode(MODE_OVERRIDE)
        write = dominion.write_byte(
            Code.SCHEDULER_CONTROL_MODE, ControlMode.TEMPORARY_HOME_ON
        ) + dominion.write_decimal(Code.SCHEDULER_SETPOINT_TEMPORARY, 21)
        assert await fake.message_starting_with(write) == write + read(
            Code.SCHEDULER_CONTROL_INFO
        ) + read(Code.SCHEDULER_AWAY_ISPLANNED) + read(Code.SCHEDULER_SETPOINT_TEMPORARY)


async def test_an_override_preset_without_a_known_comfort_only_switches_mode(
    socket_enabled,
) -> None:
    async with thermostat_in(ControlState.AWAY) as (thermostat, fake):
        await thermostat.set_mode(MODE_OVERRIDE)
        write = dominion.write_byte(Code.SCHEDULER_CONTROL_MODE, ControlMode.TEMPORARY_HOME_ON)
        assert await fake.message_starting_with(write) == write + read(
            Code.SCHEDULER_CONTROL_INFO
        ) + read(Code.SCHEDULER_AWAY_ISPLANNED)


async def test_none_ends_a_pause_only(socket_enabled) -> None:
    async with thermostat_in(ControlState.PAUSE) as (thermostat, fake):
        await thermostat.set_mode(MODE_NONE)
        write = dominion.write_byte(Code.SCHEDULER_CONTROL_MODE, ControlMode.FROST_PROTECTION_OFF)
        assert await fake.message_starting_with(write) == write + read(
            Code.SCHEDULER_CONTROL_INFO
        ) + read(Code.SCHEDULER_AWAY_ISPLANNED)


async def test_nothing_is_sent_when_there_is_nothing_to_do(socket_enabled) -> None:
    async with thermostat_in(ControlState.AT_HOME) as (thermostat, fake):
        await thermostat.set_mode(MODE_NONE)
        await asyncio.sleep(0.1)
        # Reads (counters at connection) start with 1, writes with 0
        assert [m for m in fake.received if m[:1] == b"\x00"] == []


async def test_a_manual_setpoint_reads_back_the_setpoint_and_the_state(socket_enabled) -> None:
    async with thermostat_in(ControlState.MANUAL) as (thermostat, fake):
        await thermostat.set_target_temperature(22)
        write = dominion.write_decimal(Code.SCHEDULER_SETPOINT_MANUAL, 22)
        assert await fake.message_starting_with(write) == write + read(
            Code.SCHEDULER_SETPOINT_MANUAL
        ) + read(Code.SCHEDULER_CONTROL_INFO)


async def test_a_mode_change_reads_back_the_state(socket_enabled) -> None:
    async with thermostat_in(ControlState.AT_HOME) as (thermostat, fake):
        await thermostat.set_mode(MODE_MANUAL)
        write = dominion.write_byte(Code.SCHEDULER_CONTROL_MODE, ControlMode.WEEKLY_SCHEDULE_OFF)
        assert await fake.message_starting_with(write) == write + read(
            Code.SCHEDULER_CONTROL_INFO
        ) + read(Code.SCHEDULER_AWAY_ISPLANNED)


@pytest.mark.parametrize(
    ("state", "key"),
    [
        (ControlState.PAUSE, "temperature_in_pause"),
        (ControlState.VACATION, "temperature_in_vacation"),
        (ControlState.OFF, "temperature_while_off"),
    ],
)
async def test_a_temperature_is_refused_where_it_is_a_durable_setting(
    state, key, socket_enabled
) -> None:
    async with thermostat_in(state) as (thermostat, fake):
        with pytest.raises(RefusedError) as err:
            await thermostat.set_target_temperature(20)
        assert err.value.key == key
        await asyncio.sleep(0.1)
        # Reads (counters at connection) start with 1, writes with 0
        assert [m for m in fake.received if m[:1] == b"\x00"] == []


@pytest.mark.parametrize("state", [ControlState.CONFIGURING, ControlState.FATAL])
async def test_no_temperature_is_sent_while_not_ready(state, socket_enabled) -> None:
    """Not the manual setpoint by default: the state says nothing about the setpoint used."""
    async with thermostat_in(state) as (thermostat, fake):
        with pytest.raises(DeviRegError) as err:
            await thermostat.set_target_temperature(20)
        assert not isinstance(err.value, RefusedError)
        await asyncio.sleep(0.1)
        # Reads (counters at connection) start with 1, writes with 0
        assert [m for m in fake.received if m[:1] == b"\x00"] == []


async def test_a_mode_change_waits_for_the_new_state(socket_enabled, monkeypatch) -> None:
    """So that a temperature set right after goes to the new mode's setpoint."""
    monkeypatch.setattr(api, "STATE_CONFIRM_TIMEOUT", 5)
    async with thermostat_in(ControlState.PAUSE) as (thermostat, fake):
        change = asyncio.create_task(thermostat.set_mode(MODE_NONE))
        write = dominion.write_byte(Code.SCHEDULER_CONTROL_MODE, ControlMode.FROST_PROTECTION_OFF)
        await fake.message_starting_with(write)
        await asyncio.sleep(0.1)
        assert not change.done()
        await fake.push(_packet(Code.SCHEDULER_CONTROL_INFO, bytes([ControlState.MANUAL])))
        async with asyncio.timeout(1):
            await change
        assert thermostat.control_state is ControlState.MANUAL


async def test_an_old_or_intermediate_state_does_not_confirm_a_mode_change(
    socket_enabled, monkeypatch
) -> None:
    """The read-back answers before the commands apply, with the old state; leaving a
    pause for manual then goes through the base mode (seen on hardware: 6, 2, 1)."""
    monkeypatch.setattr(api, "STATE_CONFIRM_TIMEOUT", 5)
    async with thermostat_in(ControlState.PAUSE) as (thermostat, fake):
        change = asyncio.create_task(thermostat.set_mode(MODE_MANUAL))
        await fake.message_starting_with(
            dominion.write_byte(Code.SCHEDULER_CONTROL_MODE, ControlMode.FROST_PROTECTION_OFF)
        )
        for state in (ControlState.PAUSE, ControlState.AT_HOME):
            await fake.push(_packet(Code.SCHEDULER_CONTROL_INFO, bytes([state])))
            await asyncio.sleep(0.1)
            assert not change.done()
        await fake.push(_packet(Code.SCHEDULER_CONTROL_INFO, bytes([ControlState.MANUAL])))
        async with asyncio.timeout(1):
            await change
        assert thermostat.control_state is ControlState.MANUAL


async def test_a_mode_change_not_confirmed_in_time_is_logged(socket_enabled, caplog) -> None:
    """Commands the thermostat ignores would otherwise only show as a 5 s wait."""
    caplog.set_level(logging.DEBUG, logger="custom_components.devireg.api")
    async with thermostat_in(ControlState.PAUSE) as (thermostat, _fake):
        await thermostat.set_mode(MODE_MANUAL)
    assert "did not report mode manual" in caplog.text

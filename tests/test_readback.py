"""Every command asks the thermostat to report back what it changed."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager

from custom_components.devireg import dominion
from custom_components.devireg.api import MODE_MANUAL, DeviRegHouse, Room
from custom_components.devireg.dominion import Code, ControlMode, ControlState

from custom_components.devireg.sdg import generate_private_key

from .fake_sdg import FakeGrid, FakeThermostat
from .test_protocol import _packet

read = dominion.read_request


@asynccontextmanager
async def thermostat_in(state: ControlState):
    """A connected thermostat in the given control state, and its fake."""
    fake = FakeThermostat(_packet(Code.SCHEDULER_CONTROL_INFO, bytes([state])))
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
        write = dominion.write_decimal(
            Code.SCHEDULER_SETPOINT_TEMPORARY, 20
        ) + dominion.write_byte(Code.SCHEDULER_CONTROL_MODE, ControlMode.TEMPORARY_HOME_ON)
        assert await fake.message_starting_with(write) == write + read(
            Code.SCHEDULER_SETPOINT_TEMPORARY
        ) + read(Code.SCHEDULER_CONTROL_INFO)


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

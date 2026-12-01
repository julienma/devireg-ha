"""Thermostats push a few messages per second; only meaningful ones should cost anything."""

from __future__ import annotations

import asyncio
import logging

from custom_components.devireg.api import DeviRegHouse, Room
from custom_components.devireg.dominion import Code, ControlState, MsgClass
from custom_components.devireg.sdg import generate_private_key

from .fake_sdg import FakeGrid, FakeThermostat
from .test_protocol import _packet

# Seen on hardware every second: the thermostat's clock (code 29237), unknown to us
CLOCK_TICK = bytes([MsgClass.DOMINION_SYSTEM]) + (29237).to_bytes(2, "little") + bytes(
    [6, 0x10, 0x22, 0x17, 0x41, 0x0C, 0x1A]
)
# Seen every ~7 s: the unreliable "connected to server" flag flipping
CLOUD_FLAG_ON = bytes([MsgClass.MDG]) + (29825).to_bytes(2, "little") + b"\x01\x01"
CLOUD_FLAG_OFF = bytes([MsgClass.MDG]) + (29825).to_bytes(2, "little") + b"\x01\x00"


async def _connected_house(thermostat: FakeThermostat, grid: FakeGrid):
    house = DeviRegHouse(
        generate_private_key().hex(), [Room(thermostat.peer_id, "Bathroom")], await grid.start()
    )
    await house.start()
    t = house.thermostats[thermostat.peer_id]
    async with asyncio.timeout(5):
        while not t.connected:
            await asyncio.sleep(0.01)
    return house, t


async def test_noise_does_not_notify(socket_enabled) -> None:
    thermostat = FakeThermostat(_packet(Code.SCHEDULER_CONTROL_INFO, bytes([ControlState.AT_HOME])))
    grid = FakeGrid(thermostat)
    house, t = await _connected_house(thermostat, grid)
    updates = []
    house.add_listener(updates.append)
    try:
        received = t.messages_received
        for message in (CLOCK_TICK, CLOUD_FLAG_ON, CLOUD_FLAG_OFF, CLOUD_FLAG_ON):
            await thermostat.push(message)
        async with asyncio.timeout(5):
            while t.messages_received < received + 4:
                await asyncio.sleep(0.01)
        assert updates == []
    finally:
        await house.stop()
        await grid.stop()


async def test_only_messages_that_change_something_are_logged(socket_enabled, caplog) -> None:
    caplog.set_level(logging.DEBUG, logger="custom_components.devireg")
    thermostat = FakeThermostat(_packet(Code.SCHEDULER_CONTROL_INFO, bytes([ControlState.AT_HOME])))
    grid = FakeGrid(thermostat)
    house, t = await _connected_house(thermostat, grid)
    try:
        received = t.messages_received
        reading = _packet(Code.HEATING_TEMPERATURE_ROOM, (2150).to_bytes(2, "little"))
        await thermostat.push(CLOCK_TICK)
        await thermostat.push(reading)
        async with asyncio.timeout(5):
            while t.messages_received < received + 2:
                await asyncio.sleep(0.01)
        logged = caplog.text
        assert CLOCK_TICK.hex() not in logged
        assert reading.hex() in logged
    finally:
        await house.stop()
        await grid.stop()

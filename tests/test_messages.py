"""Thermostats push a few messages per second; only meaningful ones should cost anything."""

from __future__ import annotations

import asyncio
import contextlib
import logging

from custom_components.devireg.api import DeviRegHouse, Room
from custom_components.devireg.dominion import Code, ControlState, MsgClass
from custom_components.devireg.sdg import generate_private_key

from .fake_sdg import FakeGrid, FakeThermostat
from .test_protocol import _packet

# Seen on hardware every second: the thermostat's clock, 2026-12-01 23:34:16 UTC
CLOCK_TICK = bytes([MsgClass.DOMINION_SYSTEM]) + (29237).to_bytes(2, "little") + bytes(
    [6, 0x10, 0x22, 0x17, 0x41, 0x0C, 0x1A]
)
# A code nobody has documented
MYSTERY = bytes([MsgClass.DOMINION_SYSTEM]) + (31000).to_bytes(2, "little") + b"\x01\x07"
# Pushed every second on hardware, named by the openHAB binding but not used
RUNTIME_STATS = bytes([MsgClass.DOMINION_SYSTEM]) + (29264).to_bytes(2, "little") + b"\x02\x01\x02"
# Pushed every ~7.6 s by thermostats that keep dropping out: the "connected to server" flag
CLOUD_FLAG_ON = _packet(Code.MDG_CONNECTED_TO_SERVER, b"\x01")
CLOUD_FLAG_OFF = _packet(Code.MDG_CONNECTED_TO_SERVER, b"\x00")


@contextlib.asynccontextmanager
async def _connected_house():
    """A house connected to one fake thermostat, stopped on exit even if it never connects."""
    thermostat = FakeThermostat(_packet(Code.SCHEDULER_CONTROL_INFO, bytes([ControlState.AT_HOME])))
    grid = FakeGrid(thermostat)
    house = DeviRegHouse(
        generate_private_key().hex(), [Room(thermostat.peer_id, "Bathroom")], await grid.start()
    )
    try:
        await house.start()
        t = house.thermostats[thermostat.peer_id]
        async with asyncio.timeout(5):
            while not t.connected:
                await asyncio.sleep(0.01)
        yield house, thermostat, t
    finally:
        await house.stop()
        await grid.stop()


async def _wait_for_messages(t, count: int) -> None:
    async with asyncio.timeout(5):
        while t.messages_received < count:
            await asyncio.sleep(0.01)


async def test_noise_does_not_notify(socket_enabled) -> None:
    async with _connected_house() as (house, thermostat, t):
        updates = []
        house.add_listener(updates.append)
        received = t.messages_received
        for message in (CLOCK_TICK, CLOUD_FLAG_ON, CLOUD_FLAG_OFF, CLOUD_FLAG_ON):
            await thermostat.push(message)
        await _wait_for_messages(t, received + 4)
        assert updates == []


async def test_only_messages_that_change_something_are_logged(socket_enabled, caplog) -> None:
    caplog.set_level(logging.DEBUG, logger="custom_components.devireg")
    async with _connected_house() as (_house, thermostat, t):
        received = t.messages_received
        reading = _packet(Code.HEATING_TEMPERATURE_ROOM, (2150).to_bytes(2, "little"))
        await thermostat.push(CLOCK_TICK)
        await thermostat.push(reading)
        await _wait_for_messages(t, received + 2)
        logged = caplog.text
        assert CLOCK_TICK.hex() not in logged
        assert reading.hex() in logged


async def test_each_unknown_code_is_logged_once(socket_enabled, caplog) -> None:
    """Unknown codes stay visible for protocol work, without the per-second noise."""
    caplog.set_level(logging.DEBUG, logger="custom_components.devireg")
    async with _connected_house() as (_house, thermostat, t):
        received = t.messages_received
        for _ in range(3):
            await thermostat.push(MYSTERY)
        await _wait_for_messages(t, received + 3)
        lines = [r.getMessage() for r in caplog.records if "unknown code 31000" in r.getMessage()]
        assert len(lines) == 1
        assert MYSTERY[4:].hex() in lines[0]  # the payload, to work out what it means


async def test_named_codes_we_do_not_use_are_logged_once_by_name(socket_enabled, caplog) -> None:
    caplog.set_level(logging.DEBUG, logger="custom_components.devireg")
    async with _connected_house() as (_house, thermostat, t):
        received = t.messages_received
        for _ in range(3):
            await thermostat.push(RUNTIME_STATS)
        await _wait_for_messages(t, received + 3)
        lines = [r.getMessage() for r in caplog.records if "NVM_RUNTIME_STATS" in r.getMessage()]
        assert len(lines) == 1


# Seen on hardware in class WIFI: the saved Wi-Fi password (made up here)
WIFI_SECRET = b"\x18correct-horse-battery-sta"
WIFI_PASSWORD = bytes([MsgClass.WIFI]) + (29770).to_bytes(2, "little") + bytes([len(WIFI_SECRET)])
WIFI_PASSWORD += WIFI_SECRET


async def test_wifi_and_pairing_values_are_not_logged(socket_enabled, caplog) -> None:
    """Debug logs get shared in issues: no Wi-Fi password, network name or paired key in them."""
    caplog.set_level(logging.DEBUG, logger="custom_components.devireg")
    async with _connected_house() as (_house, thermostat, t):
        received = t.messages_received
        reading = _packet(Code.HEATING_TEMPERATURE_ROOM, (2150).to_bytes(2, "little"))
        await thermostat.push(WIFI_PASSWORD + reading)
        await _wait_for_messages(t, received + 1)
        logged = caplog.text
        assert WIFI_SECRET.hex() not in logged
        assert f"unknown code 29770 (class 2): [{len(WIFI_SECRET)} bytes hidden]" in logged
        assert reading.hex() in logged  # the rest of the message is still there

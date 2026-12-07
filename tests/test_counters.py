"""Energy counters are not pushed by the thermostat: they are asked for."""

from __future__ import annotations

import asyncio

from custom_components.devireg import api, dominion
from custom_components.devireg.api import DeviRegHouse, Room
from custom_components.devireg.dominion import Code
from custom_components.devireg.sdg import generate_private_key

from .fake_sdg import FakeGrid, FakeThermostat

COUNTERS = (
    Code.LOG_ENERGY_CONSUMPTION_7DAYS,
    Code.LOG_ENERGY_CONSUMPTION_30DAYS,
    Code.SYSTEM_RUNTIME_INFO_RELAY_ON_TIME,
)


def _counter_requests(received: list[bytes]) -> int:
    """How many messages asked for all three counters."""
    return sum(
        all(dominion.read_request(code) in message for code in COUNTERS) for message in received
    )


async def test_counters_are_requested_on_connect_and_then_regularly(
    socket_enabled, monkeypatch
) -> None:
    monkeypatch.setattr(api, "COUNTERS_INTERVAL", 0.1)
    thermostat = FakeThermostat(b"")
    grid = FakeGrid(thermostat)
    house = DeviRegHouse(
        generate_private_key().hex(), [Room(thermostat.peer_id, "Bathroom")], await grid.start()
    )
    try:
        await house.start()
        async with asyncio.timeout(5):
            while _counter_requests(thermostat.received) < 3:
                await asyncio.sleep(0.02)
    finally:
        await house.stop()
        await grid.stop()


DIAGNOSTICS = (
    Code.WIFI_DISCONNECT_COUNT,
    Code.WIFI_ERROR_CODE,
    Code.MDG_SERVER_DISCONNECT_COUNT,
    Code.MDG_ERROR_CODE,
    Code.MDG_PAIRING_COUNT,
    Code.SYSTEM_RUNTIME_INFO_SYSTEM_RESETS,
    Code.SYSTEM_RUNTIME_INFO_SYSTEM_RUNTIME,
    Code.SYSTEM_MDG_CONNECT_ERROR,
    Code.SYSTEM_TIME_OFFSET,
    Code.SYSTEM_TIME_ISVALID,
)


async def test_connectivity_figures_are_requested_with_the_counters(socket_enabled) -> None:
    """Disconnection counts, restarts, error codes, pairings and clock offset, for diagnostics."""
    thermostat = FakeThermostat(b"")
    grid = FakeGrid(thermostat)
    house = DeviRegHouse(
        generate_private_key().hex(), [Room(thermostat.peer_id, "Bathroom")], await grid.start()
    )
    try:
        await house.start()
        async with asyncio.timeout(5):
            while not any(
                all(dominion.read_request(code) in message for code in DIAGNOSTICS)
                for message in thermostat.received
            ):
                await asyncio.sleep(0.02)
    finally:
        await house.stop()
        await grid.stop()

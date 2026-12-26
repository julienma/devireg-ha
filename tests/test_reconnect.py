"""Reconnection of thermostats: delays, and logging only when availability changes."""

from __future__ import annotations

import asyncio
import itertools
import logging

import pytest

from custom_components.devireg import api
from custom_components.devireg.api import DeviRegHouse, Room
from custom_components.devireg.dominion import Code, ControlState
from custom_components.devireg.sdg import generate_private_key

from .fake_sdg import FakeGrid, FakeThermostat
from .test_protocol import _packet

INITIAL = _packet(Code.SCHEDULER_CONTROL_INFO, bytes([ControlState.AT_HOME]))


@pytest.fixture
def fast_reconnect(monkeypatch):
    """Short delays, no jitter, so the timing can be measured."""
    monkeypatch.setattr(api, "RECONNECT_MIN", 0.1)
    monkeypatch.setattr(api, "RECONNECT_MAX", 0.4)
    monkeypatch.setattr(api, "RECONNECT_JITTER", 0)


async def _run_house(
    thermostat: FakeThermostat, grid: FakeGrid, calls: int, connected: bool = False
) -> None:
    """Run a house until the grid has seen this many calls to the thermostat.

    With connected, also wait until the thermostat is connected again.
    """
    house = DeviRegHouse(
        generate_private_key().hex(), [Room(thermostat.peer_id, "Bathroom")], await grid.start()
    )
    try:
        await house.start()
        t = house.thermostats[thermostat.peer_id]
        async with asyncio.timeout(5):
            while len(grid.calls) < calls or (connected and not t.connected):
                await asyncio.sleep(0.01)
    finally:
        await house.stop()
        await grid.stop()


def _intervals(times: list[float]) -> list[float]:
    return [b - a for a, b in itertools.pairwise(times)]


async def test_retries_slow_down_up_to_the_cap(socket_enabled, fast_reconnect) -> None:
    thermostat = FakeThermostat(INITIAL)
    grid = FakeGrid(thermostat)
    grid.refuse_calls = 100  # code 1: the thermostat is away from the grid
    await _run_house(thermostat, grid, calls=6)

    waits = _intervals(grid.call_times)
    assert waits[0] == pytest.approx(0.1, abs=0.05)
    assert waits[1] == pytest.approx(0.2, abs=0.05)
    assert all(wait == pytest.approx(0.4, abs=0.05) for wait in waits[2:])


async def test_retries_start_over_after_a_session_that_received_data(
    socket_enabled, fast_reconnect
) -> None:
    """A thermostat that sends its state and then drops is retried at the shortest delay."""
    thermostat = FakeThermostat(INITIAL)
    thermostat.hang_up = True
    grid = FakeGrid(thermostat)
    await _run_house(thermostat, grid, calls=4)

    assert all(wait < 0.18 for wait in _intervals(grid.call_times))


async def test_availability_changes_are_logged_once_at_info(
    socket_enabled, fast_reconnect, caplog
) -> None:
    caplog.set_level(logging.DEBUG, logger="custom_components.devireg")
    thermostat = FakeThermostat(INITIAL)
    grid = FakeGrid(thermostat)
    grid.refuse_calls = 3  # away three times, then back
    await _run_house(thermostat, grid, calls=4, connected=True)

    records = [r for r in caplog.records if r.name == "custom_components.devireg.api"]
    assert not [r for r in records if r.levelno >= logging.WARNING]
    info = [r.getMessage() for r in records if r.levelno == logging.INFO]
    assert len([m for m in info if "unavailable" in m]) == 1
    assert "code 1" in next(m for m in info if "unavailable" in m)
    assert len([m for m in info if "available again" in m]) == 1


async def test_silent_thermostat_reconnects_without_warnings(
    socket_enabled, fast_reconnect, monkeypatch, caplog
) -> None:
    monkeypatch.setattr(api, "WATCHDOG_INTERVAL", 0.02)
    monkeypatch.setattr(api, "PING_AFTER", 0.05)
    monkeypatch.setattr(api, "STALE_AFTER", 0.1)
    caplog.set_level(logging.DEBUG, logger="custom_components.devireg")
    thermostat = FakeThermostat(INITIAL)
    grid = FakeGrid(thermostat)
    await _run_house(thermostat, grid, calls=2)

    assert not [
        r for r in caplog.records
        if r.name == "custom_components.devireg.api" and r.levelno >= logging.WARNING
    ]


async def test_a_thermostat_that_hangs_up_at_once_is_not_back(
    socket_enabled, fast_reconnect, caplog
) -> None:
    """An open tunnel without data is not a thermostat coming back: no log churn."""
    caplog.set_level(logging.DEBUG, logger="custom_components.devireg")
    thermostat = FakeThermostat(INITIAL)
    thermostat.hang_up_at_once = True
    grid = FakeGrid(thermostat)
    await _run_house(thermostat, grid, calls=4)

    info = [
        r.getMessage() for r in caplog.records
        if r.name == "custom_components.devireg.api" and r.levelno == logging.INFO
    ]
    assert len([m for m in info if "unavailable" in m]) == 1
    assert not [m for m in info if "available again" in m or "Connected to" in m]


async def test_thermostats_start_one_after_the_other(socket_enabled, monkeypatch) -> None:
    """First connections are spaced out, not fired together."""
    monkeypatch.setattr(api, "STARTUP_SPACING", 0.1)
    monkeypatch.setattr(api, "RECONNECT_MIN", 10)  # only the first try of each
    thermostat = FakeThermostat(INITIAL)
    grid = FakeGrid(thermostat)
    rooms = [Room(thermostat.peer_id, "Bathroom"), Room("ab" * 32, "Kitchen"), Room("cd" * 32, "Hall")]
    house = DeviRegHouse(generate_private_key().hex(), rooms, await grid.start())
    try:
        await house.start()
        async with asyncio.timeout(5):
            while len(grid.calls) < 3:
                await asyncio.sleep(0.01)
    finally:
        await house.stop()
        await grid.stop()

    waits = _intervals(grid.call_times)
    assert all(wait == pytest.approx(0.1, abs=0.05) for wait in waits[:2])


async def test_outages_are_counted_for_the_diagnostics(socket_enabled, fast_reconnect) -> None:
    thermostat = FakeThermostat(INITIAL)
    grid = FakeGrid(thermostat)
    grid.refuse_calls = 2
    house = DeviRegHouse(
        generate_private_key().hex(), [Room(thermostat.peer_id, "Bathroom")], await grid.start()
    )
    try:
        await house.start()
        t = house.thermostats[thermostat.peer_id]
        async with asyncio.timeout(5):
            while not t.connected:
                await asyncio.sleep(0.01)

        stats = t.connection_stats()
        assert stats["outages"] == 1
        assert stats["current_outage_s"] is None
        assert 0.2 <= stats["last_outage_s"] < 2
        assert stats["total_downtime_s"] == stats["last_outage_s"]
        assert "code 1" in stats["last_outage_error"]

        grid_stats = house.grid_stats()
        assert grid_stats["connections"] == 1
        assert grid_stats["server"].startswith("127.0.0.1:")
    finally:
        await house.stop()
        await grid.stop()


async def test_a_command_sent_to_a_silent_thermostat_is_counted_as_lost(
    socket_enabled, fast_reconnect, monkeypatch
) -> None:
    monkeypatch.setattr(api, "WATCHDOG_INTERVAL", 0.02)
    monkeypatch.setattr(api, "STALE_AFTER", 0.3)
    thermostat = FakeThermostat(INITIAL)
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
            await t.set_value(Code.SCHEDULER_SETPOINT_COMFORT, 20)
            while t.connection_stats()["silent_drops"] < 1 or t.connected:
                await asyncio.sleep(0.01)
        assert t.connection_stats()["commands_lost"] == 1
    finally:
        await house.stop()
        await grid.stop()
    # Closing on purpose loses nothing
    assert t.connection_stats()["commands_lost"] == 1


async def test_an_answered_command_is_not_lost_and_silences_are_measured(
    socket_enabled, fast_reconnect, monkeypatch
) -> None:
    monkeypatch.setattr(api, "LONG_SILENCE", 0.1)
    thermostat = FakeThermostat(INITIAL)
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
            await t.set_value(Code.SCHEDULER_SETPOINT_COMFORT, 20)
            await asyncio.sleep(0.2)
            received = t.messages_received
            await thermostat.tunnel.send(INITIAL)
            while t.messages_received == received:
                await asyncio.sleep(0.01)
            thermostat.tunnel.writer.close()
            while t.connected:
                await asyncio.sleep(0.01)
        stats = t.connection_stats()
        assert stats["commands_lost"] == 0
        assert stats["silent_drops"] == 0
        assert stats["long_silences"] == 1
        assert 0.2 <= stats["longest_silence_s"] < 2
    finally:
        await house.stop()
        await grid.stop()


async def test_a_command_answered_while_it_is_sent_is_not_lost(
    socket_enabled, fast_reconnect, monkeypatch
) -> None:
    """A send that waits for the socket lets the receive loop run first."""
    thermostat = FakeThermostat(INITIAL)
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
            send = t._tunnel.send

            async def slow_send(data: bytes) -> None:
                received = t.messages_received
                await send(data)
                await thermostat.tunnel.send(INITIAL)
                while t.messages_received == received:
                    await asyncio.sleep(0.01)

            monkeypatch.setattr(t._tunnel, "send", slow_send)
            await t.set_value(Code.SCHEDULER_SETPOINT_COMFORT, 20)
            thermostat.tunnel.writer.close()
            while t.connected:
                await asyncio.sleep(0.01)
        assert t.connection_stats()["commands_lost"] == 0
    finally:
        await house.stop()
        await grid.stop()


async def test_a_connection_that_never_talked_is_not_a_silent_drop(
    socket_enabled, fast_reconnect, monkeypatch
) -> None:
    """Else every retry of one outage adds a silent drop."""
    monkeypatch.setattr(api, "WATCHDOG_INTERVAL", 0.02)
    monkeypatch.setattr(api, "STALE_AFTER", 0.1)
    thermostat = FakeThermostat(INITIAL)
    thermostat.mute = True
    grid = FakeGrid(thermostat)
    house = DeviRegHouse(
        generate_private_key().hex(), [Room(thermostat.peer_id, "Bathroom")], await grid.start()
    )
    try:
        await house.start()
        async with asyncio.timeout(5):
            while len(grid.calls) < 3:
                await asyncio.sleep(0.01)
        stats = house.thermostats[thermostat.peer_id].connection_stats()
        assert stats["outages"] == 1
        assert stats["silent_drops"] == 0
    finally:
        await house.stop()
        await grid.stop()

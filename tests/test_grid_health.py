"""A grid connection that stops answering is closed, so the next use opens a new one."""

from __future__ import annotations

import asyncio

import pytest

from custom_components.devireg.sdg import Grid, generate_private_key
from custom_components.devireg.sdg import grid as grid_module

from .fake_sdg import FakeGrid, FakeThermostat


async def _connected_client(servers) -> Grid:
    client = Grid(generate_private_key(), servers)
    await client.connect()
    assert client.connected
    return client


async def test_grid_is_closed_when_pongs_stop(socket_enabled, monkeypatch) -> None:
    monkeypatch.setattr(grid_module, "PING_INTERVAL", 0.05)
    monkeypatch.setattr(grid_module, "PONG_TIMEOUT", 0.1)
    grid = FakeGrid(FakeThermostat(b""))
    client = await _connected_client(await grid.start())
    try:
        grid.mute = True
        async with asyncio.timeout(2):
            while client.connected:
                await asyncio.sleep(0.02)
    finally:
        await client.close()
        await grid.stop()


async def test_grid_stays_open_while_pongs_arrive(socket_enabled, monkeypatch) -> None:
    monkeypatch.setattr(grid_module, "PING_INTERVAL", 0.05)
    monkeypatch.setattr(grid_module, "PONG_TIMEOUT", 0.1)
    grid = FakeGrid(FakeThermostat(b""))
    client = await _connected_client(await grid.start())
    try:
        await asyncio.sleep(0.5)
        assert client.connected
        assert grid.pings >= 3
    finally:
        await client.close()
        await grid.stop()


async def test_grid_is_closed_when_a_peer_request_gets_no_answer(socket_enabled) -> None:
    thermostat = FakeThermostat(b"")
    grid = FakeGrid(thermostat)
    client = await _connected_client(await grid.start())
    try:
        grid.mute = True
        with pytest.raises(TimeoutError):
            await client.connect_to_peer(
                bytes.fromhex(thermostat.peer_id), "dominion-1.0", timeout=0.2
            )
        assert not client.connected
    finally:
        await client.close()
        await grid.stop()


async def test_a_refused_peer_keeps_the_grid_open(socket_enabled) -> None:
    """Code 1 means the thermostat is briefly away, not that the grid is dead."""
    from custom_components.devireg.sdg import ConnectionRefused

    thermostat = FakeThermostat(b"")
    grid = FakeGrid(thermostat)
    grid.refuse_calls = 1
    client = await _connected_client(await grid.start())
    try:
        with pytest.raises(ConnectionRefused):
            await client.connect_to_peer(bytes.fromhex(thermostat.peer_id), "dominion-1.0")
        assert client.connected
    finally:
        await client.close()
        await grid.stop()


async def test_a_failed_ping_closes_the_grid_quietly(socket_enabled, monkeypatch) -> None:
    """A send error in the pinger must not end as 'Task exception was never retrieved'."""
    monkeypatch.setattr(grid_module, "PING_INTERVAL", 0.05)
    grid = FakeGrid(FakeThermostat(b""))
    client = await _connected_client(await grid.start())
    lost = asyncio.Event()
    client._on_disconnect = lost.set

    async def broken_ping() -> None:
        raise ConnectionResetError("Connection lost")

    monkeypatch.setattr(client, "_ping", broken_ping)
    try:
        await asyncio.wait_for(lost.wait(), 2)
        assert not client.connected
    finally:
        await client.close()
        await grid.stop()


async def test_an_unanswered_pairing_request_does_not_close_the_grid(socket_enabled) -> None:
    """A wrong code goes unanswered: pairing handles that, the grid is not dead."""
    grid = FakeGrid(FakeThermostat(b""))
    client = await _connected_client(await grid.start())
    try:
        with pytest.raises(TimeoutError):
            await client._request(grid_module.MSG_PAIR_REMOTE, [], 0.2)
        assert client.connected
    finally:
        await client.close()
        await grid.stop()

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


async def test_thermostats_share_one_grid_connection_attempt(socket_enabled) -> None:
    """When the grid is unreachable, waiting thermostats share the failed attempt."""
    from custom_components.devireg.api import DeviRegHouse

    connections = 0

    async def hang_up(reader, writer) -> None:
        nonlocal connections
        connections += 1
        await asyncio.sleep(0.1)  # long enough for every caller to be waiting
        writer.close()

    server = await asyncio.start_server(hang_up, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    house = DeviRegHouse(generate_private_key().hex(), [], [("127.0.0.1", port)])
    try:
        results = await asyncio.gather(
            *(house.get_grid() for _ in range(3)), return_exceptions=True
        )
        assert all(isinstance(result, Exception) for result in results)
        assert connections == 1
    finally:
        await house.stop()
        server.close()


async def test_unreachable_grid_servers_are_skipped_quickly(monkeypatch) -> None:
    """A server that never accepts the TCP connection costs the short connect delay."""

    async def never_connects(*args, **kwargs):
        await asyncio.sleep(10)

    monkeypatch.setattr(grid_module, "CONNECT_TIMEOUT", 0.05)
    monkeypatch.setattr(asyncio, "open_connection", never_connects)
    client = Grid(generate_private_key(), [("192.0.2.1", 443), ("192.0.2.2", 443)])
    async with asyncio.timeout(1):
        with pytest.raises(grid_module.SDGError):
            await client.connect()


async def test_malformed_grid_messages_are_ignored(socket_enabled) -> None:
    """Like OpenSDG, a garbled pong, reply or incoming call does not drop the grid."""
    thermostat = FakeThermostat(b"")
    grid = FakeGrid(thermostat)
    client = await _connected_client(await grid.start())
    try:
        for garbled in (b"\x05\xff", b"\x0c\xff"):  # pong, incoming call: truncated varints
            await grid.push(garbled)
        await asyncio.sleep(0.2)
        assert client.connected
        tunnel = await client.connect_to_peer(bytes.fromhex(thermostat.peer_id), "dominion-1.0")
        tunnel.close()
    finally:
        await client.close()
        await grid.stop()


async def test_a_garbled_call_reply_fails_the_call_at_once(socket_enabled) -> None:
    """A reply that cannot be matched to its call would leave the call waiting out its timeout."""
    from custom_components.devireg.sdg import SDGError

    thermostat = FakeThermostat(b"")
    grid = FakeGrid(thermostat)
    client = await _connected_client(await grid.start())
    try:
        grid.mute = True  # the real reply never comes
        call = asyncio.ensure_future(
            client.connect_to_peer(bytes.fromhex(thermostat.peer_id), "dominion-1.0", timeout=10)
        )
        await asyncio.sleep(0.1)
        await grid.push(b"\x0b\x08")  # REMOTE_REPLY with a truncated varint
        async with asyncio.timeout(2):
            with pytest.raises(SDGError):
                await call
        assert not client.connected
    finally:
        await client.close()
        await grid.stop()


async def test_a_call_reply_garbled_inside_fails_as_a_protocol_error(socket_enabled) -> None:
    from custom_components.devireg.sdg import ProtocolError, proto

    thermostat = FakeThermostat(b"")
    grid = FakeGrid(thermostat)
    client = await _connected_client(await grid.start())
    try:
        grid.mute = True
        call = asyncio.ensure_future(
            client.connect_to_peer(bytes.fromhex(thermostat.peer_id), "dominion-1.0", timeout=10)
        )
        await asyncio.sleep(0.1)
        # Readable reply (id 0, result OK) whose peer info is garbage
        await grid.push(
            b"\x0b" + proto.encode([(1, proto.VARINT, 0), (2, proto.VARINT, 0), (3, proto.LENGTH, b"\xff")])
        )
        async with asyncio.timeout(2):
            with pytest.raises(ProtocolError):
                await call
    finally:
        await client.close()
        await grid.stop()


async def test_an_incoming_call_with_fields_of_the_wrong_type_is_ignored(socket_enabled) -> None:
    """Numbers where text is expected: no crash, no huge allocation, grid kept."""
    from custom_components.devireg.sdg import proto

    thermostat = FakeThermostat(b"")
    grid = FakeGrid(thermostat)
    client = await _connected_client(await grid.start())
    try:
        await grid.push(
            b"\x0c"
            + proto.encode([(1, proto.VARINT, 7), (2, proto.VARINT, 5), (3, proto.VARINT, 10**10)])
        )
        await asyncio.sleep(0.2)
        assert client.connected
        assert client.incoming_calls == [("", "")]
    finally:
        await client.close()
        await grid.stop()


async def _garbled_reply_fails_the_call(reply_fields) -> None:
    """Push a call reply built from reply_fields while a call waits; it must fail at once."""
    from custom_components.devireg.sdg import SDGError, proto

    thermostat = FakeThermostat(b"")
    grid = FakeGrid(thermostat)
    client = await _connected_client(await grid.start())
    try:
        grid.mute = True
        call = asyncio.ensure_future(
            client.connect_to_peer(bytes.fromhex(thermostat.peer_id), "dominion-1.0", timeout=10)
        )
        await asyncio.sleep(0.1)
        await grid.push(b"\x0b" + proto.encode(reply_fields))
        async with asyncio.timeout(2):
            with pytest.raises(SDGError):
                await call
    finally:
        await client.close()
        await grid.stop()


async def test_a_call_reply_with_a_port_of_the_wrong_type_fails_at_once(socket_enabled) -> None:
    from custom_components.devireg.sdg import proto

    server = proto.encode([(1, proto.LENGTH, "127.0.0.1"), (2, proto.LENGTH, b"443")])
    peer = proto.encode([(3, proto.LENGTH, "x"), (4, proto.LENGTH, server), (5, proto.LENGTH, b"t")])
    await _garbled_reply_fails_the_call(
        [(1, proto.VARINT, 0), (2, proto.VARINT, 0), (3, proto.LENGTH, peer)]
    )


async def test_a_call_reply_without_request_id_fails_at_once(socket_enabled) -> None:
    from custom_components.devireg.sdg import proto

    await _garbled_reply_fails_the_call([(2, proto.VARINT, 1)])

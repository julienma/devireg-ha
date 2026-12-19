"""Tests for the SDG and dominion protocol layers."""

from __future__ import annotations

import asyncio
import json
import logging
import os

from nacl.bindings import crypto_box_keypair, crypto_secretbox
import pytest

from custom_components.devireg import dominion
from custom_components.devireg.api import DeviRegHouse, Room
from custom_components.devireg.dominion import Code, ControlState
from custom_components.devireg.sdg import (
    ConnectionClosed,
    Grid,
    ProtocolError,
    generate_private_key,
    grid as grid_module,
    proto,
)
from custom_components.devireg.sdg.crypto import xsalsa20_xor
from custom_components.devireg.sdg.grid import MAX_HOUSE_SIZE

from .fake_sdg import FakeGrid, FakeIPhone, FakePhone, FakeThermostat


def test_xsalsa20_matches_libsodium() -> None:
    # secretbox = Poly1305 tag + (message XOR keystream[32:]), so prefixing
    # 32 zero bytes exposes keystream bytes 32..63 from libsodium.
    key, nonce = os.urandom(32), os.urandom(24)
    expected = crypto_secretbox(bytes(64), nonce, key)[16:]
    ours = xsalsa20_xor(bytes(96), nonce, key)[32:]
    assert ours == expected


def test_proto_roundtrip() -> None:
    data = proto.encode(
        [
            (1, proto.FIXED32, 0xF09D8C95),
            (2, proto.VARINT, 300),
            (4, proto.LENGTH, b"\x00\x01"),
            (5, proto.LENGTH, "Mdg-NaCl/binary"),
        ]
    )
    assert proto.decode(data) == {1: 0xF09D8C95, 2: 300, 4: b"\x00\x01", 5: b"Mdg-NaCl/binary"}


def _packet(code: int, payload: bytes) -> bytes:
    # Incoming packets have no prefix byte
    msg_class = dominion.CODE_INFO.get(code, (dominion.MsgClass.DOMINION_SCHEDULER,))[0]
    return bytes([msg_class]) + code.to_bytes(2, "little") + bytes([len(payload)]) + payload


def test_dominion_parsing() -> None:
    data = (
        _packet(Code.HEATING_TEMPERATURE_ROOM, (2150).to_bytes(2, "little"))
        + _packet(Code.SYSTEM_HEATING_INFO, b"\x01")
        + _packet(Code.SYSTEM_ROOM_NAME, b"\x07Kitchen" + bytes(25))
    )
    packets = list(dominion.iter_packets(data + b"\x06\x00"))  # truncated tail dropped
    assert [code for _, code, _ in packets] == [
        Code.HEATING_TEMPERATURE_ROOM,
        Code.SYSTEM_HEATING_INFO,
        Code.SYSTEM_ROOM_NAME,
    ]
    assert dominion.decode_value(dominion.DECIMAL, packets[0][2]) == 21.5
    assert dominion.decode_value(dominion.STRING, packets[2][2]) == "Kitchen"


def test_dominion_requests() -> None:
    assert dominion.read_request(Code.HEATING_TEMPERATURE_FLOOR) == bytes([1, 6, 0x72, 0x72, 0])
    assert dominion.write_decimal(Code.SCHEDULER_SETPOINT_MANUAL, 21.5) == bytes(
        [0, 7, 0x94, 0x72, 2]
    ) + (2150).to_bytes(2, "little")


async def test_house_end_to_end(socket_enabled) -> None:
    initial = (
        _packet(Code.HEATING_TEMPERATURE_ROOM, (2150).to_bytes(2, "little"))
        + _packet(Code.HEATING_TEMPERATURE_FLOOR, (2300).to_bytes(2, "little"))
        + _packet(Code.SCHEDULER_CONTROL_INFO, bytes([ControlState.AT_HOME]))
        + _packet(Code.SCHEDULER_SETPOINT_COMFORT, (2200).to_bytes(2, "little"))
        + _packet(Code.SYSTEM_HEATING_INFO, b"\x01")
        # Real thermostats push their (empty) vacation period on connection
        + _packet(Code.SCHEDULER_AWAY, bytes([14]) + bytes(14))
        + _packet(0x1234, b"\x00")
    )
    thermostat = FakeThermostat(initial)
    grid = FakeGrid(thermostat)
    servers = await grid.start()

    house = DeviRegHouse(
        generate_private_key().hex(), [Room(thermostat.peer_id, "Bathroom")], servers
    )
    updated = asyncio.Event()
    house.add_listener(lambda t: updated.set() if t.values else None)
    try:
        await house.start()
        await asyncio.wait_for(updated.wait(), 5)

        t = house.thermostats[thermostat.peer_id]
        assert t.connected
        assert t.get(Code.HEATING_TEMPERATURE_ROOM) == 21.5
        assert t.get(Code.HEATING_TEMPERATURE_FLOOR) == 23.0
        assert t.mode == "schedule"
        assert t.target_temperature == 22.0
        assert t.get(Code.SCHEDULER_AWAY) == (None, None)
        assert grid.calls[0][3] == b"dominion-1.0"
        assert grid.pings >= 1

        await t.set_target_temperature(24)
        await thermostat.message_starting_with(
            dominion.write_byte(Code.SCHEDULER_CONTROL_MODE, 6)
            + dominion.write_decimal(Code.SCHEDULER_SETPOINT_TEMPORARY, 24)
        )
    finally:
        await house.stop()
        await grid.stop()


async def test_connect_to_peer_rejects_wrong_key(socket_enabled) -> None:
    """A relay that hands us a different endpoint than the peer we asked for is refused."""
    thermostat = FakeThermostat(b"")
    grid = FakeGrid(thermostat)
    servers = await grid.start()
    client = Grid(generate_private_key(), servers)
    try:
        await client.connect()
        with pytest.raises(ProtocolError):
            await client.connect_to_peer(bytes(32), "dominion-1.0")
        tunnel = await client.connect_to_peer(bytes.fromhex(thermostat.peer_id), "dominion-1.0")
        tunnel.close()
        # The phone's configuration tunnel is opened without the check (issue #1)
        tunnel = await client.connect_to_peer(bytes(32), "dominion-1.0", verify_peer=False)
        tunnel.close()
    finally:
        await client.close()
        await grid.stop()


HOUSE = {"houseName": "Flat", "rooms": [{"peerId": "AB" * 32, "roomName": "Bath"}]}


def _fake_pairing(
    monkeypatch,
    phone: FakePhone,
    *,
    register: bool = True,
    incoming_timeout: float = 0.3,
    config_timeout: float = 60,
) -> None:
    """Skip the OTP step and the waits between config attempts."""

    async def paired(self, otp, timeout=60):
        # What pair_remote does around the OTP exchange
        phone_id = bytes.fromhex(phone.peer_id)
        if register:
            self._start_accepting_calls()
            await self.register_pairings([phone_id])
        return phone_id

    monkeypatch.setattr(Grid, "pair_remote", paired)
    monkeypatch.setattr(grid_module, "CONFIG_RETRY_DELAYS", (0, 0, 0, 0))
    monkeypatch.setattr(grid_module, "INCOMING_CALL_TIMEOUT", incoming_timeout)
    monkeypatch.setattr(grid_module, "CONFIG_TIMEOUT", config_timeout)


async def test_pair_retries_when_the_app_hangs_up(socket_enabled, monkeypatch) -> None:
    """The app hanging up on the first requests is retried with the same key."""
    from custom_components.devireg.api import pair

    phone = FakePhone(HOUSE, hang_ups=2)
    grid = FakeGrid(phone)
    servers = await grid.start()
    _fake_pairing(monkeypatch, phone)
    key = generate_private_key()
    try:
        result = await pair("123-456-789", "HA", servers, private_key=key)
        assert result.house_name == "Flat"
        assert [room.peer_id for room in result.rooms] == ["ab" * 32]
        assert result.private_key == key.hex()
        assert len(phone.received) == 3
    finally:
        await grid.stop()


async def test_pair_retries_when_the_relay_refuses(socket_enabled, monkeypatch) -> None:
    """A refused CALL_REMOTE right after pairing is retried."""
    from custom_components.devireg.api import pair

    phone = FakePhone(HOUSE)
    grid = FakeGrid(phone)
    grid.refuse_calls = 3
    servers = await grid.start()
    _fake_pairing(monkeypatch, phone)
    try:
        result = await pair("123-456-789", "HA", servers)
        assert result.house_name == "Flat"
        assert len(grid.calls) == 4
        assert len(phone.received) == 1
    finally:
        await grid.stop()


async def test_pair_gives_up_when_the_relay_always_refuses(socket_enabled, monkeypatch) -> None:
    from custom_components.devireg.api import AppClosedConnection, pair

    phone = FakePhone(HOUSE)
    grid = FakeGrid(phone)
    grid.refuse_calls = 100
    servers = await grid.start()
    _fake_pairing(monkeypatch, phone)
    try:
        # The app stopped listening, which is reported like the app hanging up
        with pytest.raises(AppClosedConnection) as err:
            await pair("123-456-789", "HA", servers)
        assert "refused" in str(err.value)
        assert len(grid.calls) == len(grid_module.CONFIG_RETRY_DELAYS) + 1
    finally:
        await grid.stop()


async def test_unexpected_call_is_refused_and_reported(socket_enabled, monkeypatch, caplog) -> None:
    """While pairing, a call that is not the phone on the configuration protocol is refused."""
    from custom_components.devireg.api import AppClosedConnection, pair

    caplog.set_level(logging.DEBUG, logger="custom_components.devireg")
    phone = FakePhone()
    grid = FakeGrid(phone)
    grid.call_back_protocol = "dominion-1.0"
    servers = await grid.start()
    _fake_pairing(monkeypatch, phone)
    try:
        with pytest.raises(AppClosedConnection):
            await pair("123-456-789", "HA", servers)
        assert grid.call_replies and all(reply[2] == 0 for reply in grid.call_replies)
        summary = [r.getMessage() for r in caplog.records if "Fetching the house failed" in r.getMessage()]
        assert len(summary) == 1
        assert "Peer closed the connection" in summary[0]
        assert "The app did not call back" in summary[0]
        assert f"{phone.peer_id[:8]}… (dominion-1.0)" in summary[0]
    finally:
        await grid.stop()


async def test_iphone_pairs_by_calling_us(socket_enabled, monkeypatch, caplog) -> None:
    """The iOS app hangs up on our call and calls us instead; we accept it and get the house."""
    from custom_components.devireg.api import pair

    caplog.set_level(logging.DEBUG, logger="custom_components.devireg")
    phone = FakeIPhone(HOUSE)
    grid = FakeGrid(phone)
    grid.stranger_calls_first = True
    servers = await grid.start()
    _fake_pairing(monkeypatch, phone, incoming_timeout=5)
    try:
        result = await pair("123-456-789", "HA", servers)
        assert result.house_name == "Flat"
        assert [room.peer_id for room in result.rooms] == ["ab" * 32]
        assert phone.redy == b"\x00"
        assert grid.pairings == [[bytes.fromhex(phone.peer_id)]]
        # The stranger refused, the phone accepted
        assert [(reply[1], reply[2]) for reply in grid.call_replies] == [(8, 0), (9, 1)]
        assert json.loads(phone.received[-1])["phoneName"] == "HA"
        assert "House received over the app's call" in caplog.text
    finally:
        await grid.stop()


async def test_iphone_without_registration_fails(socket_enabled, monkeypatch) -> None:
    """Without registering the phone the grid never passes its call on: the failure before."""
    from custom_components.devireg.api import AppClosedConnection, pair

    phone = FakeIPhone(HOUSE)
    grid = FakeGrid(phone)
    servers = await grid.start()
    _fake_pairing(monkeypatch, phone, register=False)
    try:
        with pytest.raises(AppClosedConnection):
            await pair("123-456-789", "HA", servers)
        assert grid.pairings == []
        assert phone.redy is None
    finally:
        await grid.stop()


async def test_android_still_pairs_over_our_call(socket_enabled, monkeypatch, caplog) -> None:
    from custom_components.devireg.api import pair

    caplog.set_level(logging.DEBUG, logger="custom_components.devireg")
    phone = FakePhone(HOUSE)
    grid = FakeGrid(phone)
    servers = await grid.start()
    _fake_pairing(monkeypatch, phone, incoming_timeout=5)
    try:
        result = await pair("123-456-789", "HA", servers)
        assert result.house_name == "Flat"
        assert "House received over our call" in caplog.text
    finally:
        await grid.stop()


async def test_call_from_another_key_is_rejected(socket_enabled, monkeypatch, caplog) -> None:
    """The caller's authenticated key must be the paired phone's."""
    from custom_components.devireg.api import AppClosedConnection, pair

    phone = FakeIPhone(HOUSE, caller_keypair=crypto_box_keypair())
    grid = FakeGrid(phone)
    servers = await grid.start()
    _fake_pairing(monkeypatch, phone, incoming_timeout=5)
    try:
        with pytest.raises(AppClosedConnection):
            await pair("123-456-789", "HA", servers)
        assert "did not come from the paired phone" in caplog.text
    finally:
        await grid.stop()


async def test_a_failed_app_call_does_not_block_the_next(socket_enabled, monkeypatch, caplog) -> None:
    """The app's first call fails (another key); its second call still delivers the house."""
    from custom_components.devireg.api import pair

    caplog.set_level(logging.DEBUG, logger="custom_components.devireg")
    phone = FakeIPhone(HOUSE)
    phone.bad_first_call = True
    grid = FakeGrid(phone)
    servers = await grid.start()
    _fake_pairing(monkeypatch, phone, incoming_timeout=5)
    try:
        result = await pair("123-456-789", "HA", servers)
        assert result.house_name == "Flat"
        assert [(reply[1], reply[2]) for reply in grid.call_replies] == [(9, 1), (10, 1)]
        assert "did not come from the paired phone" in caplog.text
        assert "House received over the app's call" in caplog.text
    finally:
        await grid.stop()


async def test_pair_reports_a_silent_app(socket_enabled, monkeypatch, caplog) -> None:
    """The app took our request, never answered and never called: app_refused, not a timeout."""
    from custom_components.devireg.api import AppClosedConnection, pair

    phone = FakePhone()
    phone.silent = True
    grid = FakeGrid(phone)
    servers = await grid.start()
    _fake_pairing(monkeypatch, phone, incoming_timeout=0.2, config_timeout=0.6)
    try:
        with pytest.raises(AppClosedConnection, match="No answer from the app"):
            await pair("123-456-789", "HA", servers)
        assert len(phone.received) == 1
        assert "The app did not call back" in caplog.text
    finally:
        await grid.stop()


async def test_a_stalling_app_keeps_the_overall_limit(socket_enabled, monkeypatch) -> None:
    """An app that accepts our side of its call and goes quiet cannot stretch the limit."""
    from custom_components.devireg.api import AppClosedConnection, pair

    phone = FakeIPhone(HOUSE)
    phone.stall = True
    grid = FakeGrid(phone)
    servers = await grid.start()
    _fake_pairing(monkeypatch, phone, incoming_timeout=5, config_timeout=1)
    loop = asyncio.get_running_loop()
    started = loop.time()
    try:
        with pytest.raises(AppClosedConnection):
            await pair("123-456-789", "HA", servers)
        assert loop.time() - started < 1.5
        assert phone.redy == b"\x00"
    finally:
        await grid.stop()


async def test_pair_reports_app_closing_the_connection(socket_enabled, monkeypatch) -> None:
    """The app hanging up instead of sending the house is a clear pairing error."""
    import json

    from custom_components.devireg.api import AppClosedConnection, pair

    phone = FakePhone()
    grid = FakeGrid(phone)
    servers = await grid.start()
    _fake_pairing(monkeypatch, phone)
    try:
        with pytest.raises(AppClosedConnection):
            await pair("123-456-789", "HA", servers)
        # Tried every time, then gave up
        assert len(phone.received) == len(grid_module.CONFIG_RETRY_DELAYS) + 1
        request = json.loads(phone.received[0])
        assert request["phoneName"] == "HA"
        assert request["chunkedMessage"] is True
    finally:
        await grid.stop()


@pytest.mark.parametrize(
    ("hundredths", "shown"),
    [(2147, 21.5), (1772, 17.7), (2145, 21.5), (2135, 21.4), (2005, 20.1), (-235, -2.3)],
)
def test_measured_temperatures_round_half_up(hundredths: int, shown: float) -> None:
    house = DeviRegHouse(generate_private_key().hex(), [Room("ab" * 32, "Bathroom")])
    thermostat = house.thermostats["ab" * 32]
    thermostat.values[Code.HEATING_TEMPERATURE_ROOM] = hundredths / 100
    assert thermostat.measured(Code.HEATING_TEMPERATURE_ROOM) == shown


class ScriptedTunnel:
    """Stands in for a tunnel to the phone: hands out packets, then the phone hangs up."""

    def __init__(self, *packets: bytes) -> None:
        self.packets = list(packets)
        self.sent: list[bytes] = []

    async def send(self, data: bytes) -> None:
        self.sent.append(data)

    async def recv(self) -> bytes:
        if not self.packets:
            raise ConnectionClosed("Peer closed the connection")
        return self.packets.pop(0)


def _header(total: int) -> bytes:
    return bytes(4) + total.to_bytes(4, "little")


async def test_house_in_chunks_after_a_bare_header() -> None:
    body = json.dumps(HOUSE).encode()
    tunnel = ScriptedTunnel(_header(len(body)), body[:5], body[5:])
    assert await Grid(generate_private_key())._request_house(tunnel, "HA") == HOUSE


@pytest.mark.parametrize("split", [False, True], ids=["one-message", "last-chunk"])
async def test_bytes_after_the_announced_house_are_ignored(split: bool) -> None:
    """As before 0.1.11: the house is read up to its announced length."""
    body = json.dumps(HOUSE).encode()
    packets = (_header(len(body)) + body[:5], body[5:] + b"\x00\x00") if split else (
        _header(len(body)) + body + b"\x00\x00",
    )
    assert await Grid(generate_private_key())._request_house(ScriptedTunnel(*packets), "HA") == HOUSE


@pytest.mark.parametrize(
    ("packets", "error"),
    [
        ((_header(0),), ProtocolError),
        ((_header(MAX_HOUSE_SIZE + 1),), ProtocolError),
        ((_header(10) + b"12345",), ConnectionClosed),
        ((b"not json",), ProtocolError),
        ((b"[1, 2]",), ProtocolError),
    ],
    ids=["zero", "too-big", "cut-short", "not-json", "not-object"],
)
async def test_house_reply_is_checked(packets: tuple[bytes, ...], error: type[Exception]) -> None:
    with pytest.raises(error):
        await Grid(generate_private_key())._request_house(ScriptedTunnel(*packets), "HA")

"""The server side of the handshake, used to accept the iOS app's call."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable

from nacl.bindings import crypto_box_keypair
import pytest

from custom_components.devireg.sdg import ProtocolError, SDGError
from custom_components.devireg.sdg.tunnel import MAX_MESSAGE_SIZE, PACKET_MAGIC, Tunnel

from .fake_sdg import FakeCaller

OUR_PK, OUR_SK = crypto_box_keypair()


async def serve(
    caller: FakeCaller, after: Callable[[FakeCaller], Awaitable[None]] | None = None
) -> tuple[asyncio.Server, int, asyncio.Future[bool]]:
    """A relay port where caller runs its side of the call, then after(caller)."""
    done: asyncio.Future[bool] = asyncio.get_running_loop().create_future()

    async def handle(reader, writer) -> None:
        try:
            ok = await caller.connect(reader, writer)
            if ok and after is not None:
                await after(caller)
            done.set_result(ok)
        except Exception as err:  # noqa: BLE001
            done.set_exception(err)
        finally:
            writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    return server, server.sockets[0].getsockname()[1], done


async def accept(port: int) -> Tunnel:
    return await Tunnel.accept("127.0.0.1", port, OUR_PK, OUR_SK, b"callback", timeout=2)


async def test_accept_answers_the_handshake(socket_enabled) -> None:
    got: list[bytes] = []

    async def exchange(caller: FakeCaller) -> None:
        await caller.send(b"hello")
        got.append(await caller.recv())

    caller = FakeCaller()
    server, port, done = await serve(caller, exchange)
    try:
        tunnel = await accept(port)
        assert tunnel.remote_key == caller.keypair[0]
        assert await tunnel.recv() == b"hello"
        await tunnel.send(b"house")
        assert await asyncio.wait_for(done, 2) is True
        assert got == [b"house"]
        # The iOS app drops a call whose REDY is empty
        assert caller.redy == b"\x00"
        assert caller.tunnel_ids == [b"callback"]
        tunnel.close()
    finally:
        server.close()


@pytest.mark.parametrize("knob", ["helo_for", "wrong_cookie", "vouch_other_key"])
async def test_accept_rejects_a_bad_handshake(socket_enabled, knob: str) -> None:
    caller = FakeCaller()
    if knob == "helo_for":
        caller.helo_for = crypto_box_keypair()[0]
    else:
        setattr(caller, knob, True)
    server, port, done = await serve(caller)
    try:
        with pytest.raises(ProtocolError):
            await accept(port)
        assert await asyncio.wait_for(done, 2) is False
    finally:
        server.close()


async def test_accepted_tunnel_rejects_a_replayed_message(socket_enabled) -> None:
    async def send_twice(caller: FakeCaller) -> None:
        await caller.send(b"once")

    caller = FakeCaller()
    caller.replay = True
    server, port, _done = await serve(caller, send_twice)
    try:
        tunnel = await accept(port)
        assert await tunnel.recv() == b"once"
        with pytest.raises(ProtocolError):
            await tunnel.recv()
        tunnel.close()
    finally:
        server.close()


def test_the_largest_message_fills_one_frame() -> None:
    # Magic, command, nonce, box overhead and the message's own length
    assert len(PACKET_MAGIC) + 4 + 8 + 16 + 2 + MAX_MESSAGE_SIZE == 0xFFFF


async def test_send_refuses_a_message_too_big() -> None:
    tunnel = Tunnel(None, None, OUR_PK, OUR_SK, grid=False)  # type: ignore[arg-type]
    tunnel._key = bytes(32)
    with pytest.raises(SDGError, match="does not fit"):
        await tunnel.send(bytes(MAX_MESSAGE_SIZE + 1))


class _Sink:
    """A writer that keeps nothing."""

    def write(self, data: bytes) -> None:
        pass

    async def drain(self) -> None:
        pass


@pytest.mark.parametrize(
    "reply",
    [
        b"\x02\x08\x05",  # forwarding reply whose signature is a number
        b"\x02\xff",  # forwarding reply that is not protobuf
        b"\x03\x0a\x05ab",  # forwarding error cut short
    ],
    ids=["signature-number", "not-protobuf", "error-cut-short"],
)
async def test_a_garbled_forwarding_reply_is_a_protocol_error(reply: bytes) -> None:
    """Not an AttributeError: the iOS path and the pairing errors expect SDGError."""
    reader = asyncio.StreamReader()
    reader.feed_data(len(reply).to_bytes(2, "big") + reply)
    tunnel = Tunnel(reader, _Sink(), OUR_PK, OUR_SK, grid=False)
    with pytest.raises(ProtocolError):
        await tunnel._forward(b"\x01" * 16)

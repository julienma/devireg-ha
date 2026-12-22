"""In-process fake of the SDG grid and a DEVIreg thermostat, for tests.

Implements the server side of the handshake so the client is exercised
end to end over real sockets. It mirrors our reading of OpenSDG; it cannot
prove compatibility with Danfoss's servers.
"""

from __future__ import annotations

import asyncio
import json
import os

from nacl.bindings import (
    crypto_box,
    crypto_box_afternm,
    crypto_box_beforenm,
    crypto_box_keypair,
    crypto_box_open,
    crypto_box_open_afternm,
)

from custom_components.devireg.sdg import proto
from custom_components.devireg.sdg.grid import PROTOCOL_CONFIGURATION
from custom_components.devireg.sdg.tunnel import PACKET_MAGIC


def incoming_call(
    call_id: int | None,
    peer_id: str,
    protocol: str = PROTOCOL_CONFIGURATION,
    *,
    host: str = "127.0.0.1",
    port: int = 1,
    tunnel_id: bytes = b"callback",
) -> bytes:
    """Message 12 as the grid sends it, type byte included. No call_id: field left out."""
    endpoint = proto.encode([(1, proto.LENGTH, host), (2, proto.VARINT, port)])
    peer = proto.encode(
        [(3, proto.LENGTH, peer_id), (4, proto.LENGTH, endpoint), (5, proto.LENGTH, tunnel_id)]
    )
    fields: list = [] if call_id is None else [(1, proto.VARINT, call_id)]
    fields += [(2, proto.LENGTH, peer), (3, proto.LENGTH, protocol)]
    return b"\x0c" + proto.encode(fields)


def repeated(data: bytes, number: int) -> list[bytes]:
    """All values of a repeated length-delimited field (proto.decode keeps the last)."""
    values, pos = [], 0

    def varint() -> int:
        nonlocal pos
        result = shift = 0
        while True:
            byte = data[pos]
            pos += 1
            result |= (byte & 0x7F) << shift
            if not byte & 0x80:
                return result
            shift += 7

    while pos < len(data):
        key = varint()
        field, wire = key >> 3, key & 7
        if wire == proto.VARINT:
            varint()
        elif wire == proto.LENGTH:
            size = varint()
            if field == number:
                values.append(data[pos : pos + size])
            pos += size
        elif wire == proto.FIXED32:
            pos += 4
        else:
            pos += 8
    return values


def tolerate_hang_ups(handler):
    """A client closing mid-exchange (reconnect, test teardown) ends the handler quietly."""

    async def wrapper(self, reader, writer) -> None:
        try:
            await handler(self, reader, writer)
        except (asyncio.IncompleteReadError, ConnectionError):
            writer.close()

    return wrapper


class ServerTunnel:
    """Server side of one SDG connection."""

    def __init__(self, reader, writer, keypair):
        self.reader, self.writer = reader, writer
        self.pk, self.sk = keypair
        self.nonce = 0
        self.key = None
        self.client_pk = None
        self.had_certificate = None

    async def frame(self) -> bytes:
        size = int.from_bytes(await self.reader.readexactly(2), "big")
        return await self.reader.readexactly(size)

    def write_frame(self, content: bytes) -> None:
        self.writer.write(len(content).to_bytes(2, "big") + content)

    def write_packet(self, cmd: bytes, payload: bytes) -> None:
        self.write_frame(PACKET_MAGIC + cmd + payload)

    async def packet(self, expect: bytes) -> bytes:
        frame = await self.frame()
        assert frame[:4] == PACKET_MAGIC, frame
        assert frame[4:8] == expect, (frame[4:8], expect)
        return frame[8:]

    def next_nonce(self, prefix: bytes) -> bytes:
        self.nonce += 1
        return prefix + self.nonce.to_bytes(8, "big")

    async def handshake(self) -> None:
        await self.packet(b"TELL")
        self.write_packet(b"WELC", self.pk)

        helo = await self.packet(b"HELO")
        temp_pk, n, box = helo[:32], helo[32:40], helo[40:]
        assert crypto_box_open(box, b"CurveCP-client-H" + n, temp_pk, self.sk) == bytes(64)

        short_pk, short_sk = crypto_box_keypair()
        cookie = os.urandom(96)
        n16 = os.urandom(16)
        self.write_packet(b"COOK", n16 + crypto_box(short_pk + cookie, b"CurveCPK" + n16, temp_pk, self.sk))

        voch = await self.packet(b"VOCH")
        assert voch[:96] == cookie
        self.key = crypto_box_beforenm(temp_pk, short_sk)
        outer = crypto_box_open_afternm(voch[104:], b"CurveCP-client-I" + voch[96:104], self.key)
        self.client_pk = outer[:32]
        inner = crypto_box_open(outer[96 - 48 : 96], b"CurveCPV" + outer[32:48], self.client_pk, self.sk)
        assert inner == temp_pk
        self.had_certificate = outer[96] == 1

        n = self.next_nonce(b"CurveCP-server-R")
        self.write_packet(b"REDY", n[16:] + crypto_box_afternm(b"\x00", n, self.key))
        await self.writer.drain()

    async def send(self, data: bytes) -> None:
        n = self.next_nonce(b"CurveCP-server-M")
        plain = len(data).to_bytes(2, "big") + data
        self.write_packet(b"MESG", n[16:] + crypto_box_afternm(plain, n, self.key))
        await self.writer.drain()

    async def recv(self) -> bytes:
        payload = await self.packet(b"MESG")
        plain = crypto_box_open_afternm(payload[8:], b"CurveCP-client-M" + payload[:8], self.key)
        return plain[2 : 2 + int.from_bytes(plain[:2], "big")]


class FakeCaller:
    """The client side of a call to us, as the iOS app runs it from the relay.

    The knobs make it misbehave, to test Tunnel.accept's checks.
    """

    def __init__(self, keypair: tuple[bytes, bytes] | None = None) -> None:
        self.keypair = keypair or crypto_box_keypair()
        self.tunnel_ids: list[bytes] = []
        self.redy: bytes | None = None
        # Box HELO for this key instead of the server's
        self.helo_for: bytes | None = None
        # Send back a cookie other than the server's
        self.wrong_cookie = False
        # Vouch for another short-term key than the one in HELO
        self.vouch_other_key = False
        # Send every message twice
        self.replay = False
        self.nonce = 0
        self.key: bytes | None = None
        self.framing: ServerTunnel | None = None

    def _next_nonce(self, prefix: bytes) -> bytes:
        nonce = prefix + self.nonce.to_bytes(8, "big")
        self.nonce += 1
        return nonce

    async def connect(self, reader, writer) -> bool:
        """Answer the forward request and run the handshake. False: the server hung up."""
        framing = self.framing = ServerTunnel(reader, writer, self.keypair)
        self.nonce = 0
        frame = await framing.frame()
        assert frame[0] == 0  # MSG_FORWARD_REMOTE, from the accepting side too
        self.tunnel_ids.append(proto.decode(frame[1:])[4])
        framing.write_frame(b"\x01")  # FORWARD_HOLD, ignored
        framing.write_frame(b"\x02" + proto.encode([(1, proto.LENGTH, "Mdg-NaCl/binary")]))
        try:
            framing.write_packet(b"TELL", b"")
            server_pk = (await framing.packet(b"WELC"))[:32]
            temp_pk, temp_sk = crypto_box_keypair()
            n = self._next_nonce(b"CurveCP-client-H")
            box = crypto_box(bytes(64), n, self.helo_for or server_pk, temp_sk)
            framing.write_packet(b"HELO", temp_pk + n[16:] + box)

            cook = await framing.packet(b"COOK")
            plain = crypto_box_open(cook[16:], b"CurveCPK" + cook[:16], server_pk, temp_sk)
            short_pk, cookie = plain[:32], plain[32:128]
            if self.wrong_cookie:
                cookie = bytes(96)
            self.key = crypto_box_beforenm(short_pk, temp_sk)
            vouched = crypto_box_keypair()[0] if self.vouch_other_key else temp_pk
            vouch_nonce = b"CurveCPV" + os.urandom(16)
            inner = crypto_box(vouched, vouch_nonce, server_pk, self.keypair[1])
            outer = self.keypair[0] + vouch_nonce[8:] + inner + b"\x00"
            n = self._next_nonce(b"CurveCP-client-I")
            framing.write_packet(b"VOCH", cookie + n[16:] + crypto_box_afternm(outer, n, self.key))

            redy = await framing.packet(b"REDY")
            self.redy = crypto_box_open_afternm(
                redy[8:], b"CurveCP-server-R" + redy[:8], self.key
            )
            return True
        except (asyncio.IncompleteReadError, ConnectionError):
            return False

    async def send(self, data: bytes) -> None:
        assert self.framing is not None and self.key is not None
        n = self._next_nonce(b"CurveCP-client-M")
        payload = n[16:] + crypto_box_afternm(len(data).to_bytes(2, "big") + data, n, self.key)
        for _ in range(2 if self.replay else 1):
            self.framing.write_packet(b"MESG", payload)
        await self.framing.writer.drain()

    async def recv(self) -> bytes:
        assert self.framing is not None and self.key is not None
        payload = await self.framing.packet(b"MESG")
        plain = crypto_box_open_afternm(payload[8:], b"CurveCP-server-M" + payload[:8], self.key)
        return plain[2 : 2 + int.from_bytes(plain[:2], "big")]


def schedule_answer(message: bytes) -> bytes:
    """The thermostat's answer to a write of the schedule arrays with their read-back."""
    answer = b""
    pos = 0
    while pos + 5 <= len(message):
        op = message[pos]
        code = int.from_bytes(message[pos + 2 : pos + 4], "little")
        end = pos + 5 + message[pos + 4]
        if op == 0 and code in (29341, 29342):  # SCHEDULER_WEEK, SCHEDULER_WEEK_2
            answer += message[pos + 1 : end]
        pos = end
    return answer


class FakeThermostat:
    """Answers on the relay port as a DEVIreg Smart thermostat."""

    def __init__(self, initial: bytes):
        self.keypair = crypto_box_keypair()
        self.initial = initial
        self.received: list[bytes] = []
        self.got_data = asyncio.Event()
        # Hang up right after sending the initial state, like a flaky thermostat
        self.hang_up = False
        # Hang up right after the handshake, before sending anything
        self.hang_up_at_once = False
        # Keep the connection open after the handshake without ever sending anything
        self.mute = False
        # Answer the read-back of the schedule arrays written, as the thermostat does;
        # off to hold the answer and push it by hand
        self.answer_schedule_reads = True
        self.tunnel: ServerTunnel | None = None

    @property
    def peer_id(self) -> str:
        return self.keypair[0].hex()

    async def push(self, data: bytes) -> None:
        """Send a message to the connected client, as a thermostat pushes changes."""
        assert self.tunnel is not None
        await self.tunnel.send(data)

    async def message_starting_with(self, prefix: bytes, timeout: float = 5) -> bytes:
        """Wait for a message from the client that starts with prefix."""
        async with asyncio.timeout(timeout):
            while True:
                for message in self.received:
                    if message.startswith(prefix):
                        return message
                await asyncio.sleep(0.01)

    @tolerate_hang_ups
    async def handle(self, reader, writer) -> None:
        tunnel = ServerTunnel(reader, writer, self.keypair)
        frame = await tunnel.frame()
        assert frame[0] == 0  # MSG_FORWARD_REMOTE
        fields = proto.decode(frame[1:])
        assert fields[5] == b"Mdg-NaCl/binary"
        tunnel.write_frame(b"\x01")  # FORWARD_HOLD, should be ignored
        tunnel.write_frame(b"\x02" + proto.encode([(1, proto.LENGTH, "Mdg-NaCl/binary")]))
        await tunnel.handshake()
        assert tunnel.had_certificate is False
        self.tunnel = tunnel
        if self.hang_up_at_once:
            writer.close()
            return
        if not self.mute:
            await tunnel.send(b"\x00" + self.initial)  # leading garbage byte quirk
        if self.hang_up:
            writer.close()
            return
        try:
            while True:
                message = await tunnel.recv()
                self.received.append(message)
                self.got_data.set()
                if self.answer_schedule_reads and (answer := schedule_answer(message)):
                    await tunnel.send(answer)
        except asyncio.IncompleteReadError:
            pass


class FakePhone(FakeThermostat):
    """A DEVIsmart app that reads the house request and then hangs up.

    With a house, it hangs up only on the first hang_ups requests and then
    answers with the house in chunked form.
    """

    def __init__(self, house: dict | None = None, hang_ups: int = 0):
        super().__init__(b"")
        self.house = house
        self.hang_ups = hang_ups
        # Take the request and never answer, keeping the call open
        self.silent = False

    @tolerate_hang_ups
    async def handle(self, reader, writer) -> None:
        tunnel = ServerTunnel(reader, writer, self.keypair)
        frame = await tunnel.frame()
        assert frame[0] == 0  # MSG_FORWARD_REMOTE
        tunnel.write_frame(b"\x02" + proto.encode([(1, proto.LENGTH, "Mdg-NaCl/binary")]))
        await tunnel.handshake()
        self.received.append(await tunnel.recv())
        self.got_data.set()
        if self.silent:
            await reader.read()  # until we hang up
            writer.close()
            return
        if self.house is not None and len(self.received) > self.hang_ups:
            body = json.dumps(self.house).encode()
            await tunnel.send(bytes(4) + len(body).to_bytes(4, "little") + body[:10])
            await tunnel.send(body[10:])
            await writer.drain()
        writer.close()


class FakeIPhone(FakePhone):
    """The iOS app: hangs up on our call, and calls us back with the house instead.

    The fake grid passes the call on only once we registered the phone
    (message 22), like the real grid, and like the real app the call is
    dropped unless REDY holds a single zero byte. caller_keypair makes the
    call come from another key than the paired one; stall makes the app take
    the request and never answer.
    """

    def __init__(self, house: dict, caller_keypair: tuple[bytes, bytes] | None = None):
        super().__init__(house)
        self.caller = FakeCaller(caller_keypair or self.keypair)
        self.stall = False
        self.answered = asyncio.Event()
        # The first call comes from a key that is not the paired one, then the
        # app calls again (the fake grid sends a second call)
        self.bad_first_call = False
        self.callbacks = 0

    @property
    def redy(self) -> bytes | None:
        return self.caller.redy

    @tolerate_hang_ups
    async def handle(self, reader, writer) -> None:
        """Our call: read the request and hang up without an answer."""
        tunnel = ServerTunnel(reader, writer, self.keypair)
        await tunnel.frame()
        tunnel.write_frame(b"\x02" + proto.encode([(1, proto.LENGTH, "Mdg-NaCl/binary")]))
        await tunnel.handshake()
        self.received.append(await tunnel.recv())
        writer.close()

    @tolerate_hang_ups
    async def handle_callback(self, reader, writer) -> None:
        """The relay end of the app's own call to us."""
        self.callbacks += 1
        if self.bad_first_call and self.callbacks == 1:
            await FakeCaller().connect(reader, writer)
            writer.close()
            return
        try:
            if not await self.caller.connect(reader, writer) or self.caller.redy != b"\x00":
                return
            self.received.append(await self.caller.recv())
            if self.stall:
                await reader.read()  # until we hang up
                return
            body = json.dumps(self.house).encode()
            await self.caller.send(bytes(4) + len(body).to_bytes(4, "little") + body[:10])
            await self.caller.send(body[10:])
            self.answered.set()
        finally:
            writer.close()


class FakeGrid:
    """A grid server that forwards CALL_REMOTE to one fake thermostat."""

    def __init__(self, thermostat: FakeThermostat):
        self.keypair = crypto_box_keypair()
        self.thermostat = thermostat
        self.calls: list[dict] = []
        self.call_times: list[float] = []
        self.pings = 0
        self.refuse_calls = 0
        # When set, the phone calls the client back with this protocol on CALL_REMOTE
        self.call_back_protocol: str | None = None
        self.call_replies: list[dict] = []
        # When set, the grid still reads but never answers, like a half-dead connection
        self.mute = False
        # When set, calls to any other peer than the thermostat are refused (code 1)
        self.refuse_unknown_peers = False
        # Peer IDs we registered with message 22, in order
        self.pairings: list[list[bytes]] = []
        # Before the iPhone's call, a stranger calls us
        self.stranger_calls_first = False

    async def start(self) -> list[tuple[str, int]]:
        self._grid = await asyncio.start_server(self.handle, "127.0.0.1", 0)
        self._relay = await asyncio.start_server(self.thermostat.handle, "127.0.0.1", 0)
        self.relay_port = self._relay.sockets[0].getsockname()[1]
        self._callback_relay = None
        if isinstance(self.thermostat, FakeIPhone):
            self._callback_relay = await asyncio.start_server(
                self.thermostat.handle_callback, "127.0.0.1", 0
            )
            self.callback_port = self._callback_relay.sockets[0].getsockname()[1]
        return [("127.0.0.1", self._grid.sockets[0].getsockname()[1])]

    async def stop(self) -> None:
        self._grid.close()
        self._relay.close()
        if self._callback_relay:
            self._callback_relay.close()

    async def push(self, data: bytes) -> None:
        """Send a raw control message to the connected client."""
        await self.client_tunnel.send(data)

    async def _iphone_calls_back(self) -> None:
        await asyncio.sleep(0.05)  # the app calls about 20 ms after the pairing result
        if self.stranger_calls_first:
            await self.client_tunnel.send(
                incoming_call(8, "ee" * 32, port=self.callback_port, tunnel_id=b"stranger")
            )
        await self.client_tunnel.send(
            incoming_call(9, self.thermostat.peer_id, port=self.callback_port)
        )
        if self.thermostat.bad_first_call:
            await asyncio.sleep(0.2)  # the app tries again a little later
            await self.client_tunnel.send(
                incoming_call(10, self.thermostat.peer_id, port=self.callback_port)
            )

    @tolerate_hang_ups
    async def handle(self, reader, writer) -> None:
        tunnel = ServerTunnel(reader, writer, self.keypair)
        await tunnel.handshake()
        assert tunnel.had_certificate is True
        self.client_tunnel = tunnel
        try:
            while True:
                data = await tunnel.recv()
                if self.mute:
                    continue
                msg_type, fields = data[0], proto.decode(data[1:])
                if msg_type == 1:  # PROTOCOL_VERSION
                    await tunnel.send(data)
                elif msg_type == 4:  # PING
                    self.pings += 1
                    await tunnel.send(b"\x05" + proto.encode([(1, proto.VARINT, fields[1])]))
                elif msg_type == 13:  # INCOMING_CALL_REPLY
                    self.call_replies.append(fields)
                elif msg_type == 22:  # PAIRINGS
                    peers = repeated(data[1:], 2)
                    self.pairings.append(peers)
                    await tunnel.send(b"\x15" + proto.encode([(1, proto.VARINT, fields.get(1, 0))]))
                    if (
                        isinstance(self.thermostat, FakeIPhone)
                        and bytes.fromhex(self.thermostat.peer_id) in peers
                    ):
                        asyncio.get_running_loop().create_task(self._iphone_calls_back())
                elif msg_type == 10:  # CALL_REMOTE
                    self.calls.append(fields)
                    self.call_times.append(asyncio.get_running_loop().time())
                    if self.call_back_protocol is not None:
                        await tunnel.send(
                            incoming_call(
                                7,
                                self.thermostat.peer_id,
                                self.call_back_protocol,
                                port=self.relay_port,
                                tunnel_id=b"tunnel",
                            )
                        )
                    unknown = bytes(fields[2]).decode() != self.thermostat.peer_id
                    if len(self.calls) <= self.refuse_calls or (
                        self.refuse_unknown_peers and unknown
                    ):
                        reply = proto.encode([(1, proto.VARINT, fields[1]), (2, proto.VARINT, 1)])
                        await tunnel.send(b"\x0b" + reply)
                        continue
                    server = proto.encode([(1, proto.LENGTH, "127.0.0.1"), (2, proto.VARINT, self.relay_port)])
                    peer = proto.encode([(3, proto.LENGTH, fields[2]), (4, proto.LENGTH, server), (5, proto.LENGTH, b"tunnel")])
                    reply = proto.encode([(1, proto.VARINT, fields[1]), (2, proto.VARINT, 0), (3, proto.LENGTH, peer)])
                    await tunnel.send(b"\x0b" + reply)
        except asyncio.IncompleteReadError:
            pass

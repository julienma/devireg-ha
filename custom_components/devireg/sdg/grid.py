"""Grid connection: the control channel used to reach peers and to pair."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from dataclasses import dataclass
from hashlib import sha512
import json
import logging
import os
import random
import socket
import time
from typing import Any, NoReturn

from nacl.bindings import crypto_scalarmult, crypto_scalarmult_base

from . import proto
from .crypto import xsalsa20_xor
from .errors import (
    ConnectionClosed,
    ConnectionRefused,
    PairingFailed,
    PeerSilent,
    ProtocolError,
    SDGError,
)
from .tunnel import DEFAULT_TIMEOUT, PROTOCOL_VERSION_MAJOR, PROTOCOL_VERSION_MINOR, Tunnel

_LOGGER = logging.getLogger(__name__)

# The grid servers the thermostats use, as of 2026-11. The DNS name below is
# the source of truth; this list is the fallback when it cannot be resolved.
GRID_HOSTNAME = "mdg-danfoss.hosted.trifork.com"
GRID_PORT = 443
DANFOSS_SERVERS: list[tuple[str, int]] = [
    ("77.66.11.90", GRID_PORT),
    ("77.66.11.92", GRID_PORT),
    ("77.66.7.41", GRID_PORT),
    ("77.66.7.42", GRID_PORT),
    ("5.179.92.171", GRID_PORT),
    ("5.179.92.172", GRID_PORT),
    ("5.179.92.180", GRID_PORT),
    ("5.179.92.182", GRID_PORT),
]
DNS_TIMEOUT = 5
# A grid server that does not even accept the TCP connection within this
# delay is skipped; the encrypted handshake keeps the longer timeout.
CONNECT_TIMEOUT = 5

MSG_PROTOCOL_VERSION = 1
MSG_PING = 4
MSG_PONG = 5
MSG_CALL_REMOTE = 10
MSG_REMOTE_REPLY = 11
MSG_INCOMING_CALL = 12
MSG_INCOMING_CALL_REPLY = 13
MSG_PAIR_REMOTE = 32
MSG_PAIR_REMOTE_REPLY = 33
# The list of peers that may call us, and the grid's confirmation
MSG_PAIRINGS_REPLY = 21
MSG_PAIRINGS = 22

MSG_PAIRING_CHALLENGE = 3
MSG_PAIRING_RESPONSE = 4
MSG_PAIRING_RESULT = 5

PROTOCOL_VERSION_MAGIC = 0xF09D8CA8
PING_INTERVAL = 30
# A grid that does not answer a ping within this delay is considered dead
PONG_TIMEOUT = 20
MIN_OTP_LENGTH = 7

PROTOCOL_DOMINION = "dominion-1.0"
PROTOCOL_CONFIGURATION = "dominion-configuration-1.0"

# Waits between attempts to fetch the house from the phone. Right after
# pairing the relay or the app often turns the first call down.
CONFIG_RETRY_DELAYS = (1, 2, 3, 4)
# How long to wait in total for the house after pairing
CONFIG_TIMEOUT = 60
# How long the app has to call us with the house (the iOS app does)
INCOMING_CALL_TIMEOUT = 30
# Calls kept waiting while pairing; any beyond are refused
MAX_PENDING_CALLS = 4
# The largest house the app may announce; a real one is a few kilobytes
MAX_HOUSE_SIZE = 1 << 20


# Servers found by DNS that are not built in, already logged once
_reported_servers: set[str] = set()


def _text(value: Any) -> str:
    """A text field, or "" when it has another wire type.

    bytes() of a number would allocate that many bytes.
    """
    return value.decode(errors="replace") if isinstance(value, bytes) else ""


def _message(value: Any) -> dict[int, Any]:
    """A nested message, or {} when missing or garbled."""
    if not isinstance(value, bytes):
        return {}
    try:
        return proto.decode(value)
    except ValueError:
        return {}


@dataclass(frozen=True)
class IncomingCall:
    """A call another peer makes to us through the grid (message 12).

    Layout from opensdg_java's control_protocol.proto, as soundvibe/ha-danfoss
    (Apache-2.0) reads it for the iOS app.
    """

    call_id: int | None
    peer_id: str
    protocol: str
    host: str
    port: int
    tunnel_id: bytes

    @classmethod
    def decode(cls, body: bytes) -> IncomingCall:
        """Raises ValueError only when the message itself is garbled."""
        fields = proto.decode(body)
        peer = _message(fields.get(2))
        endpoint = _message(peer.get(4))
        call_id, port, tunnel_id = fields.get(1), endpoint.get(2), peer.get(5)
        return cls(
            call_id=call_id if isinstance(call_id, int) else None,
            peer_id=_text(peer.get(3)).strip().lower(),
            protocol=_text(fields.get(3)),
            host=_text(endpoint.get(1)),
            port=port if isinstance(port, int) and 0 < port < 65536 else 0,
            tunnel_id=tunnel_id if isinstance(tunnel_id, bytes) else b"",
        )

    @property
    def reachable(self) -> bool:
        """Whether the call says which relay to join."""
        return bool(self.host and self.port and self.tunnel_id)


async def _lookup(hostname: str) -> list[str]:
    """IPv4 addresses of a host name, without blocking the event loop."""
    infos = await asyncio.get_running_loop().getaddrinfo(
        hostname, GRID_PORT, family=socket.AF_INET, type=socket.SOCK_STREAM
    )
    return [info[4][0] for info in infos]


async def resolve_servers() -> list[tuple[str, int]]:
    """The built-in grid servers, plus any new ones the grid's DNS name returns."""
    servers = list(DANFOSS_SERVERS)
    try:
        addresses = await asyncio.wait_for(_lookup(GRID_HOSTNAME), DNS_TIMEOUT)
    except (OSError, TimeoutError) as err:
        _LOGGER.debug("DNS lookup of %s failed (%s), using the built-in servers", GRID_HOSTNAME, err)
        return servers
    for address in addresses:
        if (address, GRID_PORT) not in servers:
            servers.append((address, GRID_PORT))
            if address not in _reported_servers:
                _reported_servers.add(address)
                _LOGGER.info("%s returned a new grid server: %s", GRID_HOSTNAME, address)
    return servers


def generate_private_key() -> bytes:
    """Create a new long-term Curve25519 secret key."""
    return os.urandom(32)


def public_key(private_key: bytes) -> bytes:
    """Our peer ID is the public key matching the private key."""
    return crypto_scalarmult_base(private_key)


def pairing_response(
    otp: str, my_key: bytes, peer_key: bytes, session_key: bytes, challenge: bytes
) -> tuple[bytes, bytes]:
    """Answer MSG_PAIRING_CHALLENGE; returns (response, expected result)."""
    if len(challenge) < 97:
        raise ProtocolError("Short pairing challenge")
    x, nonce, y = challenge[1:33], challenge[33:65], challenge[65:97]

    digest = sha512(otp.encode() + my_key + peer_key).digest()
    key = sha512(digest + nonce).digest()
    unmasked = xsalsa20_xor(y, nonce[:24], key[:32])
    p1 = crypto_scalarmult(unmasked, crypto_scalarmult_base(session_key))

    rnd = os.urandom(32)
    response_x = crypto_scalarmult(rnd, p1)
    shared = crypto_scalarmult(rnd, x)
    response_y = sha512(sha512(x).digest() + shared).digest()[:32]
    expected = sha512(sha512(response_x).digest() + shared).digest()[:32]
    return bytes([MSG_PAIRING_RESPONSE]) + response_x + response_y, expected


class Grid:
    """Connection to the Danfoss SecureDeviceGrid."""

    def __init__(
        self,
        private_key: bytes,
        servers: list[tuple[str, int]] | None = None,
        on_disconnect: Callable[[], None] | None = None,
    ) -> None:
        self._sk = private_key
        self._pk = public_key(private_key)
        # None: built-in servers plus DNS, looked up at each connection
        self._servers = servers
        self._on_disconnect = on_disconnect
        self._tunnel: Tunnel | None = None
        self._tasks: list[asyncio.Task] = []
        self._requests: dict[int, asyncio.Future[dict[int, Any]]] = {}
        self._request_id = 0
        self._ping_seq = 0
        self._ping_delay: int | None = None
        self._last_ping = 0.0
        self._connected: asyncio.Future[None] | None = None
        self._pong = asyncio.Event()
        self.server: tuple[str, int] | None = None
        # Calls other peers made to us, as (peer ID, protocol)
        self.incoming_calls: list[tuple[str, str]] = []
        # Why each attempt of the last fetch_house_config failed
        self.config_errors: list[str] = []
        # Calls waiting for an answer while pairing; None = not accepting calls
        self._calls: asyncio.Queue[IncomingCall] | None = None
        self._pairings_seq = 0
        # Whether the last fetch_house_config sent its request to the app
        self._config_request_sent = False

    @property
    def peer_id(self) -> bytes:
        return self._pk

    @property
    def connected(self) -> bool:
        return self._tunnel is not None and not self._tunnel.closed

    async def connect(self, timeout: float = DEFAULT_TIMEOUT) -> None:
        """Connect to one of the grid servers, trying them in random order."""
        servers = list(self._servers) if self._servers else await resolve_servers()
        random.shuffle(servers)
        last_error: Exception | None = None
        for host, port in servers:
            try:
                self._tunnel = await Tunnel.open(
                    host,
                    port,
                    self._pk,
                    self._sk,
                    grid=True,
                    timeout=timeout,
                    connect_timeout=min(CONNECT_TIMEOUT, timeout),
                )
                self.server = (host, port)
                break
            except (OSError, TimeoutError, SDGError) as err:
                _LOGGER.debug("Grid server %s:%s failed: %s", host, port, err)
                last_error = err
        else:
            raise SDGError(f"No grid server reachable: {last_error}")

        loop = asyncio.get_running_loop()
        self._connected = loop.create_future()
        self._tasks = [loop.create_task(self._reader())]
        version = proto.encode(
            [
                (1, proto.FIXED32, PROTOCOL_VERSION_MAGIC),
                (2, proto.VARINT, PROTOCOL_VERSION_MAJOR),
                (3, proto.VARINT, PROTOCOL_VERSION_MINOR),
            ]
        )
        try:
            await self._send(MSG_PROTOCOL_VERSION, version)
            # Connected once the first PING (sent after version exchange) is answered
            await asyncio.wait_for(asyncio.shield(self._connected), timeout)
        except BaseException:
            await self.close()
            raise
        self._tasks.append(loop.create_task(self._pinger()))
        _LOGGER.info("Connected to grid server %s", self._host())

    async def close(self) -> None:
        for task in self._tasks:
            if task is not asyncio.current_task():
                task.cancel()
        self._tasks = []
        # Nobody left to answer the calls still waiting
        self._calls = None
        if self._tunnel:
            self._tunnel.close()
            self._tunnel = None
        for future in self._requests.values():
            if not future.done():
                future.set_exception(SDGError("Grid connection closed"))
        self._requests.clear()

    async def _lost(self) -> None:
        """Close a connection found dead, and tell the owner."""
        await self.close()
        if self._on_disconnect:
            self._on_disconnect()

    async def register_pairings(self, peer_ids: list[bytes]) -> None:
        """Tell the grid which peers may call us (message 22).

        The grid forwards a call only from a peer on this list, and the iOS
        app delivers the house by calling us right after pairing. The whole
        list goes each time, numbered per connection.
        """
        fields: list[tuple[int, int, Any]] = [(1, proto.VARINT, self._pairings_seq)]
        fields += [(2, proto.LENGTH, peer_id) for peer_id in peer_ids]
        self._pairings_seq += 1
        await self._send(MSG_PAIRINGS, proto.encode(fields))

    async def _reply_to_call(self, call: IncomingCall, accept: bool) -> None:
        assert call.call_id is not None
        reply = proto.encode([(1, proto.VARINT, call.call_id), (2, proto.VARINT, int(accept))])
        await self._send(MSG_INCOMING_CALL_REPLY, reply)
        _LOGGER.debug(
            "%s the call from %s… (%s)",
            "Accepted" if accept else "Refused",
            call.peer_id[:8],
            call.protocol,
        )

    def _start_accepting_calls(self) -> None:
        if self._calls is None:
            self._calls = asyncio.Queue(MAX_PENDING_CALLS)

    async def _stop_accepting_calls(self) -> None:
        """Refuse the calls still waiting, so callers get an answer instead of a timeout."""
        calls, self._calls = self._calls, None
        while calls is not None and not calls.empty():
            try:
                await self._reply_to_call(calls.get_nowait(), accept=False)
            except (OSError, SDGError):
                return  # The grid is gone: nobody to answer

    async def _send(self, msg_type: int, body: bytes) -> None:
        if not self._tunnel:
            raise SDGError("Grid is not connected")
        await self._tunnel.send(bytes([msg_type]) + body)

    async def _ping(self) -> None:
        fields = [(1, proto.VARINT, self._ping_seq)]
        if self._ping_delay is not None:
            fields.append((2, proto.VARINT, self._ping_delay))
        self._ping_seq += 1
        self._last_ping = time.monotonic()
        await self._send(MSG_PING, proto.encode(fields))

    async def _pinger(self) -> None:
        # A half-open TCP connection (router restart…) never errors on its
        # own; a missing pong is the only sign, so close and let the next
        # user of the grid open a new connection.
        while True:
            await asyncio.sleep(PING_INTERVAL)
            self._pong.clear()
            try:
                await self._ping()
            except (OSError, SDGError) as err:
                _LOGGER.debug("Grid ping failed: %s", err)
                await self._lost()
                return
            try:
                await asyncio.wait_for(self._pong.wait(), PONG_TIMEOUT)
            except TimeoutError:
                _LOGGER.info("Grid server %s did not answer for %ss, closing", self._host(), PONG_TIMEOUT)
                await self._lost()
                return

    def _host(self) -> str:
        return f"{self.server[0]}:{self.server[1]}" if self.server else "?"

    async def _reader(self) -> None:
        assert self._tunnel
        try:
            # Ends when _handle closed the grid itself (a garbled call reply)
            while (tunnel := self._tunnel) is not None:
                await self._handle(await tunnel.recv())
        except asyncio.CancelledError:
            raise
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Grid connection lost: %s", err)
            if self._connected and not self._connected.done():
                self._connected.set_exception(SDGError(f"Grid handshake failed: {err}"))
            await self._lost()
            return
        if self._connected and not self._connected.done():
            self._connected.set_exception(SDGError("Grid handshake failed: garbled reply"))

    async def _handle(self, data: bytes) -> None:
        if not data:
            return
        msg_type, body = data[0], data[1:]
        if msg_type == MSG_PROTOCOL_VERSION:
            # A garbled version message fails the handshake, as it should
            await self._handle_version(body)
            return
        try:
            await self._handle_message(msg_type, body)
        except ValueError as err:
            if msg_type in (MSG_REMOTE_REPLY, MSG_PAIR_REMOTE_REPLY):
                # Cannot be matched to its call, which would otherwise wait out
                # its timeout: fail the pending calls now with the grid
                _LOGGER.info("Grid server %s sent a garbled call reply, closing", self._host())
                await self._lost()
                return
            # Like OpenSDG: a garbled pong or incoming call is dropped, the grid is kept
            _LOGGER.debug("Ignoring malformed grid message %s (%s): %s", msg_type, err, body.hex())

    async def _handle_version(self, body: bytes) -> None:
        fields = proto.decode(body)
        if fields.get(1) != PROTOCOL_VERSION_MAGIC or (
            fields.get(2),
            fields.get(3),
        ) != (PROTOCOL_VERSION_MAJOR, PROTOCOL_VERSION_MINOR):
            raise ProtocolError(f"Unsupported grid protocol {fields}")
        await self._ping()

    async def _handle_message(self, msg_type: int, body: bytes) -> None:
        if msg_type == MSG_PONG:
            # A pong is a pong even if garbled: settle the handshake before
            # decoding, or a bad body would leave connect() waiting it out
            self._pong.set()
            if self._connected and not self._connected.done():
                self._connected.set_result(None)
            if proto.decode(body).get(1) == self._ping_seq - 1:
                self._ping_delay = int((time.monotonic() - self._last_ping) * 1000)
        elif msg_type in (MSG_REMOTE_REPLY, MSG_PAIR_REMOTE_REPLY):
            fields = proto.decode(body)
            request_id = fields.get(1)
            if not isinstance(request_id, int):
                # Cannot be matched to its call either: garbled
                raise ValueError(f"Call reply without a request id: {request_id!r}")
            future = self._requests.pop(request_id, None)
            if future and not future.done():
                future.set_result(fields)
        elif msg_type == MSG_INCOMING_CALL:
            # Someone (normally the phone during pairing) calls us
            call = IncomingCall.decode(body)
            self.incoming_calls.append((call.peer_id, call.protocol))
            if self._calls is None:
                # Not pairing: no reply, like opensdg_java
                _LOGGER.info(
                    "Incoming call from %s… with protocol %s, ignored",
                    call.peer_id[:8],
                    call.protocol,
                )
                return
            if call.call_id is None:
                _LOGGER.debug("Dropping an incoming call without an id: %s", body.hex())
                return
            _LOGGER.debug("Incoming call from %s… (%s)", call.peer_id[:8], call.protocol)
            try:
                self._calls.put_nowait(call)
            except asyncio.QueueFull:
                await self._reply_to_call(call, accept=False)
        elif msg_type == MSG_PAIRINGS_REPLY:
            _LOGGER.debug("The grid confirmed the list of pairings")
        else:
            _LOGGER.debug("Unhandled grid message %s: %s", msg_type, body.hex())

    async def _request(
        self, msg_type: int, fields: list[tuple[int, int, Any]], timeout: float
    ) -> tuple[str, int, bytes]:
        """Send a call/pair request; return the relay (host, port, tunnel id)."""
        request_id = self._request_id
        self._request_id += 1
        future = asyncio.get_running_loop().create_future()
        self._requests[request_id] = future
        try:
            await self._send(
                msg_type, proto.encode([(1, proto.VARINT, request_id), *fields])
            )
            reply = await asyncio.wait_for(future, timeout)
        finally:
            self._requests.pop(request_id, None)

        if reply.get(2, 0) != 0 or 3 not in reply:
            raise ConnectionRefused(f"Grid refused the connection (code {reply.get(2)})")
        try:
            peer = proto.decode(reply[3])
            server = proto.decode(peer[4])
            host, port, tunnel_id = server[1].decode(), server[2], peer[5]
        except (ValueError, KeyError, TypeError, AttributeError) as err:
            raise ProtocolError(f"Garbled call reply: {err!r}") from err
        if not isinstance(port, int) or not 0 < port < 65536 or not isinstance(tunnel_id, bytes):
            raise ProtocolError(f"Garbled call reply: relay {host!r}:{port!r}")
        return host, port, tunnel_id

    async def connect_to_peer(
        self,
        peer_id: bytes,
        protocol: str,
        timeout: float = DEFAULT_TIMEOUT,
        verify_peer: bool = True,
        close_on_timeout: bool = True,
    ) -> Tunnel:
        """Open a tunnel to a peer (thermostat or phone).

        With verify_peer, the key the peer presents must equal peer_id.
        Without close_on_timeout, an unanswered call leaves the grid open.
        """
        try:
            host, port, tunnel_id = await self._request(
                MSG_CALL_REMOTE,
                [(2, proto.LENGTH, peer_id.hex()), (3, proto.LENGTH, protocol)],
                timeout,
            )
        except TimeoutError:
            # Even a refusal comes back within milliseconds: no answer at all
            # means the grid connection is dead, so do not keep reusing it.
            # (Pairing is different: a wrong code also goes unanswered.)
            if close_on_timeout:
                _LOGGER.info("Grid server %s did not answer a call, closing", self._host())
                await self._lost()
            raise
        tunnel = await Tunnel.open(
            host, port, self._pk, self._sk, grid=False, tunnel_id=tunnel_id, timeout=timeout
        )
        # The relay picks the endpoint; make sure it is the peer we asked for.
        # OpenSDG does not check this.
        if verify_peer and tunnel.remote_key != peer_id:
            _LOGGER.debug(
                "Peer key mismatch: asked for %s…, got %s…",
                peer_id.hex()[:8],
                tunnel.remote_key.hex()[:8],
            )
            tunnel.close()
            raise ProtocolError("Peer key does not match the requested peer ID")
        return tunnel

    async def pair_remote(self, otp: str, timeout: float = 60) -> bytes:
        """Pair with the phone that generated the OTP; returns the phone's peer ID."""
        digits = "".join(c for c in otp if c.isdigit())
        if not MIN_OTP_LENGTH <= len(digits) < 32:
            raise ValueError("OTP has the wrong length")

        # Only part of the OTP goes to the server; the rest is proven in the
        # challenge-response below.
        host, port, tunnel_id = await self._request(
            MSG_PAIR_REMOTE, [(2, proto.LENGTH, digits[:-3])], DEFAULT_TIMEOUT
        )
        tunnel = await Tunnel.open(
            host, port, self._pk, self._sk, grid=False, tunnel_id=tunnel_id
        )
        paired = False
        try:
            # The iOS app calls us right after the pairing result, and the grid
            # passes the call on only if the phone is on our list of pairings:
            # register it now, before the challenge
            self._start_accepting_calls()
            await self.register_pairings([tunnel.remote_key])
            _LOGGER.debug("Registered the phone with the grid")
            async with asyncio.timeout(timeout):
                expected: bytes | None = None
                while True:
                    data = await tunnel.recv()
                    if not data:
                        continue
                    if data[0] == MSG_PAIRING_CHALLENGE:
                        response, expected = pairing_response(
                            digits, self._pk, tunnel.remote_key, tunnel.session_key, data
                        )
                        await tunnel.send(response)
                    elif data[0] == MSG_PAIRING_RESULT:
                        if expected is None or data[1:33] != expected:
                            raise PairingFailed("Pairing verification failed")
                        paired = True
                        return tunnel.remote_key
        finally:
            tunnel.close()
            if not paired:
                await self._stop_accepting_calls()

    async def fetch_house_config(
        self, phone_id: bytes, user_name: str, timeout: float | None = None
    ) -> dict[str, Any]:
        """Get the house from the phone we just paired with.

        The Android app waits for us to call it; the iOS app calls us instead.
        Both ways run at once within the overall timeout (CONFIG_TIMEOUT), and
        the first to deliver the house wins. If both fail, the error of our own
        call is raised, or PeerSilent when the app took a request and never
        answered.
        """
        if timeout is None:
            timeout = CONFIG_TIMEOUT
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout
        self.config_errors = []
        self._config_request_sent = False
        self._start_accepting_calls()
        ours = loop.create_task(self._fetch_by_calling(phone_id, user_name, deadline))
        theirs = loop.create_task(self._fetch_from_app_call(phone_id, user_name))
        try:
            async with asyncio.timeout_at(deadline):
                pending = {ours, theirs}
                while pending:
                    done, pending = await asyncio.wait(
                        pending, return_when=asyncio.FIRST_COMPLETED
                    )
                    for task in done:
                        if task.exception() is None:
                            _LOGGER.debug(
                                "House received over %s",
                                "our call" if task is ours else "the app's call",
                            )
                            return task.result()
        except TimeoutError:
            pass  # Each way's own outcome says what to report
        finally:
            for task in (ours, theirs):
                task.cancel()
            await asyncio.gather(ours, theirs, return_exceptions=True)
            await self._stop_accepting_calls()
        # A way may have delivered the house just as the deadline passed
        for task in (ours, theirs):
            if not task.cancelled() and task.exception() is None:
                return task.result()
        self._raise_fetch_failure(ours, theirs)

    def _raise_fetch_failure(self, ours: asyncio.Task, theirs: asyncio.Task) -> NoReturn:
        """Raise the error to report when neither way delivered the house."""
        their_err = None if theirs.cancelled() else theirs.exception()
        if isinstance(their_err, TimeoutError):
            self.config_errors.append("The app did not call back")
        elif their_err is not None:
            self.config_errors.append(f"The app's call failed: {their_err}")
        our_err = None if ours.cancelled() else ours.exception()
        if (our_err is None or isinstance(our_err, TimeoutError)) and self._config_request_sent:
            raise PeerSilent("No answer from the app")
        if our_err is None:
            raise TimeoutError("Timed out fetching the house configuration")
        raise our_err

    async def _fetch_from_app_call(self, phone_id: bytes, user_name: str) -> dict[str, Any]:
        """Wait for the app to call us on the configuration protocol, then ask it.

        Each accepted call gets a fresh tunnel, so a failed one does not block
        the next. When no call comes in time after one failed, its error is raised.
        """
        expected = phone_id.hex()
        give_up = asyncio.get_running_loop().time() + INCOMING_CALL_TIMEOUT
        last_err: Exception | None = None
        while True:
            try:
                call = await self._next_app_call(expected, give_up)
            except TimeoutError:
                if last_err is not None:
                    raise last_err from None
                raise
            try:
                return await self._take_app_call(call, phone_id, user_name)
            except (OSError, SDGError) as err:
                last_err = err
                _LOGGER.debug("The app's call failed: %s", err)

    async def _next_app_call(self, expected: str, give_up: float) -> IncomingCall:
        """Accept the next call from the paired phone on the configuration protocol."""
        async with asyncio.timeout_at(give_up):
            while True:
                calls = self._calls
                if calls is None:
                    raise SDGError("Not accepting calls")
                call = await calls.get()
                accept = (
                    call.protocol == PROTOCOL_CONFIGURATION
                    and call.peer_id == expected
                    and call.reachable
                )
                await self._reply_to_call(call, accept=accept)
                if accept:
                    return call

    async def _take_app_call(
        self, call: IncomingCall, phone_id: bytes, user_name: str
    ) -> dict[str, Any]:
        """Join an accepted call and ask the app for the house."""
        expected = phone_id.hex()
        _LOGGER.debug("Relay for the app's call is %s:%s", call.host, call.port)
        try:
            tunnel = await Tunnel.accept(
                call.host, call.port, self._pk, self._sk, call.tunnel_id
            )
        except TimeoutError as err:
            # Not "the app did not call back": it did, the relay or handshake stalled
            raise SDGError("Timed out joining the app's call") from err
        try:
            # Upstream saw the iOS app present another key on our call to it
            # (issue #1); this key is authenticated by the caller's VOCH
            _LOGGER.debug(
                "The app's call: paired with %s…, caller's key %s…",
                expected[:8],
                tunnel.remote_key.hex()[:8],
            )
            if tunnel.remote_key != phone_id:
                raise ProtocolError("The call did not come from the paired phone")
            return await self._request_house(tunnel, user_name)
        finally:
            tunnel.close()

    async def _fetch_by_calling(
        self, phone_id: bytes, user_name: str, deadline: float
    ) -> dict[str, Any]:
        """Call the phone and ask it for the house.

        Retried when the relay refuses the call or the app hangs up, until
        the deadline. The last such error is raised if every attempt fails.
        """
        loop = asyncio.get_running_loop()
        attempts = len(CONFIG_RETRY_DELAYS) + 1
        last_err: SDGError | None = None
        for attempt in range(1, attempts + 1):
            remaining = deadline - loop.time()
            if remaining <= 0:
                break
            _LOGGER.debug("Fetching house configuration, attempt %d of %d", attempt, attempts)
            try:
                async with asyncio.timeout(remaining):
                    return await self._fetch_house_config_once(phone_id, user_name)
            except (ConnectionRefused, ConnectionClosed) as err:
                last_err = err
                self.config_errors.append(str(err))
                _LOGGER.debug("Attempt %d failed: %s", attempt, err)
            except TimeoutError:
                if last_err is not None:
                    raise last_err from None
                raise
            if attempt < attempts:
                delay = CONFIG_RETRY_DELAYS[attempt - 1]
                if loop.time() + delay >= deadline:
                    break
                await asyncio.sleep(delay)
        if last_err is None:
            raise TimeoutError("Timed out fetching the house configuration")
        raise last_err

    async def _fetch_house_config_once(
        self, phone_id: bytes, user_name: str
    ) -> dict[str, Any]:
        """One attempt at calling the phone and asking for the house."""
        # The phone does not present the key it paired with on this tunnel
        # (issue #1), so it cannot be checked like a thermostat. The pairing
        # itself was verified with the OTP.
        tunnel = await self.connect_to_peer(
            phone_id,
            PROTOCOL_CONFIGURATION,
            verify_peer=False,
            # The app's call to us comes over the same grid: keep it open
            close_on_timeout=False,
        )
        try:
            return await self._request_house(tunnel, user_name)
        finally:
            tunnel.close()

    async def _request_house(self, tunnel: Tunnel, user_name: str) -> dict[str, Any]:
        """Send the configuration request on a tunnel to the phone and read the house.

        The phone never sends the house unasked, even on its own call to us.
        """
        request = {
            "phoneName": user_name,
            "phonePublicKey": self._pk.hex(),
            "chunkedMessage": True,
        }
        # Compact, like OpenSDG sends it
        payload = json.dumps(request, separators=(",", ":")).encode()
        _LOGGER.debug(
            "Requesting house configuration (%d bytes, fields %s)",
            len(payload),
            sorted(request),
        )
        await tunnel.send(payload)
        self._config_request_sent = True

        data = b""
        try:
            data = await tunnel.recv()
            _LOGGER.debug("Received %d bytes from the app", len(data))
            total = len(data)
            # Chunked mode: the first packet starts with int 0 and the total
            # length (little-endian), so it cannot be mistaken for JSON
            if len(data) >= 8 and data[:4] == bytes(4):
                total = int.from_bytes(data[4:8], "little")
                if not 0 < total <= MAX_HOUSE_SIZE:
                    raise ProtocolError(f"The app announced a house of {total} bytes")
                data = data[8:]
                _LOGGER.debug("House configuration is %d bytes, chunked", total)
            while len(data) < total:
                chunk = await tunnel.recv()
                _LOGGER.debug("Received chunk of %d bytes", len(chunk))
                data += chunk
        except ConnectionClosed:
            _LOGGER.debug("The app closed the connection after %d bytes", len(data))
            raise
        if len(data) > total:
            # Read up to the announced length, as before: what follows is not the house
            _LOGGER.debug("Ignoring %d bytes after the house", len(data) - total)
            data = data[:total]
        try:
            house = json.loads(data.decode())
        except ValueError as err:
            raise ProtocolError(f"The app sent a house that is not JSON: {err}") from err
        if not isinstance(house, dict):
            raise ProtocolError("The app sent a house that is not a JSON object")
        return house

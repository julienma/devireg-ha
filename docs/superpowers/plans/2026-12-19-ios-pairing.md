# iOS pairing, reconfigure and device removal: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Pair with the iOS DEVIsmart app (it calls us with the house instead of waiting to be
called), let a house be paired again with its own key (Reconfigure), and allow deleting a thermostat
that left the house.

**Architecture:** `sdg/grid.py` registers the phone with the grid (message 22), queues and answers
incoming calls (12 / 13) only while pairing, and races our call to the phone against the phone's
call to us. `sdg/tunnel.py` gains the server side of the CurveCP handshake (`Tunnel.accept`).
`config_flow.py` gains `async_step_reconfigure`, which stops the house while it pairs with the
entry's key. `__init__.py` gains `async_remove_config_entry_device`.

**Tech Stack:** Python 3.14, Home Assistant 2026.10 test harness
(`pytest-homeassistant-custom-component`), PyNaCl, ruff (line length 100).

**Spec:** `docs/superpowers/specs/2026-12-19-ios-pairing-design.md`.

**Sources:** upstream infestdead/devireg-ha `4fe0086` (iOS pairing) and `92c8bd0` (`PeerSilent`),
both ported from soundvibe/ha-danfoss PR #45 (Apache-2.0). Rewritten in this fork's style; read them
with `git show 4fe0086` / `git show 92c8bd0` if useful (the objects are in the local repo). Do **not**
copy upstream's `IncomingCall.decode` (it calls `bytes()` on fields that may be numbers) nor its
`timeout_at(max(deadline, ...))` (overruns the 60 s limit).

## Conventions for every task

- Run tests: `"/Users/julien/Projects/Home Assistant/devireg-ha/.venv/bin/python" -m pytest -q`
  (one file: add the path; one test: `path::name`).
- Lint: `"/Users/julien/Projects/Home Assistant/devireg-ha/.venv/bin/ruff" check custom_components tests`
  and `... ruff format --check custom_components tests` (fix with `ruff format` on the files you touched).
- Git: always `git -c core.fsmonitor=false ...`. Work on branch `ios-pairing` (already checked out).
- Commit messages: short imperative subject, a body that says why, and end with
  `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Never use `rm -rf` (use `trash` if a file must go). Never touch a real Home Assistant.
- Never commit `ESSAI.md`, `devireg-ha-plan.md`, `LOCAL-CONTROL.md`, `ETUDE-OPENSDG.md`, `spike-logs/`.
- Comments and docs in English, in the style of the surrounding code (short, explain why).

## File map

| File | Change |
|---|---|
| `custom_components/devireg/sdg/errors.py` | add `PeerSilent` |
| `custom_components/devireg/sdg/__init__.py` | export `PeerSilent`; attribution line |
| `custom_components/devireg/sdg/grid.py` | `IncomingCall`, call queue, `register_pairings`, registration in `pair_remote`, the race in `fetch_house_config`, `_request_house` with size checks |
| `custom_components/devireg/sdg/tunnel.py` | `Tunnel.accept` (server handshake), prefixes per side, nonce check, `MAX_MESSAGE_SIZE` |
| `custom_components/devireg/api.py` | `PeerSilent` → `AppClosedConnection` |
| `custom_components/devireg/config_flow.py` | `_pair` helper, `async_step_reconfigure` |
| `custom_components/devireg/__init__.py` | `async_remove_config_entry_device` |
| `custom_components/devireg/translations/{en,fr}.json` | reconfigure step, `wrong_house`, `reconfigure_successful` |
| `tests/fake_sdg.py` | `incoming_call`, `repeated`, `FakeCaller`, `FakeIPhone`, `FakePhone.silent`, grid message 22 |
| `tests/test_incoming_calls.py` (new) | decoding, queue, registration |
| `tests/test_tunnel_accept.py` (new) | server handshake |
| `tests/test_protocol.py` | pairing over both ways, silent app, limits, house size |
| `tests/test_reconfigure.py` (new) | reconfigure flow, device removal |
| `README.md`, `docs/PROTOCOL.md`, `manifest.json`, the spec | docs, version 0.1.11.0 |

---

### Task 1: Incoming calls and registering the phone (grid)

**Files:**
- Modify: `custom_components/devireg/sdg/grid.py`
- Modify: `tests/fake_sdg.py` (helpers only)
- Create: `tests/test_incoming_calls.py`

- [ ] **Step 1: Add the test helpers to `tests/fake_sdg.py`**

Add after the imports (module level), and add `from custom_components.devireg.sdg.grid import PROTOCOL_CONFIGURATION` to the imports:

```python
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
```

- [ ] **Step 2: Write the failing tests** in `tests/test_incoming_calls.py`

```python
"""Calls other peers make to us through the grid, and registering the phone."""

from __future__ import annotations

from custom_components.devireg.sdg import generate_private_key, proto
from custom_components.devireg.sdg.grid import (
    MAX_PENDING_CALLS,
    MSG_INCOMING_CALL_REPLY,
    MSG_PAIRINGS,
    PROTOCOL_CONFIGURATION,
    Grid,
    IncomingCall,
)

from .fake_sdg import incoming_call, repeated

PHONE = "ab" * 32


class RecordingGrid(Grid):
    """A grid connection that records what it would send."""

    def __init__(self) -> None:
        super().__init__(generate_private_key())
        self.sent: list[tuple[int, bytes]] = []

    async def _send(self, msg_type: int, body: bytes) -> None:
        self.sent.append((msg_type, body))


def replies(grid: RecordingGrid) -> list[tuple[int, int]]:
    """(call id, result) of every answer to a call."""
    decoded = [proto.decode(body) for t, body in grid.sent if t == MSG_INCOMING_CALL_REPLY]
    return [(fields[1], fields[2]) for fields in decoded]


def test_decode_reads_every_field() -> None:
    call = IncomingCall.decode(incoming_call(9, PHONE.upper(), port=4433)[1:])
    assert call == IncomingCall(9, PHONE, PROTOCOL_CONFIGURATION, "127.0.0.1", 4433, b"callback")
    assert call.reachable


def test_decode_tolerates_fields_of_the_wrong_type() -> None:
    # bytes() of the huge number would allocate a gigabyte
    body = proto.encode([(1, proto.LENGTH, b"x"), (2, proto.VARINT, 5), (3, proto.VARINT, 10**9)])
    call = IncomingCall.decode(body)
    assert call == IncomingCall(None, "", "", "", 0, b"")
    assert not call.reachable


def test_decode_ignores_a_garbled_peer() -> None:
    body = proto.encode([(1, proto.VARINT, 3), (2, proto.LENGTH, b"\xff"), (3, proto.LENGTH, "p")])
    assert IncomingCall.decode(body) == IncomingCall(3, "", "p", "", 0, b"")


async def test_call_outside_pairing_is_ignored() -> None:
    grid = RecordingGrid()
    await grid._handle(incoming_call(9, PHONE))
    assert grid.sent == []
    assert grid.incoming_calls == [(PHONE, PROTOCOL_CONFIGURATION)]


async def test_calls_beyond_the_queue_are_refused() -> None:
    grid = RecordingGrid()
    grid._start_accepting_calls()
    for call_id in range(MAX_PENDING_CALLS + 1):
        await grid._handle(incoming_call(call_id, PHONE))
    assert replies(grid) == [(MAX_PENDING_CALLS, 0)]
    assert grid._calls is not None and grid._calls.qsize() == MAX_PENDING_CALLS


async def test_stopping_refuses_the_waiting_calls() -> None:
    grid = RecordingGrid()
    grid._start_accepting_calls()
    await grid._handle(incoming_call(1, PHONE))
    await grid._handle(incoming_call(2, PHONE))
    await grid._stop_accepting_calls()
    assert replies(grid) == [(1, 0), (2, 0)]
    assert grid._calls is None


async def test_call_without_an_id_is_dropped() -> None:
    grid = RecordingGrid()
    grid._start_accepting_calls()
    await grid._handle(incoming_call(None, PHONE))
    assert grid.sent == []
    assert grid._calls is not None and grid._calls.empty()
    assert grid.incoming_calls == [(PHONE, PROTOCOL_CONFIGURATION)]


async def test_register_pairings_sends_raw_ids_and_a_sequence() -> None:
    grid = RecordingGrid()
    await grid.register_pairings([bytes.fromhex(PHONE)])
    await grid.register_pairings([b"\x01" * 32, b"\x02" * 32])
    assert [t for t, _ in grid.sent] == [MSG_PAIRINGS, MSG_PAIRINGS]
    assert [proto.decode(body)[1] for _, body in grid.sent] == [0, 1]
    assert repeated(grid.sent[0][1], 2) == [bytes.fromhex(PHONE)]
    assert repeated(grid.sent[1][1], 2) == [b"\x01" * 32, b"\x02" * 32]


async def test_closing_stops_accepting_calls() -> None:
    grid = RecordingGrid()
    grid._start_accepting_calls()
    await grid.close()
    assert grid._calls is None
```

- [ ] **Step 3: Run them to see them fail**

Run: `.venv/bin/python -m pytest -q tests/test_incoming_calls.py`
Expected: collection error, `ImportError: cannot import name 'MAX_PENDING_CALLS'`.

- [ ] **Step 4: Implement in `custom_components/devireg/sdg/grid.py`**

Imports: add `from dataclasses import dataclass`.

Constants, after `MSG_PAIR_REMOTE_REPLY = 33`:

```python
# The list of peers that may call us, and the grid's confirmation
MSG_PAIRINGS_REPLY = 21
MSG_PAIRINGS = 22
```

After `CONFIG_RETRY_DELAYS = (1, 2, 3, 4)`:

```python
# How long to wait in total for the house after pairing
CONFIG_TIMEOUT = 60
# How long the app has to call us with the house (the iOS app does)
INCOMING_CALL_TIMEOUT = 30
# Calls kept waiting while pairing; any beyond are refused
MAX_PENDING_CALLS = 4
```

After `_reported_servers` (before `_lookup`):

```python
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
```

In `Grid.__init__`, after `self.config_errors: list[str] = []`:

```python
        # Calls waiting for an answer while pairing; None = not accepting calls
        self._calls: asyncio.Queue[IncomingCall] | None = None
        self._pairings_seq = 0
        # Whether the last fetch_house_config sent its request to the app
        self._config_request_sent = False
```

In `close()`, after `self._tasks = []`:

```python
        # Nobody left to answer the calls still waiting
        self._calls = None
```

New methods, after `_lost()`:

```python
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
```

In `_handle_message`, replace the whole `elif msg_type == MSG_INCOMING_CALL:` branch with:

```python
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
```

- [ ] **Step 5: Run the new tests and the whole suite**

Run: `.venv/bin/python -m pytest -q tests/test_incoming_calls.py` → all pass.
Run: `.venv/bin/python -m pytest -q` → all pass (281 + 9).

- [ ] **Step 6: Lint and commit**

```bash
.venv/bin/ruff check custom_components tests && .venv/bin/ruff format --check custom_components tests
git -c core.fsmonitor=false add custom_components/devireg/sdg/grid.py tests/fake_sdg.py tests/test_incoming_calls.py
git -c core.fsmonitor=false commit -m "Queue and answer incoming calls while pairing

The iOS app delivers the house by calling us, and the grid only forwards
that call from a peer we registered (message 22). Decode incoming calls
defensively, queue up to four while pairing, refuse the rest and the
ones left when pairing ends; outside pairing they stay unanswered.
Ported from upstream 4fe0086 (from soundvibe/ha-danfoss, Apache-2.0),
keeping this fork's type checks.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 2: The server side of the handshake (`Tunnel.accept`)

**Files:**
- Modify: `custom_components/devireg/sdg/tunnel.py`
- Modify: `tests/fake_sdg.py` (add `FakeCaller`)
- Create: `tests/test_tunnel_accept.py`

- [ ] **Step 1: Add `FakeCaller` to `tests/fake_sdg.py`** (after `ServerTunnel`)

```python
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
```

- [ ] **Step 2: Write the failing tests** in `tests/test_tunnel_accept.py`

```python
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
```

- [ ] **Step 3: Run them to see them fail**

Run: `.venv/bin/python -m pytest -q tests/test_tunnel_accept.py`
Expected: `ImportError: cannot import name 'MAX_MESSAGE_SIZE'`.

- [ ] **Step 4: Implement in `custom_components/devireg/sdg/tunnel.py`**

Module docstring: append a paragraph:

```
The server side (Tunnel.accept), used to accept the iOS app's call, follows
soundvibe/ha-danfoss (https://github.com/soundvibe/ha-danfoss, Apache-2.0), as
ported by infestdead/devireg-ha.
```

Imports: add `import hmac`.

After `DEFAULT_TIMEOUT = 15`:

```python
# The largest message one frame holds: the frame's 2-byte length also covers
# the magic, the command, the nonce, the box overhead and the message's length
MAX_MESSAGE_SIZE = 0xFFFF - len(PACKET_MAGIC) - 4 - 8 - 16 - 2
```

In `__init__`, after `self.session_key: bytes = bytes(32)`:

```python
        # We are the client on tunnels we open, the server on calls we accept
        self._send_prefix = b"CurveCP-client-M"
        self._recv_prefix = b"CurveCP-server-M"
        # On calls we accept, the caller's nonces must strictly increase
        self._check_peer_nonce = False
        self._last_peer_nonce = -1
```

After `open()`:

```python
    @classmethod
    async def accept(
        cls,
        host: str,
        port: int,
        public_key: bytes,
        secret_key: bytes,
        tunnel_id: bytes,
        *,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> Tunnel:
        """Join the relay of a call made to us, and answer the caller's handshake.

        The server side of what open() runs as client. remote_key is the
        caller's long-term key, authenticated by its VOCH.
        """
        reader, writer = await asyncio.wait_for(asyncio.open_connection(host, port), timeout)
        tunnel = cls(reader, writer, public_key, secret_key, grid=False)
        tunnel._send_prefix = b"CurveCP-server-M"
        tunnel._recv_prefix = b"CurveCP-client-M"
        tunnel._check_peer_nonce = True
        try:
            async with asyncio.timeout(timeout):
                await tunnel._forward(tunnel_id)
                await tunnel._answer_handshake()
        except BaseException:
            tunnel.close()
            raise
        return tunnel
```

After `_handshake()`:

```python
    async def _answer_handshake(self) -> None:
        command, payload = await self._read_packet()
        if command == CMD_TELL:
            self._write_packet(CMD_WELC, self._pk)
            await self._writer.drain()
            command, payload = await self._read_packet()

        # HELO: the caller's short-term key, a nonce, and a box of zeros for our key
        if command != CMD_HELO or len(payload) < 32 + 8 + 80:
            raise ProtocolError(f"Expected HELO, got {command!r}")
        client_short, helo_nonce = payload[:32], payload[32:40]
        try:
            crypto_box_open(
                payload[40:120], b"CurveCP-client-H" + helo_nonce, client_short, self._sk
            )
        except CryptoError as err:
            raise ProtocolError("Cannot decrypt HELO") from err
        self._accept_peer_nonce(helo_nonce)

        # COOK: our short-term key and a random cookie, kept here instead of
        # being sealed with a minute key: one handshake per tunnel
        server_short_pk, server_short_sk = crypto_box_keypair()
        cookie = os.urandom(96)
        cook_nonce = os.urandom(16)
        box = crypto_box(
            server_short_pk + cookie, b"CurveCPK" + cook_nonce, client_short, self._sk
        )
        self._write_packet(CMD_COOK, cook_nonce + box)
        await self._writer.drain()

        # VOCH: the cookie, then the caller's long-term key vouching for its short-term one
        command, payload = await self._read_packet()
        if command != CMD_VOCH or len(payload) < 96 + 8 + 16 + 32 + 16 + 48:
            raise ProtocolError(f"Expected VOCH, got {command!r}")
        if not hmac.compare_digest(payload[:96], cookie):
            raise ProtocolError("VOCH carries a wrong cookie")
        self._key = crypto_box_beforenm(client_short, server_short_sk)
        self.session_key = self._key
        voch_nonce = payload[96:104]
        try:
            vouch = crypto_box_open_afternm(
                payload[104:], b"CurveCP-client-I" + voch_nonce, self._key
            )
        except CryptoError as err:
            raise ProtocolError("Cannot decrypt VOCH") from err
        self._accept_peer_nonce(voch_nonce)
        client_long = vouch[:32]
        try:
            vouched = crypto_box_open(
                vouch[48:96], b"CurveCPV" + vouch[32:48], client_long, self._sk
            )
        except CryptoError as err:
            raise ProtocolError("Cannot decrypt the vouch") from err
        if vouched != client_short:
            raise ProtocolError("VOCH does not vouch for the HELO key")
        self.remote_key = client_long

        # REDY with one zero byte: the iOS app drops the call if REDY is empty
        nonce = self._next_nonce(b"CurveCP-server-R")
        self._write_packet(CMD_REDY, nonce[16:] + crypto_box_afternm(b"\x00", nonce, self._key))
        await self._writer.drain()

    def _accept_peer_nonce(self, nonce: bytes) -> None:
        value = int.from_bytes(nonce, "big")
        if value <= self._last_peer_nonce:
            raise ProtocolError("Replayed or out-of-order packet")
        self._last_peer_nonce = value
```

Replace `send()` and `recv()` with:

```python
    async def send(self, data: bytes) -> None:
        """Send one encrypted message."""
        assert self._key is not None
        if len(data) > MAX_MESSAGE_SIZE:
            raise SDGError(
                f"A message of {len(data)} bytes does not fit one frame (max {MAX_MESSAGE_SIZE})"
            )
        nonce = self._next_nonce(self._send_prefix)
        plain = len(data).to_bytes(2, "big") + data
        box = crypto_box_afternm(plain, nonce, self._key)
        self._write_packet(CMD_MESG, nonce[16:] + box)
        await self._writer.drain()

    async def recv(self) -> bytes:
        """Receive the next encrypted message."""
        while True:
            command, payload = await self._read_packet()
            if command == CMD_MESG:
                plain = self._decrypt(payload, self._recv_prefix)
                if self._check_peer_nonce:
                    # After decrypting, so a forged packet cannot move the counter
                    self._accept_peer_nonce(payload[:8])
                size = int.from_bytes(plain[:2], "big")
                return plain[2 : 2 + size]
            _LOGGER.debug("Ignoring unexpected packet %r", command)
```

- [ ] **Step 5: Run the new tests and the whole suite**

Run: `.venv/bin/python -m pytest -q tests/test_tunnel_accept.py` → 7 pass.
Run: `.venv/bin/python -m pytest -q` → all pass.

- [ ] **Step 6: Lint and commit**

```bash
.venv/bin/ruff check custom_components tests && .venv/bin/ruff format --check custom_components tests
git -c core.fsmonitor=false add custom_components/devireg/sdg/tunnel.py tests/fake_sdg.py tests/test_tunnel_accept.py
git -c core.fsmonitor=false commit -m "Answer a caller's handshake (Tunnel.accept)

To accept the iOS app's call we play the server side of the CurveCP
handshake: a random cookie checked in constant time, the vouch checked
against the HELO key, strictly increasing nonces from the caller, and a
REDY holding one zero byte, without which the app drops the call.
Messages too big for one frame now fail clearly. Ported from upstream
4fe0086 (from soundvibe/ha-danfoss, Apache-2.0).

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 3: Pairing over both ways (register, race, silent app, size checks)

**Files:**
- Modify: `custom_components/devireg/sdg/errors.py`, `custom_components/devireg/sdg/__init__.py`
- Modify: `custom_components/devireg/sdg/grid.py`
- Modify: `custom_components/devireg/api.py`
- Modify: `tests/fake_sdg.py`, `tests/test_protocol.py`

- [ ] **Step 1: Extend the fakes in `tests/fake_sdg.py`**

In `FakePhone.__init__`, add `self.silent = False` with the comment `# Take the request and never answer, keeping the call open`. In `FakePhone.handle`, right after `self.got_data.set()`:

```python
        if self.silent:
            await reader.read()  # until we hang up
            writer.close()
            return
```

Add after `FakePhone`:

```python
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
```

In `FakeGrid.__init__` add:

```python
        # Peer IDs we registered with message 22, in order
        self.pairings: list[list[bytes]] = []
        # Before the iPhone's call, a stranger calls us
        self.stranger_calls_first = False
```

In `FakeGrid.start`, before the `return`:

```python
        self._callback_relay = None
        if isinstance(self.thermostat, FakeIPhone):
            self._callback_relay = await asyncio.start_server(
                self.thermostat.handle_callback, "127.0.0.1", 0
            )
            self.callback_port = self._callback_relay.sockets[0].getsockname()[1]
```

In `FakeGrid.stop` add `if self._callback_relay: self._callback_relay.close()` (two lines).

Add the method:

```python
    async def _iphone_calls_back(self) -> None:
        await asyncio.sleep(0.05)  # the app calls about 20 ms after the pairing result
        if self.stranger_calls_first:
            await self.client_tunnel.send(
                incoming_call(8, "ee" * 32, port=self.callback_port, tunnel_id=b"stranger")
            )
        await self.client_tunnel.send(
            incoming_call(9, self.thermostat.peer_id, port=self.callback_port)
        )
```

In `FakeGrid.handle`, add a branch after the `msg_type == 13` one:

```python
                elif msg_type == 22:  # PAIRINGS
                    peers = repeated(data[1:], 2)
                    self.pairings.append(peers)
                    await tunnel.send(b"\x15" + proto.encode([(1, proto.VARINT, fields.get(1, 0))]))
                    if (
                        isinstance(self.thermostat, FakeIPhone)
                        and bytes.fromhex(self.thermostat.peer_id) in peers
                    ):
                        asyncio.get_running_loop().create_task(self._iphone_calls_back())
```

and replace the `call_back_protocol` block's message building (the `caller = ...`/`call = ...`
lines) so the call names a relay:

```python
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
```

(`proto.decode` keeps the last value of field 2 in a 22 message; that is why `repeated` is used.)

- [ ] **Step 2: Write the failing tests in `tests/test_protocol.py`**

Imports: add `import json`, `import logging`, `from nacl.bindings import crypto_box_keypair`,
`from custom_components.devireg.sdg import ConnectionClosed` (to the existing `sdg` import list),
`from custom_components.devireg.sdg.grid import MAX_HOUSE_SIZE`, and change the fake import to
`from .fake_sdg import FakeGrid, FakeIPhone, FakePhone, FakeThermostat`.

Replace `_fake_pairing` with:

```python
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
```

Replace `test_incoming_call_is_ignored_and_reported` with:

```python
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
```

Add:

```python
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


@pytest.mark.parametrize(
    ("packets", "error"),
    [
        ((_header(0),), ProtocolError),
        ((_header(MAX_HOUSE_SIZE + 1),), ProtocolError),
        ((_header(5) + b"123456",), ProtocolError),
        ((_header(5) + b"12", b"3456"), ProtocolError),
        ((_header(10) + b"12345",), ConnectionClosed),
        ((b"not json",), ProtocolError),
        ((b"[1, 2]",), ProtocolError),
    ],
    ids=["zero", "too-big", "longer", "longer-chunk", "cut-short", "not-json", "not-object"],
)
async def test_house_reply_is_checked(packets: tuple[bytes, ...], error: type[Exception]) -> None:
    with pytest.raises(error):
        await Grid(generate_private_key())._request_house(ScriptedTunnel(*packets), "HA")
```

- [ ] **Step 3: Run them to see them fail**

Run: `.venv/bin/python -m pytest -q tests/test_protocol.py`
Expected: `ImportError: cannot import name 'MAX_HOUSE_SIZE'`.

- [ ] **Step 4: Add `PeerSilent`**

`sdg/errors.py`, at the end:

```python
class PeerSilent(SDGError):
    """The peer took our request and never answered."""
```

`sdg/__init__.py`: add `PeerSilent` to the `.errors` import and to `__all__` (alphabetical, after
`PairingFailed`), and append to the module docstring:

```
Accepting the iOS app's call when pairing follows soundvibe/ha-danfoss
(https://github.com/soundvibe/ha-danfoss, Apache-2.0), as ported by
infestdead/devireg-ha.
```

- [ ] **Step 5: Implement in `sdg/grid.py`**

Imports: `PeerSilent` in the `.errors` import; `from typing import Any, NoReturn`.

After `MAX_PENDING_CALLS = 4`:

```python
# The largest house the app may announce; a real one is a few kilobytes
MAX_HOUSE_SIZE = 1 << 20
```

In `pair_remote`, replace from `tunnel = await Tunnel.open(` to the end of the method with:

```python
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
```

Replace `fetch_house_config` and `_fetch_house_config_once` (everything from
`async def fetch_house_config` to the end of the file) with:

```python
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
        """Wait for the app to call us on the configuration protocol, then ask it."""
        expected = phone_id.hex()
        async with asyncio.timeout(INCOMING_CALL_TIMEOUT):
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
                    break
        _LOGGER.debug("Relay for the app's call is %s:%s", call.host, call.port)
        tunnel = await Tunnel.accept(call.host, call.port, self._pk, self._sk, call.tunnel_id)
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
            phone_id, PROTOCOL_CONFIGURATION, verify_peer=False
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
            raise ProtocolError(f"The app sent {len(data)} bytes for a house of {total}")
        try:
            house = json.loads(data.decode())
        except ValueError as err:
            raise ProtocolError(f"The app sent a house that is not JSON: {err}") from err
        if not isinstance(house, dict):
            raise ProtocolError("The app sent a house that is not a JSON object")
        return house
```

(`UnicodeDecodeError` is a `ValueError`, so the one `except` covers both.)

- [ ] **Step 6: Map `PeerSilent` in `api.py`**

Add `PeerSilent` to the `.sdg` import, and in `pair()` change
`except (ConnectionClosed, ConnectionRefused) as err:` to
`except (ConnectionClosed, ConnectionRefused, PeerSilent) as err:`.

- [ ] **Step 7: Run the tests**

Run: `.venv/bin/python -m pytest -q tests/test_protocol.py` → all pass.
Run: `.venv/bin/python -m pytest -q` → all pass. If an existing test in another file relied on
`fetch_house_config(..., timeout=60)` positional behaviour or on calls being ignored during
pairing, adapt the test to the new behaviour (not the code), and say so in the commit body.

- [ ] **Step 8: Lint and commit**

```bash
.venv/bin/ruff check custom_components tests && .venv/bin/ruff format --check custom_components tests
git -c core.fsmonitor=false add custom_components/devireg/sdg custom_components/devireg/api.py tests/fake_sdg.py tests/test_protocol.py
git -c core.fsmonitor=false commit -m "Pair with the iOS app: accept its call with the house

Register the phone with the grid as soon as the pairing tunnel is up,
then get the house over whichever way answers first within a strict
60 s: our call (the Android app waits for it) or the app's call (the
iOS app makes it). The caller must be the paired phone. An app that
took the request and never answered is reported as app_refused (No
answer from the app). The house's announced size is capped at 1 MiB and
a reply longer than announced or not a JSON object is refused.
Ported from upstream 4fe0086 and 92c8bd0 (from soundvibe/ha-danfoss,
Apache-2.0).

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 4: Reconfigure (pair the house again with its key)

**Files:**
- Modify: `custom_components/devireg/config_flow.py`
- Modify: `custom_components/devireg/translations/en.json`, `.../fr.json`
- Create: `tests/test_reconfigure.py`

- [ ] **Step 1: Write the failing tests** in `tests/test_reconfigure.py`

```python
"""Pairing an existing house again, and deleting thermostats that left it."""

from __future__ import annotations

from unittest.mock import patch

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.devireg.api import AppClosedConnection, PairingResult, Room
from custom_components.devireg.const import (
    CONF_HOUSE_NAME,
    CONF_NAME,
    CONF_PEER_ID,
    CONF_PRIVATE_KEY,
    CONF_ROOMS,
    DOMAIN,
)
from custom_components.devireg.sdg import generate_private_key, public_key

KEY = generate_private_key()
BATH, KITCHEN, OFFICE = "ab" * 32, "cd" * 32, "ef" * 32
USER_INPUT = {"otp": "123-456-789", "user_name": "HA"}


def make_entry(hass: HomeAssistant, rooms: list[str] = [BATH, KITCHEN], key: bytes = KEY):  # noqa: B006
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="My house",
        unique_id=public_key(key).hex(),
        data={
            CONF_PRIVATE_KEY: key.hex(),
            CONF_HOUSE_NAME: "Flat",
            CONF_ROOMS: [{CONF_PEER_ID: peer, CONF_NAME: peer[:2]} for peer in rooms],
        },
    )
    entry.add_to_hass(hass)
    return entry


def house(*peers: str) -> PairingResult:
    return PairingResult(
        private_key=KEY.hex(), house_name="Flat 2", rooms=[Room(peer, peer[:2]) for peer in peers]
    )


def patched_setup():
    return (
        patch("custom_components.devireg.async_setup_entry", return_value=True),
        patch("custom_components.devireg.async_unload_entry", return_value=True),
    )


async def reconfigure(hass: HomeAssistant, entry: MockConfigEntry, **pair_kwargs) -> dict:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    with patch("custom_components.devireg.config_flow.pair", **pair_kwargs):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    await hass.async_block_till_done()
    return result


async def test_reconfigure_refreshes_the_rooms_with_the_same_key(hass: HomeAssistant) -> None:
    entry = make_entry(hass)
    states: list[ConfigEntryState] = []

    async def fake_pair(otp, user_name, private_key=None):
        # The house is stopped meanwhile, and pairs with its own key
        states.append(entry.state)
        assert private_key == KEY
        return house(BATH, KITCHEN, OFFICE)

    setup, unload = patched_setup()
    with setup as setup_mock, unload:
        await hass.config_entries.async_setup(entry.entry_id)
        assert entry.state is ConfigEntryState.LOADED
        result = await reconfigure(hass, entry, side_effect=fake_pair)
        assert entry.state is ConfigEntryState.LOADED
        assert setup_mock.call_count == 2
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert states == [ConfigEntryState.NOT_LOADED]
    assert entry.title == "My house"
    assert entry.unique_id == public_key(KEY).hex()
    assert entry.data[CONF_PRIVATE_KEY] == KEY.hex()
    assert entry.data[CONF_HOUSE_NAME] == "Flat 2"
    assert [room[CONF_PEER_ID] for room in entry.data[CONF_ROOMS]] == [BATH, KITCHEN, OFFICE]


async def test_a_failed_pairing_starts_the_house_again(hass: HomeAssistant) -> None:
    entry = make_entry(hass)
    data = dict(entry.data)
    setup, unload = patched_setup()
    with setup as setup_mock, unload:
        await hass.config_entries.async_setup(entry.entry_id)
        result = await reconfigure(hass, entry, side_effect=AppClosedConnection("closed"))
        assert entry.state is ConfigEntryState.LOADED
        assert setup_mock.call_count == 2
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "app_refused"}
    assert dict(entry.data) == data


async def test_another_house_is_refused(hass: HomeAssistant) -> None:
    entry = make_entry(hass)
    data = dict(entry.data)
    setup, unload = patched_setup()
    with setup, unload:
        await hass.config_entries.async_setup(entry.entry_id)
        result = await reconfigure(hass, entry, return_value=house("99" * 32))
        assert entry.state is ConfigEntryState.LOADED
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_house"
    assert dict(entry.data) == data


async def test_a_thermostat_of_another_entry_is_refused(hass: HomeAssistant) -> None:
    entry = make_entry(hass)
    make_entry(hass, rooms=[OFFICE], key=generate_private_key())
    setup, unload = patched_setup()
    with setup, unload:
        result = await reconfigure(hass, entry, return_value=house(BATH, OFFICE))
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert [room[CONF_PEER_ID] for room in entry.data[CONF_ROOMS]] == [BATH, KITCHEN]


async def test_a_house_not_loaded_is_set_up_with_its_new_rooms(hass: HomeAssistant) -> None:
    entry = make_entry(hass)
    setup, unload = patched_setup()
    with setup, unload:
        result = await reconfigure(hass, entry, return_value=house(BATH))
        assert entry.state is ConfigEntryState.LOADED
    assert result["reason"] == "reconfigure_successful"
    assert [room[CONF_PEER_ID] for room in entry.data[CONF_ROOMS]] == [BATH]
```

- [ ] **Step 2: Run them to see them fail**

Run: `.venv/bin/python -m pytest -q tests/test_reconfigure.py`
Expected: FAIL, the flow aborts with `not_implemented` (no `reconfigure` step) or an `UnknownStep` error.

- [ ] **Step 3: Implement in `config_flow.py`**

Imports: `ConfigEntryState` from `homeassistant.config_entries`; `PairingResult` from `.api`.

Add a module-level helper after `_parse_addon_config`:

```python
def _rooms_data(rooms: list[Room]) -> list[dict[str, str]]:
    return [{CONF_PEER_ID: room.peer_id, CONF_NAME: room.name} for room in rooms]
```

and use it in `_create_house` (`CONF_ROOMS: _rooms_data(rooms),`).

Replace `async_step_pair` with:

```python
    async def async_step_pair(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            result, error = await self._pair(user_input, self._private_key)
            if result is not None:
                return await self._create_house(
                    result.private_key, result.house_name, result.rooms
                )
            errors["base"] = error

        return self.async_show_form(
            step_id="pair", data_schema=STEP_PAIR_SCHEMA, errors=errors
        )

    async def _pair(
        self, user_input: dict[str, Any], private_key: bytes
    ) -> tuple[PairingResult | None, str]:
        """Pair with the code entered: (result, "") or (None, error key)."""
        try:
            result = await pair(
                user_input[CONF_OTP], user_input[CONF_USER_NAME], private_key=private_key
            )
        except InvalidOtp:
            return None, "invalid_otp"
        except AppClosedConnection as err:
            _LOGGER.warning("Pairing failed: %s (%s)", err, err.__cause__)
            return None, "app_refused"
        except CannotConnect as err:
            _LOGGER.warning("Pairing failed: %s", err)
            return None, "cannot_connect"
        except DeviRegError:
            return None, "no_thermostats"
        except Exception:
            _LOGGER.exception("Unexpected error while pairing")
            return None, "unknown"
        return result, ""

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pair a house again with its own key, to refresh its thermostats."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            loaded = entry.state is ConfigEntryState.LOADED
            updated = False
            if loaded:
                # Same key: the house's own grid connection could get the app's
                # call or the registration meant for this pairing
                await self.hass.config_entries.async_unload(entry.entry_id)
            try:
                result, error = await self._pair(
                    user_input, bytes.fromhex(entry.data[CONF_PRIVATE_KEY])
                )
                if result is None:
                    errors["base"] = error
                else:
                    if reason := self._reconfigure_refusal(entry, result.rooms):
                        return self.async_abort(reason=reason)
                    self.hass.config_entries.async_update_entry(
                        entry,
                        data={
                            **entry.data,
                            CONF_HOUSE_NAME: result.house_name,
                            CONF_ROOMS: _rooms_data(result.rooms),
                        },
                    )
                    updated = True
                    return self.async_abort(reason="reconfigure_successful")
            finally:
                # Back on line whatever happened, even if the flow was
                # cancelled, with the new list when there is one
                if loaded or updated:
                    self.hass.config_entries.async_schedule_reload(entry.entry_id)

        return self.async_show_form(
            step_id="reconfigure", data_schema=STEP_PAIR_SCHEMA, errors=errors
        )

    def _reconfigure_refusal(self, entry: ConfigEntry, rooms: list[Room]) -> str | None:
        """Why the house received cannot replace the entry's, if it cannot."""
        own = {room[CONF_PEER_ID] for room in entry.data[CONF_ROOMS]}
        if not own & {room.peer_id for room in rooms}:
            return "wrong_house"
        others = {
            room[CONF_PEER_ID]
            for other in self._async_current_entries()
            if other.entry_id != entry.entry_id
            for room in other.data.get(CONF_ROOMS, [])
        }
        if any(room.peer_id in others for room in rooms):
            return "already_configured"
        return None
```

- [ ] **Step 4: Translations**

`translations/en.json`, in `config.step` after `"import_addon"`:

```json
      "reconfigure": {
        "title": "Pair the house again",
        "description": "Refreshes the list of thermostats and the house name, for example after adding a thermostat in the DEVIsmart app. In the app, open Settings > Share house > Generate OTP and enter the code here; keep the app open on that screen until it finishes. Home Assistant keeps its key and its entities. The thermostats are unavailable for up to a minute meanwhile.",
        "data": {
          "otp": "One-time code",
          "user_name": "Name shown in the app"
        }
      }
```

and in `config.abort`:

```json
      "already_configured": "This house is already configured.",
      "wrong_house": "This code shares another house: none of its thermostats belong to this one. Add it as a new house instead.",
      "reconfigure_successful": "The house was updated."
```

`translations/fr.json`, same places:

```json
      "reconfigure": {
        "title": "Associer la maison à nouveau",
        "description": "Met à jour la liste des thermostats et le nom de la maison, par exemple après l'ajout d'un thermostat dans l'app DEVIsmart. Dans l'app, ouvrez Réglages > Partager la maison > Générer un code et saisissez-le ici ; laissez l'app ouverte sur cet écran jusqu'à la fin. Home Assistant garde sa clé et ses entités. Les thermostats sont indisponibles jusqu'à une minute pendant l'opération.",
        "data": {
          "otp": "Code à usage unique",
          "user_name": "Nom affiché dans l'app"
        }
      }
```

```json
      "already_configured": "Cette maison est déjà configurée.",
      "wrong_house": "Ce code partage une autre maison : aucun de ses thermostats n'appartient à celle-ci. Ajoutez-la plutôt comme nouvelle maison.",
      "reconfigure_successful": "La maison a été mise à jour."
```

- [ ] **Step 5: Run the tests**

Run: `.venv/bin/python -m pytest -q tests/test_reconfigure.py tests/test_init.py tests/test_import.py tests/test_translations.py` → all pass.
Run: `.venv/bin/python -m pytest -q` → all pass.

- [ ] **Step 6: Lint and commit**

```bash
.venv/bin/ruff check custom_components tests && .venv/bin/ruff format --check custom_components tests
git -c core.fsmonitor=false add custom_components/devireg/config_flow.py custom_components/devireg/translations tests/test_reconfigure.py
git -c core.fsmonitor=false commit -m "Reconfigure: pair a house again with its own key

Refreshes the thermostat list and the house name, for a thermostat added
in the app, without a new key, entry or entities. The house is stopped
while it pairs, since two grid connections with one key could take the
app's call meant for the pairing, and started again whatever happens.
A house with no thermostat in common is refused (wrong_house), and so is
a thermostat that belongs to another entry.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 5: Delete a thermostat that left the house

**Files:**
- Modify: `custom_components/devireg/__init__.py`
- Modify: `tests/test_reconfigure.py`

- [ ] **Step 1: Write the failing test** (append to `tests/test_reconfigure.py`; add
`from homeassistant.helpers import device_registry as dr` to its imports)

```python
async def test_only_a_thermostat_gone_from_the_house_can_be_deleted(hass: HomeAssistant) -> None:
    from custom_components.devireg import async_remove_config_entry_device

    entry = make_entry(hass)
    registry = dr.async_get(hass)
    listed = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, BATH)}
    )
    gone = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "99" * 32)}
    )
    # One still listed would come back at the next reload
    assert not await async_remove_config_entry_device(hass, entry, listed)
    assert await async_remove_config_entry_device(hass, entry, gone)
```

- [ ] **Step 2: Run it to see it fail**

Run: `.venv/bin/python -m pytest -q tests/test_reconfigure.py::test_only_a_thermostat_gone_from_the_house_can_be_deleted`
Expected: `ImportError: cannot import name 'async_remove_config_entry_device'`.

- [ ] **Step 3: Implement in `__init__.py`** (imports: `from homeassistant.helpers import device_registry as dr`; add after `async_unload_entry`)

```python
async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: DeviRegConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Allow deleting a thermostat once it is no longer in the house.

    One still in the list would come back at the next reload.
    """
    listed = {room[CONF_PEER_ID] for room in entry.data[CONF_ROOMS]}
    return not any(
        domain == DOMAIN and peer_id in listed for domain, peer_id in device_entry.identifiers
    )
```

- [ ] **Step 4: Run the tests**

Run: `.venv/bin/python -m pytest -q` → all pass.

- [ ] **Step 5: Lint and commit**

```bash
.venv/bin/ruff check custom_components tests && .venv/bin/ruff format --check custom_components tests
git -c core.fsmonitor=false add custom_components/devireg/__init__.py tests/test_reconfigure.py
git -c core.fsmonitor=false commit -m "Allow deleting a thermostat that left the house

A thermostat no longer in the house's list stays, unavailable, so its
history is kept if it went missing by mistake; its device page now
offers Delete. One still listed is refused: it would come back.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 6: Documentation and version

**Files:**
- Modify: `README.md`, `docs/PROTOCOL.md`, `custom_components/devireg/manifest.json`,
  `docs/superpowers/specs/2026-12-19-ios-pairing-design.md`

- [ ] **Step 1: README**

In "Installation", step 3, after "keep the app open until pairing finishes.", add the sentence
"Pairing works with the Android and the iOS app." Then add, right after the numbered list of the
Installation section:

```markdown
### Thermostats added or removed later

Pair the house again: Settings > Devices & services > DEVIreg Smart > ⋮ on the house >
**Reconfigure**, with a new code from the app (Settings > Share house > Generate OTP). Home
Assistant keeps its key, its entities and their history; the list of thermostats and the house
name are refreshed. The thermostats are unavailable for up to a minute meanwhile.

A thermostat no longer in the house stays, unavailable, so nothing is lost if it went missing by
mistake. Delete it from its device page (⋮ > Delete), offered once it has left the house.
```

- [ ] **Step 2: `docs/PROTOCOL.md`**

- §4 table: add two rows after the `13` row:
  `| 21 | `PAIRINGS_REPLY` | → client | 1 sequence (confirms the list) |` and
  `| 22 | `PAIRINGS` | client → | 1 sequence (per connection, from 0), 2 repeated peer ID (32 raw bytes, not hex): the peers that may call us; the whole list each time |`;
  and complete row 12's fields: `1 call ID, 2 peer info {3 peer ID (hex), 4 server {1 host, 2 port}, 5 tunnel ID}, 3 protocol`.
- §4, replace the bullet that starts "`INCOMING_CALL`: OpenSDG refuses" with:

```markdown
- `INCOMING_CALL`: outside pairing, ignored without a reply (like the Java port; OpenSDG refuses
  with `result 0`) and recorded for pairing diagnostics. While pairing, up to four calls are queued;
  the paired phone's call on `dominion-configuration-1.0` is accepted, any other refused, and so are
  calls beyond four and those still queued when pairing ends. **[fork]** (from soundvibe/ha-danfoss)
- The grid forwards a call only from a peer the client listed with `PAIRINGS` (22). **[ref]**
  (soundvibe/ha-danfoss, iOS pairing)
```

- §2 "Handshake": add at the end of the subsection:

```markdown
**Accepting a call (server side)** **[ref][fork]** (`Tunnel.accept`, from soundvibe/ha-danfoss):
after the forwarding request on the relay given in the call, the roles swap. `TELL` is optional and
answered with `WELC` (our long-term key). `COOK` carries a random 96-byte cookie, checked when
`VOCH` comes back. The vouch must be for the `HELO` short-term key; the caller's long-term key in it
is authenticated. **`REDY` must hold one zero byte: the iOS app drops the call when it is empty.**
The caller's nonces must strictly increase from `HELO` to every `MESG`; ours count from 0 over
`REDY` and `MESG`, with the `server` prefixes.
```

- §6: replace the bullet that starts "The app often refuses the first call" with:

```markdown
- The Android app waits for the client's call, and often refuses the first one (code 1) or hangs
  up: the fork retries. The iOS app hangs up and **calls the client** instead, on
  `dominion-configuration-1.0`, about 20 ms after the pairing result, which the grid forwards only
  because the client registered the phone with `PAIRINGS` (22) before the challenge. The client
  sends the same request on that call. **[ref][fork]** (soundvibe/ha-danfoss; upstream `4fe0086`)
- Both ways run at once, the first to deliver the house wins, within 60 s in total; the app's call
  must come within 30 s and from the paired phone's key. The announced size is capped at 1 MiB; a
  reply longer than announced is refused. **[fork]**
```

and in §5 after "Pairing uses one of the thermostats' **10 sharing slots**." add: "Reconfigure pairs
again with the same key (whether that takes another slot is not known yet)."

- [ ] **Step 3: Spec wording**

In `docs/superpowers/specs/2026-12-19-ios-pairing-design.md`, replace the line
"- `Tunnel.send` refuses a payload over 65,535 bytes with a clear error (today an `OverflowError`)."
with "- `Tunnel.send` refuses a message too big for one frame (over 65,501 bytes) with a clear error
(today an `OverflowError`)." and in "## Tests" change "`Tunnel.send` over 65,535 bytes." to
"`Tunnel.send` over 65,501 bytes.". Set the status line to
"Status: design approved; implemented in 0.1.11.0 (pre-release), hardware checks pending."

- [ ] **Step 4: Version**

`custom_components/devireg/manifest.json`: `"version": "0.1.11.0"`.

- [ ] **Step 5: Check and commit**

Run: `.venv/bin/python -m pytest -q` → all pass.

```bash
git -c core.fsmonitor=false add README.md docs/PROTOCOL.md docs/superpowers/specs/2026-12-19-ios-pairing-design.md custom_components/devireg/manifest.json
git -c core.fsmonitor=false commit -m "Document iOS pairing and Reconfigure; version 0.1.11.0

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

## After the tasks (controller, not a subagent)

1. Final review of the whole branch (`superpowers:code-reviewer`), then `/code-review --fix` as the
   user asked, tests and ruff green after the fixes.
2. Add a section "§12 Appairage iOS / Reconfigurer (0.1.11.0)" to the local `ESSAI.md` (never
   committed) with the hardware checks of the spec, plus: note the thermostat's pairing count
   (`MDG_PAIRING_COUNT`, in the diagnostics) before and after Reconfigure.
3. Push the branch `ios-pairing` and publish the **pre-release** 0.1.11.0 on julienma/devireg-ha
   (target the branch head, `--prerelease`), release notes in English. Do not merge into `main`.

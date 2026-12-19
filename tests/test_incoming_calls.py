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

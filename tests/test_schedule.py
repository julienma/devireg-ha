"""The weekly schedule: codec, thermostat, sensor, action and card."""

from __future__ import annotations

import pytest

from custom_components.devireg import dominion
from custom_components.devireg.dominion import Code

from .test_protocol import _packet

# Read from the house on 2026-12-18 (the arrays without their length byte)
ENTREE_WEEK_1 = bytes.fromhex("c488d097c488d097c4c8d097c488d097c488d0978797000087970000")
SDB_WEEK_1 = bytes.fromhex("c688d1d5" * 5 + "878ad1d5" * 2)
EMPTY_WEEK_1 = bytes(28)
EMPTY_WEEK_2 = bytes(42)


def _week_packets(week_1: bytes, week_2: bytes = EMPTY_WEEK_2) -> bytes:
    """The two arrays as the thermostat sends them."""
    return _packet(Code.SCHEDULER_WEEK, bytes([len(week_1)]) + week_1) + _packet(
        Code.SCHEDULER_WEEK_2, bytes([len(week_2)]) + week_2
    )


def test_the_schedule_arrays_are_decoded_without_their_length() -> None:
    packets = list(dominion.iter_packets(_week_packets(ENTREE_WEEK_1)))
    values = {code: dominion.decode_value(dominion.CODE_INFO[code][1], payload) for _, code, payload in packets}
    assert values[Code.SCHEDULER_WEEK] == ENTREE_WEEK_1
    assert values[Code.SCHEDULER_WEEK_2] == EMPTY_WEEK_2


def test_an_array_whose_length_does_not_match_is_rejected() -> None:
    with pytest.raises(ValueError):
        dominion.decode_value(dominion.ARRAY, bytes([28]) + bytes(27))


def test_an_array_is_written_with_its_length() -> None:
    assert dominion.write_array(Code.SCHEDULER_WEEK, ENTREE_WEEK_1) == (
        b"\x00\x07\x9d\x72\x1d\x1c" + ENTREE_WEEK_1
    )

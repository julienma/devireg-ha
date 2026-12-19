"""What the debug log shows of a thermostat's messages."""

from __future__ import annotations

from custom_components.devireg import dominion
from custom_components.devireg.dominion import Code, MsgClass


def test_loggable_hides_wifi_and_pairing_payloads() -> None:
    """Payloads of unknown Wi-Fi and pairing codes are hidden, the headers stay."""
    password = bytes([MsgClass.WIFI]) + (29770).to_bytes(2, "little") + b"\x03abc"
    peer = bytes([MsgClass.MDG]) + (29962).to_bytes(2, "little") + b"\x02\xb2\x2c"
    count = bytes([MsgClass.MDG]) + int(Code.MDG_PAIRING_COUNT).to_bytes(2, "little") + b"\x01\x03"
    room = bytes([MsgClass.DOMINION_HEATING]) + (29700).to_bytes(2, "little") + b"\x01\x07"
    tail = b"\x02\x4a"
    shown = dominion.loggable(password + peer + count + room + tail)
    assert shown == (
        password[:4].hex() + "[3 bytes hidden]"
        + peer[:4].hex() + "[2 bytes hidden]"
        + count.hex()  # decoded, not secret
        + room.hex()
        + "[2 trailing bytes hidden]"
    )
    assert dominion.loggable_payload(MsgClass.WIFI, 29770, b"abc") == "[3 bytes hidden]"
    assert dominion.loggable_payload(MsgClass.DOMINION_HEATING, 29700, b"\x07") == "07"

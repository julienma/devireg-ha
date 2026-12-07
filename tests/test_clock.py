"""The thermostat's clock drives its weekly schedule: check it against ours."""

from __future__ import annotations

import logging
from datetime import UTC, datetime, timedelta

from custom_components.devireg import api
from custom_components.devireg.dominion import MsgClass

from .test_messages import _connected_house, _wait_for_messages


def _tick(when: datetime) -> bytes:
    """SYSTEM_TIME as thermostats push it every second."""
    when = when.astimezone(UTC)
    payload = bytes(
        [
            when.second,
            when.minute,
            when.hour,
            when.day | (when.isoweekday() << 5),
            when.month,
            when.year - 2000,
        ]
    )
    return bytes([MsgClass.DOMINION_SYSTEM]) + (29237).to_bytes(2, "little") + bytes([6]) + payload


async def test_clock_ticks_measure_drift_without_updating_entities(socket_enabled) -> None:
    async with _connected_house() as (house, thermostat, t):
        updates = []
        house.add_listener(updates.append)
        received = t.messages_received
        for _ in range(3):
            await thermostat.push(_tick(datetime.now(UTC)))
        await _wait_for_messages(t, received + 3)

        assert abs(t.clock_stats()["drift_s"]) < 5
        assert updates == []


async def test_a_wrong_clock_is_reported_once(socket_enabled, caplog, monkeypatch) -> None:
    monkeypatch.setattr(api, "CLOCK_SETTLE", 0)
    caplog.set_level(logging.DEBUG, logger="custom_components.devireg")
    async with _connected_house() as (_house, thermostat, t):
        received = t.messages_received
        for _ in range(3):
            await thermostat.push(_tick(datetime.now(UTC) - timedelta(minutes=10)))
        await _wait_for_messages(t, received + 3)

        assert -660 < t.clock_stats()["drift_s"] < -540
        warnings = [
            r.getMessage() for r in caplog.records
            if r.levelno == logging.WARNING and "clock" in r.getMessage()
        ]
        assert len(warnings) == 1
        assert "Bathroom" in warnings[0]


async def test_a_clock_not_set_yet_is_not_reported(socket_enabled, caplog, monkeypatch) -> None:
    """Right after a restart the thermostat has no time yet: not worth the warning."""
    monkeypatch.setattr(api, "CLOCK_SETTLE", 0)  # test the check itself, not the settling
    caplog.set_level(logging.DEBUG, logger="custom_components.devireg")
    not_valid = bytes([MsgClass.DOMINION_SYSTEM]) + (29236).to_bytes(2, "little") + b"\x01\x00"
    async with _connected_house() as (_house, thermostat, t):
        received = t.messages_received
        await thermostat.push(not_valid)
        for _ in range(3):
            await thermostat.push(_tick(datetime(2000, 1, 1, tzinfo=UTC)))
        await _wait_for_messages(t, received + 4)

        assert t.clock_stats()["drift_s"] < 0
        assert not [r for r in caplog.records if r.levelno == logging.WARNING and "clock" in r.getMessage()]


async def test_a_clock_back_at_2000_is_not_reported(socket_enabled, caplog, monkeypatch) -> None:
    """Right after a restart the clock reads 2000 until the thermostat gets the time."""
    monkeypatch.setattr(api, "CLOCK_SETTLE", 0)  # test the check itself, not the settling
    caplog.set_level(logging.DEBUG, logger="custom_components.devireg")
    async with _connected_house() as (_house, thermostat, t):
        received = t.messages_received
        await thermostat.push(_tick(datetime(2000, 1, 1, tzinfo=UTC)))
        await _wait_for_messages(t, received + 1)
        assert not [r for r in caplog.records if r.levelno == logging.WARNING]


async def test_no_clock_warning_right_after_connecting(socket_enabled, caplog) -> None:
    """A thermostat that just restarted may not have said yet that its clock is unset."""
    caplog.set_level(logging.DEBUG, logger="custom_components.devireg")
    async with _connected_house() as (_house, thermostat, t):
        received = t.messages_received
        await thermostat.push(_tick(datetime.now(UTC) - timedelta(minutes=10)))
        await _wait_for_messages(t, received + 1)
        assert not [r for r in caplog.records if r.levelno == logging.WARNING]
        assert -660 < t.clock_stats()["drift_s"] < -540  # still measured


async def test_a_clock_confirmed_valid_is_reported_without_waiting(socket_enabled, caplog) -> None:
    """A thermostat that keeps reconnecting must not hide its drift behind the settle time."""
    from custom_components.devireg.dominion import Code

    from .test_protocol import _packet

    caplog.set_level(logging.DEBUG, logger="custom_components.devireg")
    async with _connected_house() as (_house, thermostat, t):
        received = t.messages_received
        await thermostat.push(_packet(Code.SYSTEM_TIME_ISVALID, b"\x01"))
        await thermostat.push(_tick(datetime.now(UTC) - timedelta(minutes=10)))
        await _wait_for_messages(t, received + 2)
        assert [r for r in caplog.records if r.levelno == logging.WARNING and "clock" in r.getMessage()]

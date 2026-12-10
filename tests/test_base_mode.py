"""The base mode (manual or schedule) a thermostat returns to after a pause, vacation or off."""

from __future__ import annotations

import asyncio

from custom_components.devireg.api import MODE_MANUAL, MODE_SCHEDULE
from custom_components.devireg.dominion import Code, ControlState

from .test_protocol import _packet
from .test_readback import thermostat_in


def nvm(manual: int, state: ControlState, previous: ControlState) -> bytes:
    return _packet(Code.NVM_SCHEDULER_MODE, bytes([manual, state, previous, 1]))


async def _push_state(thermostat, fake, state: ControlState) -> None:
    await fake.push(_packet(Code.SCHEDULER_CONTROL_INFO, bytes([state])))
    async with asyncio.timeout(5):
        while thermostat.control_state is not state:
            await asyncio.sleep(0.01)


async def test_plain_states_are_their_own_base(socket_enabled) -> None:
    async with thermostat_in(ControlState.MANUAL) as (thermostat, _):
        assert thermostat.base_mode == MODE_MANUAL
    async with thermostat_in(ControlState.AT_HOME_OVERRIDE) as (thermostat, _):
        assert thermostat.base_mode == MODE_SCHEDULE


async def test_a_pause_keeps_the_last_base_mode_seen(socket_enabled) -> None:
    async with thermostat_in(ControlState.MANUAL) as (thermostat, fake):
        await _push_state(thermostat, fake, ControlState.PAUSE)
        assert thermostat.base_mode == MODE_MANUAL


async def test_a_fresh_stored_copy_gives_the_base_mode(socket_enabled) -> None:
    """Connected during a pause started from manual: only the stored copy knows."""
    extra = nvm(1, ControlState.PAUSE, ControlState.MANUAL)
    async with thermostat_in(ControlState.PAUSE, extra) as (thermostat, _):
        assert thermostat.base_mode == MODE_MANUAL


async def test_a_stale_stored_copy_is_ignored(socket_enabled) -> None:
    """Seen on hardware: 'manual, after a pause' long after the thermostat went back to its schedule."""
    extra = nvm(1, ControlState.MANUAL, ControlState.PAUSE)
    async with thermostat_in(ControlState.PAUSE, extra) as (thermostat, _):
        assert thermostat.base_mode == MODE_SCHEDULE


async def test_the_last_base_mode_seen_beats_a_stale_copy(socket_enabled) -> None:
    extra = nvm(0, ControlState.AWAY, ControlState.OFF)
    async with thermostat_in(ControlState.MANUAL, extra) as (thermostat, fake):
        await _push_state(thermostat, fake, ControlState.VACATION)
        assert thermostat.base_mode == MODE_MANUAL


async def test_the_last_base_mode_seen_beats_a_matching_copy(socket_enabled) -> None:
    """Vacations do not rewrite the stored copy: one from an older vacation can match."""
    extra = nvm(1, ControlState.VACATION, ControlState.MANUAL)
    async with thermostat_in(ControlState.AT_HOME, extra) as (thermostat, fake):
        await _push_state(thermostat, fake, ControlState.VACATION)
        assert thermostat.base_mode == MODE_SCHEDULE


async def test_a_message_without_a_state_does_not_set_the_base_mode(socket_enabled) -> None:
    """After a reconnection, values keep the previous connection's state until a new one."""
    async with thermostat_in(ControlState.MANUAL) as (thermostat, fake):
        thermostat._last_base = None  # as after a disconnection
        await fake.push(_packet(Code.SCHEDULER_SETPOINT_COMFORT, (2100).to_bytes(2, "little")))
        async with asyncio.timeout(5):
            while Code.SCHEDULER_SETPOINT_COMFORT not in thermostat.values:
                await asyncio.sleep(0.01)
        assert thermostat._last_base is None

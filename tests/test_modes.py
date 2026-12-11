"""Mode changes: what is sent for each state and request (spec, 'Transitions')."""

from __future__ import annotations

import pytest

from custom_components.devireg import dominion
from custom_components.devireg.api import (
    MODE_MANUAL,
    MODE_NONE,
    MODE_OFF,
    MODE_ON,
    MODE_OVERRIDE,
    MODE_PAUSE,
    MODE_SCHEDULE,
    MODE_VACATION,
    DeviRegError,
    RefusedError,
    mode_commands,
    mode_reached,
)
from custom_components.devireg.dominion import Code, ControlMode as M, ControlState as S

COMFORT = 21.0


def cmd(*commands: M) -> bytes:
    return b"".join(dominion.write_byte(Code.SCHEDULER_CONTROL_MODE, c) for c in commands)


COMFORT_SETPOINT = dominion.write_decimal(Code.SCHEDULER_SETPOINT_TEMPORARY, COMFORT)
VACATION_END = dominion.write_away_cleared() + dominion.write_bool(
    Code.SCHEDULER_AWAY_ISPLANNED, False
)
VACATION_START = dominion.write_away_cleared() + dominion.write_bool(
    Code.SCHEDULER_AWAY_ISPLANNED, True
)


@pytest.mark.parametrize(
    ("state", "base", "mode", "expected"),
    [
        # None ends the layer only: the thermostat returns to its base mode
        (S.PAUSE, MODE_MANUAL, MODE_NONE, cmd(M.FROST_PROTECTION_OFF)),
        (S.PAUSE, MODE_SCHEDULE, MODE_NONE, cmd(M.FROST_PROTECTION_OFF)),
        (S.VACATION, MODE_MANUAL, MODE_NONE, VACATION_END),
        (S.AT_HOME_OVERRIDE, MODE_SCHEDULE, MODE_NONE, cmd(M.TEMPORARY_HOME_OFF)),
        (S.AT_HOME, MODE_SCHEDULE, MODE_NONE, b""),
        (S.MANUAL, MODE_MANUAL, MODE_NONE, b""),
        (S.OFF, MODE_SCHEDULE, MODE_NONE, b""),
        # Turning on only leaves Off
        (S.OFF, MODE_MANUAL, MODE_ON, cmd(M.OFF_STATE_OFF)),
        (S.PAUSE, MODE_SCHEDULE, MODE_ON, b""),
        (S.AT_HOME, MODE_SCHEDULE, MODE_ON, b""),
        # Comfort until the next period: the override, then the comfort setpoint
        (S.AWAY, MODE_SCHEDULE, MODE_OVERRIDE, cmd(M.TEMPORARY_HOME_ON) + COMFORT_SETPOINT),
        (
            S.AT_HOME_OVERRIDE,
            MODE_SCHEDULE,
            MODE_OVERRIDE,
            cmd(M.TEMPORARY_HOME_ON) + COMFORT_SETPOINT,
        ),
        (
            S.MANUAL,
            MODE_MANUAL,
            MODE_OVERRIDE,
            cmd(M.WEEKLY_SCHEDULE_ON, M.TEMPORARY_HOME_ON) + COMFORT_SETPOINT,
        ),
        (
            S.PAUSE,
            MODE_SCHEDULE,
            MODE_OVERRIDE,
            cmd(M.FROST_PROTECTION_OFF, M.TEMPORARY_HOME_ON) + COMFORT_SETPOINT,
        ),
        (
            S.PAUSE,
            MODE_MANUAL,
            MODE_OVERRIDE,
            cmd(M.FROST_PROTECTION_OFF, M.WEEKLY_SCHEDULE_ON, M.TEMPORARY_HOME_ON)
            + COMFORT_SETPOINT,
        ),
        (
            S.VACATION,
            MODE_MANUAL,
            MODE_OVERRIDE,
            VACATION_END + cmd(M.WEEKLY_SCHEDULE_ON, M.TEMPORARY_HOME_ON) + COMFORT_SETPOINT,
        ),
        # An explicit mode leaves the layer, then forces the mode
        (S.PAUSE, MODE_MANUAL, MODE_SCHEDULE, cmd(M.FROST_PROTECTION_OFF, M.WEEKLY_SCHEDULE_ON)),
        # On the schedule, a pause may hide an override that comes back when
        # it ends: ended too, as the app's "use the schedule" does
        (
            S.PAUSE,
            MODE_SCHEDULE,
            MODE_SCHEDULE,
            cmd(M.FROST_PROTECTION_OFF, M.TEMPORARY_HOME_OFF, M.WEEKLY_SCHEDULE_ON),
        ),
        (
            S.PAUSE,
            MODE_SCHEDULE,
            MODE_MANUAL,
            cmd(M.FROST_PROTECTION_OFF, M.TEMPORARY_HOME_OFF, M.WEEKLY_SCHEDULE_OFF),
        ),
        (S.VACATION, MODE_SCHEDULE, MODE_PAUSE, VACATION_END + cmd(M.FROST_PROTECTION_ON)),
        (
            S.PAUSE,
            MODE_SCHEDULE,
            MODE_VACATION,
            cmd(M.FROST_PROTECTION_OFF, M.TEMPORARY_HOME_OFF) + VACATION_START,
        ),
        (
            S.AT_HOME_OVERRIDE,
            MODE_SCHEDULE,
            MODE_MANUAL,
            cmd(M.TEMPORARY_HOME_OFF, M.WEEKLY_SCHEDULE_OFF),
        ),
        (S.OFF, MODE_MANUAL, MODE_SCHEDULE, cmd(M.OFF_STATE_OFF, M.WEEKLY_SCHEDULE_ON)),
        (S.AT_HOME, MODE_SCHEDULE, MODE_OFF, cmd(M.OFF_STATE_ON)),
        (S.MANUAL, MODE_MANUAL, MODE_PAUSE, cmd(M.FROST_PROTECTION_ON)),
        # Like the app, a pause leaves an override running under it: the
        # thermostat returns to it after the pause, or expires it if its period ended
        (S.AT_HOME_OVERRIDE, MODE_SCHEDULE, MODE_PAUSE, cmd(M.FROST_PROTECTION_ON)),
        (S.AT_HOME, MODE_SCHEDULE, MODE_VACATION, VACATION_START),
        # Already there
        (S.PAUSE, MODE_SCHEDULE, MODE_PAUSE, b""),
        (S.AWAY, MODE_SCHEDULE, MODE_SCHEDULE, b""),
        (S.MANUAL, MODE_MANUAL, MODE_MANUAL, b""),
    ],
)
def test_commands_for_each_request(state, base, mode, expected) -> None:
    assert mode_commands(state, base, mode, COMFORT) == expected


def test_an_override_without_a_known_comfort_setpoint_only_switches() -> None:
    assert mode_commands(S.AWAY, MODE_SCHEDULE, MODE_OVERRIDE, None) == cmd(M.TEMPORARY_HOME_ON)


@pytest.mark.parametrize("mode", [MODE_OVERRIDE, MODE_VACATION, MODE_PAUSE])
def test_presets_are_refused_while_off(mode) -> None:
    """An Off thermostat must never start heating as a side effect."""
    with pytest.raises(RefusedError) as err:
        mode_commands(S.OFF, MODE_SCHEDULE, mode, COMFORT)
    assert err.value.key == "preset_while_off"


@pytest.mark.parametrize("state", [None, S.CONFIGURING, S.FATAL])
def test_nothing_is_sent_while_not_ready(state) -> None:
    with pytest.raises(DeviRegError) as err:
        mode_commands(state, MODE_SCHEDULE, MODE_SCHEDULE, COMFORT)
    assert not isinstance(err.value, RefusedError)


@pytest.mark.parametrize(
    ("mode", "before", "state", "reached"),
    [
        (MODE_MANUAL, S.PAUSE, S.MANUAL, True),
        # Leaving a pause for manual goes through the base mode first
        (MODE_MANUAL, S.PAUSE, S.PAUSE, False),
        (MODE_MANUAL, S.PAUSE, S.AT_HOME, False),
        (MODE_SCHEDULE, S.MANUAL, S.AT_HOME, True),
        (MODE_SCHEDULE, S.MANUAL, S.AWAY, True),
        (MODE_SCHEDULE, S.AT_HOME_OVERRIDE, S.AT_HOME_OVERRIDE, False),
        (MODE_OVERRIDE, S.AWAY, S.AT_HOME_OVERRIDE, True),
        (MODE_OVERRIDE, S.MANUAL, S.AWAY, False),
        (MODE_PAUSE, S.AT_HOME, S.PAUSE, True),
        (MODE_VACATION, S.AT_HOME, S.VACATION, True),
        (MODE_OFF, S.AT_HOME, S.OFF, True),
        (MODE_OFF, S.AT_HOME, S.AT_HOME, False),
        # None and On: any state other than the one being left
        (MODE_NONE, S.PAUSE, S.PAUSE, False),
        (MODE_NONE, S.PAUSE, S.MANUAL, True),
        (MODE_NONE, S.AT_HOME_OVERRIDE, S.AWAY, True),
        (MODE_ON, S.OFF, S.OFF, False),
        (MODE_ON, S.OFF, S.MANUAL, True),
        # No state (the connection dropped) never confirms
        (MODE_MANUAL, S.PAUSE, None, False),
        (MODE_NONE, S.PAUSE, None, False),
    ],
)
def test_a_mode_is_reached_on_its_own_state(mode, before, state, reached) -> None:
    """Only the requested state confirms a change, not an old or intermediate one."""
    assert mode_reached(mode, before, state) is reached

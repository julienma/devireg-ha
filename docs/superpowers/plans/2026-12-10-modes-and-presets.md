# Modes and presets closer to the app: implementation plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Implement `docs/superpowers/specs/2026-12-10-modes-and-presets-design.md`: "None" ends a pause or vacation and lets the thermostat restore its base mode, preset `home` uses the comfort setpoint, presets are refused in Off, the base mode is shown during a pause or vacation, temperatures are refused in pause and vacation, app-like labels, low temperature warning range 0–10 °C.

**Architecture:** A pure function `mode_commands(state, base, mode, comfort)` in `api.py` turns a request into the bytes to send (or a `RefusedError`); `Thermostat.set_mode` only gathers its inputs and sends. `Thermostat.base_mode` comes from the state, a fresh `NVM_SCHEDULER_MODE`, or the last base mode seen. `climate.py` maps HA calls to requests and refusals to translated `ServiceValidationError`s.

**Tech Stack:** Python 3.14, Home Assistant custom integration, pytest + pytest-homeassistant-custom-component, fake SDG grid and thermostat in `tests/fake_sdg.py`.

**Conventions:**
- Branch `modes-presets` (already created, holds the spec). Run everything from the repo root.
- Tests: `.venv/bin/python -m pytest -q` (all) or `.venv/bin/python -m pytest -q tests/<file>::<test>`.
- Lint: `.venv/bin/ruff check custom_components tests` (one import-order error in `api.py` predates this work; do not add new ones).
- Commit messages: imperative sentence, short body, ending with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- Never commit `ESSAI.md`, `TEMPO.md`, `devireg-ha-plan.md`, `LOCAL-CONTROL.md`, `thermostat_pause_open_window.yaml` (git-excluded local files).

## File structure

| File | Change |
|---|---|
| `custom_components/devireg/dominion.py` | `Code.NVM_SCHEDULER_MODE`, value type `SCHEDULER_MODE`, decoding |
| `custom_components/devireg/api.py` | `MODE_NONE`, `MODE_ON`, `RefusedError`, `STATE_TO_BASE`, `mode_commands`; `Thermostat.base_mode`; `set_mode` and `set_target_temperature` rewritten; `_sent_temporary` removed |
| `custom_components/devireg/climate.py` | HVAC mode from the base mode, preset None → `MODE_NONE`, `turn_on` → `MODE_ON`, refusals as `ServiceValidationError` |
| `custom_components/devireg/number.py` | `_setpoint` takes a range; low temperature warning 0–10 |
| `custom_components/devireg/strings.json`, `translations/en.json`, `translations/fr.json` | HVAC mode and preset labels, refusal messages |
| `tests/test_modes.py` (new) | `mode_commands` table |
| `tests/test_base_mode.py` (new) | `base_mode` |
| `tests/test_readback.py`, `tests/test_climate.py`, `tests/test_firmware_codes.py` | updated and new tests |
| `README.md`, `docs/PROTOCOL.md` | documentation |

---

### Task 1: Decode `NVM_SCHEDULER_MODE`

**Files:**
- Modify: `custom_components/devireg/dominion.py` (enum `Code`, value types, `CODE_INFO`, `decode_value`)
- Test: `tests/test_firmware_codes.py`

- [ ] **Step 1: Write the failing test** (append to `tests/test_firmware_codes.py`)

```python
def test_scheduler_mode_copy_is_decoded() -> None:
    """NVM_SCHEDULER_MODE: base mode (1 = manual), state, previous state, unknown."""
    assert dominion.CODE_INFO[Code.NVM_SCHEDULER_MODE] == (
        dominion.MsgClass.DOMINION_SYSTEM,
        dominion.SCHEDULER_MODE,
    )
    # Seen on hardware: paused from manual mode
    assert dominion.decode_value(dominion.SCHEDULER_MODE, bytes.fromhex("01060101")) == {
        "manual": True,
        "state": 6,
        "previous": 1,
    }
    # Seen on hardware: off from the economy period of the schedule
    assert dominion.decode_value(dominion.SCHEDULER_MODE, bytes.fromhex("00070301")) == {
        "manual": False,
        "state": 7,
        "previous": 3,
    }
```

If `tests/test_firmware_codes.py` does not import them yet, add at its top:

```python
from custom_components.devireg import dominion
from custom_components.devireg.dominion import Code
```

- [ ] **Step 2: Run it to verify it fails**

Run: `.venv/bin/python -m pytest -q tests/test_firmware_codes.py::test_scheduler_mode_copy_is_decoded`
Expected: FAIL with `AttributeError: NVM_SCHEDULER_MODE`.

- [ ] **Step 3: Implement**

In `class Code(IntEnum)`, after `SYSTEM_HOUSE_NAME = 29251`:

```python
    # Stored copy of the mode, written on some transitions only (see decode_value)
    NVM_SCHEDULER_MODE = 29260
```

After `DATETIME = "datetime"` (value types):

```python
# NVM_SCHEDULER_MODE, 4 bytes, observed (no other client decodes it): base mode
# (0 schedule, 1 manual), state, previous state, unknown (always 1 so far).
# Written on thermostat start, off and pause on/off, and pushed then and on
# every connection; not on a return to the schedule nor on period changes,
# so it is only current when its state is the current state.
SCHEDULER_MODE = "scheduler_mode"
```

In `CODE_INFO`, after the `Code.SYSTEM_WIZARD_INFO` entry:

```python
    Code.NVM_SCHEDULER_MODE: (MsgClass.DOMINION_SYSTEM, SCHEDULER_MODE),
```

In `decode_value`, before the final `raise ValueError(kind)`:

```python
    if kind == SCHEDULER_MODE:
        return {"manual": payload[0] == 1, "state": payload[1], "previous": payload[2]}
```

- [ ] **Step 4: Run the tests**

Run: `.venv/bin/python -m pytest -q tests/test_firmware_codes.py`
Expected: all pass (the existing "every named code has a class" test covers the new code too).

- [ ] **Step 5: Commit**

```bash
git add custom_components/devireg/dominion.py tests/test_firmware_codes.py
git commit -m "Decode the thermostat's stored copy of its mode"
```

---

### Task 2: Base mode of a thermostat

**Files:**
- Modify: `custom_components/devireg/api.py` (constants after `STATE_TO_MODE`; `Thermostat.__init__`, `_handle`, new property after `mode`)
- Create: `tests/test_base_mode.py`

- [ ] **Step 1: Write the failing tests** (`tests/test_base_mode.py`)

```python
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
```

- [ ] **Step 2: Run them to verify they fail**

Run: `.venv/bin/python -m pytest -q tests/test_base_mode.py`
Expected: FAIL with `AttributeError: 'Thermostat' object has no attribute 'base_mode'`.

- [ ] **Step 3: Implement**

In `api.py`, after the `STATE_TO_MODE` dict:

```python
# The durable mode under pauses, vacations and off: the weekly schedule on
# (overrides included) or off (manual). The thermostat returns to it by itself
# when a pause, a vacation or off ends.
STATE_TO_BASE = {
    ControlState.MANUAL: MODE_MANUAL,
    ControlState.AT_HOME: MODE_SCHEDULE,
    ControlState.AWAY: MODE_SCHEDULE,
    ControlState.AT_HOME_OVERRIDE: MODE_SCHEDULE,
}
```

In `Thermostat.__init__`, next to the other state fields (for example after `self._last_outage_error`):

```python
        # Base mode last seen, for pauses, vacations and off (see base_mode)
        self._last_base: str | None = None
```

In `Thermostat._handle`, just before `if changed:` (after the `for` loop):

```python
        if (base := STATE_TO_BASE.get(self.control_state)) is not None:
            self._last_base = base
```

After the `mode` property:

```python
    @property
    def base_mode(self) -> str | None:
        """MODE_MANUAL or MODE_SCHEDULE: where a pause, vacation or off returns to.

        During one of those, the thermostat's stored copy of its mode says it
        when it was written at that transition (its state is the current one);
        a copy left from an older transition is ignored. Then the last base mode
        seen, then the schedule.
        """
        state = self.control_state
        if state is None:
            return None
        if (base := STATE_TO_BASE.get(state)) is not None:
            return base
        stored = self.values.get(Code.NVM_SCHEDULER_MODE)
        if stored is not None and stored["state"] == state:
            return MODE_MANUAL if stored["manual"] else MODE_SCHEDULE
        return self._last_base or MODE_SCHEDULE
```

- [ ] **Step 4: Run the tests**

Run: `.venv/bin/python -m pytest -q tests/test_base_mode.py`
Expected: 5 passed.

- [ ] **Step 5: Commit**

```bash
git add custom_components/devireg/api.py tests/test_base_mode.py
git commit -m "Know the base mode a thermostat returns to after a pause"
```

---

### Task 3: The transition table as a pure function

**Files:**
- Modify: `custom_components/devireg/api.py` (new constants after `MODE_OFF`, new exception after `InvalidOtp`, new function after `STATE_SETPOINT`)
- Create: `tests/test_modes.py`

- [ ] **Step 1: Write the failing tests** (`tests/test_modes.py`)

```python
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
)
from custom_components.devireg.dominion import Code
from custom_components.devireg.dominion import ControlMode as M
from custom_components.devireg.dominion import ControlState as S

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
        (S.PAUSE, MODE_SCHEDULE, MODE_MANUAL, cmd(M.FROST_PROTECTION_OFF, M.WEEKLY_SCHEDULE_OFF)),
        (S.VACATION, MODE_SCHEDULE, MODE_PAUSE, VACATION_END + cmd(M.FROST_PROTECTION_ON)),
        (S.PAUSE, MODE_SCHEDULE, MODE_VACATION, cmd(M.FROST_PROTECTION_OFF) + VACATION_START),
        (
            S.AT_HOME_OVERRIDE,
            MODE_SCHEDULE,
            MODE_MANUAL,
            cmd(M.TEMPORARY_HOME_OFF, M.WEEKLY_SCHEDULE_OFF),
        ),
        (S.OFF, MODE_MANUAL, MODE_SCHEDULE, cmd(M.OFF_STATE_OFF, M.WEEKLY_SCHEDULE_ON)),
        (S.AT_HOME, MODE_SCHEDULE, MODE_OFF, cmd(M.OFF_STATE_ON)),
        (S.MANUAL, MODE_MANUAL, MODE_PAUSE, cmd(M.FROST_PROTECTION_ON)),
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
```

- [ ] **Step 2: Run them to verify they fail**

Run: `.venv/bin/python -m pytest -q tests/test_modes.py`
Expected: FAIL with `ImportError: cannot import name 'MODE_NONE'`.

- [ ] **Step 3: Implement**

In `api.py`, after `class InvalidOtp`:

```python
class RefusedError(DeviRegError):
    """A request that makes no sense in the current mode: the user's mistake.

    key names the translated message (strings.json, "exceptions").
    """

    def __init__(self, key: str) -> None:
        super().__init__(key)
        self.key = key
```

After `MODE_OFF = "off"`:

```python
# Requests that are not modes: end the current pause, vacation or override
# (the thermostat returns to its base mode), and leave Off
MODE_NONE = "none"
MODE_ON = "on"
```

After the `STATE_SETPOINT` dict:

```python
def _command(command: ControlMode) -> bytes:
    return dominion.write_byte(Code.SCHEDULER_CONTROL_MODE, command)


def _leave(state: ControlState) -> bytes:
    """End a pause, a vacation, off or an override; nothing for plain states."""
    if state is ControlState.VACATION:
        return dominion.write_away_cleared() + dominion.write_bool(
            Code.SCHEDULER_AWAY_ISPLANNED, False
        )
    if state is ControlState.PAUSE:
        return _command(ControlMode.FROST_PROTECTION_OFF)
    if state is ControlState.OFF:
        return _command(ControlMode.OFF_STATE_OFF)
    if state is ControlState.AT_HOME_OVERRIDE:
        return _command(ControlMode.TEMPORARY_HOME_OFF)
    return b""


def _enter(mode: str) -> bytes:
    if mode == MODE_MANUAL:
        return _command(ControlMode.WEEKLY_SCHEDULE_OFF)
    if mode == MODE_SCHEDULE:
        return _command(ControlMode.WEEKLY_SCHEDULE_ON)
    if mode == MODE_VACATION:
        return dominion.write_away_cleared() + dominion.write_bool(
            Code.SCHEDULER_AWAY_ISPLANNED, True
        )
    if mode == MODE_PAUSE:
        return _command(ControlMode.FROST_PROTECTION_ON)
    if mode == MODE_OFF:
        return _command(ControlMode.OFF_STATE_ON)
    raise ValueError(mode)


def mode_commands(
    state: ControlState | None, base: str | None, mode: str, comfort: float | None
) -> bytes:
    """What to send to go from state (over base mode) to the requested mode.

    Like the app, None only ends a pause, vacation or override and turning on
    only leaves Off: the thermostat returns to its base mode by itself. An
    explicit mode ends the current layer, then forces the mode. Presets are
    refused while Off. The override ("comfort until the next period") uses the
    comfort setpoint, written after the override command: the other way round
    the thermostat's screen shows the period setpoint and saves it as the
    override as soon as someone looks at it.
    """
    if state is None or state not in STATE_TO_MODE:
        raise DeviRegError("The thermostat cannot change mode right now")
    if mode == MODE_ON:
        return _leave(state) if state is ControlState.OFF else b""
    if mode == MODE_NONE:
        if state in (ControlState.PAUSE, ControlState.VACATION, ControlState.AT_HOME_OVERRIDE):
            return _leave(state)
        return b""
    if state is ControlState.OFF and mode in (MODE_OVERRIDE, MODE_VACATION, MODE_PAUSE):
        raise RefusedError("preset_while_off")
    if mode == MODE_OVERRIDE:
        out = b""
        if state in (ControlState.PAUSE, ControlState.VACATION):
            out += _leave(state)
        if base == MODE_MANUAL:
            # The override only exists on the schedule
            out += _command(ControlMode.WEEKLY_SCHEDULE_ON)
        out += _command(ControlMode.TEMPORARY_HOME_ON)
        if comfort is not None:
            out += dominion.write_decimal(Code.SCHEDULER_SETPOINT_TEMPORARY, comfort)
        return out
    if STATE_TO_MODE[state] == mode:
        return b""
    return _leave(state) + _enter(mode)
```

Note: in state MANUAL the base is always MODE_MANUAL, and in the schedule states always MODE_SCHEDULE (`STATE_TO_BASE`), so `base == MODE_MANUAL` covers both "from manual" and "from a pause or vacation over manual".

- [ ] **Step 4: Run the tests**

Run: `.venv/bin/python -m pytest -q tests/test_modes.py`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add custom_components/devireg/api.py tests/test_modes.py
git commit -m "Describe mode changes as a table, like the app"
```

---

### Task 4: `set_mode` sends what the table says

**Files:**
- Modify: `custom_components/devireg/api.py` (`Thermostat.set_mode`; remove `_sent_temporary` from `__init__`, `_close`, `_handle`, `set_target_temperature`)
- Modify: `tests/test_readback.py`

- [ ] **Step 1: Replace the override preset tests**

In `tests/test_readback.py`, delete the three tests `test_an_override_preset_rewrites_the_known_setpoint_after_the_mode`, `test_an_override_preset_keeps_a_setpoint_not_read_back_yet` and `test_an_override_preset_without_a_known_setpoint_only_switches_mode`, and add:

```python
COMFORT_21 = _packet(Code.SCHEDULER_SETPOINT_COMFORT, (2100).to_bytes(2, "little"))


async def test_an_override_preset_writes_the_comfort_setpoint_after_the_mode(
    socket_enabled,
) -> None:
    """Like the app's 'Chez vous ?': comfort until the next period."""
    async with thermostat_in(ControlState.AWAY, COMFORT_21) as (thermostat, fake):
        await thermostat.set_mode(MODE_OVERRIDE)
        write = dominion.write_byte(
            Code.SCHEDULER_CONTROL_MODE, ControlMode.TEMPORARY_HOME_ON
        ) + dominion.write_decimal(Code.SCHEDULER_SETPOINT_TEMPORARY, 21)
        assert await fake.message_starting_with(write) == write + read(
            Code.SCHEDULER_CONTROL_INFO
        ) + read(Code.SCHEDULER_AWAY_ISPLANNED) + read(Code.SCHEDULER_SETPOINT_TEMPORARY)


async def test_an_override_preset_without_a_known_comfort_only_switches_mode(
    socket_enabled,
) -> None:
    async with thermostat_in(ControlState.AWAY) as (thermostat, fake):
        await thermostat.set_mode(MODE_OVERRIDE)
        write = dominion.write_byte(Code.SCHEDULER_CONTROL_MODE, ControlMode.TEMPORARY_HOME_ON)
        assert await fake.message_starting_with(write) == write + read(
            Code.SCHEDULER_CONTROL_INFO
        ) + read(Code.SCHEDULER_AWAY_ISPLANNED)


async def test_none_ends_a_pause_only(socket_enabled) -> None:
    async with thermostat_in(ControlState.PAUSE) as (thermostat, fake):
        await thermostat.set_mode(MODE_NONE)
        write = dominion.write_byte(Code.SCHEDULER_CONTROL_MODE, ControlMode.FROST_PROTECTION_OFF)
        assert await fake.message_starting_with(write) == write + read(
            Code.SCHEDULER_CONTROL_INFO
        ) + read(Code.SCHEDULER_AWAY_ISPLANNED)


async def test_nothing_is_sent_when_there_is_nothing_to_do(socket_enabled) -> None:
    async with thermostat_in(ControlState.AT_HOME) as (thermostat, fake):
        await thermostat.set_mode(MODE_NONE)
        await asyncio.sleep(0.1)
        # Reads (counters at connection) start with 1, writes with 0
        assert [m for m in fake.received if m[:1] == b"\x00"] == []
```

Update the import line of `tests/test_readback.py`:

```python
from custom_components.devireg.api import (
    MODE_MANUAL,
    MODE_NONE,
    MODE_OVERRIDE,
    DeviRegHouse,
    Room,
)
```

(`test_a_mode_change_reads_back_the_state` stays: AT_HOME to MODE_MANUAL is still command 1 with the same read-backs.)

- [ ] **Step 2: Run them to verify they fail**

Run: `.venv/bin/python -m pytest -q tests/test_readback.py`
Expected: `test_an_override_preset_writes_the_comfort_setpoint_after_the_mode` and `test_none_ends_a_pause_only` FAIL (`set_mode` still reuses the override setpoint and does not know MODE_NONE).

- [ ] **Step 3: Implement**

Replace the whole `Thermostat.set_mode` method with:

```python
    async def set_mode(self, mode: str) -> None:
        """Change mode the way the app does (see mode_commands)."""
        comfort = self.values.get(Code.SCHEDULER_SETPOINT_COMFORT)
        out = mode_commands(self.control_state, self.base_mode, mode, comfort)
        if not out:
            return
        read_back: tuple[Code, ...] = (Code.SCHEDULER_CONTROL_INFO, Code.SCHEDULER_AWAY_ISPLANNED)
        if mode == MODE_OVERRIDE and comfort is not None:
            read_back += (Code.SCHEDULER_SETPOINT_TEMPORARY,)
        await self._send(out, read_back)
```

Remove `_sent_temporary`, now unused:
- in `__init__`: the line `self._sent_temporary: float | None = None` (and its comment);
- in `_close`: the line `self._sent_temporary = None`;
- in `_handle`: the block

```python
            if known is Code.SCHEDULER_SETPOINT_TEMPORARY:
                # Read back: values is up to date again (not on a bad payload)
                self._sent_temporary = None
```

- in `set_target_temperature`: replace everything from `read_back = (code, Code.SCHEDULER_CONTROL_INFO)` to the end of the method with:

```python
        await self._send(data, (code, Code.SCHEDULER_CONTROL_INFO))
```

- [ ] **Step 4: Run the tests**

Run: `.venv/bin/python -m pytest -q`
Expected: all pass (the climate entity is unchanged so far; its tests still hold). `grep -rn _sent_temporary custom_components` returns nothing.

- [ ] **Step 5: Commit**

```bash
git add custom_components/devireg/api.py tests/test_readback.py
git commit -m "Change modes like the app: end layers only, override at comfort"
```

---

### Task 5: Refuse a temperature in pause and vacation

**Files:**
- Modify: `custom_components/devireg/api.py` (`set_target_temperature`)
- Modify: `tests/test_readback.py`

- [ ] **Step 1: Write the failing test** (append to `tests/test_readback.py`)

```python
@pytest.mark.parametrize(
    ("state", "key"),
    [
        (ControlState.PAUSE, "temperature_in_pause"),
        (ControlState.VACATION, "temperature_in_vacation"),
        (ControlState.OFF, "temperature_while_off"),
    ],
)
async def test_a_temperature_is_refused_where_it_is_a_durable_setting(
    state, key, socket_enabled
) -> None:
    async with thermostat_in(state) as (thermostat, fake):
        with pytest.raises(RefusedError) as err:
            await thermostat.set_target_temperature(20)
        assert err.value.key == key
        await asyncio.sleep(0.1)
        # Reads (counters at connection) start with 1, writes with 0
        assert [m for m in fake.received if m[:1] == b"\x00"] == []
```

Add `import pytest` at the top and `RefusedError` to the `api` import.

- [ ] **Step 2: Run it to verify it fails**

Run: `.venv/bin/python -m pytest -q tests/test_readback.py -k refused`
Expected: FAIL (pause and vacation send a setpoint; off raises a plain `DeviRegError`).

- [ ] **Step 3: Implement**

In `api.py`, after `STATE_SETPOINT`:

```python
# Setting a temperature from the card would change a durable setting there:
# refused, the message points to the setting's own entity
REFUSED_TEMPERATURE = {
    ControlState.OFF: "temperature_while_off",
    ControlState.PAUSE: "temperature_in_pause",
    ControlState.VACATION: "temperature_in_vacation",
}
```

In `set_target_temperature`, replace

```python
        if state is ControlState.OFF:
            raise DeviRegError("Cannot set a temperature while the thermostat is off")
```

with

```python
        if (refused := REFUSED_TEMPERATURE.get(state)) is not None:
            raise RefusedError(refused)
```

and update its docstring to: `"""Change the setpoint used by the current mode (an override on the schedule)."""`

- [ ] **Step 4: Run the tests**

Run: `.venv/bin/python -m pytest -q`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add custom_components/devireg/api.py tests/test_readback.py
git commit -m "Refuse a temperature where it would change a durable setting"
```

---

### Task 6: Climate entity: base mode, None, turn on, refusals

**Files:**
- Modify: `custom_components/devireg/climate.py`
- Modify: `custom_components/devireg/strings.json`, `translations/en.json`, `translations/fr.json` (new top-level `"exceptions"`)
- Modify: `tests/test_climate.py`

- [ ] **Step 1: Write the failing tests**

In `tests/test_climate.py`, replace `test_turn_on_resumes_the_schedule_when_off` with the first test below and append the others:

```python
read = dominion.read_request
STATE_READ_BACK = read(Code.SCHEDULER_CONTROL_INFO) + read(Code.SCHEDULER_AWAY_ISPLANNED)


def _nvm(manual: int, state: ControlState, previous: ControlState) -> bytes:
    return _packet(Code.NVM_SCHEDULER_MODE, bytes([manual, state, previous, 1]))


async def test_turn_on_only_leaves_off(hass: HomeAssistant, socket_enabled) -> None:
    """The thermostat returns to its previous mode by itself, manual included."""
    async with house_with(hass, ControlState.OFF) as fake:
        await hass.services.async_call(
            "climate", "turn_on", {"entity_id": "climate.bathroom"}, blocking=True
        )
        write = dominion.write_byte(Code.SCHEDULER_CONTROL_MODE, ControlMode.OFF_STATE_OFF)
        assert await fake.message_starting_with(write) == write + STATE_READ_BACK


async def test_preset_none_ends_a_pause_only(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.PAUSE) as fake:
        await hass.services.async_call(
            "climate",
            "set_preset_mode",
            {"entity_id": "climate.bathroom", "preset_mode": "none"},
            blocking=True,
        )
        write = dominion.write_byte(Code.SCHEDULER_CONTROL_MODE, ControlMode.FROST_PROTECTION_OFF)
        assert await fake.message_starting_with(write) == write + STATE_READ_BACK


async def test_a_pause_shows_the_base_mode(hass: HomeAssistant, socket_enabled) -> None:
    extra = _nvm(1, ControlState.PAUSE, ControlState.MANUAL)
    async with house_with(hass, ControlState.PAUSE, extra):
        state = hass.states.get("climate.bathroom")
        assert state.state == "heat"
        assert state.attributes["preset_mode"] == "frost_protection"


async def test_a_preset_is_refused_while_off(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.OFF) as fake:
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                "climate",
                "set_preset_mode",
                {"entity_id": "climate.bathroom", "preset_mode": "frost_protection"},
                blocking=True,
            )
        assert err.value.translation_key == "preset_while_off"
        await asyncio.sleep(0.1)
        assert _writes(fake) == []


async def test_a_temperature_is_refused_during_a_pause(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.PAUSE) as fake:
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                "climate",
                "set_temperature",
                {"entity_id": "climate.bathroom", "temperature": 20},
                blocking=True,
            )
        assert err.value.translation_key == "temperature_in_pause"
        await asyncio.sleep(0.1)
        assert _writes(fake) == []
```

Add to the imports of `tests/test_climate.py`:

```python
from homeassistant.exceptions import ServiceValidationError
```

- [ ] **Step 2: Run them to verify they fail**

Run: `.venv/bin/python -m pytest -q tests/test_climate.py`
Expected: the five new tests FAIL (turn on also sends command 0, None forces the schedule, a pause shows `auto`, refusals are `HomeAssistantError`).

- [ ] **Step 3: Implement**

In `climate.py`:

Imports: replace `from homeassistant.exceptions import HomeAssistantError` with

```python
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
```

replace the `.api` import with

```python
from .api import (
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
)
```

and replace `from .const import MAX_TEMP, MIN_TEMP, TEMP_STEP` with

```python
from .const import DOMAIN, MAX_TEMP, MIN_TEMP, TEMP_STEP
```

Replace the `hvac_mode` property with:

```python
    @property
    def hvac_mode(self) -> HVACMode | None:
        mode = self.thermostat.mode
        if mode is None:
            return None
        if mode == MODE_OFF:
            return HVACMode.OFF
        # During a pause or vacation, the mode the thermostat will return to
        if self.thermostat.base_mode == MODE_MANUAL:
            return HVACMode.HEAT
        return HVACMode.AUTO
```

Replace `_call` with:

```python
    async def _call(self, coro) -> None:
        try:
            await coro
        except RefusedError as err:
            # The user's mistake: a translated message, no error in the log
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key=err.key) from err
        except DeviRegError as err:
            raise HomeAssistantError(str(err)) from err
```

Replace `async_turn_on` with:

```python
    async def async_turn_on(self) -> None:
        """Leave Off; the thermostat returns to its previous mode (schedule or manual).

        HA's default would pick HEAT, which is manual mode here. A thermostat
        that is already on (a pause for an open window, an override...) is left
        as it is.
        """
        await self._call(self.thermostat.set_mode(MODE_ON))
```

Replace `async_set_preset_mode` with:

```python
    async def async_set_preset_mode(self, preset_mode: str) -> None:
        # None ends a pause, vacation or override; the thermostat returns to its base mode
        await self._call(self.thermostat.set_mode(PRESET_TO_MODE.get(preset_mode, MODE_NONE)))
```

`MODE_SCHEDULE` stays imported (used by `HVAC_TO_MODE`).

In `strings.json` and `translations/en.json`, add a top-level key (after `"entity"`):

```json
  "exceptions": {
    "preset_while_off": {
      "message": "The thermostat is off: turn it on first (Auto or Manual)."
    },
    "temperature_while_off": {
      "message": "The thermostat is off: turn it on first to set a temperature."
    },
    "temperature_in_pause": {
      "message": "During a pause, set the frost protection temperature with its own entity."
    },
    "temperature_in_vacation": {
      "message": "During a vacation, set the vacation temperature with its own entity."
    }
  }
```

In `translations/fr.json`:

```json
  "exceptions": {
    "preset_while_off": {
      "message": "Le thermostat est éteint : allumez-le d'abord (Auto ou Manuel)."
    },
    "temperature_while_off": {
      "message": "Le thermostat est éteint : allumez-le d'abord pour régler une température."
    },
    "temperature_in_pause": {
      "message": "En pause, la température hors-gel se règle avec l'entité Température hors-gel."
    },
    "temperature_in_vacation": {
      "message": "En vacances, la température vacances se règle avec l'entité Température vacances."
    }
  }
```

- [ ] **Step 4: Run the tests**

Run: `.venv/bin/python -m pytest -q`
Expected: all pass (including `tests/test_translations.py`: `en.json` equals `strings.json`, `fr.json` has the same keys).

- [ ] **Step 5: Commit**

```bash
git add custom_components/devireg/climate.py custom_components/devireg/strings.json custom_components/devireg/translations tests/test_climate.py
git commit -m "Show the base mode and explain refusals in the climate entity"
```

---

### Task 7: Labels

**Files:**
- Modify: `custom_components/devireg/strings.json`, `translations/en.json`, `translations/fr.json` (`entity.climate.thermostat`)

- [ ] **Step 1: Edit the labels**

In `strings.json` and `translations/en.json`, `entity.climate.thermostat` becomes:

```json
      "thermostat": {
        "state": {
          "auto": "Auto",
          "heat": "Manual",
          "off": "Off"
        },
        "state_attributes": {
          "preset_mode": {
            "state": {
              "none": "None",
              "home": "Comfort until the next period",
              "away": "Vacation",
              "frost_protection": "Pause (frost protection)"
            }
          },
          "schedule_period": {
            "name": "Schedule period",
            "state": {
              "comfort": "Comfort",
              "economy": "Economy"
            }
          }
        }
      }
```

In `translations/fr.json`:

```json
      "thermostat": {
        "state": {
          "auto": "Auto",
          "heat": "Manuel",
          "off": "Arrêt"
        },
        "state_attributes": {
          "preset_mode": {
            "state": {
              "none": "Aucun",
              "home": "Confort jusqu'à la prochaine plage",
              "away": "Vacances",
              "frost_protection": "Pause (hors-gel)"
            }
          },
          "schedule_period": {
            "name": "Plage du programme",
            "state": {
              "comfort": "Confort",
              "economy": "Éco"
            }
          }
        }
      }
```

- [ ] **Step 2: Run the tests and hassfest's schema locally**

Run: `.venv/bin/python -m pytest -q tests/test_translations.py`
Expected: pass. (CI's hassfest job validates the translation schema; `entity.<domain>.<key>.state` is allowed for any domain.)

- [ ] **Step 3: Commit**

```bash
git add custom_components/devireg/strings.json custom_components/devireg/translations
git commit -m "Name modes and presets like the app"
```

Whether the frontend applies `state.heat` to the HVAC mode list is checked on hardware (Task 11). If it does not, remove the `"state"` block from the three files in a follow-up commit and keep the README note of Task 9.

---

### Task 8: Low temperature warning range

**Files:**
- Modify: `custom_components/devireg/number.py` (`_setpoint`, `NUMBERS`)
- Test: `tests/test_firmware_codes.py` (append; any test file importing `number` works)

- [ ] **Step 1: Write the failing test**

```python
def test_the_low_temperature_warning_goes_from_0_to_10() -> None:
    """The app's range; a thermostat set to 3 °C was outside the old 5-35 range."""
    from custom_components.devireg.number import NUMBERS

    warning = next(d for d in NUMBERS if d.key == "low_temperature_warning")
    assert (warning.native_min_value, warning.native_max_value, warning.native_step) == (0, 10, 0.5)
    frost = next(d for d in NUMBERS if d.key == "frost_protection_temperature")
    assert frost.native_min_value == 5
```

- [ ] **Step 2: Run it to verify it fails**

Run: `.venv/bin/python -m pytest -q tests/test_firmware_codes.py::test_the_low_temperature_warning_goes_from_0_to_10`
Expected: FAIL (`(5.0, 35.0, 0.5)`).

- [ ] **Step 3: Implement**

Change `_setpoint` to take a range:

```python
def _setpoint(
    key: str, code: Code, minimum: float = MIN_TEMP, maximum: float = MAX_TEMP
) -> DeviRegNumberDescription:
    return DeviRegNumberDescription(
        key=key,
        translation_key=key,
        code=code,
        device_class=NumberDeviceClass.TEMPERATURE,
        native_unit_of_measurement=UnitOfTemperature.CELSIUS,
        native_min_value=minimum,
        native_max_value=maximum,
        native_step=TEMP_STEP,
        mode=NumberMode.BOX,
        entity_category=EntityCategory.CONFIG,
    )
```

and in `NUMBERS`:

```python
    # The app's range for this push notification threshold
    _setpoint("low_temperature_warning", Code.HEATING_LOW_TEMPERATURE_WARNING, 0, 10),
```

- [ ] **Step 4: Run the tests**

Run: `.venv/bin/python -m pytest -q`
Expected: all pass.

- [ ] **Step 5: Commit**

```bash
git add custom_components/devireg/number.py tests/test_firmware_codes.py
git commit -m "Allow the low temperature warning from 0 to 10 °C"
```

---

### Task 9: README

**Files:**
- Modify: `README.md`

- [ ] **Step 1: Name the Danfoss twin**

Line 3 becomes:

```markdown
Custom integration for Danfoss DEVIreg Smart Wi-Fi floor heating thermostats, also sold by
Danfoss as ECtemp Smart (same thermostat, same protocol; DEVIsmart or ECtemp Smart app).
```

- [ ] **Step 2: Replace the paragraph starting "In Auto mode, changing the target temperature"** (and its "Turning a thermostat on from Off resumes its weekly schedule." sentence) with a new section placed before `## Development`:

```markdown
## Modes and presets

The thermostat has a **base mode**, Auto (weekly schedule) or Manual (one fixed setpoint), and
layers on top of it: an override until the next schedule period, a vacation, a pause (frost
protection) or Off. When a layer ends, the thermostat goes back to its base mode by itself, as with
the app.

| | Auto | Manual | Off |
|---|---|---|---|
| Preset **None** | follow the schedule | fixed setpoint | — |
| Preset **Comfort until the next period** | comfort setpoint until the next period | switches to Auto, then the same | refused |
| Preset **Vacation** | vacation setpoint until cancelled, then back to Auto | same, then back to Manual | refused |
| Preset **Pause (frost protection)** | frost protection setpoint, then back to Auto | same, then back to Manual | refused |

- Choosing **None** during a pause, a vacation or an override only ends it: the thermostat returns to
  its base mode. Choosing **Auto** or **Manual** ends it and forces that mode.
- During a pause or a vacation the entity shows the base mode it will return to, with the preset.
- **Turn on** from Off returns to the base mode.
- Presets are refused while Off, so that an automation never starts an Off thermostat heating.
- Setting the target temperature: in Auto it holds it until the next schedule period (an override);
  the DEVIsmart app changes the current period's comfort or economy setpoint for every day instead,
  which you can do with the *Comfort temperature* and *Economy temperature* entities. In Manual it
  changes the manual setpoint. It is refused during a pause, a vacation (use the *Frost protection
  temperature* or *Vacation temperature* entity, a durable setting) and while Off.
- Planned vacations (start and end dates) set in the app are followed and shown; they cannot be set
  from Home Assistant yet.
```

- [ ] **Step 3: Commit**

```bash
git add README.md
git commit -m "Document modes and presets"
```

---

### Task 10: Protocol reference

**Files:**
- Modify: `docs/PROTOCOL.md` (section 7 "What the app does", "Changing mode"; section 8 row 29260)

- [ ] **Step 1: Section 7, "Changing mode" paragraph**

Replace the paragraph starting "Changing mode (`api.py`, `set_mode`) **[fork]**" with:

```markdown
Changing mode (`api.py`, `mode_commands`) **[fork]**, like the app: preset None only ends the current
pause (command 5), vacation (`SCHEDULER_AWAY` with both dates invalid and
`SCHEDULER_AWAY_ISPLANNED = false`) or override (command 7), and turning on only leaves Off (command
3): the thermostat returns to its base mode by itself. An explicit mode first ends the current layer,
then sends the mode (manual 1, schedule 0, pause 4, off 2, vacation: `SCHEDULER_AWAY` cleared and
`SCHEDULER_AWAY_ISPLANNED = true`, which starts it now). The override ("comfort until the next
period") is command 6 then `SETPOINT_TEMPORARY` = the comfort setpoint, after command 0 if the base
mode is manual. Presets are refused while off. In configuring or fatal states, do not send mode
commands.
```

- [ ] **Step 2: Section 7, "What the app does" list: replace the "Leaving pause or vacation" item with**

```markdown
- **Leaving pause or vacation**, it writes the end (command 5; or `SCHEDULER_AWAY` with both dates
  invalid and `SCHEDULER_AWAY_ISPLANNED = false`), and **the thermostat goes back by itself to the mode
  it was in before**: manual, pause, end of pause gives manual again (seen on 2026-12-09). Ending a
  pause, the app sent commands 5, 7 and 0 to every thermostat of the zone: after 5 the thermostat
  was back in manual, then 0 put it on the schedule.
```

- [ ] **Step 3: Section 7, after the "setpoint screen" paragraph, add**

```markdown
**Base mode and `NVM_SCHEDULER_MODE`** **[obs]**: the weekly schedule on or off (commands 0 / 1) is a
durable base mode; override, vacation, pause and off are layers on top of it. `NVM_SCHEDULER_MODE`
(29260, 4 bytes) is a stored copy: base mode (0 schedule, 1 manual), state, previous state, unknown
(always 1 so far). Seen: `00 07 03 01` going off from the economy period, `00 03 07 01` back on,
`00 06 03 01` paused, `01 06 01 01` paused from manual, `01 01 06 01` back to manual. It is written on
thermostat start, off and pause on and off, and pushed then and on every connection; not on a return
to the schedule (command 0) nor on schedule period changes, so a copy whose state is not the
current state is stale (one thermostat read "manual, after a pause" while following its schedule).
No other client decodes it.
```

- [ ] **Step 4: Section 8, row 29260**

Replace

```markdown
| DOMINION_SYSTEM | 29260 | NVM_SCHEDULER_MODE |  |  |  |
```

with

```markdown
| DOMINION_SYSTEM | 29260 | NVM_SCHEDULER_MODE |  | decoded (scheduler mode) | 4 bytes: base mode (1 manual), state, previous state, 1; stored copy, see section 7 |
```

- [ ] **Step 5: Commit**

```bash
git add docs/PROTOCOL.md
git commit -m "Document the base mode and the stored copy of the mode"
```

---

### Task 11: Verify, review, push

- [ ] **Step 1: Full test run and lint**

Run: `.venv/bin/python -m pytest -q && .venv/bin/ruff check custom_components tests`
Expected: all tests pass; ruff reports only the pre-existing import-order error in `api.py`.

- [ ] **Step 2: Review**

Run `/code-review high --fix` on the branch; re-run the tests after its fixes.

- [ ] **Step 3: Push the branch** (the user approves pushes)

```bash
git push -u origin modes-presets
gh run watch "$(gh run list --branch modes-presets --limit 1 --json databaseId --jq '.[0].databaseId')" --exit-status
```

Expected: tests, hassfest, hacs, deprecations green.

---

### Task 12: Release 0.1.8.0 (only with the user's approval)

- [ ] **Step 1:** bump `"version"` in `custom_components/devireg/manifest.json` to `"0.1.8.0"`, commit `Version 0.1.8.0`, push the branch, wait for CI.
- [ ] **Step 2:** `git push origin modes-presets:main` (fast-forward), `git tag -a v0.1.8.0 -m 0.1.8.0 && git push origin v0.1.8.0`.
- [ ] **Step 3:** `gh release create v0.1.8.0 --title 0.1.8.0 --notes-file <notes>`; notes in English, as previous releases, with a "Changes for automations" section: None after a pause or vacation no longer forces Auto; preset `home` (now "Comfort until the next period") uses the comfort setpoint; presets are refused in Off; temperatures are refused in pause and vacation.

---

### After the release (local files, not committed)

- `ESSAI.md`: add the hardware checks of the spec ("Tests", 1–7), including whether the HVAC mode list shows "Manuel".
- `thermostat_pause_open_window.yaml`: rewrite per the spec ("Automations"); the user updates the gist.
- `TEMPO.md`: add the re-arm rule and rewrite "Cohabitation avec le blueprint « fenêtre ouverte »" per the spec; the user pastes the YAML into Home Assistant.

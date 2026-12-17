# Dated Vacations Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Let Home Assistant plan, cancel and show the thermostat's own vacation period (start, end),
for the whole house by default, as specified in
`docs/superpowers/specs/2026-12-16-dated-vacations-design.md`.

**Architecture:** `dominion.py` gets a date codec and decodes `SCHEDULER_AWAY` (two 7-byte dates).
`api.Thermostat` gets `vacation_period()`, `set_vacation()` and `cancel_vacation()`, reusing the
state-confirmation wait of `set_mode`. A new `services.py` registers two integration-level actions
(`devireg.set_vacation`, `devireg.cancel_vacation`) whose optional target defaults to every DEVIreg
thermostat; the climate entity shows the period as `vacation_start` / `vacation_end` attributes.

**Tech Stack:** Python 3.12+, Home Assistant custom integration, pytest with
`pytest-homeassistant-custom-component`, the repository's fake SDG grid (`tests/fake_sdg.py`), ruff.

---

## Ground rules for this repository

- Work on a branch `dated-vacations` in a worktree (`.worktrees/dated-vacations`, already
  git-excluded); never on `main`.
- Commands, from the repository (or worktree) root:
  - tests: `"/Users/julien/Projects/Home Assistant/devireg-ha/.venv/bin/python" -m pytest -q`
  - lint: `"/Users/julien/Projects/Home Assistant/devireg-ha/.venv/bin/ruff" check .`
- Commit with `git -c core.fsmonitor=false commit` (the fsmonitor daemon errors are harmless noise).
  End every commit message with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`.
- **Never commit** `ESSAI.md`, `devireg-ha-plan.md`, `LOCAL-CONTROL.md`, `ETUDE-OPENSDG.md`,
  `spike-logs/` (git-excluded on purpose; the repository is public).
- Code comments and docs in English, in the existing plain style (say why, not what).
- `voluptuous` imports resolve to Home Assistant's `probatio` at runtime; keep `import voluptuous as
  vol` like `config_flow.py`.

## File structure

| File | Change |
|---|---|
| `custom_components/devireg/dominion.py` | `INTERVAL` value type, `DATE_SIZE`, `encode_date`, `write_away`; `SCHEDULER_AWAY` moves from `_CLASS_ONLY` to `CODE_INFO` |
| `custom_components/devireg/api.py` | poll the period; `Thermostat.vacation_period`, `_send_and_confirm`, `set_vacation`, `cancel_vacation` |
| `custom_components/devireg/climate.py` | `vacation_start` / `vacation_end` attributes |
| `custom_components/devireg/services.py` (new) | the two actions and their target resolution |
| `custom_components/devireg/__init__.py` | `CONFIG_SCHEMA`, `async_setup` registering the actions |
| `custom_components/devireg/services.yaml` (new) | action fields and target for the UI |
| `custom_components/devireg/icons.json` (new) | action icons |
| `custom_components/devireg/translations/en.json`, `fr.json` | `services` section, four `exceptions` |
| `custom_components/devireg/manifest.json` | version 0.1.9.0 |
| `tests/test_vacation_period.py` (new) | codec, `vacation_period`, `Thermostat` commands |
| `tests/test_vacation_actions.py` (new) | the actions inside Home Assistant, the attributes |
| `tests/test_protocol.py` | end-to-end test now decodes the pushed period |
| `README.md`, `docs/PROTOCOL.md` | documentation |

---

### Task 0: Branch and worktree

- [ ] **Step 1: Create the worktree**

```bash
cd "/Users/julien/Projects/Home Assistant/devireg-ha"
git -c core.fsmonitor=false worktree add .worktrees/dated-vacations -b dated-vacations main
cd .worktrees/dated-vacations
```

- [ ] **Step 2: Check the baseline is green**

Run: `"/Users/julien/Projects/Home Assistant/devireg-ha/.venv/bin/python" -m pytest -q`
Expected: `177 passed` (or the current count), no failures.

---

### Task 1: Date codec and the vacation period value

**Files:**
- Modify: `custom_components/devireg/dominion.py` (value types near line 140, `CODE_INFO` near line
  195, `decode_value`, `_CLASS_ONLY`, `write_away_cleared`)
- Create: `tests/test_vacation_period.py`
- Modify: `tests/test_protocol.py:84` (comment and an assertion)

- [ ] **Step 1: Write the failing tests**

Create `tests/test_vacation_period.py`:

```python
"""The thermostat's vacation period: codec, reading and commands."""

from __future__ import annotations

from datetime import UTC, datetime
from zoneinfo import ZoneInfo

import pytest

from custom_components.devireg import dominion
from custom_components.devireg.dominion import Code

# Thursday: isoweekday 4
CHRISTMAS_EVE = datetime(2026, 12, 24, 17, 30, 5, tzinfo=UTC)


def test_a_date_is_a_valid_flag_then_the_utc_clock_format() -> None:
    assert dominion.encode_date(CHRISTMAS_EVE) == bytes([1, 5, 30, 17, 4 << 5 | 24, 12, 26])


def test_a_local_date_is_written_in_utc() -> None:
    paris = datetime(2026, 12, 24, 18, 30, 5, tzinfo=ZoneInfo("Europe/Paris"))
    assert dominion.encode_date(paris) == dominion.encode_date(CHRISTMAS_EVE)


def test_no_date_is_seven_zero_bytes() -> None:
    assert dominion.encode_date(None) == bytes(7)


def test_a_period_round_trips() -> None:
    end = datetime(2027, 1, 3, 4, 0, tzinfo=UTC)
    raw = dominion.encode_date(CHRISTMAS_EVE) + dominion.encode_date(end)
    assert dominion.decode_value(dominion.INTERVAL, raw) == (CHRISTMAS_EVE, end)


def test_an_immediate_vacation_has_a_start_and_no_end() -> None:
    raw = dominion.encode_date(CHRISTMAS_EVE) + bytes(7)
    assert dominion.decode_value(dominion.INTERVAL, raw) == (CHRISTMAS_EVE, None)


def test_an_empty_period() -> None:
    assert dominion.decode_value(dominion.INTERVAL, bytes(14)) == (None, None)
    assert dominion.write_away_cleared() == dominion.write(Code.SCHEDULER_AWAY, bytes(14))


def test_a_short_period_is_rejected() -> None:
    with pytest.raises(ValueError):
        dominion.decode_value(dominion.INTERVAL, bytes(13))


def test_writing_a_period() -> None:
    end = datetime(2027, 1, 3, 4, 0, tzinfo=UTC)
    assert dominion.write_away(CHRISTMAS_EVE, end) == dominion.write(
        Code.SCHEDULER_AWAY, dominion.encode_date(CHRISTMAS_EVE) + dominion.encode_date(end)
    )


def test_the_period_is_requested_in_the_scheduler_class() -> None:
    # 29340 = 0x729C
    assert dominion.read_request(Code.SCHEDULER_AWAY) == bytes([1, 7, 0x9C, 0x72, 0])
```

- [ ] **Step 2: Run them to see them fail**

Run: `.venv/bin/python -m pytest -q tests/test_vacation_period.py` (use the absolute venv path
from the ground rules)
Expected: FAIL, `AttributeError: module ... has no attribute 'encode_date'`.

- [ ] **Step 3: Implement in `dominion.py`**

After the `DATETIME = "datetime"` line add:

```python
# Vacation period (SCHEDULER_AWAY, 14 bytes): start then end, each a valid
# flag (0: no date) and a DATETIME
INTERVAL = "interval"
DATE_SIZE = 7
```

In `CODE_INFO`, after `Code.SCHEDULER_AWAY_ISPLANNED: (MsgClass.DOMINION_SCHEDULER, BOOL),` add:

```python
    Code.SCHEDULER_AWAY: (MsgClass.DOMINION_SCHEDULER, INTERVAL),
```

In `decode_value`, before `if kind == WIZARD:` add:

```python
    if kind == INTERVAL:
        if len(payload) < 2 * DATE_SIZE:
            raise ValueError("Short vacation period")
        return _decode_date(payload[:DATE_SIZE]), _decode_date(payload[DATE_SIZE : 2 * DATE_SIZE])
```

After `decode_value` add:

```python
def _decode_date(raw: bytes) -> datetime | None:
    return decode_value(DATETIME, raw[1:]) if raw[0] else None
```

Remove `Code.SCHEDULER_AWAY: MsgClass.DOMINION_SCHEDULER,` from `_CLASS_ONLY`.

Replace `write_away_cleared` with:

```python
def encode_date(value: datetime | None) -> bytes:
    """A date as the thermostat stores it: valid flag, then UTC to the second."""
    if value is None:
        return bytes(DATE_SIZE)
    utc = value.astimezone(UTC)
    return bytes(
        [
            1,
            utc.second,
            utc.minute,
            utc.hour,
            utc.isoweekday() << 5 | utc.day,
            utc.month,
            utc.year - 2000,
        ]
    )


def write_away(start: datetime | None, end: datetime | None) -> bytes:
    """Set the vacation period; no dates clears it."""
    return write(Code.SCHEDULER_AWAY, encode_date(start) + encode_date(end))


def write_away_cleared() -> bytes:
    """Clear the vacation period (two 'invalid date' entries)."""
    return write_away(None, None)
```

- [ ] **Step 4: Update the end-to-end protocol test**

In `tests/test_protocol.py`, `test_house_end_to_end`, replace

```python
        # Real thermostats also report codes we only write (seen on hardware)
        + _packet(Code.SCHEDULER_AWAY, bytes(14))
```

with

```python
        # Real thermostats push their (empty) vacation period on connection
        + _packet(Code.SCHEDULER_AWAY, bytes(14))
```

and after `assert t.target_temperature == 22.0` add:

```python
        assert t.get(Code.SCHEDULER_AWAY) == (None, None)
```

- [ ] **Step 5: Run the tests**

Run: full suite (ground rules command).
Expected: all pass.

- [ ] **Step 6: Lint and commit**

```bash
"/Users/julien/Projects/Home Assistant/devireg-ha/.venv/bin/ruff" check .
git add custom_components/devireg/dominion.py tests/test_vacation_period.py tests/test_protocol.py
git -c core.fsmonitor=false commit -m "Decode and encode the vacation period

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 2: Read the period and tell whether a vacation is planned

**Files:**
- Modify: `custom_components/devireg/api.py` (`COUNTERS`, `Thermostat.schedule_period` area, the
  comment in `_handle` near line 627)
- Modify: `tests/test_vacation_period.py`

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_vacation_period.py` (add the imports at the top, merged with the existing
ones: `from datetime import UTC, datetime, timedelta`; `from custom_components.devireg import api`;
`from custom_components.devireg.api import DeviRegHouse, Room`;
`from custom_components.devireg.dominion import Code, ControlState`;
`from custom_components.devireg.sdg import generate_private_key`):

```python
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)


def _thermostat(period=None, planned=None, state=ControlState.AT_HOME):
    house = DeviRegHouse(generate_private_key().hex(), [Room("ab" * 32, "Bathroom")])
    thermostat = house.thermostats["ab" * 32]
    thermostat.values[Code.SCHEDULER_CONTROL_INFO] = state
    if period is not None:
        thermostat.values[Code.SCHEDULER_AWAY] = period
    if planned is not None:
        thermostat.values[Code.SCHEDULER_AWAY_ISPLANNED] = planned
    return thermostat


def test_a_planned_vacation() -> None:
    period = (NOW + timedelta(days=1), NOW + timedelta(days=8))
    assert _thermostat(period, True).vacation_period(NOW) == period


def test_a_vacation_under_way() -> None:
    period = (NOW - timedelta(days=1), NOW + timedelta(days=8))
    assert _thermostat(period, True).vacation_period(NOW) == period


def test_an_immediate_vacation_has_no_end() -> None:
    thermostat = _thermostat((NOW, None), True, ControlState.VACATION)
    assert thermostat.vacation_period(NOW) == (NOW, None)


def test_a_period_with_no_end_outside_a_vacation_is_no_vacation() -> None:
    """An immediate vacation written back after it ends would never get past."""
    assert _thermostat((NOW, None), True).vacation_period(NOW) == (None, None)


def test_a_past_period_left_by_the_thermostat_is_no_vacation() -> None:
    """After a cancel or the end, the thermostat writes the past period back, planned."""
    period = (NOW - timedelta(days=8), NOW - timedelta(days=1))
    assert _thermostat(period, True).vacation_period(NOW) == (None, None)


def test_a_period_not_planned_is_no_vacation() -> None:
    period = (NOW + timedelta(days=1), NOW + timedelta(days=8))
    assert _thermostat(period, False).vacation_period(NOW) == (None, None)


def test_nothing_known_yet() -> None:
    assert _thermostat().vacation_period(NOW) == (None, None)


def test_the_period_is_polled_with_the_counters() -> None:
    """Pushed on connection; polled in case the app changes it without a push."""
    assert Code.SCHEDULER_AWAY in api.COUNTERS
    assert Code.SCHEDULER_AWAY_ISPLANNED in api.COUNTERS
```

- [ ] **Step 2: Run them to see them fail**

Run: `... -m pytest -q tests/test_vacation_period.py`
Expected: FAIL, `AttributeError: 'Thermostat' object has no attribute 'vacation_period'`.

- [ ] **Step 3: Implement in `api.py`**

In `COUNTERS`, after `Code.SYSTEM_TIME_ISVALID,` add:

```python
    # The vacation period: pushed on connection, polled in case the app
    # changes it without the thermostat pushing it
    Code.SCHEDULER_AWAY,
    Code.SCHEDULER_AWAY_ISPLANNED,
```

In `Thermostat`, after the `schedule_period` property add:

```python
    def vacation_period(
        self, now: datetime | None = None
    ) -> tuple[datetime | None, datetime | None]:
        """(start, end) of the vacation planned or under way, else (None, None).

        An immediate vacation has a start (filled in by the thermostat) and no
        end. After a vacation ends or is cancelled the thermostat keeps the
        past period, still marked planned: a period whose end is past is none,
        and so is one with no end outside a vacation (it never gets past).
        """
        period = self.values.get(Code.SCHEDULER_AWAY)
        if not self.values.get(Code.SCHEDULER_AWAY_ISPLANNED) or period is None:
            return None, None
        start, end = period
        if end is None:
            if self.control_state is not ControlState.VACATION:
                return None, None
        elif end <= (now or datetime.now(UTC)):
            return None, None
        return start, end
```

In `_handle`, replace the comment `# Named but not used (or write-only, such as SCHEDULER_AWAY)` with
`# Named but not used`.

- [ ] **Step 4: Run the tests**

Run: full suite.
Expected: all pass (`tests/test_counters.py` only checks its three counters are in each request).

- [ ] **Step 5: Lint and commit**

```bash
git add custom_components/devireg/api.py tests/test_vacation_period.py
git -c core.fsmonitor=false commit -m "Read the vacation period

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 3: Plan and cancel a vacation on one thermostat

**Files:**
- Modify: `custom_components/devireg/api.py` (`set_mode` near line 755, new methods after it, a
  module constant near `STATE_CONFIRM_TIMEOUT`)
- Modify: `tests/test_vacation_period.py`

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_vacation_period.py` (imports to merge at the top: `import asyncio`;
`from custom_components.devireg.dominion import ControlMode`;
`from .test_readback import thermostat_in`; `from .test_protocol import _packet`):

```python
VACATION_READ_BACK = (
    dominion.read_request(Code.SCHEDULER_AWAY)
    + dominion.read_request(Code.SCHEDULER_AWAY_ISPLANNED)
    + dominion.read_request(Code.SCHEDULER_CONTROL_INFO)
)


def _soon(**delta) -> datetime:
    return datetime.now(UTC).replace(microsecond=0) + timedelta(**delta)


async def test_a_planned_vacation_writes_the_period_then_planned(socket_enabled) -> None:
    start, end = _soon(days=1), _soon(days=8)
    async with thermostat_in(ControlState.AT_HOME) as (thermostat, fake):
        assert await thermostat.set_vacation(start, end) is True
        out = dominion.write_away(start, end) + dominion.write_bool(
            Code.SCHEDULER_AWAY_ISPLANNED, True
        )
        assert await fake.message_starting_with(out) == out + VACATION_READ_BACK


async def test_a_vacation_starting_now_waits_for_the_vacation_state(
    socket_enabled, monkeypatch
) -> None:
    monkeypatch.setattr(api, "STATE_CONFIRM_TIMEOUT", 5)
    start, end = _soon(), _soon(days=8)
    async with thermostat_in(ControlState.AT_HOME) as (thermostat, fake):
        change = asyncio.create_task(thermostat.set_vacation(start, end))
        await fake.message_starting_with(dominion.write_away(start, end))
        await asyncio.sleep(0.1)
        assert not change.done()
        await fake.push(_packet(Code.SCHEDULER_CONTROL_INFO, bytes([ControlState.VACATION])))
        async with asyncio.timeout(1):
            assert await change is True


async def test_a_vacation_starting_now_ends_a_pause_first(socket_enabled, monkeypatch) -> None:
    """Like preset away: the pause, and an override waiting under it, end first."""
    monkeypatch.setattr(api, "STATE_CONFIRM_TIMEOUT", 0.1)
    start, end = _soon(), _soon(days=8)
    async with thermostat_in(ControlState.PAUSE) as (thermostat, fake):
        await thermostat.set_vacation(start, end)
        leave = dominion.write_byte(
            Code.SCHEDULER_CONTROL_MODE, ControlMode.FROST_PROTECTION_OFF
        ) + dominion.write_byte(Code.SCHEDULER_CONTROL_MODE, ControlMode.TEMPORARY_HOME_OFF)
        assert await fake.message_starting_with(leave + dominion.write_away(start, end))


async def test_a_future_vacation_leaves_a_pause_alone(socket_enabled) -> None:
    start, end = _soon(days=1), _soon(days=8)
    async with thermostat_in(ControlState.PAUSE) as (thermostat, fake):
        await thermostat.set_vacation(start, end)
        assert await fake.message_starting_with(dominion.write_away(start, end))


async def test_an_off_thermostat_gets_no_vacation(socket_enabled) -> None:
    """Already as low as it goes; a whole-house vacation must not fail for it."""
    async with thermostat_in(ControlState.OFF) as (thermostat, fake):
        assert await thermostat.set_vacation(_soon(days=1), _soon(days=8)) is False
        await asyncio.sleep(0.1)
        assert [m for m in fake.received if m[:1] == b"\x00"] == []


async def test_cancelling_clears_the_period_and_planned(socket_enabled) -> None:
    async with thermostat_in(ControlState.AT_HOME) as (thermostat, fake):
        await thermostat.cancel_vacation()
        out = dominion.write_away_cleared() + dominion.write_bool(
            Code.SCHEDULER_AWAY_ISPLANNED, False
        )
        assert await fake.message_starting_with(out) == out + VACATION_READ_BACK


async def test_cancelling_a_vacation_under_way_waits_for_it_to_end(
    socket_enabled, monkeypatch
) -> None:
    monkeypatch.setattr(api, "STATE_CONFIRM_TIMEOUT", 5)
    async with thermostat_in(ControlState.VACATION) as (thermostat, fake):
        change = asyncio.create_task(thermostat.cancel_vacation())
        await fake.message_starting_with(dominion.write_away_cleared())
        await asyncio.sleep(0.1)
        assert not change.done()
        await fake.push(_packet(Code.SCHEDULER_CONTROL_INFO, bytes([ControlState.AT_HOME])))
        async with asyncio.timeout(1):
            await change
```

- [ ] **Step 2: Run them to see them fail**

Run: `... -m pytest -q tests/test_vacation_period.py`
Expected: FAIL, `AttributeError: 'Thermostat' object has no attribute 'set_vacation'`.

- [ ] **Step 3: Implement in `api.py`**

After `STATE_CONFIRM_TIMEOUT = 5` add:

```python
# Asked back with every vacation command
VACATION_READ_BACK = (
    Code.SCHEDULER_AWAY,
    Code.SCHEDULER_AWAY_ISPLANNED,
    Code.SCHEDULER_CONTROL_INFO,
)
```

Replace the body of `set_mode` from `# Wait for the requested state, ...` to the end of the method
with a call, and move that code into a new method. The result:

```python
    async def set_mode(self, mode: str) -> None:
        """Change mode the way the app does (see mode_commands)."""
        state = self.control_state
        if state is None or state not in STATE_TO_MODE:
            raise DeviRegError(f"{self.name} cannot change mode right now")
        comfort = self.values.get(Code.SCHEDULER_SETPOINT_COMFORT)
        out = mode_commands(state, self.base_mode, mode, comfort)
        if not out:
            return
        read_back: tuple[Code, ...] = (Code.SCHEDULER_CONTROL_INFO, Code.SCHEDULER_AWAY_ISPLANNED)
        if mode == MODE_OVERRIDE and comfort is not None:
            read_back += (Code.SCHEDULER_SETPOINT_TEMPORARY,)
        await self._send_and_confirm(out, read_back, mode, state)

    async def _send_and_confirm(
        self, out: bytes, read_back: tuple[Code, ...], mode: str, state: ControlState
    ) -> None:
        """Send, then wait for the state that shows mode (see mode_reached).

        The state is pushed by the thermostat once it has handled the commands
        (the read-back answers before, with the old state): what follows (a
        temperature, an automation's next step) then sees the new mode. Late
        answers are not an error.
        """
        confirmed: asyncio.Future[None] = asyncio.get_running_loop().create_future()
        waiter = (mode, state, confirmed)
        self._state_waiters.append(waiter)
        try:
            await self._send(out, read_back)
            await asyncio.wait((confirmed,), timeout=STATE_CONFIRM_TIMEOUT)
            if not confirmed.done():
                # Ignored or slow commands would otherwise only show as a wait
                _LOGGER.debug(
                    "%s did not report mode %s within %s s (state %s)",
                    self.name,
                    mode,
                    STATE_CONFIRM_TIMEOUT,
                    self.control_state,
                )
        finally:
            if waiter in self._state_waiters:
                self._state_waiters.remove(waiter)
            confirmed.cancel()

    async def set_vacation(self, start: datetime, end: datetime) -> bool:
        """Plan a vacation from start to end, like the app's "Planifier la période".

        The thermostat starts and ends it by itself, back to its base mode.
        One that is Off is left alone (False): it is already as low as it
        goes. Waits for the vacation state when the vacation starts now.
        """
        # Values outlive the connection: an Off seen before an outage must not
        # hide a thermostat that did not get the vacation
        if not self.connected:
            raise DeviRegError(f"{self.name} is not connected")
        state = self.control_state
        if state is None or state not in STATE_TO_MODE:
            raise DeviRegError(f"{self.name} cannot plan a vacation right now")
        if state is ControlState.OFF:
            return False
        out = dominion.write_away(start, end) + dominion.write_bool(
            Code.SCHEDULER_AWAY_ISPLANNED, True
        )
        if start <= datetime.now(UTC):
            # Like preset away (mode_commands): end a pause or an override
            # first, and an override waiting under a pause on the schedule
            if state is ControlState.PAUSE and self.base_mode == MODE_SCHEDULE:
                out = _leave(state) + _leave(ControlState.AT_HOME_OVERRIDE) + out
            elif state in (ControlState.PAUSE, ControlState.AT_HOME_OVERRIDE):
                out = _leave(state) + out
            await self._send_and_confirm(out, VACATION_READ_BACK, MODE_VACATION, state)
        else:
            await self._send(out, VACATION_READ_BACK)
        return True

    async def cancel_vacation(self) -> None:
        """Clear the vacation period, planned or under way (like the app)."""
        state = self.control_state
        if state is None or state not in STATE_TO_MODE:
            raise DeviRegError(f"{self.name} cannot cancel a vacation right now")
        out = _leave(ControlState.VACATION)
        if state is ControlState.VACATION:
            await self._send_and_confirm(out, VACATION_READ_BACK, MODE_NONE, state)
        else:
            await self._send(out, VACATION_READ_BACK)
```

- [ ] **Step 4: Run the tests**

Run: full suite.
Expected: all pass, including the existing `tests/test_readback.py` mode-change tests (the wait
moved, its behaviour did not).

- [ ] **Step 5: Lint and commit**

```bash
git add custom_components/devireg/api.py tests/test_vacation_period.py
git -c core.fsmonitor=false commit -m "Plan and cancel a vacation on a thermostat

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 4: Show the period on the climate entity

**Files:**
- Modify: `custom_components/devireg/climate.py` (`extra_state_attributes`, imports)
- Create: `tests/test_vacation_actions.py`

- [ ] **Step 1: Write the failing tests**

Create `tests/test_vacation_actions.py`:

```python
"""Dated vacations inside Home Assistant: the actions and the attributes."""

from __future__ import annotations

from datetime import datetime, timedelta

from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.devireg import dominion
from custom_components.devireg.dominion import Code, ControlState

from .test_climate import house_with
from .test_protocol import _packet


def _soon(**delta) -> datetime:
    return dt_util.utcnow().replace(microsecond=0) + timedelta(**delta)


def _period(start: datetime | None, end: datetime | None, planned: bool = True) -> bytes:
    return _packet(
        Code.SCHEDULER_AWAY, dominion.encode_date(start) + dominion.encode_date(end)
    ) + _packet(Code.SCHEDULER_AWAY_ISPLANNED, b"\x01" if planned else b"\x00")


async def test_a_planned_vacation_is_shown(hass: HomeAssistant, socket_enabled) -> None:
    start, end = _soon(days=1), _soon(days=8)
    async with house_with(hass, ControlState.AT_HOME, _period(start, end)):
        attributes = hass.states.get("climate.bathroom").attributes
        assert attributes["vacation_start"] == start
        assert attributes["vacation_end"] == end


async def test_a_past_period_is_not_shown(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.AT_HOME, _period(_soon(days=-8), _soon(days=-1))):
        attributes = hass.states.get("climate.bathroom").attributes
        assert attributes["vacation_start"] is None
        assert attributes["vacation_end"] is None
```

- [ ] **Step 2: Run them to see them fail**

Run: `... -m pytest -q tests/test_vacation_actions.py`
Expected: FAIL, `KeyError: 'vacation_start'`.

- [ ] **Step 3: Implement in `climate.py`**

Add the import `from homeassistant.util import dt as dt_util` (after the
`homeassistant.helpers.entity_platform` import). Replace `extra_state_attributes` with:

```python
    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        start, end = self.thermostat.vacation_period()
        return {
            "floor_temperature": self.thermostat.measured(Code.HEATING_TEMPERATURE_FLOOR),
            "room_temperature": self.thermostat.measured(Code.HEATING_TEMPERATURE_ROOM),
            # Lets automations act at the start of a comfort period
            "schedule_period": self.thermostat.schedule_period,
            # The vacation planned or under way (no end: until cancelled)
            "vacation_start": dt_util.as_local(start) if start else None,
            "vacation_end": dt_util.as_local(end) if end else None,
        }
```

- [ ] **Step 4: Run the tests**

Run: full suite.
Expected: all pass.

- [ ] **Step 5: Lint and commit**

```bash
git add custom_components/devireg/climate.py tests/test_vacation_actions.py
git -c core.fsmonitor=false commit -m "Show the vacation period on the climate entity

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 5: The `set_vacation` and `cancel_vacation` actions

**Files:**
- Create: `custom_components/devireg/services.py`, `custom_components/devireg/services.yaml`,
  `custom_components/devireg/icons.json`
- Modify: `custom_components/devireg/__init__.py`, `translations/en.json`, `translations/fr.json`
- Modify: `tests/test_vacation_actions.py`

- [ ] **Step 1: Write the failing tests**

Append to `tests/test_vacation_actions.py` (imports to merge at the top: `import asyncio`;
`from homeassistant.config_entries import ConfigEntryState`;
`from pytest_homeassistant_custom_component.common import MockConfigEntry`;
`from homeassistant.exceptions import HomeAssistantError, ServiceValidationError`;
`from homeassistant.helpers import device_registry as dr`; `import pytest`;
`from custom_components.devireg import api, dominion`;
`from custom_components.devireg.const import DOMAIN`; `from .test_climate import _writes`):

```python
def _planned(start: datetime, end: datetime) -> bytes:
    return dominion.write_away(start, end) + dominion.write_bool(
        Code.SCHEDULER_AWAY_ISPLANNED, True
    )


async def _call(hass: HomeAssistant, action: str, data: dict) -> None:
    await hass.services.async_call(DOMAIN, action, data, blocking=True)


async def test_without_target_every_thermostat_gets_the_vacation(
    hass: HomeAssistant, socket_enabled
) -> None:
    start, end = _soon(days=1), _soon(days=8)
    async with house_with(hass, ControlState.AT_HOME) as fake:
        await _call(hass, "set_vacation", {"start": start, "end": end})
        assert await fake.message_starting_with(_planned(start, end))


async def test_a_thermostat_not_reached_is_named_and_the_others_get_it(
    hass: HomeAssistant, socket_enabled
) -> None:
    start, end = _soon(days=1), _soon(days=8)
    async with house_with(hass, ControlState.AT_HOME, other_rooms=1) as fake:
        with pytest.raises(HomeAssistantError) as error:
            await _call(hass, "set_vacation", {"start": start, "end": end})
        assert error.value.translation_key == "vacation_not_sent"
        assert error.value.translation_placeholders == {"names": "Room 0"}
        assert await fake.message_starting_with(_planned(start, end))


async def test_a_house_not_loaded_is_named_too(hass: HomeAssistant, socket_enabled) -> None:
    """A house whose setup is retrying must not make the action succeed silently."""
    start, end = _soon(days=1), _soon(days=8)
    async with house_with(hass, ControlState.AT_HOME) as fake:
        # Added once the integration is set up, so that nothing sets it up
        MockConfigEntry(
            domain=DOMAIN,
            data={"rooms": [{"peer_id": "cd" * 32, "name": "Garage"}]},
            state=ConfigEntryState.SETUP_RETRY,
        ).add_to_hass(hass)
        with pytest.raises(HomeAssistantError) as error:
            await _call(hass, "set_vacation", {"start": start, "end": end})
        assert error.value.translation_placeholders == {"names": "Garage"}
        assert await fake.message_starting_with(_planned(start, end))


async def test_a_device_target_only_reaches_its_thermostat(
    hass: HomeAssistant, socket_enabled
) -> None:
    start, end = _soon(days=1), _soon(days=8)
    async with house_with(hass, ControlState.AT_HOME, other_rooms=1) as fake:
        device = dr.async_get(hass).async_get_device(identifiers={(DOMAIN, fake.peer_id)})
        # Room 0 is never reachable: no error means it was not targeted
        await _call(hass, "set_vacation", {"device_id": device.id, "start": start, "end": end})
        assert await fake.message_starting_with(_planned(start, end))


async def test_other_entities_in_the_target_are_ignored(
    hass: HomeAssistant, socket_enabled
) -> None:
    start, end = _soon(days=1), _soon(days=8)
    async with house_with(hass, ControlState.AT_HOME) as fake:
        await _call(
            hass,
            "set_vacation",
            {"entity_id": ["climate.bathroom", "light.kitchen"], "start": start, "end": end},
        )
        assert await fake.message_starting_with(_planned(start, end))


async def test_a_target_without_thermostat_is_refused(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.AT_HOME):
        with pytest.raises(ServiceValidationError) as error:
            await _call(hass, "set_vacation", {"entity_id": "light.kitchen", "end": _soon(days=8)})
        assert error.value.translation_key == "no_thermostat_targeted"


async def test_an_end_in_the_past_is_refused(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.AT_HOME) as fake:
        with pytest.raises(ServiceValidationError) as error:
            await _call(hass, "set_vacation", {"end": _soon(minutes=-1)})
        assert error.value.translation_key == "vacation_end_in_past"
        assert _writes(fake) == []


async def test_an_end_before_the_start_is_refused(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.AT_HOME):
        with pytest.raises(ServiceValidationError) as error:
            await _call(hass, "set_vacation", {"start": _soon(days=8), "end": _soon(days=1)})
        assert error.value.translation_key == "vacation_end_before_start"


async def test_a_start_in_the_past_becomes_now(
    hass: HomeAssistant, socket_enabled, monkeypatch
) -> None:
    # Starting now waits for the vacation state, which the fake never sends
    monkeypatch.setattr(api, "STATE_CONFIRM_TIMEOUT", 0.1)
    end = _soon(days=8)
    async with house_with(hass, ControlState.AT_HOME) as fake:
        before = dt_util.utcnow()
        await _call(hass, "set_vacation", {"start": _soon(days=-2), "end": end})
        message = await fake.message_starting_with(dominion.write(Code.SCHEDULER_AWAY, b"")[:4])
        # Prefix byte, class, code (2), length: then the 14-byte period
        start, written_end = dominion.decode_value(dominion.INTERVAL, message[5:19])
        assert abs((start - before).total_seconds()) < 2
        assert written_end == end


async def test_a_date_without_time_zone_is_read_in_home_assistant_s(
    hass: HomeAssistant, socket_enabled
) -> None:
    local = dt_util.as_local(_soon(days=8)).replace(tzinfo=None)
    start = _soon(days=1)
    async with house_with(hass, ControlState.AT_HOME) as fake:
        await _call(hass, "set_vacation", {"start": start, "end": local})
        assert await fake.message_starting_with(_planned(start, dt_util.as_utc(local)))


async def test_an_off_thermostat_is_skipped(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.OFF) as fake:
        await _call(hass, "set_vacation", {"start": _soon(days=1), "end": _soon(days=8)})
        await asyncio.sleep(0.1)
        assert _writes(fake) == []


async def test_cancel_without_target_clears_every_thermostat(
    hass: HomeAssistant, socket_enabled
) -> None:
    async with house_with(hass, ControlState.AT_HOME) as fake:
        await _call(hass, "cancel_vacation", {})
        assert await fake.message_starting_with(
            dominion.write_away_cleared()
            + dominion.write_bool(Code.SCHEDULER_AWAY_ISPLANNED, False)
        )
```

- [ ] **Step 2: Run them to see them fail**

Run: `... -m pytest -q tests/test_vacation_actions.py`
Expected: FAIL, `ServiceNotFound: Action devireg.set_vacation not found`.

- [ ] **Step 3: Create `custom_components/devireg/services.py`**

```python
"""Actions of the DEVIreg Smart integration: dated vacations.

Registered for the integration rather than per entity, so that the target is
optional: without one, every DEVIreg thermostat, as the app always applies
vacations to the whole house.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import inspect

from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    ATTR_AREA_ID,
    ATTR_DEVICE_ID,
    ATTR_ENTITY_ID,
    ATTR_FLOOR_ID,
    ATTR_LABEL_ID,
    ENTITY_MATCH_ALL,
)
from homeassistant.core import HomeAssistant, ServiceCall, callback
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv, entity_registry as er, service
from homeassistant.util import dt as dt_util
import voluptuous as vol

from .api import DeviRegError, Thermostat
from .const import CONF_NAME, CONF_PEER_ID, CONF_ROOMS, DOMAIN

SERVICE_SET_VACATION = "set_vacation"
SERVICE_CANCEL_VACATION = "cancel_vacation"
ATTR_START = "start"
ATTR_END = "end"
TARGET_FIELDS = (ATTR_ENTITY_ID, ATTR_DEVICE_ID, ATTR_AREA_ID, ATTR_FLOOR_ID, ATTR_LABEL_ID)

SET_VACATION_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_END): cv.datetime,
        vol.Optional(ATTR_START): cv.datetime,
        **cv.ENTITY_SERVICE_FIELDS,
    }
)
CANCEL_VACATION_SCHEMA = vol.Schema(cv.ENTITY_SERVICE_FIELDS)


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the actions, once for every house."""
    hass.services.async_register(
        DOMAIN, SERVICE_SET_VACATION, _set_vacation, schema=SET_VACATION_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_CANCEL_VACATION, _cancel_vacation, schema=CANCEL_VACATION_SCHEMA
    )


def _refused(key: str) -> ServiceValidationError:
    return ServiceValidationError(translation_domain=DOMAIN, translation_key=key)


async def _set_vacation(call: ServiceCall) -> None:
    # The thermostat stores dates to the second; datetimes without a time
    # zone are read in Home Assistant's
    now = dt_util.utcnow().replace(microsecond=0)
    end = dt_util.as_utc(call.data[ATTR_END]).replace(microsecond=0)
    start = (
        dt_util.as_utc(call.data[ATTR_START]).replace(microsecond=0)
        if ATTR_START in call.data
        else now
    )
    if end <= now:
        raise _refused("vacation_end_in_past")
    start = max(start, now)
    if end <= start:
        raise _refused("vacation_end_before_start")
    await _run(*await _targets(call), lambda thermostat: thermostat.set_vacation(start, end))


async def _cancel_vacation(call: ServiceCall) -> None:
    await _run(*await _targets(call), lambda thermostat: thermostat.cancel_vacation())


async def _targets(call: ServiceCall) -> tuple[list[Thermostat], list[str]]:
    """The DEVIreg thermostats in the call's target (all of them without one).

    Also the names of those targeted whose house is not loaded (setup failed
    or retrying): they cannot get the request, and must not be skipped
    silently. Houses the user disabled are left out.
    """
    hass = call.hass
    registry = er.async_get(hass)
    found: list[tuple[str | None, Thermostat | str]] = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.disabled_by is not None:
            continue
        house = entry.runtime_data.house if entry.state is ConfigEntryState.LOADED else None
        for room in entry.data[CONF_ROOMS]:
            peer_id = room[CONF_PEER_ID]
            entity_id = registry.async_get_entity_id("climate", DOMAIN, f"{peer_id}_climate")
            found.append((entity_id, house.thermostats[peer_id] if house else room[CONF_NAME]))
    if any(call.data.get(key) for key in TARGET_FIELDS) and (
        call.data.get(ATTR_ENTITY_ID) != ENTITY_MATCH_ALL
    ):
        selected = await _referenced_entity_ids(call)
        found = [(entity_id, target) for entity_id, target in found if entity_id in selected]
    if not found:
        raise _refused("no_thermostat_targeted")
    return (
        [target for _entity_id, target in found if isinstance(target, Thermostat)],
        [target for _entity_id, target in found if isinstance(target, str)],
    )


async def _referenced_entity_ids(call: ServiceCall) -> set[str]:
    """Entities named in the target, directly or through devices, areas, floors, labels."""
    if "hass" in inspect.signature(service.async_extract_entity_ids).parameters:
        # Older Home Assistant releases took hass first
        return await service.async_extract_entity_ids(call.hass, call)
    return await service.async_extract_entity_ids(call)


async def _run(
    thermostats: list[Thermostat],
    not_loaded: list[str],
    action: Callable[[Thermostat], Awaitable[object]],
) -> None:
    """Act on every thermostat; then name the ones that did not get the request."""
    results = await asyncio.gather(*(action(t) for t in thermostats), return_exceptions=True)
    failed = list(not_loaded)
    for thermostat, result in zip(thermostats, results, strict=True):
        if isinstance(result, DeviRegError):
            failed.append(thermostat.name)
        elif isinstance(result, BaseException):
            raise result
    if failed:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="vacation_not_sent",
            translation_placeholders={"names": ", ".join(failed)},
        )
```

- [ ] **Step 4: Register the actions in `__init__.py`**

Add the imports (keep Home Assistant's import order):

```python
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType
```

and `from .const import CONF_NAME, CONF_PEER_ID, CONF_PRIVATE_KEY, CONF_ROOMS, DOMAIN`, and
`from .services import async_setup_services`. After `type DeviRegConfigEntry = ...` add:

```python
# Set up from the UI only; async_setup only registers the actions
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions, shared by every house."""
    async_setup_services(hass)
    return True
```

- [ ] **Step 5: Create `custom_components/devireg/services.yaml`**

```yaml
set_vacation:
  target:
    entity:
      integration: devireg
      domain: climate
  fields:
    start:
      selector:
        datetime:
    end:
      required: true
      selector:
        datetime:
cancel_vacation:
  target:
    entity:
      integration: devireg
      domain: climate
```

- [ ] **Step 6: Create `custom_components/devireg/icons.json`**

```json
{
  "services": {
    "set_vacation": {
      "service": "mdi:airplane-takeoff"
    },
    "cancel_vacation": {
      "service": "mdi:airplane-off"
    }
  }
}
```

- [ ] **Step 7: Translations**

In `translations/en.json`, add to `"exceptions"`:

```json
    "vacation_end_in_past": {
      "message": "The end of the vacation must be in the future."
    },
    "vacation_end_before_start": {
      "message": "The end of the vacation must be after its start."
    },
    "no_thermostat_targeted": {
      "message": "The target has no DEVIreg thermostat."
    },
    "vacation_not_sent": {
      "message": "These thermostats did not get the request: {names}. The others did."
    }
```

and a top-level `"services"` section:

```json
  "services": {
    "set_vacation": {
      "name": "Set vacation",
      "description": "Plans a vacation on the thermostats: from the start to the end they heat to their vacation temperature, then return to their mode by themselves, even if Home Assistant is down. Without a target, every DEVIreg thermostat. Thermostats that are off are left off.",
      "fields": {
        "start": {
          "name": "Start",
          "description": "When the vacation starts. Now if empty or past."
        },
        "end": {
          "name": "End",
          "description": "When the thermostats return to their mode. Leave time for the floor to warm up before you arrive."
        }
      }
    },
    "cancel_vacation": {
      "name": "Cancel vacation",
      "description": "Cancels the vacation planned or under way: the thermostats return to their mode. Without a target, every DEVIreg thermostat."
    }
  }
```

In `translations/fr.json`, the same keys:

```json
    "vacation_end_in_past": {
      "message": "La fin des vacances doit être dans le futur."
    },
    "vacation_end_before_start": {
      "message": "La fin des vacances doit être après leur début."
    },
    "no_thermostat_targeted": {
      "message": "La cible ne contient aucun thermostat DEVIreg."
    },
    "vacation_not_sent": {
      "message": "Ces thermostats n'ont pas reçu la demande : {names}. Les autres l'ont reçue."
    }
```

```json
  "services": {
    "set_vacation": {
      "name": "Programmer des vacances",
      "description": "Programme des vacances sur les thermostats : du départ à la fin, ils chauffent à leur température vacances, puis reviennent seuls à leur mode, même si Home Assistant est arrêté. Sans cible, tous les thermostats DEVIreg. Les thermostats éteints restent éteints.",
      "fields": {
        "start": {
          "name": "Départ",
          "description": "Début des vacances. Maintenant si vide ou passé."
        },
        "end": {
          "name": "Fin",
          "description": "Retour des thermostats à leur mode. Prévoir le temps que le sol chauffe avant votre arrivée."
        }
      }
    },
    "cancel_vacation": {
      "name": "Annuler les vacances",
      "description": "Annule les vacances programmées ou en cours : les thermostats reviennent à leur mode. Sans cible, tous les thermostats DEVIreg."
    }
  }
```

- [ ] **Step 8: Run the tests**

Run: full suite.
Expected: all pass, including `tests/test_translations.py` (both files have the same keys) and
`tests/test_init.py`.

- [ ] **Step 9: Lint and commit**

```bash
git add custom_components/devireg/services.py custom_components/devireg/services.yaml \
  custom_components/devireg/icons.json custom_components/devireg/__init__.py \
  custom_components/devireg/translations tests/test_vacation_actions.py
git -c core.fsmonitor=false commit -m "Add the set_vacation and cancel_vacation actions

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 6: Documentation and version

**Files:**
- Modify: `README.md` (end of "Modes and presets", new section before "## Development")
- Modify: `docs/PROTOCOL.md` (the `interval` row near line 229, the `SCHEDULER_AWAY` row near
  line 489, the "Planned vacation" bullet near line 284)
- Modify: `custom_components/devireg/manifest.json`

- [ ] **Step 1: README**

Replace the bullet

```markdown
- Planned vacations (start and end dates) set in the app are followed and shown; they cannot be set
  from Home Assistant yet.
```

with

```markdown
- Planned vacations: see [Dated vacations](#dated-vacations).
```

and add before `## Development`:

````markdown
## Dated vacations

Two actions plan the thermostats' own vacation, like *Planifier la période* in the app. The
thermostats then start and end it by themselves, even if Home Assistant or the cloud is down at that
time, and return to their mode (Auto or Manual).

- `devireg.set_vacation`: `end` (required) and `start` (optional, now by default). Without a target,
  every DEVIreg thermostat, as the app does; with one, only the DEVIreg thermostats in it. A
  thermostat that is off is left off. Dates without a time zone are in Home Assistant's.
- `devireg.cancel_vacation`: cancels the vacation planned or under way. Preset *None* still ends a
  vacation under way.

The climate entity's `vacation_start` and `vacation_end` attributes show the vacation planned or
under way (an immediate vacation, preset *Vacation*, has no end), and are empty otherwise.

A floor takes hours to warm up: end the vacation before you arrive. For example, with an
`input_datetime.arrival` and an `input_number.heating_lead_hours`:

```yaml
action: devireg.set_vacation
data:
  end: >
    {{ (states('input_datetime.arrival') | as_datetime | as_local
        - timedelta(hours=states('input_number.heating_lead_hours') | float)).isoformat() }}
```
````

- [ ] **Step 2: PROTOCOL.md**

Replace the `interval` row (near line 229) with:

```markdown
| interval | 14 bytes: valid flag (1) ‖ start datetime (6) ‖ valid flag (1) ‖ end datetime (6), as the binding and this fork write it (the binding's table lists `SCHEDULER_AWAY` as 15 bytes; thermostats send 14). This fork writes the valid flag as 1 |
```

In the `SCHEDULER_AWAY` row (near line 489), change the status column `written` to
`decoded (interval), written`, and append to its notes: `; planned from Home Assistant with
devireg.set_vacation (0.1.9.0)`.

After the "Planned vacation" bullet (near line 284) add:

```markdown
- **Dated vacations from this fork** (0.1.9.0): the same writes as the app's planned vacation, dates
  in UTC. Time zone and end-of-vacation behaviour to be confirmed on hardware (see the 0.1.9.0
  pre-release checks).
```

- [ ] **Step 3: Version**

In `custom_components/devireg/manifest.json`, `"version": "0.1.8.2"` → `"version": "0.1.9.0"`.

- [ ] **Step 4: Full checks**

Run: full test suite, then ruff.
Expected: all pass, ruff clean.

- [ ] **Step 5: Commit**

```bash
git add README.md docs/PROTOCOL.md custom_components/devireg/manifest.json
git -c core.fsmonitor=false commit -m "Document dated vacations; version 0.1.9.0

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 7: Hardware check sheet (local, not committed)

**Files:**
- Modify: `/Users/julien/Projects/Home Assistant/devireg-ha/ESSAI.md` (main checkout; git-excluded,
  **never `git add` it**)

- [ ] **Step 1: Add a section at the end of `ESSAI.md`**

```markdown
## 12. Vacances datées (0.1.9.0, pré-release)

Sur Entrée, logs de debug activés pendant l'essai (`logger: logs: custom_components.devireg: debug`),
à retirer ensuite.

1. [ ] **Fuseau** : Outils de développement > Actions, `devireg.set_vacation` ciblé sur Entrée,
   départ dans 5 min, fin dans 15 min. Le thermostat passe en vacances à l'heure locale prévue
   (écran, app, preset `away` dans HA). Puis planifier une période dans l'app : les attributs
   `vacation_start` / `vacation_end` de HA montrent les mêmes heures locales. Enfin le preset
   `away` (vacances immédiates) : `vacation_start` montre-t-il l'heure du passage en vacances (le
   départ inscrit par le thermostat « ne collait pas » avec l'UTC) ?
2. [ ] **Lecture** : la période planifiée dans l'app apparaît dans HA sans recharger l'intégration
   (poussée, ou au plus tard 5 min après, à la relecture des compteurs).
3. [ ] **Fin** : à la fin de l'essai 1, le thermostat revient seul en Auto ; les attributs se vident.
   Si simple : même essai en Manuel.
4. [ ] **Départ futur pendant une dérogation ou une pause** : noter ce que fait le thermostat au
   départ.
5. [ ] **Annulation de vacances futures** : `devireg.cancel_vacation` ; plus rien dans HA ni dans
   l'app.
6. [ ] **Annulation de vacances datées en cours** : `devireg.cancel_vacation` pendant des
   vacances datées ; relever la période que le thermostat réécrit (HA ne doit rien afficher).

Octets à relever dans les logs : la période écrite par l'app (`079c720e…`), pour vérifier l'octet
de validité (1 supposé).
```

No commit (the file is git-excluded).

---

### Task 8: Push, CI, pre-release (with the user's approval)

- [ ] **Step 1: Ask the user** before pushing the branch and publishing the pre-release.

- [ ] **Step 2: Push the branch**

```bash
U="https://julienma@github.com/julienma/devireg-ha.git"
git -c credential.helper= -c credential.helper='!gh auth git-credential' -c core.fsmonitor=false \
  push "$U" dated-vacations
```

- [ ] **Step 3: Wait for CI** (`gh run list --branch dated-vacations`, then `gh run watch`):
  hassfest, tests, deprecations, hacs must be green. hassfest checks `services.yaml`, `icons.json`
  and the `services` translations; fix what it reports.

- [ ] **Step 4: Pre-release on the branch head** (`--target` needs the full SHA)

```bash
gh release create v0.1.9.0 --repo julienma/devireg-ha --prerelease \
  --target "$(git rev-parse HEAD)" --title "0.1.9.0 (pre-release)" --notes-file <notes>
```

Notes in English: the two actions, the attributes, "pre-release: time zone and end of vacation to
be confirmed on hardware".

- [ ] **Step 5: After the hardware checks** (Task 7): fix what they show, then fast-forward `main`
  to the branch, push `main`, and turn the release into a final one (`gh release edit v0.1.9.0
  --prerelease=false --latest`), or tag a 0.1.9.1 if code changed. Remove the worktree.

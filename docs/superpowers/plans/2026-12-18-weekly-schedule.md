# Weekly Schedule Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Read and edit each DEVIreg thermostat's weekly schedule from Home Assistant (sensor, `devireg.set_schedule`, bundled card) and optionally show comfort/economy as a range on the climate card, ported from upstream infestdead/devireg-ha.

**Architecture:** `schedule.py` (pure codec and time arithmetic) and the card JavaScript are copied from upstream nearly verbatim; everything else is written in this fork's style: `dominion.py` gets an array type, `api.py` reads/polls/writes the two schedule arrays, `sensor.py` gets a Schedule sensor, `services.py` gets `set_schedule` on the shared target resolution, `climate.py` gets the optional range, `config_flow.py` an options flow. Spec: `docs/superpowers/specs/2026-12-18-weekly-schedule-design.md`.

**Tech Stack:** Python 3.14, Home Assistant custom integration (2026.10 in the dev venv), pytest with pytest-homeassistant-custom-component, a fake SDG grid (`tests/fake_sdg.py`), vanilla JS web component for the card.

---

## Ground rules (read first)

- Work in a git worktree on a new branch `weekly-schedule` (superpowers:using-git-worktrees), at
  `.worktrees/weekly-schedule` under the repository root `/Users/julien/Projects/Home Assistant/devireg-ha`.
- Commands, from the worktree root:
  - tests: `"/Users/julien/Projects/Home Assistant/devireg-ha/.venv/bin/python" -m pytest -q`
  - lint: `"/Users/julien/Projects/Home Assistant/devireg-ha/.venv/bin/ruff" check .`
  - git: always `git -c core.fsmonitor=false …`
- Upstream is fetched as `refs/upstream/main` in the main repository (shared by worktrees). If
  missing: `git -c credential.helper= -c credential.helper='!gh auth git-credential' -c core.fsmonitor=false fetch -q https://julienma@github.com/infestdead/devireg-ha.git '+refs/heads/*:refs/upstream/*' --no-tags`
- Commit messages end with `Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>`. Name the
  upstream commits a task ports in its commit message.
- Never `rm -rf` (use `trash`). Never commit `ESSAI.md`, `devireg-ha-plan.md`, `LOCAL-CONTROL.md`,
  `ETUDE-OPENSDG.md`, `spike-logs/`, `devi_config.json`.
- Do not push or publish anything: the controller does it after asking the user.
- Wire format reminder: an incoming packet is `class, code (2 bytes LE), length, payload`
  (`tests/test_protocol.py::_packet`); an outgoing write is `00` + that; a read request is `01` +
  header with an empty payload. Arrays carry their own length as the payload's first byte.

## File map

| File | Change |
|---|---|
| `custom_components/devireg/dominion.py` | `SCHEDULER_WEEK`, `SCHEDULER_WEEK_2` codes; `ARRAY` kind; `write_array` |
| `custom_components/devireg/schedule.py` | new, copied from upstream |
| `custom_components/devireg/api.py` | `Thermostat.schedule`, `Thermostat.set_schedule`, schedule in `COUNTERS` poll |
| `custom_components/devireg/sensor.py` | `DeviRegScheduleSensor` |
| `custom_components/devireg/services.py` | `set_schedule`; target resolution by any entity of a thermostat; `_run` error key |
| `custom_components/devireg/services.yaml` | `set_schedule` |
| `custom_components/devireg/frontend/devireg-schedule-card.js` | new, upstream's + French strings |
| `custom_components/devireg/__init__.py` | serve and load the card; reload on option change |
| `custom_components/devireg/manifest.json` | `after_dependencies`; version |
| `custom_components/devireg/const.py` | `CONF_SCHEDULE_RANGE` |
| `custom_components/devireg/config_flow.py` | options flow |
| `custom_components/devireg/climate.py` | optional comfort/economy range |
| `custom_components/devireg/translations/en.json`, `fr.json` | sensor, action, errors, options |
| `tests/test_schedule.py` | new: codec, api, sensor, action, card |
| `tests/test_schedule_range.py` | new: range option |
| `tests/test_climate.py` | `house_with` takes `options` |
| `README.md`, `docs/PROTOCOL.md` | documentation |

---

### Task 1: Array type and schedule codes in `dominion.py`

**Files:**
- Modify: `custom_components/devireg/dominion.py`
- Test: `tests/test_schedule.py` (create)

- [ ] **Step 1: Write the failing tests**

Create `tests/test_schedule.py`:

```python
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
```

- [ ] **Step 2: Run them, expect failure**

Run: `… -m pytest -q tests/test_schedule.py`
Expected: FAIL (`Code` has no `SCHEDULER_WEEK`).

- [ ] **Step 3: Implement**

In `dominion.py`, in `class Code`, after `SCHEDULER_AWAY = 29340`:

```python
    # Weekly schedule: comfort periods 1-2, then 3-5, of each day (see schedule.py)
    SCHEDULER_WEEK = 29341
    SCHEDULER_WEEK_2 = 29342
```

After the `INTERVAL` / `DATE_SIZE` / `PERIOD_SIZE` block:

```python
# An array: its length, then that many bytes (the weekly schedule)
ARRAY = "array"
```

In `CODE_INFO`, after the `SCHEDULER_AWAY` line:

```python
    Code.SCHEDULER_WEEK: (MsgClass.DOMINION_SCHEDULER, ARRAY),
    Code.SCHEDULER_WEEK_2: (MsgClass.DOMINION_SCHEDULER, ARRAY),
```

In `decode_value`, before `if kind == WIZARD:`:

```python
    if kind == ARRAY:
        # Another length would be read misaligned
        if not payload or payload[0] != len(payload) - 1:
            raise ValueError("Unexpected array layout")
        return bytes(payload[1:])
```

After `write_byte`:

```python
def write_array(code: Code, data: bytes) -> bytes:
    """Set an array value: its length, then its bytes, as the thermostat sends it."""
    return write(code, bytes([len(data)]) + data)
```

- [ ] **Step 4: Run the tests, expect PASS**

Run: `… -m pytest -q tests/test_schedule.py tests/test_protocol.py`

- [ ] **Step 5: Commit**

```bash
git -c core.fsmonitor=false add custom_components/devireg/dominion.py tests/test_schedule.py
git -c core.fsmonitor=false commit -m "Decode the weekly schedule arrays

Ported from infestdead/devireg-ha ca84c5e, with the length checked.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 2: `schedule.py` from upstream

**Files:**
- Create: `custom_components/devireg/schedule.py` (copied)
- Test: `tests/test_schedule.py`

- [ ] **Step 1: Copy the module**

```bash
git -c core.fsmonitor=false show refs/upstream/main:custom_components/devireg/schedule.py > custom_components/devireg/schedule.py
```

Do not edit it (later syncs with upstream stay a plain copy). It provides: `DAYS`, `PERIODS_PER_DAY`,
`Week` (`dict[str, list[tuple[int, int]]]`, minutes since midnight), `decode_time`, `encode_time`,
`decode_week(week_1, week_2)`, `encode_week(week) -> (week_1, week_2)`, `parse_time("06:30")`,
`format_time`, `validate_day(day, periods)` (raises `ValueError` with an English message),
`week_to_attribute(week)`, `in_comfort(week, when)`, `next_change(week, when)`.

- [ ] **Step 2: Add the tests** (append to `tests/test_schedule.py`; add the imports at the top)

```python
from datetime import datetime
from zoneinfo import ZoneInfo

from custom_components.devireg import schedule

PARIS = ZoneInfo("Europe/Paris")


def test_the_house_s_schedules_decode() -> None:
    entree = schedule.week_to_attribute(schedule.decode_week(ENTREE_WEEK_1, EMPTY_WEEK_2))
    assert entree["mon"] == [["04:30", "08:00"], ["16:30", "23:00"]]
    assert entree["wed"] == [["04:30", "08:30"], ["16:30", "23:00"]]
    assert entree["sat"] == entree["sun"] == [["07:00", "23:00"]]
    sdb = schedule.week_to_attribute(schedule.decode_week(SDB_WEEK_1, EMPTY_WEEK_2))
    assert sdb["fri"] == [["06:30", "08:00"], ["17:30", "21:30"]]
    assert sdb["sun"] == [["07:00", "10:00"], ["17:30", "21:30"]]
    assert schedule.decode_week(EMPTY_WEEK_1, EMPTY_WEEK_2) == {day: [] for day in schedule.DAYS}


def test_the_house_s_schedules_encode_back_to_the_same_bytes() -> None:
    for week_1 in (ENTREE_WEEK_1, SDB_WEEK_1, EMPTY_WEEK_1):
        assert schedule.encode_week(schedule.decode_week(week_1, EMPTY_WEEK_2)) == (week_1, EMPTY_WEEK_2)


def test_five_periods_fill_both_arrays() -> None:
    day = [(0, 60), (120, 180), (240, 300), (360, 420), (1380, 1440)]
    week_1, week_2 = schedule.encode_week({"mon": day})
    assert len(week_1) == 28 and len(week_2) == 42
    assert schedule.decode_week(week_1, week_2)["mon"] == day


@pytest.mark.parametrize(
    "periods",
    [
        [(0, 60)] * 6,  # six periods
        [(120, 60)],  # end before start
        [(0, 120), (60, 180)],  # overlap
    ],
)
def test_a_day_that_cannot_be_stored_is_refused(periods) -> None:
    with pytest.raises(ValueError):
        schedule.validate_day("mon", periods)


@pytest.mark.parametrize("text", ["06:10", "25:00", "24:15", "six"])
def test_a_time_off_the_quarter_hour_is_refused(text) -> None:
    with pytest.raises(ValueError):
        schedule.parse_time(text)


def _entree() -> schedule.Week:
    return schedule.decode_week(ENTREE_WEEK_1, EMPTY_WEEK_2)


def test_next_change_within_the_day() -> None:
    # Thursday 2026-12-17, 10:00: economy until 16:30
    when = datetime(2026, 12, 17, 10, 0, tzinfo=PARIS)
    assert not schedule.in_comfort(_entree(), when)
    assert schedule.next_change(_entree(), when) == datetime(2026, 12, 17, 16, 30, tzinfo=PARIS)


def test_next_change_over_the_week_end() -> None:
    # Sunday 2026-12-20, 23:30: economy until Monday 04:30
    when = datetime(2026, 12, 20, 23, 30, tzinfo=PARIS)
    assert schedule.next_change(_entree(), when) == datetime(2026, 12, 21, 4, 30, tzinfo=PARIS)


def test_an_empty_week_never_changes() -> None:
    empty = schedule.decode_week(EMPTY_WEEK_1, EMPTY_WEEK_2)
    assert schedule.next_change(empty, datetime(2026, 12, 17, 10, 0, tzinfo=PARIS)) is None


def test_next_change_keeps_the_wall_clock_over_daylight_saving() -> None:
    # Saturday 2027-03-27 23:00, the night clocks go forward: Sunday's 07:00 stays 07:00
    when = datetime(2027, 3, 27, 23, 0, tzinfo=PARIS)
    change = schedule.next_change(_entree(), when)
    assert (change.day, change.hour, change.minute) == (28, 7, 0)
```

- [ ] **Step 3: Run, expect PASS** (the module is upstream's, already tested there)

Run: `… -m pytest -q tests/test_schedule.py`
If `test_next_change_keeps_the_wall_clock_over_daylight_saving` fails, do not edit `schedule.py`:
report the failure to the controller (it is an upstream bug to decide on).

- [ ] **Step 4: Commit**

```bash
git -c core.fsmonitor=false add custom_components/devireg/schedule.py tests/test_schedule.py
git -c core.fsmonitor=false commit -m "Add the weekly schedule codec from upstream

Copied unchanged from infestdead/devireg-ha (ca84c5e), tested on the
schedules read from the house.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 3: Read, poll and write the schedule in `api.py`

**Files:**
- Modify: `custom_components/devireg/api.py`
- Test: `tests/test_schedule.py`

- [ ] **Step 1: Write the failing tests** (append; add imports at the top)

```python
import asyncio

from custom_components.devireg import api
from custom_components.devireg.api import DeviRegHouse, Room
from custom_components.devireg.sdg import generate_private_key

from .fake_sdg import FakeGrid, FakeThermostat


async def _house(thermostat: FakeThermostat):
    grid = FakeGrid(thermostat)
    house = DeviRegHouse(
        generate_private_key().hex(), [Room(thermostat.peer_id, "Bathroom")], await grid.start()
    )
    await house.start()
    return house, grid, house.thermostats[thermostat.peer_id]


async def _until(predicate) -> None:
    async with asyncio.timeout(5):
        while not predicate():
            await asyncio.sleep(0.02)


async def test_the_schedule_is_known_once_both_arrays_arrive(socket_enabled) -> None:
    fake = FakeThermostat(_packet(Code.SCHEDULER_CONTROL_INFO, b"\x02") + _week_packets(ENTREE_WEEK_1))
    house, grid, thermostat = await _house(fake)
    try:
        await _until(lambda: thermostat.schedule is not None)
        assert thermostat.schedule["mon"] == [(270, 480), (990, 1380)]
    finally:
        await house.stop()
        await grid.stop()


async def test_the_schedule_is_polled_with_the_counters(socket_enabled, monkeypatch) -> None:
    monkeypatch.setattr(api, "COUNTERS_INTERVAL", 0.1)
    fake = FakeThermostat(b"")
    house, grid, _thermostat = await _house(fake)
    asks = dominion.read_request(Code.SCHEDULER_WEEK) + dominion.read_request(Code.SCHEDULER_WEEK_2)
    try:
        await _until(lambda: sum(asks in m for m in fake.received) >= 2)
    finally:
        await house.stop()
        await grid.stop()


async def test_set_schedule_writes_both_arrays_then_reads_them_back(socket_enabled) -> None:
    fake = FakeThermostat(_packet(Code.SCHEDULER_CONTROL_INFO, b"\x02") + _week_packets(EMPTY_WEEK_1))
    house, grid, thermostat = await _house(fake)
    try:
        await _until(lambda: thermostat.schedule is not None and thermostat.connected)
        week = schedule.decode_week(ENTREE_WEEK_1, EMPTY_WEEK_2)
        await thermostat.set_schedule(week)
        write = dominion.write_array(Code.SCHEDULER_WEEK, ENTREE_WEEK_1) + dominion.write_array(
            Code.SCHEDULER_WEEK_2, EMPTY_WEEK_2
        )
        assert await fake.message_starting_with(write) == write + dominion.read_request(
            Code.SCHEDULER_WEEK
        ) + dominion.read_request(Code.SCHEDULER_WEEK_2)
    finally:
        await house.stop()
        await grid.stop()
```

- [ ] **Step 2: Run, expect FAIL** (`Thermostat` has no `schedule`)

Run: `… -m pytest -q tests/test_schedule.py`

- [ ] **Step 3: Implement**

In `api.py`, import the module: change `from . import dominion` (top of file) to `from . import dominion, schedule`.
Check first that no local variable named `schedule` shadows it inside `api.py`
(`grep -n "schedule =" custom_components/devireg/api.py`); rename any such local if found.

In `COUNTERS`, after `Code.SCHEDULER_AWAY_ISPLANNED,`:

```python
    # The weekly schedule: the thermostat does not push it when the app changes it
    Code.SCHEDULER_WEEK,
    Code.SCHEDULER_WEEK_2,
```

Under `COUNTERS`, add:

```python
SCHEDULE_ARRAYS = (Code.SCHEDULER_WEEK, Code.SCHEDULER_WEEK_2)
SCHEDULE_SIZES = {Code.SCHEDULER_WEEK: 7 * 4, Code.SCHEDULER_WEEK_2: 7 * 6}
```

In `class Thermostat`, after the `schedule_period` property:

```python
    @property
    def schedule(self) -> schedule.Week | None:
        """The weekly comfort periods, once both arrays have been received."""
        arrays = [self.values.get(code) for code in SCHEDULE_ARRAYS]
        if any(
            array is None or len(array) != SCHEDULE_SIZES[code]
            for code, array in zip(SCHEDULE_ARRAYS, arrays, strict=True)
        ):
            return None
        return schedule.decode_week(*arrays)
```

In the commands section, after `cancel_vacation`:

```python
    async def set_schedule(self, week: schedule.Week) -> None:
        """Replace the weekly schedule; each day must pass schedule.validate_day."""
        week_1, week_2 = schedule.encode_week(week)
        await self._send(
            dominion.write_array(Code.SCHEDULER_WEEK, week_1)
            + dominion.write_array(Code.SCHEDULER_WEEK_2, week_2),
            SCHEDULE_ARRAYS,
        )
```

- [ ] **Step 4: Run, expect PASS; then the whole suite**

Run: `… -m pytest -q` (all green; `tests/test_counters.py` still passes: it only checks its three codes are in a message).

- [ ] **Step 5: Commit**

```bash
git -c core.fsmonitor=false add custom_components/devireg/api.py tests/test_schedule.py
git -c core.fsmonitor=false commit -m "Read, poll and write the weekly schedule

Polled every 5 minutes with the counters: the thermostat does not push
it when the app changes it. Ported from infestdead/devireg-ha ca84c5e.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 4: Schedule sensor

**Files:**
- Modify: `custom_components/devireg/sensor.py`, `translations/en.json`, `translations/fr.json`
- Test: `tests/test_schedule.py`

- [ ] **Step 1: Write the failing tests** (append; add imports)

```python
from homeassistant.core import HomeAssistant
from homeassistant.util import dt as dt_util

from custom_components.devireg.dominion import ControlState

from .test_climate import house_with


async def test_the_schedule_sensor_shows_the_week(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.AT_HOME, _week_packets(ENTREE_WEEK_1)):
        async with asyncio.timeout(5):
            while (s := hass.states.get("sensor.bathroom_schedule")) is None or s.state == "unavailable":
                await hass.async_block_till_done()
                await asyncio.sleep(0.02)
        expected = "comfort" if schedule.in_comfort(_entree(), dt_util.now()) else "economy"
        assert s.state == expected
        assert s.attributes["schedule"]["mon"] == [["04:30", "08:00"], ["16:30", "23:00"]]
        assert s.attributes["next_change"] == schedule.next_change(_entree(), dt_util.now()).isoformat()


async def test_the_schedule_sensor_waits_for_the_schedule(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.AT_HOME):
        await hass.async_block_till_done()
        assert hass.states.get("sensor.bathroom_schedule").state == "unavailable"
```

(`next_change` is computed with `dt_util.now()` twice; if the test runs across a quarter-hour edge it
could differ: acceptable, as upstream's test does the same.)

- [ ] **Step 2: Run, expect FAIL** (no `sensor.bathroom_schedule`)

- [ ] **Step 3: Implement**

In `sensor.py`, add imports:

```python
from datetime import datetime
from typing import Any

from homeassistant.core import CALLBACK_TYPE, callback
from homeassistant.helpers.event import async_track_point_in_time
from homeassistant.util import dt as dt_util

from . import schedule
```

(`HomeAssistant` is already imported from `homeassistant.core`: merge into one import line.)

In `async_setup_entry`, replace the `async_add_entities(...)` call with:

```python
    async_add_entities(
        [
            *(
                DeviRegSensor(coordinator, peer_id, description)
                for peer_id in all_thermostats(coordinator)
                for description in SENSORS
            ),
            *(DeviRegScheduleSensor(coordinator, peer_id) for peer_id in all_thermostats(coordinator)),
        ]
    )
```

At the end of the file:

```python
class DeviRegScheduleSensor(DeviRegEntity, SensorEntity):
    """The period the weekly schedule is in now: comfort or economy.

    The schedule, not what the thermostat does (an override, a vacation or a
    pause do not change it; the climate entity's schedule_period does). The
    whole week is in the "schedule" attribute, in the format of the
    devireg.set_schedule action, so an automation can save and restore it.
    """

    _attr_translation_key = "schedule"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_options = ["comfort", "economy"]

    def __init__(self, coordinator: DeviRegCoordinator, peer_id: str) -> None:
        super().__init__(coordinator, peer_id, "schedule")
        self._unsub_timer: CALLBACK_TYPE | None = None

    @property
    def available(self) -> bool:
        return super().available and self.thermostat.schedule is not None

    @property
    def native_value(self) -> str | None:
        week = self.thermostat.schedule
        if week is None:
            return None
        return "comfort" if schedule.in_comfort(week, dt_util.now()) else "economy"

    @property
    def extra_state_attributes(self) -> dict[str, Any] | None:
        week = self.thermostat.schedule
        if week is None:
            return None
        change = schedule.next_change(week, dt_util.now())
        return {
            "schedule": schedule.week_to_attribute(week),
            "next_change": change.isoformat() if change else None,
        }

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        self._plan_update()
        self.async_on_remove(self._cancel_timer)

    @callback
    def _handle_coordinator_update(self) -> None:
        if self.coordinator.updated_peer in (None, self._peer_id):
            self._plan_update()
        super()._handle_coordinator_update()

    @callback
    def _cancel_timer(self) -> None:
        if self._unsub_timer:
            self._unsub_timer()
            self._unsub_timer = None

    @callback
    def _plan_update(self) -> None:
        """Write the state again at the next comfort/economy change."""
        self._cancel_timer()
        week = self.thermostat.schedule
        change = schedule.next_change(week, dt_util.now()) if week else None
        if change is not None:
            self._unsub_timer = async_track_point_in_time(self.hass, self._at_change, change)

    @callback
    def _at_change(self, _now: datetime) -> None:
        self._unsub_timer = None
        self._plan_update()
        self.async_write_ha_state()
```

Translations: in `translations/en.json`, under `entity.sensor`, add:

```json
      "schedule": {
        "name": "Schedule",
        "state": {
          "comfort": "Comfort",
          "economy": "Economy"
        },
        "state_attributes": {
          "schedule": { "name": "Week" },
          "next_change": { "name": "Next change" }
        }
      }
```

In `translations/fr.json`, same place:

```json
      "schedule": {
        "name": "Programme",
        "state": {
          "comfort": "Confort",
          "economy": "Éco"
        },
        "state_attributes": {
          "schedule": { "name": "Semaine" },
          "next_change": { "name": "Prochain changement" }
        }
      }
```

- [ ] **Step 4: Run, expect PASS** (`… -m pytest -q tests/test_schedule.py tests/test_translations.py`)

- [ ] **Step 5: Commit**

```bash
git -c core.fsmonitor=false add custom_components/devireg/sensor.py custom_components/devireg/translations tests/test_schedule.py
git -c core.fsmonitor=false commit -m "Add the Schedule sensor

Comfort or economy by the weekly schedule, the next change, and the
week in the format of set_schedule. Ported from infestdead/devireg-ha
ca84c5e.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 5: `devireg.set_schedule`

**Files:**
- Modify: `custom_components/devireg/services.py`, `services.yaml`, `translations/en.json`, `translations/fr.json`
- Test: `tests/test_schedule.py`

- [ ] **Step 1: Write the failing tests** (append; add imports)

```python
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError

from custom_components.devireg.const import DOMAIN

from .test_climate import _writes


async def _set_schedule(hass: HomeAssistant, data: dict) -> None:
    await hass.services.async_call(DOMAIN, "set_schedule", data, blocking=True)


def _wait_for_schedule(hass: HomeAssistant):
    async def wait() -> None:
        async with asyncio.timeout(5):
            while (s := hass.states.get("sensor.bathroom_schedule")) is None or s.state == "unavailable":
                await hass.async_block_till_done()
                await asyncio.sleep(0.02)

    return wait()


async def test_set_schedule_changes_only_the_days_given(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.AT_HOME, _week_packets(ENTREE_WEEK_1)) as fake:
        await _wait_for_schedule(hass)
        await _set_schedule(
            hass, {"entity_id": "climate.bathroom", "schedule": {"monday": [["06:00", "08:00"]], "sun": []}}
        )
        expected = dict(_entree(), mon=[(360, 480)], sun=[])
        week_1, week_2 = schedule.encode_week(expected)
        write = dominion.write_array(Code.SCHEDULER_WEEK, week_1) + dominion.write_array(
            Code.SCHEDULER_WEEK_2, week_2
        )
        assert await fake.message_starting_with(write)


async def test_the_card_s_target_the_schedule_sensor_works(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.AT_HOME, _week_packets(EMPTY_WEEK_1)) as fake:
        await _wait_for_schedule(hass)
        await _set_schedule(
            hass, {"entity_id": ["sensor.bathroom_schedule"], "schedule": {"mon": [["06:00", "07:00"]]}}
        )
        week_1, _ = schedule.encode_week({"mon": [(360, 420)]})
        assert await fake.message_starting_with(dominion.write_array(Code.SCHEDULER_WEEK, week_1))


async def test_set_schedule_needs_a_target(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.AT_HOME, _week_packets(ENTREE_WEEK_1)) as fake:
        await _wait_for_schedule(hass)
        with pytest.raises(ServiceValidationError) as error:
            await _set_schedule(hass, {"schedule": {"mon": []}})
        assert error.value.translation_key == "schedule_needs_target"
        await asyncio.sleep(0.1)
        assert _writes(fake) == []


@pytest.mark.parametrize(
    "days",
    [
        {"mon": [["06:10", "08:00"]]},
        {"mon": [["08:00", "06:00"]]},
        {"mon": [["06:00", "09:00"], ["08:00", "10:00"]]},
        {"funday": []},
    ],
)
async def test_an_invalid_schedule_writes_nothing(hass: HomeAssistant, socket_enabled, days) -> None:
    async with house_with(hass, ControlState.AT_HOME, _week_packets(ENTREE_WEEK_1)) as fake:
        await _wait_for_schedule(hass)
        with pytest.raises(ServiceValidationError) as error:
            await _set_schedule(hass, {"entity_id": "climate.bathroom", "schedule": days})
        assert error.value.translation_key == "invalid_schedule"
        await asyncio.sleep(0.1)
        assert _writes(fake) == []


async def test_a_schedule_not_received_yet_writes_nothing(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.AT_HOME) as fake:
        with pytest.raises(ServiceValidationError) as error:
            await _set_schedule(hass, {"entity_id": "climate.bathroom", "schedule": {"mon": []}})
        assert error.value.translation_key == "schedule_not_received"
        assert error.value.translation_placeholders == {"names": "Bathroom"}
        await asyncio.sleep(0.1)
        assert _writes(fake) == []


async def test_a_thermostat_that_did_not_get_it_is_named(
    hass: HomeAssistant, socket_enabled, monkeypatch
) -> None:
    async with house_with(hass, ControlState.AT_HOME, _week_packets(ENTREE_WEEK_1)):
        await _wait_for_schedule(hass)
        thermostat = hass.config_entries.async_entries(DOMAIN)[0].runtime_data.house.thermostats

        async def fail(_week) -> None:
            raise api.DeviRegError("lost")

        (only,) = thermostat.values()
        monkeypatch.setattr(only, "set_schedule", fail)
        with pytest.raises(HomeAssistantError) as error:
            await _set_schedule(hass, {"entity_id": "climate.bathroom", "schedule": {"mon": []}})
        assert error.value.translation_key == "schedule_not_sent"
        assert error.value.translation_placeholders == {"names": "Bathroom"}
```

- [ ] **Step 2: Run, expect FAIL** (action not registered)

- [ ] **Step 3: Implement in `services.py`**

Update the module docstring's first line to: `"""Actions of the DEVIreg Smart integration: dated vacations and the weekly schedule.`
and add a sentence: `The weekly schedule always needs a target.`

Imports: add `from typing import Any` and change `from .api import DeviRegError, Thermostat` to
`from . import schedule` + `from .api import DeviRegError, Thermostat`.

Constants and schema, after `CANCEL_VACATION_SCHEMA`:

```python
SERVICE_SET_SCHEDULE = "set_schedule"
ATTR_SCHEDULE = "schedule"
SET_SCHEDULE_SCHEMA = vol.Schema({vol.Required(ATTR_SCHEDULE): dict, **cv.ENTITY_SERVICE_FIELDS})

_FULL_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_DAY_NAMES = {**{day: day for day in schedule.DAYS}, **dict(zip(_FULL_DAYS, schedule.DAYS, strict=True))}
```

Register it in `async_setup_services`:

```python
    hass.services.async_register(
        DOMAIN, SERVICE_SET_SCHEDULE, _set_schedule, schema=SET_SCHEDULE_SCHEMA
    )
```

Parsing (from upstream's `services.py`, 1af6f9a), after `_cancel_vacation`:

```python
def _parse_periods(day: str, value: Any) -> list[tuple[int, int]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{day}: expected a list of periods")
    periods = []
    for item in value:
        if isinstance(item, dict):
            start, end = item.get("start"), item.get("end")
        elif isinstance(item, (list, tuple)) and len(item) == 2:
            start, end = item
        else:
            raise ValueError(f"{day}: a period is [start, end] or {{start, end}}")
        periods.append((schedule.parse_time(start), schedule.parse_time(end)))
    return schedule.validate_day(day, periods)


def parse_schedule(data: dict[str, Any]) -> dict[str, list[tuple[int, int]]]:
    """The days given in the action, validated; days left out are not included."""
    days: dict[str, list[tuple[int, int]]] = {}
    for name, value in data.items():
        day = _DAY_NAMES.get(str(name).strip().lower())
        if day is None:
            raise ValueError(f"Unknown day '{name}'")
        days[day] = _parse_periods(day, value)
    return days


async def _set_schedule(call: ServiceCall) -> None:
    # Rewriting every room's schedule by accident must not be possible
    if not any(key in call.data for key in TARGET_FIELDS):
        raise _refused("schedule_needs_target")
    try:
        days = parse_schedule(call.data[ATTR_SCHEDULE])
    except ValueError as err:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="invalid_schedule",
            translation_placeholders={"error": str(err)},
        ) from err
    thermostats, not_loaded = await _targets(call)
    # The days left out come from each thermostat's own schedule
    missing = not_loaded + [t.name for t in thermostats if t.schedule is None]
    if missing:
        raise ServiceValidationError(
            translation_domain=DOMAIN,
            translation_key="schedule_not_received",
            translation_placeholders={"names": ", ".join(missing)},
        )
    await _run(
        thermostats,
        [],
        lambda thermostat: thermostat.set_schedule(
            {day: days.get(day, thermostat.schedule[day]) for day in schedule.DAYS}
        ),
        "schedule_not_sent",
    )
```

Target resolution by any entity of a thermostat. In `_targets`, replace the loop that builds
`found` and the filter with:

```python
    found: list[tuple[set[str], Thermostat | str]] = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.disabled_by is not None:
            continue
        house = entry.runtime_data.house if entry.state is ConfigEntryState.LOADED else None
        # Any entity of a thermostat selects it: the schedule card targets
        # the Schedule sensors (unique IDs are "<peer_id>_<key>")
        entities: dict[str, set[str]] = {}
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
            entities.setdefault(entity.unique_id.split("_", 1)[0], set()).add(entity.entity_id)
        for room in entry.data[CONF_ROOMS]:
            peer_id = room[CONF_PEER_ID]
            thermostat = house.thermostats.get(peer_id) if house else None
            found.append((entities.get(peer_id, set()), thermostat or room[CONF_NAME]))
    # By presence, not truthiness: an empty target selects nothing, not the house
    if any(key in call.data for key in TARGET_FIELDS) and (
        call.data.get(ATTR_ENTITY_ID) != ENTITY_MATCH_ALL
    ):
        selected = await _referenced_entity_ids(call)
        found = [(ids, target) for ids, target in found if ids & selected]
    if not found:
        raise _refused("no_thermostat_targeted")
    return (
        [target for _ids, target in found if isinstance(target, Thermostat)],
        [target for _ids, target in found if isinstance(target, str)],
    )
```

Update the `_targets` docstring's first line to: `"""The DEVIreg thermostats in the call's target (all of them without one), by any of their entities.`

`_run` takes the error key: change its signature to

```python
async def _run(
    thermostats: list[Thermostat],
    not_loaded: list[str],
    action: Callable[[Thermostat], Awaitable[object]],
    error_key: str = "vacation_not_sent",
) -> None:
```

and use `translation_key=error_key` in its `HomeAssistantError`.

`services.yaml`, append:

```yaml
set_schedule:
  target:
    entity:
      integration: devireg
      domain: climate
  fields:
    schedule:
      required: true
      example: '{"mon": [["06:00", "08:30"], ["17:00", "22:00"]], "sat": [], "sun": [["08:00", "23:00"]]}'
      selector:
        object:
```

Translations, `en.json`: under `services`:

```json
    "set_schedule": {
      "name": "Set schedule",
      "description": "Changes the comfort periods of the weekly schedule of the targeted thermostats (a target is required). Days left out stay as they are; an empty list leaves a day at economy.",
      "fields": {
        "schedule": {
          "name": "Schedule",
          "description": "Days (mon … sun) with up to 5 comfort periods each, [start, end], on the quarter hour; 24:00 ends a day. The Schedule sensor's week attribute has this format."
        }
      }
    }
```

under `exceptions`:

```json
    "schedule_needs_target": { "message": "Choose the thermostats whose schedule to change: this action needs a target." },
    "invalid_schedule": { "message": "This schedule cannot be stored: {error}." },
    "schedule_not_received": { "message": "The schedule of these thermostats has not been received yet, nothing was changed: {names}." },
    "schedule_not_sent": { "message": "These thermostats did not get the schedule: {names}." }
```

`fr.json`: under `services`:

```json
    "set_schedule": {
      "name": "Modifier le programme",
      "description": "Modifie les périodes de confort du programme hebdomadaire des thermostats ciblés (une cible est obligatoire). Les jours non donnés restent tels quels ; une liste vide laisse un jour en éco.",
      "fields": {
        "schedule": {
          "name": "Programme",
          "description": "Jours (mon … sun) avec jusqu'à 5 périodes de confort chacun, [début, fin], au quart d'heure ; 24:00 termine une journée. L'attribut semaine du capteur Programme a ce format."
        }
      }
    }
```

under `exceptions`:

```json
    "schedule_needs_target": { "message": "Choisissez les thermostats dont modifier le programme : cette action exige une cible." },
    "invalid_schedule": { "message": "Ce programme ne peut pas être enregistré : {error}." },
    "schedule_not_received": { "message": "Le programme de ces thermostats n'a pas encore été reçu, rien n'a été modifié : {names}." },
    "schedule_not_sent": { "message": "Ces thermostats n'ont pas reçu le programme : {names}." }
```

Keep the existing JSON formatting style of each file (2-space indent, one key per line).

- [ ] **Step 4: Run, expect PASS; then the whole suite** (`… -m pytest -q`; the vacation target tests must still pass)

- [ ] **Step 5: Commit**

```bash
git -c core.fsmonitor=false add custom_components/devireg/services.py custom_components/devireg/services.yaml custom_components/devireg/translations tests/test_schedule.py
git -c core.fsmonitor=false commit -m "Add devireg.set_schedule

A target is required; days left out stay as they are; nothing is
written if a targeted thermostat's schedule is not known yet. Any
entity of a thermostat selects it, as the card targets the Schedule
sensors. Ported from infestdead/devireg-ha ca84c5e and f39154b.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 6: The schedule card, in English and French

**Files:**
- Create: `custom_components/devireg/frontend/devireg-schedule-card.js`
- Modify: `custom_components/devireg/__init__.py`, `custom_components/devireg/manifest.json`
- Test: `tests/test_schedule.py`

- [ ] **Step 1: Copy upstream's card**

```bash
mkdir -p custom_components/devireg/frontend
git -c core.fsmonitor=false show refs/upstream/main:custom_components/devireg/frontend/devireg-schedule-card.js > custom_components/devireg/frontend/devireg-schedule-card.js
git -c core.fsmonitor=false add custom_components/devireg/frontend/devireg-schedule-card.js
git -c core.fsmonitor=false commit -m "Add the schedule card from upstream

Copied unchanged from infestdead/devireg-ha 1af6f9a.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

(A separate commit, so the French strings show as their own diff for later syncs.)

- [ ] **Step 2: Translate the card**

Replace upstream's `DAY_LABELS` constant (line ~21–23) with a strings table and a lookup, kept
together at the top of the file:

```js
const STRINGS = {
  en: {
    days: { mon: "Mon", tue: "Tue", wed: "Wed", thu: "Thu", fri: "Fri", sat: "Sat", sun: "Sun" },
    schedule: "Schedule",
    not_found: "Entity {entity} not found.",
    not_received: "The schedule hasn't been received from the thermostat yet.",
    economy_all_day: "Economy all day",
    edit_day: "Edit {day}: {times}",
    now: "Now:",
    comfort: "Comfort",
    economy: "Economy",
    until: "until",
    no_schedule_from: "No schedule yet from {names}.",
    same_schedule: "Same schedule on all {count} thermostats.",
    differ: "The thermostats' schedules differ. Showing {name}. Saving a day writes it to all of them.",
    earlier: "{label} 15 minutes earlier",
    later: "{label} 15 minutes later",
    period_start: "Period {n} start",
    period_end: "Period {n} end",
    remove_period: "Remove period {n}",
    comfort_periods: "{day}: comfort periods",
    save_writes_all: "Save writes to all {count} thermostats.",
    also_apply: "Also apply to",
    cancel: "Cancel",
    save: "Save",
    saving: "Saving…",
    fill_every_time: "Fill in every time.",
    quarter_hour: "Times must be on a quarter hour (:00, :15, :30, :45).",
    not_before: "{start} is not before {end}.",
    overlap: "Periods overlap.",
  },
  fr: {
    days: { mon: "Lun", tue: "Mar", wed: "Mer", thu: "Jeu", fri: "Ven", sat: "Sam", sun: "Dim" },
    schedule: "Programme",
    not_found: "Entité {entity} introuvable.",
    not_received: "Le programme n'a pas encore été reçu du thermostat.",
    economy_all_day: "Éco toute la journée",
    edit_day: "Modifier {day} : {times}",
    now: "Maintenant :",
    comfort: "Confort",
    economy: "Éco",
    until: "jusqu'à",
    no_schedule_from: "Pas encore de programme de {names}.",
    same_schedule: "Même programme sur les {count} thermostats.",
    differ: "Les programmes des thermostats diffèrent. Affiché : {name}. Enregistrer un jour l'écrit sur tous.",
    earlier: "{label} 15 minutes plus tôt",
    later: "{label} 15 minutes plus tard",
    period_start: "Début de la période {n}",
    period_end: "Fin de la période {n}",
    remove_period: "Supprimer la période {n}",
    comfort_periods: "{day} : périodes de confort",
    save_writes_all: "Enregistrer écrit sur les {count} thermostats.",
    also_apply: "Appliquer aussi à",
    cancel: "Annuler",
    save: "Enregistrer",
    saving: "Enregistrement…",
    fill_every_time: "Renseignez toutes les heures.",
    quarter_hour: "Les heures doivent tomber au quart d'heure (:00, :15, :30, :45).",
    not_before: "{start} n'est pas avant {end}.",
    overlap: "Les périodes se chevauchent.",
  },
};
```

Add to the card class a lookup that follows Home Assistant's language:

```js
  _t(key, params = {}) {
    const language = ((this._hass && this._hass.language) || "en").split("-")[0];
    const table = STRINGS[language] || STRINGS.en;
    const text = table[key] !== undefined ? table[key] : STRINGS.en[key];
    return text.replace(/\{(\w+)\}/g, (_, name) => String(params[name]));
  }

  _day(day) {
    const language = ((this._hass && this._hass.language) || "en").split("-")[0];
    return (STRINGS[language] || STRINGS.en).days[day];
  }
```

Then replace every user-visible literal in the card with `this._t(...)` / `this._day(...)` (the
lines are those listed by `grep -n '"[A-Z]\|`.*[A-Za-z]\{4,\}' …js`; each maps to the key of the
same English text in `STRINGS.en`). Every `DAY_LABELS[x]` becomes `this._day(x)`. Leave the
`console`/`throw new Error(...)` configuration error, the `getStubConfig`/`customCards` description
and CSS untouched (English is fine there). If some string sits in a module-level function without
`this`, pass the card instance or move the function into the class: do not duplicate the table.

Check by hand: `grep -n "DAY_LABELS" custom_components/devireg/frontend/devireg-schedule-card.js`
returns nothing, and `node --check custom_components/devireg/frontend/devireg-schedule-card.js`
passes (if `node` is installed; else skip and say so).

- [ ] **Step 3: Write the failing test** (append to `tests/test_schedule.py`)

```python
from homeassistant.setup import async_setup_component


async def test_the_card_is_served(hass: HomeAssistant, hass_client, socket_enabled) -> None:
    assert await async_setup_component(hass, "http", {})
    async with house_with(hass, ControlState.AT_HOME):
        client = await hass_client()
        response = await client.get("/devireg/devireg-schedule-card.js")
        assert response.status == 200
        assert "devireg-schedule-card" in await response.text()
```

Run it: expect FAIL (404).

- [ ] **Step 4: Serve and load the card**

`__init__.py`, add imports:

```python
from hashlib import sha256
from pathlib import Path
```

Constants after `CONFIG_SCHEMA`:

```python
# The schedule card, served by the integration so one install brings it
CARD_URL = "/devireg/devireg-schedule-card.js"
CARD_PATH = Path(__file__).parent / "frontend" / "devireg-schedule-card.js"


def _card_hash() -> str:
    return sha256(CARD_PATH.read_bytes()).hexdigest()[:12]
```

Replace `async_setup` with:

```python
async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions, shared by every house, and the schedule card."""
    async_setup_services(hass)
    if hass.http is not None:
        from homeassistant.components.http import StaticPathConfig

        await hass.http.async_register_static_paths(
            [StaticPathConfig(CARD_URL, str(CARD_PATH), cache_headers=False)]
        )
        if "frontend" in hass.config.components:
            from homeassistant.components.frontend import add_extra_js_url

            # A hash of the file, so browsers fetch the card again whenever it changes
            digest = await hass.async_add_executor_job(_card_hash)
            add_extra_js_url(hass, f"{CARD_URL}?v={digest}")
    return True
```

`manifest.json`: add `"after_dependencies": ["frontend", "http"],` after `"name"` (keep the file's
one-line-list style).

- [ ] **Step 5: Run, expect PASS; then the whole suite and hassfest-like checks**

Run: `… -m pytest -q` and `… ruff check .`

- [ ] **Step 6: Commit**

```bash
git -c core.fsmonitor=false add custom_components/devireg/frontend custom_components/devireg/__init__.py custom_components/devireg/manifest.json tests/test_schedule.py
git -c core.fsmonitor=false commit -m "Serve the schedule card, in English and French

The card follows Home Assistant's language. Serving and loading it are
ported from infestdead/devireg-ha ca84c5e.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 7: Options flow and the comfort/economy range

**Files:**
- Modify: `custom_components/devireg/const.py`, `config_flow.py`, `__init__.py`, `climate.py`, `translations/en.json`, `translations/fr.json`, `tests/test_climate.py`
- Test: `tests/test_schedule_range.py` (create)

- [ ] **Step 1: Let `house_with` take options**

In `tests/test_climate.py`, add a keyword parameter `options: dict | None = None` to `house_with`
and pass `options=options or {}` to `MockConfigEntry(...)`.

- [ ] **Step 2: Write the failing tests**

Create `tests/test_schedule_range.py`:

```python
"""The comfort/economy range on the climate card (option)."""

from __future__ import annotations

import asyncio

from homeassistant.components.climate import ClimateEntityFeature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ServiceValidationError
import pytest

from custom_components.devireg import dominion
from custom_components.devireg.const import CONF_SCHEDULE_RANGE, DOMAIN
from custom_components.devireg.dominion import Code, ControlMode, ControlState

from .test_climate import _writes, house_with

RANGE = {CONF_SCHEDULE_RANGE: True}


def _features(hass: HomeAssistant) -> ClimateEntityFeature:
    return ClimateEntityFeature(hass.states.get("climate.bathroom").attributes["supported_features"])


async def test_off_by_default_a_single_setpoint(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.AT_HOME):
        attributes = hass.states.get("climate.bathroom").attributes
        assert not _features(hass) & ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
        assert attributes["temperature"] == 21


@pytest.mark.parametrize("state", [ControlState.AT_HOME, ControlState.AWAY])
async def test_on_the_schedule_shows_economy_and_comfort(
    hass: HomeAssistant, socket_enabled, state
) -> None:
    async with house_with(hass, state, options=RANGE):
        attributes = hass.states.get("climate.bathroom").attributes
        assert _features(hass) & ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
        assert _features(hass) & ClimateEntityFeature.TARGET_TEMPERATURE
        assert attributes["temperature"] is None
        assert (attributes["target_temp_low"], attributes["target_temp_high"]) == (18, 21)


@pytest.mark.parametrize(
    "state", [ControlState.AT_HOME_OVERRIDE, ControlState.MANUAL, ControlState.VACATION]
)
async def test_other_modes_keep_a_single_setpoint(hass: HomeAssistant, socket_enabled, state) -> None:
    # (The fake thermostat only has the comfort and economy setpoints, so the
    # single setpoint itself may be empty here: only the range is checked)
    async with house_with(hass, state, options=RANGE):
        attributes = hass.states.get("climate.bathroom").attributes
        assert attributes["target_temp_low"] is None
        assert attributes["target_temp_high"] is None


async def test_the_range_writes_the_schedule_setpoints(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.AT_HOME, options=RANGE) as fake:
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": "climate.bathroom", "target_temp_low": 17, "target_temp_high": 20.5},
            blocking=True,
        )
        assert await fake.message_starting_with(
            dominion.write_decimal(Code.SCHEDULER_SETPOINT_COMFORT, 20.5)
        )
        assert await fake.message_starting_with(
            dominion.write_decimal(Code.SCHEDULER_SETPOINT_ECONOMY, 17)
        )


async def test_a_single_temperature_still_sets_an_override(hass: HomeAssistant, socket_enabled) -> None:
    """The Tempo automations lower the comfort period with an override."""
    async with house_with(hass, ControlState.AT_HOME, options=RANGE) as fake:
        await hass.services.async_call(
            "climate",
            "set_temperature",
            {"entity_id": "climate.bathroom", "temperature": 20},
            blocking=True,
        )
        write = dominion.write_byte(Code.SCHEDULER_CONTROL_MODE, ControlMode.TEMPORARY_HOME_ON)
        assert await fake.message_starting_with(write + dominion.write_decimal(Code.SCHEDULER_SETPOINT_TEMPORARY, 20))


async def test_the_range_is_refused_outside_the_schedule(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.AT_HOME_OVERRIDE, options=RANGE) as fake:
        with pytest.raises(ServiceValidationError) as error:
            await hass.services.async_call(
                "climate",
                "set_temperature",
                {"entity_id": "climate.bathroom", "target_temp_low": 17, "target_temp_high": 20},
                blocking=True,
            )
        assert error.value.translation_key == "range_not_available"
        await asyncio.sleep(0.1)
        assert _writes(fake) == []


async def test_the_option_is_set_from_the_options_flow(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.AT_HOME):
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        result = await hass.config_entries.options.async_init(entry.entry_id)
        result = await hass.config_entries.options.async_configure(
            result["flow_id"], {CONF_SCHEDULE_RANGE: True}
        )
        assert entry.options == RANGE
        # The entry reloads with the option
        async with asyncio.timeout(5):
            while not _features(hass) & ClimateEntityFeature.TARGET_TEMPERATURE_RANGE:
                await hass.async_block_till_done()
                await asyncio.sleep(0.02)
```

Note: after the reload in the last test, `house_with`'s cleanup unloads the entry as usual.

- [ ] **Step 3: Run, expect FAIL** (`CONF_SCHEDULE_RANGE` missing)

- [ ] **Step 4: Implement**

`const.py`, after `CONF_ADDON_CONFIG`:

```python
# Option: show comfort and economy as a range on the climate card
CONF_SCHEDULE_RANGE: Final = "schedule_range"
```

`config_flow.py`: import `ConfigEntry`, `OptionsFlow` with `ConfigFlow, ConfigFlowResult` from
`homeassistant.config_entries`, `from homeassistant.core import callback`, and `CONF_SCHEDULE_RANGE`
from `.const`. In `DeviRegConfigFlow`, after `VERSION = 1` and its neighbours:

```python
    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> DeviRegOptionsFlow:
        return DeviRegOptionsFlow()
```

At the end of the file:

```python
class DeviRegOptionsFlow(OptionsFlow):
    """Options of a house."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        current = self.config_entry.options.get(CONF_SCHEDULE_RANGE, False)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema({vol.Optional(CONF_SCHEDULE_RANGE, default=current): bool}),
        )
```

`__init__.py`, in `async_setup_entry` before `await hass.config_entries.async_forward_entry_setups(...)`:

```python
    # Changing an option (the comfort/economy range) reloads the house
    entry.async_on_unload(entry.add_update_listener(_async_reload))
```

and at the end of the file:

```python
async def _async_reload(hass: HomeAssistant, entry: DeviRegConfigEntry) -> None:
    await hass.config_entries.async_reload(entry.entry_id)
```

`climate.py`:
- import `ATTR_TARGET_TEMP_HIGH`, `ATTR_TARGET_TEMP_LOW` from `homeassistant.components.climate`;
  `CONF_SCHEDULE_RANGE` from `.const`; `ControlState` from `.dominion` (with `Code`).
- `async_setup_entry`:

```python
    coordinator = entry.runtime_data
    schedule_range = entry.options.get(CONF_SCHEDULE_RANGE, False)
    async_add_entities(
        DeviRegClimate(coordinator, peer_id, schedule_range)
        for peer_id in all_thermostats(coordinator)
    )
```

- class: replace `_attr_supported_features = (...)` with a module constant above the class and a
  per-instance value:

```python
BASE_FEATURES = (
    ClimateEntityFeature.TARGET_TEMPERATURE
    | ClimateEntityFeature.PRESET_MODE
    | ClimateEntityFeature.TURN_ON
    | ClimateEntityFeature.TURN_OFF
)
# Following the schedule with no override: comfort and economy both apply
RANGE_STATES = (ControlState.AT_HOME, ControlState.AWAY)
```

```python
    def __init__(
        self, coordinator: DeviRegCoordinator, peer_id: str, schedule_range: bool = False
    ) -> None:
        super().__init__(coordinator, peer_id, "climate")
        self._schedule_range = schedule_range
        # The single setpoint stays supported with the range: automations
        # (the Tempo ones) set an override with it. Home Assistant's card
        # shows the range whenever the single setpoint is empty.
        self._attr_supported_features = BASE_FEATURES | (
            ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
            if schedule_range
            else ClimateEntityFeature(0)
        )

    @property
    def _showing_range(self) -> bool:
        return self._schedule_range and self.thermostat.control_state in RANGE_STATES
```

- replace the target temperature properties with:

```python
    @property
    def native_target_temperature(self) -> float | None:
        if self._showing_range:
            return None
        return self.thermostat.target_temperature

    @property
    def target_temperature(self) -> float | None:
        return self.native_target_temperature

    @property
    def native_target_temperature_low(self) -> float | None:
        if not self._showing_range:
            return None
        return self.thermostat.get(Code.SCHEDULER_SETPOINT_ECONOMY)

    @property
    def target_temperature_low(self) -> float | None:
        return self.native_target_temperature_low

    @property
    def native_target_temperature_high(self) -> float | None:
        if not self._showing_range:
            return None
        return self.thermostat.get(Code.SCHEDULER_SETPOINT_COMFORT)

    @property
    def target_temperature_high(self) -> float | None:
        return self.native_target_temperature_high
```

- in `async_set_temperature`, at the end (after the `ATTR_TEMPERATURE` branch):

```python
        low, high = kwargs.get(ATTR_TARGET_TEMP_LOW), kwargs.get(ATTR_TARGET_TEMP_HIGH)
        if low is not None or high is not None:
            # Home Assistant gives both, within bounds, low not above high
            if not self._showing_range:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="range_not_available"
                )
            if high is not None:
                await self._call(self.thermostat.set_value(Code.SCHEDULER_SETPOINT_COMFORT, high))
            if low is not None:
                await self._call(self.thermostat.set_value(Code.SCHEDULER_SETPOINT_ECONOMY, low))
```

Translations. `en.json`, top level next to `config`:

```json
  "options": {
    "step": {
      "init": {
        "title": "DEVIreg Smart options",
        "data": {
          "schedule_range": "Comfort and economy on the climate card"
        },
        "data_description": {
          "schedule_range": "On the schedule, the climate card shows the economy and comfort temperatures, and moving them changes the schedule's setpoints for every day, like the DEVIsmart app. Without it, changing the temperature sets an override until the next period, like the thermostat's own screen. Manual, override, vacation and pause keep a single temperature."
        }
      }
    }
  },
```

`exceptions`:

```json
    "range_not_available": { "message": "Comfort and economy can only be set while the thermostat follows its schedule, with the option turned on." }
```

`fr.json`:

```json
  "options": {
    "step": {
      "init": {
        "title": "Options DEVIreg Smart",
        "data": {
          "schedule_range": "Confort et éco sur la carte climat"
        },
        "data_description": {
          "schedule_range": "En programme, la carte climat affiche les températures éco et confort, et les déplacer modifie les consignes du programme pour tous les jours, comme l'app DEVIsmart. Sans l'option, changer la température pose une dérogation jusqu'à la prochaine période, comme l'écran du thermostat. Manuel, dérogation, vacances et pause gardent une seule température."
        }
      }
    }
  },
```

```json
    "range_not_available": { "message": "Le confort et l'éco ne se règlent que quand le thermostat suit son programme, avec l'option activée." }
```

- [ ] **Step 5: Run, expect PASS; then the whole suite** (`… -m pytest -q`, `… ruff check .`)

- [ ] **Step 6: Commit**

```bash
git -c core.fsmonitor=false add custom_components/devireg tests/test_climate.py tests/test_schedule_range.py
git -c core.fsmonitor=false commit -m "Optionally show comfort and economy as a range

Off by default. Unlike upstream, the single setpoint stays supported,
so climate.set_temperature with a temperature still sets an override
(the Tempo automations rely on it). Ported from infestdead/devireg-ha
3eff222.

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 8: Documentation and version

**Files:**
- Modify: `README.md`, `docs/PROTOCOL.md`, `custom_components/devireg/manifest.json`, the spec's status line

- [ ] **Step 1: README** — a `## Weekly schedule` section after `## Dated vacations`, in the README's
plain style (English), covering:
  - the Schedule sensor (`sensor.<room>_schedule`): state comfort/economy by the schedule (not what
    the thermostat does; the climate entity's `schedule_period` is), `next_change`, `schedule`
    (the week in the format of the action); polled every 5 minutes, so a change made in the app
    shows within 5 minutes;
  - `devireg.set_schedule` with this example, and the rules (target required, days left out kept,
    up to 5 periods, quarter hours, `24:00`, nothing written if a schedule is not known yet):

```yaml
action: devireg.set_schedule
target:
  entity_id: climate.bathroom
data:
  schedule:
    mon: [["06:00", "08:30"], ["17:00", "22:00"]]
    sat: []
```

  - the card:

```yaml
type: custom:devireg-schedule-card
entity: sensor.bathroom_schedule
title: Bathroom
```

    and for a zone, `entities: [sensor.entree_schedule, sensor.couloir_schedule]` (shows the first,
    notes differences, Save writes all); English or French after Home Assistant's language;
  - the range option (Settings → Devices & services → DEVIreg → Configure), with the change of
    behaviour: moving the handles changes the schedule's setpoints for every day, like the app;
    preset `home` (or the thermostat's own screen) for an override; `climate.set_temperature` with
    `temperature` still sets an override.
  Add `Weekly schedule: see [Weekly schedule](#weekly-schedule).` to the features list next to the
  dated vacations line (around line 116), and credit upstream (infestdead/devireg-ha) for the
  schedule codec and the card.

- [ ] **Step 2: PROTOCOL.md**
  - the `SCHEDULER_WEEK` / `SCHEDULER_WEEK_2` table rows: description `Weekly schedule, periods 1-2 /
    3-5 (array: length 28 / 42, then the bytes)`, status `decoded (array), written, polled`, note
    `times in the thermostat's local time; not pushed when the app changes it (polled every 5 min,
    0.1.10.0)`;
  - the paragraph near line 349 (`SCHEDULER_WEEK holds the first 2 periods …`): add the length byte
    and the time byte layout (bit 7 set, hour in bits 0-4, quarter in bits 5-6, `24:00` = `0x98`).

- [ ] **Step 3: Version** — `manifest.json` `"version": "0.1.10.0"`; in the spec, status becomes
`implemented; 0.1.10.0 pre-release, hardware checks under way. Final release after them.`

- [ ] **Step 4: Checks** — `… -m pytest -q` (all pass), `… ruff check .` (clean).

- [ ] **Step 5: Commit**

```bash
git -c core.fsmonitor=false add README.md docs/PROTOCOL.md custom_components/devireg/manifest.json docs/superpowers/specs/2026-12-18-weekly-schedule-design.md
git -c core.fsmonitor=false commit -m "Document the weekly schedule; version 0.1.10.0

Co-Authored-By: Claude Opus 5.5 <noreply@anthropic.com>"
```

---

### Task 9 (controller): review, hardware check list, pre-release

- [ ] Final code review of the branch against the spec (superpowers:requesting-code-review).
- [ ] Add section 11 "Programme hebdomadaire (0.1.10.0, pré-release)" to the local `ESSAI.md`
  (not committed) with the spec's 8 hardware checks, in French, as checkboxes.
- [ ] Ask the user before pushing the branch and publishing the `v0.1.10.0` pre-release
  (`gh release create v0.1.10.0 -R julienma/devireg-ha --prerelease --target <sha>`), as for the
  vacations. Release notes in English.

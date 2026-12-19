# Weekly schedule

Date: 2026-12-18. Status: implemented; checked on hardware with the 0.1.10.0 pre-release (2026-12-18), released in
0.1.10.1.

## Goal

Read and edit each thermostat's weekly schedule from Home Assistant, ported from upstream
(infestdead/devireg-ha 0.1.10 to 0.1.12):

- a **Schedule sensor** per thermostat, for automations (when the next comfort period starts);
- a **`devireg.set_schedule` action**, for the card and for automations (a Tempo red day may rewrite
  a day's comfort periods, then restore them; that strategy belongs to the heating optimisation
  work, outside this repository);
- the **schedule card** bundled with the integration, to see and edit the week from a dashboard;
- an **option to show comfort and economy as a range** on the climate card.

Out of scope: the iOS pairing (a separate design, next); keeping a "reference" schedule inside the
integration (an automation that rewrites the schedule saves and restores it itself, from the
sensor's attribute).

## Porting approach

Take upstream's self-contained parts nearly as they are, so later syncs stay easy:
`custom_components/devireg/schedule.py` (codec and time arithmetic, no Home Assistant code) and
`frontend/devireg-schedule-card.js` (plus a French translation, see below). Rewrite the glue in this
fork's style: `api.py`, the sensor, the action, the option and the climate range, with translated
errors and this fork's tests. The code review then changed `schedule.py` in two places, worth offering upstream:
`next_change` takes each day's edges in time order (the thermostat's order need not be
chronological), and `replace_days` re-encodes only the days given, so writing one day keeps the
other days' bytes (decoding drops bytes it cannot read). Each commit names the upstream commits it ports (`ca84c5e`,
`f39154b` for zones, `3eff222` for the range, `1af6f9a` for the README).

## What is known about the schedule

From `docs/PROTOCOL.md` and upstream:

- `SCHEDULER_WEEK` (29341): an array, its length (`1C`) then 7 × 4 bytes: comfort periods 1–2 of
  each day, Monday first. `SCHEDULER_WEEK_2` (29342): length `2A` then 7 × 6 bytes: periods 3–5.
  A period is a start byte and an end byte; an unused period is two zero bytes.
- A time byte: bit 7 set, the hour (0–24) in bits 0–4, the quarter hour in bits 5–6 (`00` = :00,
  `01` = :15, `10` = :30, `11` = :45). Times are the thermostat's local time (like the vacation
  dates), read in Home Assistant's time zone.
- Outside the comfort periods the thermostat runs at the economy setpoint. A day with no period is
  economy all day (the Bureau's schedule today).
- The thermostat does **not** push the schedule when the app changes it (seen 2026-12-11): it has
  to be polled.

The schedules read from the house on 2026-12-18 (test data, decoded by hand): Entrée and Couloir
04:30–08:00 and 16:30–23:00 on weekdays (08:30 on Wednesday), 07:00–23:00 at the weekend; Bureau
empty; Salle de bains 06:30–08:00 and 17:30–21:30, weekend 07:00–10:00 and 17:30–21:30.

## Reading

- `Thermostat.schedule`: the week as `{day: [(start, end), ...]}` (minutes), or `None` until both
  arrays have been received.
- Read on every connection, and **polled every 5 minutes with the counters and the vacation
  period** (`COUNTERS` in `api.py`), so a change made in the app shows within 5 minutes. Upstream
  only reads it on connection.

## Schedule sensor

One per thermostat, `sensor.<room>_schedule` (translation key `schedule`), enum `comfort` /
`economy`:

- **State**: the period the weekly schedule is in now. It is the schedule, not what the thermostat
  does: during an override, a vacation or a pause it still follows the schedule. The climate
  entity's existing `schedule_period` attribute stays what the thermostat actually runs (the Tempo
  automations use it, unchanged).
- **`next_change`**: the next switch between comfort and economy (ISO datetime), or `None` for a
  week with no period.
- **`schedule`**: the whole week, in exactly the format `devireg.set_schedule` takes
  (`{"mon": [["06:00", "08:30"], ...], ...}`), so an automation can save it and write it back.
- Updates itself at `next_change` (timer), and whenever the thermostat reports.
- Unavailable until the schedule has been received.

## `devireg.set_schedule`

- **Target required**: entities, devices or areas; only DEVIreg climate entities in it are used.
  Unlike the vacation actions, no target is refused: rewriting the whole house's schedule by
  accident must not be possible (`entity_id: all` is accepted: it is a choice). Any DEVIreg entity
  of a thermostat named in the target selects it (the card targets the Schedule sensors); through
  a device, an area, a floor or a label only the climate entity counts, so a sensor moved to
  another area does not bring its thermostat into that area. The vacation actions share this.
- **Field `schedule`**: `{day: [[start, end], ...]}`, days as `mon`…`sun` (full English names
  accepted, as upstream). Days left out keep their periods; an empty list clears a day.
- **Checks, before anything is sent** (translated `ServiceValidationError`, English and French): at
  most 5 periods a day, times on the quarter hour, start before end, no overlap, `24:00` only as an
  end (the translated message carries upstream's English detail, so `schedule.py` stays as
  upstream's); every targeted thermostat must have its schedule already (else nothing is written,
  as the days left out come from it), and the ones that do not are named.
- **Writes**: per thermostat, the merged week as both arrays in one message, then a read-back of both.
  Writes to one thermostat go one at a time, each once the thermostat has answered the previous
  read-back (5 s at most): that answer would otherwise undo a write made meanwhile (0.1.11.2, found
  by the 0.1.11.1 code review).
- **Partial failure**: the others are written; one `HomeAssistantError` names the thermostats that
  did not get it (same rules as the vacation actions, including houses not loaded).

## Schedule card

- `custom:devireg-schedule-card`, served by the integration (`/devireg/devireg-schedule-card.js`,
  with a hash of the file in the URL so browsers reload it) and loaded on every dashboard by
  `add_extra_js_url`: no separate install.
- Shows the week; edits a day with −/+ steppers (quarter hours); copies a day to other days; Save
  calls `devireg.set_schedule`.
- `entity:` for one thermostat, or `entities:` for thermostats that share a schedule (a zone in the
  app): it shows the first one's week, notes the ones that differ, and Save writes to all of them.
- **French** when Home Assistant's language is French (day names, buttons, notes), English
  otherwise. Kept as a small table of strings at the top of the file, so the diff with upstream
  stays easy to carry over.

## Comfort and economy range on the climate card

- **Option**, off by default: Settings → Devices & services → DEVIreg → Configure (a new options
  flow, one switch per house). Changing it reloads the entry.
- When it is on and the thermostat runs its schedule with no override (states 2 and 3), the climate
  entity shows `target_temp_low` = economy setpoint and `target_temp_high` = comfort setpoint, and
  `temperature` is `None`. In every other case (manual, override, vacation, pause, Off) it shows the
  single setpoint as today, and `target_temp_low` / `target_temp_high` are `None`.
- **Unlike upstream, the entity always supports `TARGET_TEMPERATURE`**, and adds
  `TARGET_TEMPERATURE_RANGE` when the option is on. The Home Assistant card shows the single
  setpoint whenever `temperature` is set, and the range otherwise (checked in the frontend's
  `ha-state-control-climate-temperature.ts`), so:
  - `climate.set_temperature` with `temperature` still sets an override until the next period, as
    today. The "dérogations Tempo" automation relies on it (with `continue_on_error`, upstream's
    version would have made it fail silently on every red day);
  - with `target_temp_low` / `target_temp_high`, it writes the economy / comfort setpoints of the
    schedule (every day). Home Assistant already requires both together, within 5–35 °C, low not
    above high; the integration refuses, translated, a range outside schedule mode (option off, or
    an override, manual, vacation, pause, Off).
- **Change of behaviour, accepted**: with the range on, moving the card's handles (or HomeKit, Siri)
  changes the schedule's setpoints for good, like the DEVIsmart app's main screen, instead of an
  override until the next period, like the thermostat's own screen (`ESSAI.md` test 22). Preset
  `home` stays the way to get warm now without touching the schedule. Said in the README.
- The window blueprint and the load shedding automation only use presets: unaffected.

## Tests

- Codec both ways on the house's real bytes (Entrée, Bureau empty, Salle de bains), quarter hours,
  `24:00`, a byte without bit 7.
- `next_change`: end of a day, end of the week (Sunday to Monday), a day with no period, a week with
  none, a daylight saving change.
- `set_schedule`: bytes sent, days left out kept, each refusal, no target refused, schedule not yet
  received, partial failure, read-back.
- The 5-minute poll includes both arrays; a polled change updates the sensor.
- Sensor: state, attributes, timer at the next change, unavailable before the schedule.
- Range: features with and without the option; range in states 2 and 3 only; `temperature` still
  sets an override with the option on; low/high write the setpoints; the refusals; the options flow
  reloads the entry.
- The card file is served at its URL (no JavaScript tests, as upstream).

## Hardware checks

With the 0.1.10.0 pre-release, mostly on the Bureau (its schedule is empty, nothing to break). They
go into `ESSAI.md` as a new section.

1. The sensors show the same schedules as the app (all seven thermostats).
2. A change in the app shows in Home Assistant within 5 minutes.
3. The card adds a period to the Bureau: the app shows it, the thermostat switches to comfort on
   time; then the empty schedule is put back.
4. `set_schedule` on one day leaves the other days as they were.
5. The card with `entities:` Entrée + Couloir: shown together, Save writes both.
6. Range on: two handles in schedule mode, one during an override; a change shows in the app.
7. A simulated red day: `set_temperature` during a comfort period still sets the override; the Tempo
   automation works unchanged.
8. HomeKit on the iPhone shows the two thresholds in schedule mode.

## Documentation

- README: the sensor, the action with an example, the card (one thermostat, a zone), the range
  option and its change of behaviour.
- `docs/PROTOCOL.md`: `SCHEDULER_WEEK` / `SCHEDULER_WEEK_2` become "decoded, written, polled"; the
  layout with its length bytes.
- `services.yaml`, `strings.json` and the translations (English, French).
- Version 0.1.10.0 (pre-release), then 0.1.10.1.

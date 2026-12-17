# Dated vacations

Date: 2026-12-16. Status: implemented; 0.1.9.0 pre-release wrote the period without its length byte (fixed in
0.1.9.1), and 0.1.9.1 wrote UTC where the thermostat reads local time (fixed in 0.1.9.2);
0.1.9.3 (pre-release) also reads the period back after a vacation preset. Released in 0.1.9.4
after the hardware checks (see "Hardware results"); checks 4 and 7 are left to document.

## Goal

Let Home Assistant write and read the thermostat's own vacation period, like "Planifier la période"
(Départ / Retour) in the DEVIsmart app. The thermostat then starts and ends the vacation by itself:
the house warms up again on time even if Home Assistant or the Danfoss cloud is down at the end of
the vacation.

The integration only provides the tool. Deciding when the house is on vacation (an arrival time, an
optional departure, a heating lead time, Presence Simulation, a dashboard) is a Home Assistant
automation written outside this repository, after this release.

Out of scope: one end per room (the automation can still call the action once per room); a lead
time computed by the integration; `datetime` entities to edit the period from the UI (each edit
would write half a period, and a `datetime` entity cannot be emptied from the UI).

## What is known about the period

From the app tests of 2026-12-07 / 2026-12-09 (`docs/PROTOCOL.md` section 7):

- `SCHEDULER_AWAY` (29340) holds the period: an array, its length (`0E`) then two dates of 7 bytes,
  15 bytes in all (corrected 2026-12-17: the length byte was missed at first). A date is:
  validity, seconds, minutes, hour, `weekday << 5 | day`, month, year − 2000. Validity 0 = no date;
  14 zero bytes after the length = no period.
- `SCHEDULER_AWAY_ISPLANNED` (29339) says whether the period is in use.
- Planned vacation in the app: the period (start, end), then `ISPLANNED = true`. The hours the app
  writes are UTC.
- Immediate vacation in the app ("Oui", and this integration's preset `away`): an empty period, then
  `ISPLANNED = true`. The thermostat fills in a start itself, with no end: the day the vacation
  began, at 00:00 UTC (which is why it "did not match" the time).
- Cancelling: an empty period and `ISPLANNED = false`. The thermostat then writes the past period
  back with `ISPLANNED = true`; the app does not show it. (Read again on 2026-12-18: if `ISPLANNED`
  is still true when the empty period arrives, the thermostat takes it for an immediate vacation for
  a few milliseconds, fills in a start at 00:00, then `ISPLANNED = false` ends it; it keeps that
  start with `ISPLANNED = false`.)
- The integration does not decode `SCHEDULER_AWAY` today (it only writes the empty period).

## Actions

Both are registered by the integration (`hass.services`), not per entity, so that the target is
optional.

### `devireg.set_vacation`

- **Target** (optional): entities, devices or areas. Only DEVIreg climate entities in it are used;
  other entities are ignored. **No target = every DEVIreg thermostat** (every config entry), like the
  app, which always applies vacations to the whole house.
- **Fields**: `end` (date and time, required); `start` (date and time, optional, default now).
  Datetimes without a time zone are read in Home Assistant's time zone.
- **Checks, before anything is sent** (raised as a translated `ServiceValidationError`):
  - `end` must be in the future;
  - `end` must be after `start`;
  - a `start` in the past becomes now.
  - A target with no DEVIreg thermostat in it is an error too.
- **Writes**: one message per thermostat: `SCHEDULER_AWAY` = (start, end), then
  `SCHEDULER_AWAY_ISPLANNED = true`; then the read-back of `SCHEDULER_AWAY`,
  `SCHEDULER_AWAY_ISPLANNED` and `SCHEDULER_CONTROL_INFO`.
- **Effect**: if the start is now, the thermostat enters the vacation at once (preset `away`; a
  pause or an override is ended first, as preset `away` does); otherwise it carries on and
  switches by itself at the start. At the end it returns by itself to its
  base mode (schedule or manual).
- **A thermostat that is Off is skipped**, not an error: it is already as low as it goes, and a
  whole-house vacation must not fail because one room is turned off (in summer, say). Its period is
  left as it was: empty unless one was planned before (in the app, say), which it keeps. The skip is
  logged. Presets stay refused while Off, unchanged.
- **Partial failure**: every reachable thermostat gets the period; then the action raises one
  `HomeAssistantError` naming the thermostats that did not get it, including those of a house that
  is not loaded (setup failed or retrying).

### `devireg.cancel_vacation`

- Same target rules (no target = the whole house).
- Writes an empty period and `ISPLANNED = false` (the existing exit of a vacation), then the same
  read-back.
- Also cancels a vacation that has not started yet, which preset `none` cannot do (it only ends the
  current layer).
- Sent whatever the current state; a thermostat with nothing planned is unchanged.

### Unchanged

- Preset `away` stays an immediate vacation with no end (the app's "Oui").
- Preset `none` during a vacation still ends it.

## Reading and showing the period

- `SCHEDULER_AWAY` gets a decoder: two optional UTC datetimes (a date with validity 0 is `None`).
  The date codec is shared with the write side and tested both ways.
- It is read on every connection, after each `set_vacation` / `cancel_vacation`, and taken from the
  thermostat's own pushes (expected when the app changes the period, to be confirmed).
- Each climate entity gets two attributes, `vacation_start` and `vacation_end` (datetimes in ISO
  format, or `None`). They are filled only when `ISPLANNED` is true **and** the period is not over:
  - planned vacation: both dates;
  - vacation under way (start past): shown only while the thermostat is in vacation. After a
    cancel or an end the thermostat writes a period back, still planned (the past one, or the
    original one with its end still ahead), so a past start outside a vacation is hidden. This also
    covers an immediate vacation (only `vacation_start`, no end) written back after it ends;
  - a period whose end is past: both `None`, so a dashboard never shows a ghost vacation;
  - a vacation paused or turned off meanwhile is hidden too (accepted).

## Hardware checks

On one stable thermostat (Entrée), with the 0.1.9.0 pre-release and debug logs on, before the final
release. They go into `ESSAI.md` as a new section.

1. **Time zone**: a vacation set from HA to start in 5 minutes starts at the right local time on the
   thermostat; a period planned in the app reads back with the expected local times; the start the
   thermostat fills in for preset `away` shows the time the vacation began. If the dates are not
   UTC, fix the conversion before the final release.
2. **Reading**: the thermostat answers a read of `SCHEDULER_AWAY`, and pushes it when the app changes
   the period.
3. **End**: a 10-minute vacation ends by itself and the thermostat returns to its base mode
   (schedule; manual too if easy).
4. **Future start during an override or a pause**: what the thermostat does at the start (to
   document, not a blocker).
5. **Cancel a future vacation**: nothing left, in HA nor in the app.
6. **Cancel a dated vacation under way**: what period the thermostat writes back (the rule above
   hides it either way).
7. **Future start during a vacation under way** (preset `away` or a dated one): whether the
   thermostat ends the current vacation at once or keeps it until the new start.

## Hardware results

2026-12-17, Entrée, 0.1.9.0 pre-release:

- `set_vacation` starting now put every thermostat in vacation at once (HA, app and the thermostat's
  own screen); cancelling from the app ended it everywhere.
- **Bug**: 0.1.9.0 wrote the 14 bytes without the array's length byte. The thermostat stored them as
  is and sent back `01003207910c1a01003707910c1a00`: the dates shifted by one byte, so the end it
  kept was garbage. Every push of the period was also rejected by the decoder, which expected 14
  bytes, so `vacation_start` / `vacation_end` stayed empty. Fixed in 0.1.9.1: the period is read and
  written as `0E` ‖ 14 bytes.
- Check 1 (in part): a period planned in the app for 12:00–20:00 Paris time read back as
  11:00–19:00 UTC: the app writes UTC. The start the thermostat fills in for an immediate vacation
  is the day at 00:00 UTC.
- Check 2 (in part): the thermostat pushes the period when the app changes it.

2026-12-17, the seven thermostats, 0.1.9.1:

- **The dates are the thermostat's local time, not UTC.** Planned 10:00–11:00 in the app (written
  09:00–10:00): every thermostat went into vacation at once at 09:09 (already past 09:00 local).
  Then planned 11:00–12:00 (written 10:00–11:00): every thermostat started at 10:00:02–10:00:07 and
  returned to its schedule at 11:00:02–11:00:07, so the whole period runs an hour early in winter.
  The app has the bug. 0.1.9.2 writes and reads the dates in Home Assistant's time zone, which is
  assumed to be the thermostats' (they keep a UTC offset, `SYSTEM_TIME_OFFSET`, presumably following
  daylight saving time).
- Check 3: the vacation starts and ends by itself, to the second, and the thermostat returns to its
  schedule; the attributes empty afterwards. Three thermostats power-cycled twice during the morning
  (09:17, 09:28) kept the period and its times.
- Couloir came back from the vacation in an override (state 8) instead of its schedule, unlike the
  six others; it had been power-cycled and reached directly by the local control work that morning.
  To watch: whether a vacation ending on a thermostat restarted during it can leave an override.

2026-12-18, 0.1.9.3:

- Check 1 (rest): `set_vacation` from HA for 00:18–00:19 on Couloir: it went into vacation at
  00:18:01 and back to its schedule (economy, state 3, no override) at 00:19:01; the attributes showed
  00:18 / 00:19 local time, then emptied.
- Preset `away` then `none` on Couloir: the thermostat filled in a start at the day's 00:00, then the
  read-back after `none` gave `ISPLANNED = false` and state 3 in the same second.
- Check 5: a vacation planned 01:00–02:00 on Couloir, cancelled from HA before it started: empty
  period and `ISPLANNED = false`, the thermostat stayed on its schedule.
- Check 6: a dated vacation started from HA (00:44:47–02:00, Couloir, state 4 within 54 ms) then
  cancelled: the thermostat wrote back a start at the day's 00:00 with no end (not the dated
  period), `ISPLANNED` ended false, and it went back to its schedule (state 3, no override); the
  attributes stayed empty.
- **A vacation that ends by itself stays marked as planned** (`ISPLANNED = true`, the past period
  kept), seen on the six thermostats after the app's vacation of 2026-12-17. The app then says a
  vacation is under way. `cancel_vacation` with no target cleared it on all seven, and the app's
  message went. Documented in the README; the integration does not clear it by itself (the next
  `set_vacation` overwrites it anyway).
- The *Actions* developer tool refuses an action whose `services.yaml` declares a target when it
  has none (a frontend check, automations and scripts are not affected): `entity_id: all` works
  there. Documented in the README.

## Tests

- Date codec round trip (valid date, invalid date, empty period).
- Bytes sent by `set_vacation` and `cancel_vacation`.
- Checks: end in the past, end before start, start in the past becomes now, naive datetimes read in
  HA's time zone.
- Target resolution: no target = every DEVIreg thermostat; a device or an area; non-DEVIreg climate
  entities ignored; a target with no DEVIreg thermostat refused.
- A thermostat that is Off skipped; an unreachable thermostat named in the error while the others still get the
  period.
- Attributes: planned, immediate, past period shown as `None`, `ISPLANNED = false`.

## Documentation

- `docs/PROTOCOL.md`: the `SCHEDULER_AWAY` row becomes "decoded, written"; the time zone result.
- README: the two actions, with an example automation that ends the vacation at "arrival − lead
  time".
- `services.yaml` and the translations (English, French).
- Version 0.1.9.0.

## Afterwards, outside this repository

In the user's Home Assistant (heating optimisation work): helpers for the arrival, an optional
departure and the heating lead time; an automation that drives Presence Simulation
(`switch.vacances`, to be renamed) and calls `devireg.set_vacation` with
`end = arrival − lead time`; a dashboard view showing the settings, Presence Simulation and each
thermostat's `vacation_end`.

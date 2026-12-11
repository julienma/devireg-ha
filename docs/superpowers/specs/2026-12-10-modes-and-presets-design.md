# Modes and presets closer to the DEVIsmart app

Date: 2026-12-10. Status: approved design, not implemented. Target release: 0.1.8.0.

## Goal

Make the climate entity behave and read like the thermostat and its app (DEVIsmart, or ECtemp Smart
for the Danfoss-branded twin), based on tests against the app on 2026-12-07 and 2026-12-09
(`docs/PROTOCOL.md` section 7). Then adapt the user's two automations that depend on it (window
pause blueprint, Tempo), which live outside this repository.

Out of scope: dated (planned) vacations, deferred to a later release after a time zone test on
hardware; changing how a temperature set in Auto works (it stays an override, see below).

## How the thermostat stacks its modes

Observed on hardware (`PROTOCOL.md` section 7):

- The **base mode** is a durable setting: weekly schedule on (Auto) or off (manual), commands 0 / 1.
- On top come layers, each with its own entry and exit: override (6 / 7), vacation (`SCHEDULER_AWAY`
  + `SCHEDULER_AWAY_ISPLANNED`), pause (4 / 5), off (2 / 3).
- Ending a layer with its exit command alone puts the thermostat back on what lies below: manual,
  then pause, then end of pause gives manual again (seen on 2026-12-09). The app relies on this.
- Not tested yet: an override, then a pause spanning a schedule period change, then the end of the
  pause. Whatever the thermostat does there, this design leaves it to the thermostat.
  (Tested on 2026-12-11, see 0.1.8.1 below: the override comes back if its period is not over,
  else the thermostat follows the schedule.)

## Decisions

1. **"None" ends the layer only.** From pause or vacation, preset None sends only the exit (command 5;
   or the cleared vacation period with `ISPLANNED = false`) and the thermostat returns to its base
   mode. From an override, command 7. Today the integration also forces the schedule.
2. **Preset `home` uses the comfort setpoint,** like the app's "Chez vous ? Débuter la période de
   chauffage maintenant": command 6, then `SETPOINT_TEMPORARY` = `SETPOINT_COMFORT`. Today it reuses
   the last override setpoint, which can be days old.
3. **Turn on from Off** sends command 3 only; the thermostat returns to its base mode. Today it forces
   the schedule.
4. **Presets that make no sense in the current mode.** The preset list stays fixed (a list that
   changes with the mode would change the entity's capabilities, which Home Assistant reports when
   it happens often).
   - From **Off**, every preset other than None is refused: an Off thermostat must never start
     heating as a side effect (automations send presets on their own).
   - **`home` from manual** switches to the schedule, then sets the override (command 0, then 6,
     then the comfort setpoint). The label says "until the next period", so leaving manual is what
     was asked for; Home Assistant shows Auto right away.
5. **Display.** During pause or vacation the entity shows the base mode (Auto or Manual) with the
   preset, for example Manual + Pause. During Off it shows Off. The target temperature shown is the
   setpoint of the current state (frost protection in pause, vacation in vacation), as today.
6. **Setting a temperature in pause or vacation is refused,** with a message pointing to the
   *Frost protection temperature* or *Vacation temperature* entity: from the card, + / − would
   otherwise change a durable setting by mistake. In Off it stays refused. In schedule it is still an
   override (command 6, then the setpoint), in override it changes the override setpoint, in manual
   the manual setpoint.
7. **Labels** (translation keys unchanged, so automations keep working), French and English:

   | Key | French | English |
   |---|---|---|
   | HVAC mode `heat` | Manuel | Manual |
   | Preset `home` | Confort jusqu'à la prochaine plage | Comfort until the next period |
   | Preset `away` | Vacances | Vacation |
   | Preset `frost_protection` | Pause (hors-gel) | Pause (frost protection) |
   | `schedule_period` `comfort` / `economy` | Confort / Éco | Comfort / Economy |

   Setpoint entities keep their names (more explicit than the app's). Renaming the `heat` mode needs
   Home Assistant to apply integration state translations to HVAC modes; if it does not, keep
   "Chauffage" / "Heat" and say in the README that it is manual mode.
8. **Low temperature warning:** the number entity accepts 0 to 10 °C in steps of 0.5 (the app's range;
   a thermostat set to 3 °C in the app is below today's 5 °C minimum). Frost protection keeps its 5 °C minimum
   (confirmed in the app).

## Transitions

Rule: to reach a requested mode, first leave the current layer as today (vacation: cleared period +
`ISPLANNED = false`; pause: 5; off: 3; override: 7), then send the requested mode. Exceptions:

| From | Request | Sent |
|---|---|---|
| Pause, vacation | None | the exit only |
| Override | None | 7 |
| Off | turn on | 3 only |
| Off | any preset except None | refused |
| Manual | `home` | 0, then 6, then the comfort setpoint |
| Override | `home` | 6, then the comfort setpoint |
| Override | pause | 4 only (0.1.8.1, as the app) |
| Pause, vacation | `home` | the exit, then as from the base mode |
| any | the state it is already in | nothing, as today |

An explicit HVAC mode (Auto, Manual, Off) chosen during a pause or vacation ends it and forces that
mode, as today. In configuring or fatal states nothing is sent, as today.

## Base mode

The integration needs the base mode only to display it (decision 5); the thermostat restores it by
itself.

- **`NVM_SCHEDULER_MODE` (29260)**, 4 bytes, observed on 2026-12-09: base mode (0 schedule, 1 manual),
  current state, previous state, unknown (always 1 so far). It is a stored copy, written on some
  transitions only (thermostat start, off, pause on and off) and pushed then and on every connection;
  not on a return to the schedule nor on schedule period changes. A stale copy was seen (one thermostat
  read "manual, after a pause" while following its schedule). No other client decodes it.
- The thermostat object keeps the last base mode it saw from `SCHEDULER_CONTROL_INFO`: manual for
  state 1, schedule for states 2, 3 and 8.
- While in pause, vacation or off, the base mode is the last base mode seen on this connection (forgotten
  on disconnection: it may change meanwhile). Connected during one of those, it is taken from
  `NVM_SCHEDULER_MODE` when its second byte equals the current state (written at this transition, so
  fresh; vacations do not rewrite it, so a copy from an older vacation could match, hence the order),
  else schedule.
- Nothing is persisted: the thermostat pushes `NVM_SCHEDULER_MODE` on every connection.

## Components

- `dominion.py`: decode `NVM_SCHEDULER_MODE` (4-byte array).
- `api.py`:
  - a pure function from (current state, base mode, request) to the bytes to send or a refusal,
    tested on its own; `Thermostat.set_mode` and `set_target_temperature` use it;
  - the base mode (last seen, and from `NVM_SCHEDULER_MODE`);
  - preset `home` writes the comfort setpoint;
  - errors that are the user's mistake (refusals) are a distinct exception type.
  - a mode change waits (5 s at most) for the state of the requested mode, so that a temperature
    set right after it sees the new mode (added after the code review; in 0.1.8.1 the wait no longer
    ends on the state read back in the same message, which is the old one).
- `climate.py`: HVAC mode from the base mode; `turn_on` leaves Off only; `set_temperature` applies
  its `hvac_mode` first; refusals raised as
  `ServiceValidationError` with translated messages (shown as a toast in the UI, in the trace of an
  automation, by Assist); other failures stay `HomeAssistantError`.
- `number.py`: range of the low temperature warning.
- `translations/en.json`, `translations/fr.json`: labels and refusal messages.
- `README.md`:
  - name the Danfoss ECtemp Smart next to the DEVIreg Smart;
  - new section "Modes and presets": what each mode and preset does, the combinations, the refusals,
    the return to the previous mode, the difference with the app (a temperature set in Auto is an
    override; the app changes the period setpoint instead).
- `docs/PROTOCOL.md`: `NVM_SCHEDULER_MODE`; the app's end of pause (5, 7, 0 to the whole zone);
  the return to manual after a pause; leaving pause and vacation.

## Automations (outside the repository)

Deployed by the user after the release.

- **Window pause blueprint:**
  - on a long enough open window, a thermostat heating normally (Auto or Manual, preset None or
    `home`) is paused and the helper notes "pause requested"; the pause is re-sent until confirmed
    (on any thermostat change, on reconnection, every 5 minutes), then the helper notes "paused";
  - once windows stay closed, a thermostat still in that pause gets preset None and the helper is
    cleared;
  - a pause ended by someone else while a window is open is a takeover: the helper is cleared;
  - the "Max pause to restore an override" input and the saved mode and time are removed.
- **Tempo (red-day setback automation):**
  - new rule: on a red day in peak hours, during a comfort period, going back yourself from your own
    override to None turns the "Tempo cancelled" helper off and sets the reduction again;
  - setting a temperature, or preset `home` (now the comfort setpoint), is still a takeover until the
    end of the period;
  - the "living with the window blueprint" section is rewritten; the "short pause across the end of
    a comfort period" limit goes away. The new rule can be deployed before the release.

## Tests

- Unit tests (pytest, fake thermostat): every row of the transition table and the general rule, the
  exact bytes sent; refusals; `turn_on`; base mode from the last state seen, from a fresh
  `NVM_SCHEDULER_MODE` after a reconnection, and a stale one ignored; temperature refused in pause
  and vacation; the warning range; translations present for every new key.
- On hardware, after installation (added to the local test guide):
  1. Manual, Pause, None: back to manual; Manual + Pause shown during the pause.
  2. `home` from Manual: Auto, override at the comfort setpoint.
  3. A preset from Off: refused; then turn on: back to the previous mode.
  4. + in pause: refused.
  5. Restart Home Assistant during a pause started from manual: still Manual + Pause.
  6. Override, then a pause spanning a schedule period change, then None.
  7. The window blueprint and Tempo once updated.

## Release notes (0.1.8.0)

Warn about the three changes visible to automations: None after a pause or vacation no longer
forces Auto; preset `home` uses the comfort setpoint; presets are refused in Off.

## 0.1.8.1 (after the hardware tests of 2026-12-11)

- The state read back with the commands is answered before they apply (the old state), and leaving
  a pause for manual goes through the base mode (6, 2, 1). A mode change now waits for the state of
  the requested mode (`mode_reached`); None and turn on wait for any state other than the one left.
  A script setting a mode then a temperature failed with "did not confirm its new mode".
- Pause from an override sends 4 alone, like the app: after the pause the thermostat returns to the
  override, or drops it itself if its period ended during the pause (both seen on hardware).
  So an explicit mode leaving a pause on the schedule sends 5, 7, then the mode (the app's "use the
  schedule" is 5, 7, 0): otherwise Auto from such a pause would bring the override back (found by
  the code review).
- `docs/PROTOCOL.md`: the app's end of pause is 5 alone; 5, 7, 0 to the zone is its "use the
  schedule"; turning on from the thermostat's button restarts it.

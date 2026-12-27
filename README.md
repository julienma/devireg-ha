# DEVIreg Smart for Home Assistant

Custom integration for Danfoss DEVIreg Smart Wi-Fi floor heating thermostats, also sold by
Danfoss as ECtemp Smart (same thermostat, same protocol; DEVIsmart or ECtemp Smart app).

> **Status:** early but working. Runs daily against a real DEVIreg Smart
> (firmware 1.0.127): pairing, live push updates, mode and setpoint control.
> The protocol is a Python port of [OpenSDG](https://github.com/Sonic-Amiga/opensdg),
> with tests against a simulated Danfoss server. Danfoss Icon is not supported.

A fork of [infestdead/devireg-ha](https://github.com/infestdead/devireg-ha), maintained on its own:
report issues here.

## How it works

DEVIreg Smart has no local API. The thermostats and the DEVIsmart app talk
through Danfoss's SecureDeviceGrid cloud relay. This integration joins your
house the same way another phone would: you generate a one-time code in the
app, Home Assistant pairs with the app, receives the list of thermostats, and
then connects to each one. Updates are pushed by the thermostats, no polling.

Things to know:

- A thermostat accepts only about two connections at once. If the app is open
  on two phones and Home Assistant connects too, one of them may be refused.
- Pairing creates a key that lives only in Home Assistant's config entry. If
  you remove the integration, pair again with a new code.
- Coming from the Devismart MQTT add-on (ha-devi-mqtt)? Choose *Import from the
  Devismart MQTT add-on* and paste its `devi_config.json`: Home Assistant
  reuses the add-on's key, so no new code and no extra user in the app. Stop
  the add-on first and keep it stopped, as both would use the same identity.

## Installation

[![Open your Home Assistant instance and open this repository in HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=julienma&repository=devireg-ha&category=integration)

1. Open **Marketplace** in Home Assistant 2026.11 or later (on older versions,
   **HACS**), add `https://github.com/julienma/devireg-ha` as a custom
   repository (⋮ > Custom repositories, category *Integration*), open
   **DEVIreg Smart**, select **Download**, and restart Home Assistant. The
   catalog's *DEVIreg Smart* is the original project, with the same domain:
   if it is downloaded, remove that download first.
2. Go to Settings > Devices & services > Add integration > **DEVIreg Smart**.
3. Choose *Pair with a code from the DEVIsmart app*. In the app, open Settings
   > Share house > Generate OTP, enter the code, and keep the app open until
   pairing finishes. Pairing works with the Android and the iOS app. (Or
   import from the Devismart MQTT add-on, see above.)

### Thermostats added or removed later

Pair the house again: Settings > Devices & services > DEVIreg Smart > ⋮ on
the house > **Reconfigure**, with a new code from the app (Settings > Share
house > Generate OTP). Home Assistant keeps its key, its entities and their
history; the list of thermostats and the house name are refreshed. The
thermostats are unavailable for about a minute meanwhile.

A thermostat no longer in the house stays, unavailable, so nothing is lost if
it went missing by mistake. Delete it from its device page (⋮ > Delete),
offered once it has left the house.

## Entities (per thermostat)

| Platform | Entities |
| --- | --- |
| Climate | Target temperature; Auto (weekly schedule), Manual, Off; presets *Comfort until the next period*, *Vacation*, *Pause (frost protection)* (see [Modes and presets](#modes-and-presets)) |
| Sensor | Room temperature, floor temperature, heating time (7 days, 30 days, total), energy in kWh (7 days, 30 days, total), heater power; Wi-Fi signal and relay switch count (diagnostic, disabled by default) |
| Binary sensor | Heating, window open; problems: sensor disconnected, sensor short circuit, overheat, unrecoverable error |
| Switch | Open window detection, forecast, screen lock, minimum floor temperature |
| Number | Comfort, economy, manual, vacation and frost protection temperatures; min/max floor temperature; low temperature warning; display brightness |

The climate entity's current temperature is the sensor the thermostat
regulates on (floor or room, from its installer setup); both readings are
also available as attributes.

Energy is estimated the same way the DEVIsmart app does it: heater on-time
multiplied by the heater power set during installation. Use *Energy (total)*
in the Energy dashboard. Thermostats wired to an external relay report no
power, so their energy sensors stay empty.

Measured temperatures are shown to a tenth of a degree (thermostats report
hundredths, which are noise). The diagnostics download includes, per
thermostat, the number and duration of outages since Home Assistant started,
its longest silences, and the commands sent just before a connection was lost
without any answer.

For thermostats that keep going offline, three diagnostic sensors (disabled
by default) show the firmware's Wi-Fi disconnections, cloud disconnections and
restarts. Cloud disconnections are counted since the thermostat last
restarted: on a healthy thermostat they stay near 0. On one that keeps going
offline they can climb every 7 to 8 seconds, around 11,000 a day: the
thermostat keeps failing to reconnect to the Danfoss server, even while Home
Assistant still reaches it, and it restarts on its own a few times a day. Home
Assistant sees those restarts as outages of one to three minutes. The Danfoss
server closes these connections; nothing in Home Assistant or on your network
is known to fix it (see [the protocol notes](docs/PROTOCOL.md#9-limits-and-behaviour)).
A thermostat clock
that drifts by more than 2 minutes, which shifts its weekly schedule, is
reported once in the log.

The climate entity's `schedule_period` attribute is `comfort` or `economy`
while the thermostat follows its schedule, and empty otherwise (override,
pause, manual, vacation, off). Automations can use it to act at the start of
a comfort period.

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
- A pause started during an override keeps it underneath, as with the app: when the pause ends, the
  override comes back if its schedule period is not over; otherwise the thermostat follows the
  schedule.
- **Turn on** from Off returns to the base mode.
- Presets are refused while Off, so that an automation never starts an Off thermostat heating.
- Setting the target temperature: in Auto it holds it until the next schedule period (an override);
  the DEVIsmart app changes the current period's comfort or economy setpoint for every day instead,
  which you can do with the *Comfort temperature* and *Economy temperature* entities. In Manual it
  changes the manual setpoint. It is refused during a pause, a vacation (use the *Frost protection
  temperature* or *Vacation temperature* entity, a durable setting) and while Off.
- Looking at the setpoint on the thermostat itself also sets an override: the first press shows the
  measured temperature, the second one the setpoint, and the thermostat then holds the value shown
  until the next schedule period, even if you do not change it. That can replace a temperature set
  from Home Assistant.
- A mode or preset change returns once the thermostat reports the requested state (5 s at most), so
  a script can set a temperature right after it. `climate.set_temperature` with an `hvac_mode` changes
  the mode first.
- Planned vacations: see [Dated vacations](#dated-vacations).
- Weekly schedule: see [Weekly schedule](#weekly-schedule).

## Dated vacations

Two actions plan the thermostats' own vacation, like *Planifier la période* in the app. The
thermostats then start and end it by themselves, even if Home Assistant or the cloud is down at that
time, and return to their mode (Auto or Manual).

- `devireg.set_vacation`: `end` (required) and `start` (optional, now by default). An end in the
  past, or before the start, is refused; a start in the past becomes now. A thermostat that is off
  is left off. Dates without a time zone are in Home Assistant's.
- `devireg.cancel_vacation`: cancels the vacation planned or under way. Preset *None* still ends a
  vacation under way.

Both take the usual target. Without one (or with `entity_id: all`), they apply to every DEVIreg
thermostat, as the app does; with one, only to the DEVIreg thermostats in it. An empty target list
selects nothing and is refused. If a thermostat cannot get the request (its house is not loaded or
not reachable), the error names it, and the others still get the request. The *Actions* tool in the
developer tools insists on a target: give it `entity_id: all` for the whole house.

The climate entity's `vacation_start` and `vacation_end` attributes show the vacation planned or
under way (an immediate vacation, preset *Vacation*, has no end), and are empty otherwise. A vacation
that has already started only shows while the thermostat is in vacation: the period the thermostat
writes back after a cancel or an end is not shown.

When a vacation ends by itself, the thermostat keeps it marked as planned, and the app then says a
vacation is under way, though none is. `devireg.cancel_vacation` clears it. A vacation planned in the
app does the same.

The thermostats read vacation dates as their local time, so the integration writes them in Home
Assistant's time zone, and they start and end at the time you asked. The DEVIsmart app writes UTC
instead: a vacation planned in the app runs early by the UTC offset (an hour in winter in France),
and the attributes show the times it really runs. A vacation planned from Home Assistant shows late
by the same offset in the app.

A floor takes hours to warm up: end the vacation before you arrive. For example, in an automation
with an `input_datetime.arrival` (it needs both date and time) and an
`input_number.heating_lead_hours`. The condition skips a trip shorter than the lead time, which the
action would refuse:

```yaml
actions:
  - condition: template
    value_template: >
      {{ (states('input_datetime.arrival') | as_datetime | as_local)
         - timedelta(hours=states('input_number.heating_lead_hours') | float) > now() }}
  - action: devireg.set_vacation
    data:
      end: >
        {{ ((states('input_datetime.arrival') | as_datetime | as_local)
            - timedelta(hours=states('input_number.heating_lead_hours') | float)).isoformat() }}
```

## Weekly schedule

Each thermostat's weekly schedule can be read and changed from Home Assistant: comfort periods, up to
5 a day. The rest of the day is economy. The schedule codec and the card come from upstream
([infestdead/devireg-ha](https://github.com/infestdead/devireg-ha)).

**Schedule sensor.** `sensor.<room>_schedule` ("Programme" in French). Its state is `comfort` or
`economy`, as the weekly schedule says now. It is the schedule, not what the thermostat does: during
an override, a vacation or a pause it still follows the schedule. The climate entity's
`schedule_period` attribute is what the thermostat really runs. Attributes:

- `next_change`: when the schedule next switches between comfort and economy (empty if the week has
  no period).
- `schedule`: the whole week, in the format of `devireg.set_schedule`, so an automation can save it
  and write it back.

The sensor is unavailable until the schedule has been received. The thermostat does not report a
change made in the app, so the integration reads the schedule every 5 minutes: a change made in the
app shows within 5 minutes.

**`devireg.set_schedule`.** Writes the schedule of the thermostats in the target:

```yaml
action: devireg.set_schedule
target:
  entity_id: climate.bathroom
data:
  schedule:
    mon: [["06:00", "08:30"], ["17:00", "22:00"]]
    sat: []
```

- A target is required, unlike the vacation actions: rewriting the whole house by accident must not be
  possible. `entity_id: all` is accepted. Any DEVIreg entity of a thermostat, named in the target,
  selects it (the card targets the Schedule sensors); through a device, an area, a floor or a label,
  only its climate entity counts.
- Days are `mon` to `sun` (full English names also work). Days left out keep their periods; an empty
  list clears a day.
- A period is `["06:00", "08:30"]` or `{start: "06:00", end: "08:30"}`. At most 5 periods a day,
  times on the quarter hour, start before end, no overlap. `24:00` is allowed as an end.
- Nothing is written if a thermostat's schedule is not known yet, because the days left out come from
  it. The error names those thermostats. Errors are translated.
- If some thermostats cannot get it, the error names them, and the others still get it.

**Schedule card.** Loaded automatically: there is no resource to add.

```yaml
type: custom:devireg-schedule-card
entity: sensor.bathroom_schedule
title: Bathroom
```

For thermostats that share a schedule (a zone in the app), give a list:

```yaml
type: custom:devireg-schedule-card
entities:
  - sensor.entree_schedule
  - sensor.couloir_schedule
```

The card shows the first one's week, notes the thermostats that differ, and Save writes all of them.
List every thermostat of the zone: each thermostat keeps its own schedule, and the DEVIsmart app shows
a single one for the whole zone, so a thermostat left out would drift from the others with nothing in
the app to show it.
`title` is optional. The card is in English or French, after Home Assistant's language.

**Comfort and economy as a range.** Off by default. Turn it on in Settings, Devices & services,
DEVIreg Smart, Configure (changing it reloads the house). When the thermostat follows its schedule
with no override, the climate card then shows two handles: economy and comfort. In every other case
(manual, override, vacation, pause, Off) it shows the single setpoint as before. Home Assistant draws
the range for heating and cooling: economy, the low handle, is orange (heat below it) and comfort,
the high one, is blue (cool above it). The integration cannot change these colours; HomeKit likewise
calls them heating and cooling thresholds. After turning the option on or off, reload the HomeKit Bridge
integration (or restart Home Assistant): HomeKit Bridge does not rebuild an accessory whose features
change across a reload, and would keep showing a single, stale setpoint.

This changes what the handles do. Moving them changes the schedule's setpoints for every day, like the
main screen of the DEVIsmart app, instead of an override until the next period (HomeKit and Siri
change them too). To get warm now without touching the schedule, use preset *Comfort until the next
period* (`home`), or the thermostat's own screen. `climate.set_temperature` with `temperature` still
sets an override. Outside schedule mode, the handles are refused.

## Development

Python 3.14, like Home Assistant 2026.x:

```bash
pip install pytest-homeassistant-custom-component PyNaCl
pytest
```

The protocol is described in [`docs/PROTOCOL.md`](docs/PROTOCOL.md).
`custom_components/devireg/sdg/` is the SecureDeviceGrid client,
`dominion.py` the thermostat message format, `api.py` the house/thermostat
model, and the rest is Home Assistant glue.

## License

Licensed under the GNU General Public License v3.0 (see `LICENSE`).

The SecureDeviceGrid client in `custom_components/devireg/sdg/` is a port of
[OpenSDG](https://github.com/Sonic-Amiga/opensdg) by Pavel Fedin, also GPL-3.0.

SecureDeviceGrid is proprietary technology of Trifork. This project is not
affiliated with or endorsed by Danfoss or Trifork.

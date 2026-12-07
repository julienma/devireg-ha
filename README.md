# DEVIreg Smart for Home Assistant

Custom integration for Danfoss DEVIreg Smart Wi-Fi floor heating thermostats.

> **Status:** early but working. Runs daily against a real DEVIreg Smart
> (firmware 1.0.127): pairing, live push updates, mode and setpoint control.
> The protocol is a Python port of [OpenSDG](https://github.com/Sonic-Amiga/opensdg),
> with tests against a simulated Danfoss server. Danfoss Icon is not supported.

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

[![Open your Home Assistant instance and open this repository in HACS.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=infestdead&repository=devireg-ha&category=integration)

1. Open **Marketplace** in Home Assistant 2026.11 or later (on older versions,
   **HACS**), search for **DEVIreg Smart**, select **Download**, and restart
   Home Assistant.
2. Go to Settings > Devices & services > Add integration > **DEVIreg Smart**.
3. Choose *Pair with a code from the DEVIsmart app*. In the app, open Settings
   > Share house > Generate OTP, enter the code, and keep the app open until
   pairing finishes. (Or import from the Devismart MQTT add-on, see above.)

If DEVIreg Smart doesn't show up in the search, add this repository as a
custom repository (⋮ > Custom repositories, category *Integration*), then
continue with step 1.

## Entities (per thermostat)

| Platform | Entities |
| --- | --- |
| Climate | Target temperature; Auto (weekly schedule), Heat (manual), Off; presets *At home* (until next schedule period), *Vacation*, *Pause (frost protection)* |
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

In Auto mode, changing the target temperature holds it until the next
schedule period (an override, preset *Home*). The DEVIsmart app edits the
current period's comfort or economy setpoint for every day instead; those
setpoints are available as number entities.
Turning a thermostat on from Off resumes its weekly schedule.

Measured temperatures are shown to a tenth of a degree (thermostats report
hundredths, which are noise). The diagnostics download includes, per
thermostat, the number and duration of outages since Home Assistant started.

For thermostats that keep going offline, three diagnostic sensors (disabled
by default) show the firmware's Wi-Fi disconnections, cloud disconnections and
restarts. A thermostat clock that drifts by more than 2 minutes, which shifts
its weekly schedule, is reported once in the log.

The climate entity's `schedule_period` attribute is `comfort` or `economy`
while the thermostat follows its schedule, and empty otherwise (override,
pause, manual, vacation, off). Automations can use it to act at the start of
a comfort period.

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

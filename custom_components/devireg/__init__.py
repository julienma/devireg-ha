"""The DEVIreg Smart integration."""

from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EVENT_HOMEASSISTANT_STOP, Platform
from homeassistant.core import Event, HomeAssistant
from homeassistant.exceptions import ConfigEntryNotReady
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.typing import ConfigType
from homeassistant.util import dt as dt_util

from .api import CannotConnect, DeviRegHouse, Room
from .const import CONF_NAME, CONF_PEER_ID, CONF_PRIVATE_KEY, CONF_ROOMS, DOMAIN
from .coordinator import DeviRegCoordinator
from .services import async_setup_services

PLATFORMS: list[Platform] = [
    Platform.BINARY_SENSOR,
    Platform.CLIMATE,
    Platform.NUMBER,
    Platform.SENSOR,
    Platform.SWITCH,
]

type DeviRegConfigEntry = ConfigEntry[DeviRegCoordinator]

# Set up from the UI only; async_setup only registers the actions
CONFIG_SCHEMA = cv.config_entry_only_config_schema(DOMAIN)


async def async_setup(hass: HomeAssistant, config: ConfigType) -> bool:
    """Register the actions, shared by every house."""
    async_setup_services(hass)
    return True


async def async_setup_entry(hass: HomeAssistant, entry: DeviRegConfigEntry) -> bool:
    """Set up a DEVIreg Smart house from a config entry."""
    rooms = [Room(room[CONF_PEER_ID], room[CONF_NAME]) for room in entry.data[CONF_ROOMS]]
    # Vacation dates are the thermostats' local time: the house's zone
    house = DeviRegHouse(
        entry.data[CONF_PRIVATE_KEY], rooms, time_zone=dt_util.get_default_time_zone
    )
    coordinator = DeviRegCoordinator(hass, entry, house)
    try:
        await coordinator.async_start()
    except CannotConnect as err:
        raise ConfigEntryNotReady(str(err)) from err

    entry.runtime_data = coordinator
    entry.async_on_unload(coordinator.async_stop)

    async def _on_stop(_event: Event) -> None:
        await coordinator.async_stop()

    # Entries are not unloaded on shutdown, so close connections explicitly
    entry.async_on_unload(hass.bus.async_listen_once(EVENT_HOMEASSISTANT_STOP, _on_stop))
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: DeviRegConfigEntry) -> bool:
    """Unload a config entry."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)

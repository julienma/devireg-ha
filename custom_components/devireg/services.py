"""Actions of the DEVIreg Smart integration: dated vacations.

Registered for the integration rather than per entity, so that the target is
optional: without one, every DEVIreg thermostat, as the app always applies
vacations to the whole house.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import inspect
import logging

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

_LOGGER = logging.getLogger(__name__)

# Older Home Assistant releases took hass first
_EXTRACT_TAKES_HASS = "hass" in inspect.signature(service.async_extract_entity_ids).parameters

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
            thermostat = house.thermostats.get(peer_id) if house else None
            found.append((entity_id, thermostat or room[CONF_NAME]))
    # By presence, not truthiness: an empty target selects nothing, not the house
    if any(key in call.data for key in TARGET_FIELDS) and (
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
    if _EXTRACT_TAKES_HASS:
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
        elif isinstance(result, Exception):
            # One thermostat's bug must not hide the outcome of the others
            _LOGGER.error("Vacation request failed for %s", thermostat.name, exc_info=result)
            failed.append(thermostat.name)
        elif isinstance(result, BaseException):
            raise result
    if failed:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key="vacation_not_sent",
            translation_placeholders={"names": ", ".join(failed)},
        )

"""Actions of the DEVIreg Smart integration: dated vacations and the weekly schedule.

Registered for the integration rather than per entity, so that the target is
optional: without one, every DEVIreg thermostat, as the app always applies
vacations to the whole house. The weekly schedule always needs a target.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
import inspect
import logging
from typing import Any

from homeassistant.components.climate import DOMAIN as CLIMATE_DOMAIN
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

from . import schedule
from .api import DeviRegError, Thermostat
from .const import CONF_NAME, CONF_PEER_ID, CONF_ROOMS, DOMAIN

_LOGGER = logging.getLogger(__name__)

# Older Home Assistant releases took hass first
_EXTRACT_TAKES_HASS = "hass" in inspect.signature(service.async_extract_entity_ids).parameters

SERVICE_SET_VACATION = "set_vacation"
SERVICE_CANCEL_VACATION = "cancel_vacation"
ATTR_START = "start"
ATTR_END = "end"
MAX_VACATION_YEAR = 2099
TARGET_FIELDS = (ATTR_ENTITY_ID, ATTR_DEVICE_ID, ATTR_AREA_ID, ATTR_FLOOR_ID, ATTR_LABEL_ID)

SET_VACATION_SCHEMA = vol.Schema(
    {
        vol.Required(ATTR_END): cv.datetime,
        vol.Optional(ATTR_START): cv.datetime,
        **cv.ENTITY_SERVICE_FIELDS,
    }
)
CANCEL_VACATION_SCHEMA = vol.Schema(cv.ENTITY_SERVICE_FIELDS)

SERVICE_SET_SCHEDULE = "set_schedule"
ATTR_SCHEDULE = "schedule"
SET_SCHEDULE_SCHEMA = vol.Schema({vol.Required(ATTR_SCHEDULE): dict, **cv.ENTITY_SERVICE_FIELDS})

_FULL_DAYS = ("monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday")
_DAY_NAMES = {**{day: day for day in schedule.DAYS}, **dict(zip(_FULL_DAYS, schedule.DAYS, strict=True))}


@callback
def async_setup_services(hass: HomeAssistant) -> None:
    """Register the actions, once for every house."""
    hass.services.async_register(
        DOMAIN, SERVICE_SET_VACATION, _set_vacation, schema=SET_VACATION_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_CANCEL_VACATION, _cancel_vacation, schema=CANCEL_VACATION_SCHEMA
    )
    hass.services.async_register(
        DOMAIN, SERVICE_SET_SCHEDULE, _set_schedule, schema=SET_SCHEDULE_SCHEMA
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
    # The thermostat keeps the year as year - 2000 in one byte: a later date
    # would fail while encoding, logged as a bug instead of refused
    if end.year > MAX_VACATION_YEAR:
        raise _refused("vacation_too_far")
    await _run(*await _targets(call), lambda thermostat: thermostat.set_vacation(start, end))


async def _cancel_vacation(call: ServiceCall) -> None:
    await _run(*await _targets(call), lambda thermostat: thermostat.cancel_vacation())


def _parse_periods(day: str, value: Any) -> list[tuple[int, int]]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise ValueError(f"{day}: expected a list of periods")  # noqa: TRY004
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
        if day in days:
            # "mon" and "monday" together: one would silently replace the other
            raise ValueError(f"{day} is given twice")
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
    # Only the days given are re-encoded: the others keep the thermostat's bytes
    await _run(
        thermostats, [], lambda thermostat: thermostat.set_schedule(days), "schedule_not_sent"
    )


async def _targets(call: ServiceCall) -> tuple[list[Thermostat], list[str]]:
    """The DEVIreg thermostats in the call's target (all of them without one).

    An entity named in the target selects its thermostat whatever entity it
    is: the schedule card targets the Schedule sensors. Through a device, an
    area, a floor or a label, only the climate entity counts, so that a sensor
    moved to another area does not bring its thermostat into that area.

    Also the names of those targeted whose house is not loaded (setup failed
    or retrying): they cannot get the request, and must not be skipped
    silently. Houses the user disabled are left out.
    """
    hass = call.hass
    registry = er.async_get(hass)
    # Each thermostat: its entities, its climate entity, itself (or its name)
    found: list[tuple[set[str], str | None, Thermostat | str]] = []
    for entry in hass.config_entries.async_entries(DOMAIN):
        if entry.disabled_by is not None:
            continue
        house = entry.runtime_data.house if entry.state is ConfigEntryState.LOADED else None
        # Unique IDs are "<peer_id>_<key>"
        entities: dict[str, set[str]] = {}
        climates: dict[str, str] = {}
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id):
            peer_id = entity.unique_id.split("_", 1)[0]
            entities.setdefault(peer_id, set()).add(entity.entity_id)
            if entity.domain == CLIMATE_DOMAIN:
                climates[peer_id] = entity.entity_id
        for room in entry.data[CONF_ROOMS]:
            peer_id = room[CONF_PEER_ID]
            thermostat = house.thermostats.get(peer_id) if house else None
            found.append(
                (entities.get(peer_id, set()), climates.get(peer_id), thermostat or room[CONF_NAME])
            )
    # By presence, not truthiness: an empty target selects nothing, not the house
    if any(key in call.data for key in TARGET_FIELDS) and (
        call.data.get(ATTR_ENTITY_ID) != ENTITY_MATCH_ALL
    ):
        named = set(call.data.get(ATTR_ENTITY_ID) or ())
        selected = await _referenced_entity_ids(call)
        found = [
            (ids, climate, target)
            for ids, climate, target in found
            if ids & named or climate in selected
        ]
    if not found:
        raise _refused("no_thermostat_targeted")
    return (
        [target for *_ids, target in found if isinstance(target, Thermostat)],
        [target for *_ids, target in found if isinstance(target, str)],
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
    error_key: str = "vacation_not_sent",
) -> None:
    """Act on every thermostat; then name the ones that did not get the request."""
    results = await asyncio.gather(*(action(t) for t in thermostats), return_exceptions=True)
    failed = list(not_loaded)
    for thermostat, result in zip(thermostats, results, strict=True):
        if isinstance(result, DeviRegError):
            failed.append(thermostat.name)
        elif isinstance(result, Exception):
            # One thermostat's bug must not hide the outcome of the others
            _LOGGER.error("Request failed for %s", thermostat.name, exc_info=result)
            failed.append(thermostat.name)
        elif isinstance(result, BaseException):
            raise result
    if failed:
        raise HomeAssistantError(
            translation_domain=DOMAIN,
            translation_key=error_key,
            translation_placeholders={"names": ", ".join(failed)},
        )

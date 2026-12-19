"""Dated vacations inside Home Assistant: the actions and the attributes."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta

from homeassistant.config_entries import ConfigEntryDisabler, ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import area_registry as ar, device_registry as dr, entity_registry as er
from homeassistant.util import dt as dt_util
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.devireg import api, dominion
from custom_components.devireg.const import DOMAIN
from custom_components.devireg.dominion import Code, ControlState

from .test_climate import _writes, house_with
from .test_protocol import _packet


def _soon(**delta) -> datetime:
    return dt_util.utcnow().replace(microsecond=0) + timedelta(**delta)


def _local(value: datetime | None) -> datetime | None:
    """A date as the thermostats keep it: Home Assistant's local time, no zone."""
    return dt_util.as_local(value).replace(tzinfo=None) if value is not None else None


def _period(start: datetime | None, end: datetime | None, planned: bool = True) -> bytes:
    return _packet(
        Code.SCHEDULER_AWAY, dominion.encode_period(_local(start), _local(end))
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


def _planned(start: datetime, end: datetime) -> bytes:
    return dominion.write_away(_local(start), _local(end)) + dominion.write_bool(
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
        # async_get_device(identifiers=...) is deprecated in recent releases
        entry = hass.config_entries.async_entries(DOMAIN)[0]
        device = next(
            d
            for d in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
            if (DOMAIN, fake.peer_id) in d.identifiers
        )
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


async def test_an_end_after_2099_is_refused(hass: HomeAssistant, socket_enabled) -> None:
    """The thermostat keeps the year in one byte: refused, not a traceback."""
    async with house_with(hass, ControlState.AT_HOME) as fake:
        with pytest.raises(ServiceValidationError) as error:
            await _call(hass, "set_vacation", {"end": "2300-01-01 12:00:00"})
        assert error.value.translation_key == "vacation_too_far"
        assert _writes(fake) == []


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
        # Prefix byte, class, code (2), length: then the period (length byte, 14 bytes)
        start, written_end = dominion.decode_value(dominion.INTERVAL, message[5:20])
        assert abs((start - _local(before)).total_seconds()) < 2
        assert written_end == _local(end)


async def test_a_vacation_is_written_in_the_house_s_local_time(
    hass: HomeAssistant, socket_enabled
) -> None:
    """The thermostat reads the dates in its local time (the app's UTC runs early)."""
    assert hass.config.time_zone != "UTC"
    end = (dt_util.now() + timedelta(days=8)).replace(hour=18, minute=0, second=0, microsecond=0)
    async with house_with(hass, ControlState.AT_HOME) as fake:
        await _call(hass, "set_vacation", {"start": _soon(days=1), "end": end})
        message = await fake.message_starting_with(dominion.write(Code.SCHEDULER_AWAY, b"")[:4])
        _, written_end = dominion.decode_value(dominion.INTERVAL, message[5:20])
        assert (written_end.hour, written_end.minute) == (18, 0)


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


async def test_an_empty_target_selects_nothing(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.AT_HOME) as fake:
        with pytest.raises(ServiceValidationError) as error:
            await _call(hass, "set_vacation", {"entity_id": [], "end": _soon(days=8)})
        assert error.value.translation_key == "no_thermostat_targeted"
        assert _writes(fake) == []


async def test_entity_id_all_reaches_every_thermostat(
    hass: HomeAssistant, socket_enabled
) -> None:
    start, end = _soon(days=1), _soon(days=8)
    async with house_with(hass, ControlState.AT_HOME) as fake:
        await _call(hass, "set_vacation", {"entity_id": "all", "start": start, "end": end})
        assert await fake.message_starting_with(_planned(start, end))


async def test_cancel_names_a_thermostat_not_reached(
    hass: HomeAssistant, socket_enabled
) -> None:
    async with house_with(hass, ControlState.AT_HOME, other_rooms=1) as fake:
        with pytest.raises(HomeAssistantError) as error:
            await _call(hass, "cancel_vacation", {})
        assert error.value.translation_placeholders == {"names": "Room 0"}
        assert await fake.message_starting_with(dominion.write_away_cleared())


async def test_a_disabled_house_is_left_out(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.AT_HOME) as fake:
        MockConfigEntry(
            domain=DOMAIN,
            data={"rooms": [{"peer_id": "cd" * 32, "name": "Garage"}]},
            disabled_by=ConfigEntryDisabler.USER,
        ).add_to_hass(hass)
        await _call(hass, "cancel_vacation", {})
        assert await fake.message_starting_with(dominion.write_away_cleared())


async def test_an_unexpected_error_does_not_hide_the_others(
    hass: HomeAssistant, socket_enabled, monkeypatch
) -> None:
    original = api.Thermostat.set_vacation

    async def broken(self, start, end):
        if self.name == "Room 0":
            raise RuntimeError("boom")
        return await original(self, start, end)

    monkeypatch.setattr(api.Thermostat, "set_vacation", broken)
    start, end = _soon(days=1), _soon(days=8)
    async with house_with(hass, ControlState.AT_HOME, other_rooms=1) as fake:
        with pytest.raises(HomeAssistantError) as error:
            await _call(hass, "set_vacation", {"start": start, "end": end})
        assert error.value.translation_placeholders == {"names": "Room 0"}
        assert await fake.message_starting_with(_planned(start, end))


async def _area_with(hass: HomeAssistant, entity_id: str) -> str:
    area = ar.async_get(hass).async_create("Living room")
    er.async_get(hass).async_update_entity(entity_id, area_id=area.id)
    return area.id


async def test_an_area_reaches_the_thermostat_whose_device_is_in_it(
    hass: HomeAssistant, socket_enabled
) -> None:
    start, end = _soon(days=1), _soon(days=8)
    async with house_with(hass, ControlState.AT_HOME, other_rooms=1) as fake:
        area_id = ar.async_get(hass).async_create("Bathroom area").id
        device_id = er.async_get(hass).async_get("climate.bathroom").device_id
        dr.async_get(hass).async_update_device(device_id, area_id=area_id)
        # Room 0 is never reachable: no error means it was not targeted
        await _call(hass, "set_vacation", {"area_id": area_id, "start": start, "end": end})
        assert await fake.message_starting_with(_planned(start, end))


async def test_a_sensor_moved_to_an_area_does_not_bring_its_thermostat(
    hass: HomeAssistant, socket_enabled
) -> None:
    async with house_with(hass, ControlState.AT_HOME) as fake:
        area_id = await _area_with(hass, "sensor.bathroom_schedule")
        with pytest.raises(ServiceValidationError) as error:
            await _call(hass, "set_vacation", {"area_id": area_id, "end": _soon(days=8)})
        assert error.value.translation_key == "no_thermostat_targeted"
        await asyncio.sleep(0.1)
        assert _writes(fake) == []

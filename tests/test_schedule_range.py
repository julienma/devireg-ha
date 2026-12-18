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

"""Climate entity for DEVIreg Smart."""

from __future__ import annotations

from typing import Any

from homeassistant.components.climate import (
    ATTR_HVAC_MODE,
    ATTR_TARGET_TEMP_HIGH,
    ATTR_TARGET_TEMP_LOW,
    PRESET_AWAY,
    PRESET_HOME,
    PRESET_NONE,
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from . import DeviRegConfigEntry
from .api import (
    MODE_MANUAL,
    MODE_NONE,
    MODE_OFF,
    MODE_ON,
    MODE_OVERRIDE,
    MODE_PAUSE,
    MODE_SCHEDULE,
    MODE_VACATION,
    DeviRegError,
    RefusedError,
)
from .const import CONF_SCHEDULE_RANGE, DOMAIN, MAX_TEMP, MIN_TEMP, TEMP_STEP
from .coordinator import DeviRegCoordinator
from .dominion import Code, ControlState
from .entity import DeviRegEntity, all_thermostats

PRESET_FROST_PROTECTION = "frost_protection"

# Presets are the app's "special" modes; schedule and manual are HVAC modes
PRESET_TO_MODE = {
    PRESET_HOME: MODE_OVERRIDE,
    PRESET_AWAY: MODE_VACATION,
    PRESET_FROST_PROTECTION: MODE_PAUSE,
}
MODE_TO_PRESET = {mode: preset for preset, mode in PRESET_TO_MODE.items()}

HVAC_TO_MODE = {
    HVACMode.AUTO: MODE_SCHEDULE,
    HVACMode.HEAT: MODE_MANUAL,
    HVACMode.OFF: MODE_OFF,
}


async def async_setup_entry(
    hass: HomeAssistant,
    entry: DeviRegConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up one climate entity per thermostat."""
    coordinator = entry.runtime_data
    schedule_range = entry.options.get(CONF_SCHEDULE_RANGE, False)
    async_add_entities(
        DeviRegClimate(coordinator, peer_id, schedule_range)
        for peer_id in all_thermostats(coordinator)
    )


BASE_FEATURES = (
    ClimateEntityFeature.TARGET_TEMPERATURE
    | ClimateEntityFeature.PRESET_MODE
    | ClimateEntityFeature.TURN_ON
    | ClimateEntityFeature.TURN_OFF
)
# Following the schedule with no override: comfort and economy both apply
RANGE_STATES = (ControlState.AT_HOME, ControlState.AWAY)


class DeviRegClimate(DeviRegEntity, ClimateEntity):
    """A DEVIreg Smart floor heating thermostat."""

    _attr_name = None
    _attr_translation_key = "thermostat"
    # Home Assistant 2026.11 reads the native_* members and warns about the
    # plain ones unless both are provided; earlier releases only know the
    # plain ones. Provide both until 2026.11 is the minimum.
    _attr_native_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_temperature_unit = UnitOfTemperature.CELSIUS
    _attr_hvac_modes = list(HVAC_TO_MODE)
    _attr_preset_modes = [PRESET_NONE, *PRESET_TO_MODE]
    _attr_min_temp = MIN_TEMP
    _attr_max_temp = MAX_TEMP
    _attr_target_temperature_step = TEMP_STEP

    def __init__(
        self, coordinator: DeviRegCoordinator, peer_id: str, schedule_range: bool = False
    ) -> None:
        super().__init__(coordinator, peer_id, "climate")
        self._schedule_range = schedule_range
        # The single setpoint stays supported with the range: automations
        # (the Tempo ones) set an override with it. Home Assistant's card
        # shows the range whenever the single setpoint is empty.
        self._attr_supported_features = BASE_FEATURES | (
            ClimateEntityFeature.TARGET_TEMPERATURE_RANGE
            if schedule_range
            else ClimateEntityFeature(0)
        )

    @property
    def _showing_range(self) -> bool:
        return self._schedule_range and self.thermostat.control_state in RANGE_STATES

    @property
    def native_current_temperature(self) -> float | None:
        return self.thermostat.regulated_temperature

    @property
    def current_temperature(self) -> float | None:
        return self.native_current_temperature

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        start, end = self.thermostat.vacation_period()
        return {
            "floor_temperature": self.thermostat.measured(Code.HEATING_TEMPERATURE_FLOOR),
            "room_temperature": self.thermostat.measured(Code.HEATING_TEMPERATURE_ROOM),
            # Lets automations act at the start of a comfort period
            "schedule_period": self.thermostat.schedule_period,
            # The vacation planned or under way (no end: until cancelled)
            "vacation_start": dt_util.as_local(start) if start else None,
            "vacation_end": dt_util.as_local(end) if end else None,
        }

    @property
    def native_target_temperature(self) -> float | None:
        if self._showing_range:
            return None
        return self.thermostat.target_temperature

    @property
    def target_temperature(self) -> float | None:
        return self.native_target_temperature

    @property
    def native_target_temperature_low(self) -> float | None:
        if not self._showing_range:
            return None
        return self.thermostat.get(Code.SCHEDULER_SETPOINT_ECONOMY)

    @property
    def target_temperature_low(self) -> float | None:
        return self.native_target_temperature_low

    @property
    def native_target_temperature_high(self) -> float | None:
        if not self._showing_range:
            return None
        return self.thermostat.get(Code.SCHEDULER_SETPOINT_COMFORT)

    @property
    def target_temperature_high(self) -> float | None:
        return self.native_target_temperature_high

    @property
    def hvac_mode(self) -> HVACMode | None:
        mode = self.thermostat.mode
        if mode is None:
            return None
        if mode == MODE_OFF:
            return HVACMode.OFF
        # During a pause or vacation, the mode the thermostat will return to
        if self.thermostat.base_mode == MODE_MANUAL:
            return HVACMode.HEAT
        return HVACMode.AUTO

    @property
    def hvac_action(self) -> HVACAction | None:
        if self.thermostat.mode == MODE_OFF:
            return HVACAction.OFF
        heating = self.thermostat.get(Code.SYSTEM_HEATING_INFO)
        if heating is None:
            return None
        return HVACAction.HEATING if heating else HVACAction.IDLE

    @property
    def preset_mode(self) -> str | None:
        return MODE_TO_PRESET.get(self.thermostat.mode, PRESET_NONE)

    async def _call(self, coro) -> None:
        try:
            await coro
        except RefusedError as err:
            # The user's mistake: a translated message, no error in the log
            raise ServiceValidationError(translation_domain=DOMAIN, translation_key=err.key) from err
        except DeviRegError as err:
            raise HomeAssistantError(str(err)) from err

    async def async_set_temperature(self, **kwargs: Any) -> None:
        hvac_mode = kwargs.get(ATTR_HVAC_MODE)
        if hvac_mode == HVACMode.OFF and kwargs.get(ATTR_TEMPERATURE) is not None:
            # Refused before turning off, rather than half done
            raise ServiceValidationError(
                translation_domain=DOMAIN, translation_key="temperature_while_off"
            )
        # The mode first: the temperature then goes to the new mode's setpoint
        if hvac_mode is not None:
            # Validated like the set_hvac_mode service (set_temperature accepts
            # any HVAC mode)
            await self.async_handle_set_hvac_mode_service(hvac_mode)
            if self.thermostat.mode != HVAC_TO_MODE[hvac_mode]:
                # Not confirmed in time: the temperature would go to the old
                # mode's setpoint (in Auto, an override back on the schedule).
                # The mode, not hvac_mode: during a pause, a vacation or an
                # override hvac_mode already shows the base mode
                raise HomeAssistantError(f"{self.thermostat.name} did not confirm its new mode")
        if (temperature := kwargs.get(ATTR_TEMPERATURE)) is not None:
            await self._call(self.thermostat.set_target_temperature(temperature))
        low, high = kwargs.get(ATTR_TARGET_TEMP_LOW), kwargs.get(ATTR_TARGET_TEMP_HIGH)
        if low is not None or high is not None:
            # Home Assistant gives both, within bounds, low not above high
            if not self._showing_range:
                raise ServiceValidationError(
                    translation_domain=DOMAIN, translation_key="range_not_available"
                )
            writes = []
            if high is not None:
                writes.append((Code.SCHEDULER_SETPOINT_COMFORT, high))
            if low is not None:
                writes.append((Code.SCHEDULER_SETPOINT_ECONOMY, low))
            # Economy first when comfort goes below the current economy, so
            # economy never ends up above comfort between the two writes
            economy = self.thermostat.get(Code.SCHEDULER_SETPOINT_ECONOMY)
            if high is not None and economy is not None and high < economy:
                writes.reverse()
            for code, value in writes:
                await self._call(self.thermostat.set_value(code, value))

    async def async_set_hvac_mode(self, hvac_mode: HVACMode) -> None:
        await self._call(self.thermostat.set_mode(HVAC_TO_MODE[hvac_mode]))

    async def async_turn_on(self) -> None:
        """Leave Off; the thermostat returns to its previous mode (schedule or manual).

        HA's default would pick HEAT, which is manual mode here. A thermostat
        that is already on (a pause for an open window, an override...), or
        whose state is not known yet, is left as it is.
        """
        if self.thermostat.mode == MODE_OFF:
            await self._call(self.thermostat.set_mode(MODE_ON))

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        # None ends a pause, vacation or override; the thermostat returns to its base mode
        # (or to the override a pause was started from)
        await self._call(self.thermostat.set_mode(PRESET_TO_MODE.get(preset_mode, MODE_NONE)))

"""Climate entity behaviour inside Home Assistant."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from unittest.mock import patch

from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.devireg import api, dominion
from custom_components.devireg.const import DOMAIN
from custom_components.devireg.dominion import Code, ControlMode, ControlState
from custom_components.devireg.sdg import generate_private_key

from .fake_sdg import FakeGrid, FakeThermostat
from .test_protocol import _packet


@asynccontextmanager
async def house_with(
    hass: HomeAssistant,
    state: ControlState,
    extra: bytes = b"",
    other_rooms: int = 0,
    options: dict | None = None,
):
    """Set up the integration with one fake thermostat in the given state.

    other_rooms adds thermostats that never answer (always unavailable).
    """
    fake = FakeThermostat(
        _packet(Code.SCHEDULER_CONTROL_INFO, bytes([state]))
        + _packet(Code.SCHEDULER_SETPOINT_COMFORT, (2100).to_bytes(2, "little"))
        + _packet(Code.SCHEDULER_SETPOINT_ECONOMY, (1800).to_bytes(2, "little"))
        + extra
    )
    grid = FakeGrid(fake)
    grid.refuse_unknown_peers = True
    servers = await grid.start()
    entry = MockConfigEntry(
        domain=DOMAIN,
        data={
            "private_key": generate_private_key().hex(),
            "house_name": "My Flat",
            "rooms": [{"peer_id": fake.peer_id, "name": "Bathroom"}]
            + [{"peer_id": f"{i:02x}" * 32, "name": f"Room {i}"} for i in range(other_rooms)],
        },
        options=options or {},
    )
    entry.add_to_hass(hass)
    with patch("custom_components.devireg.sdg.grid.DANFOSS_SERVERS", servers):
        assert await hass.config_entries.async_setup(entry.entry_id)
        async with asyncio.timeout(5):
            while (s := hass.states.get("climate.bathroom")) is None or s.state == "unavailable":
                await hass.async_block_till_done()
                await asyncio.sleep(0.02)
        try:
            yield fake
        finally:
            assert await hass.config_entries.async_unload(entry.entry_id)
            await hass.async_block_till_done()
            await grid.stop()


def _writes(fake: FakeThermostat) -> list[bytes]:
    """Messages that change something (reads start with 1)."""
    return [m for m in fake.received if m[:1] == b"\x00"]


read = dominion.read_request
STATE_READ_BACK = read(Code.SCHEDULER_CONTROL_INFO) + read(Code.SCHEDULER_AWAY_ISPLANNED)


def _nvm(manual: int, state: ControlState, previous: ControlState) -> bytes:
    return _packet(Code.NVM_SCHEDULER_MODE, bytes([manual, state, previous, 1]))


async def test_turn_on_only_leaves_off(hass: HomeAssistant, socket_enabled) -> None:
    """The thermostat returns to its previous mode by itself, manual included."""
    async with house_with(hass, ControlState.OFF) as fake:
        await hass.services.async_call(
            "climate", "turn_on", {"entity_id": "climate.bathroom"}, blocking=True
        )
        write = dominion.write_byte(Code.SCHEDULER_CONTROL_MODE, ControlMode.OFF_STATE_OFF)
        assert await fake.message_starting_with(write) == write + STATE_READ_BACK


async def test_preset_none_ends_a_pause_only(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.PAUSE) as fake:
        await hass.services.async_call(
            "climate",
            "set_preset_mode",
            {"entity_id": "climate.bathroom", "preset_mode": "none"},
            blocking=True,
        )
        write = dominion.write_byte(Code.SCHEDULER_CONTROL_MODE, ControlMode.FROST_PROTECTION_OFF)
        assert await fake.message_starting_with(write) == write + STATE_READ_BACK


async def test_a_pause_shows_the_base_mode(hass: HomeAssistant, socket_enabled) -> None:
    extra = _nvm(1, ControlState.PAUSE, ControlState.MANUAL)
    async with house_with(hass, ControlState.PAUSE, extra):
        state = hass.states.get("climate.bathroom")
        assert state.state == "heat"
        assert state.attributes["preset_mode"] == "frost_protection"


async def test_a_preset_is_refused_while_off(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.OFF) as fake:
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                "climate",
                "set_preset_mode",
                {"entity_id": "climate.bathroom", "preset_mode": "frost_protection"},
                blocking=True,
            )
        assert err.value.translation_key == "preset_while_off"
        await asyncio.sleep(0.1)
        assert _writes(fake) == []


async def test_a_temperature_is_refused_during_a_pause(hass: HomeAssistant, socket_enabled) -> None:
    async with house_with(hass, ControlState.PAUSE) as fake:
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                "climate",
                "set_temperature",
                {"entity_id": "climate.bathroom", "temperature": 20},
                blocking=True,
            )
        assert err.value.translation_key == "temperature_in_pause"
        await asyncio.sleep(0.1)
        assert _writes(fake) == []


async def test_turn_on_leaves_a_running_thermostat_alone(
    hass: HomeAssistant, socket_enabled
) -> None:
    """A Pause (open window) or an override must not be cancelled by 'turn on'."""
    async with house_with(hass, ControlState.PAUSE) as fake:
        await hass.services.async_call(
            "climate", "turn_on", {"entity_id": "climate.bathroom"}, blocking=True
        )
        await asyncio.sleep(0.1)
        assert _writes(fake) == []


@pytest.mark.parametrize(
    ("state", "period"),
    [
        (ControlState.AT_HOME, "comfort"),
        (ControlState.AWAY, "economy"),
        # Not plainly following the schedule: the thermostat does not say which period
        (ControlState.AT_HOME_OVERRIDE, None),
        (ControlState.PAUSE, None),
        (ControlState.MANUAL, None),
    ],
)
async def test_schedule_period_shows_the_current_period(
    hass: HomeAssistant, socket_enabled, state: ControlState, period: str | None
) -> None:
    async with house_with(hass, state):
        assert hass.states.get("climate.bathroom").attributes["schedule_period"] == period


async def test_measured_temperatures_are_rounded_to_a_tenth(
    hass: HomeAssistant, socket_enabled
) -> None:
    """Hundredths are noise that would record a new state at every push."""
    readings = _packet(Code.HEATING_TEMPERATURE_ROOM, (2147).to_bytes(2, "little")) + _packet(
        Code.HEATING_TEMPERATURE_FLOOR, (1772).to_bytes(2, "little")
    )
    async with house_with(hass, ControlState.AT_HOME, readings):
        assert hass.states.get("sensor.bathroom_room_temperature").state == "21.5"
        assert hass.states.get("sensor.bathroom_floor_temperature").state == "17.7"
        attributes = hass.states.get("climate.bathroom").attributes
        assert attributes["current_temperature"] == 21.5
        assert attributes["room_temperature"] == 21.5
        assert attributes["floor_temperature"] == 17.7


async def test_a_push_only_updates_the_entities_of_its_thermostat(
    hass: HomeAssistant, socket_enabled
) -> None:
    async with house_with(hass, ControlState.AT_HOME, other_rooms=1) as fake:
        other = hass.states.get("climate.room_0")
        before = other.last_reported

        await fake.push(_packet(Code.HEATING_TEMPERATURE_ROOM, (2300).to_bytes(2, "little")))
        async with asyncio.timeout(5):
            while hass.states.get("sensor.bathroom_room_temperature").state != "23.0":
                await hass.async_block_till_done()
                await asyncio.sleep(0.02)

        assert hass.states.get("climate.room_0").last_reported == before


async def test_connectivity_sensors_exist_but_are_disabled(hass: HomeAssistant, socket_enabled) -> None:
    """For thermostats that keep going offline: Wi-Fi drops, cloud drops or restarts?"""
    from homeassistant.helpers import entity_registry as er

    async with house_with(hass, ControlState.AT_HOME):
        registry = er.async_get(hass)
        for entity_id in (
            "sensor.bathroom_wi_fi_disconnections",
            "sensor.bathroom_cloud_disconnections",
            "sensor.bathroom_restarts",
        ):
            entry = registry.async_get(entity_id)
            assert entry is not None, entity_id
            assert entry.disabled_by is er.RegistryEntryDisabler.INTEGRATION
            assert entry.entity_category == "diagnostic"


async def test_a_temperature_with_a_mode_sets_the_mode_first(
    hass: HomeAssistant, socket_enabled, monkeypatch
) -> None:
    """On a paused thermostat: leave the pause for manual, then the manual setpoint."""
    monkeypatch.setattr(api, "STATE_CONFIRM_TIMEOUT", 5)
    async with house_with(hass, ControlState.PAUSE) as fake:
        call = asyncio.create_task(
            hass.services.async_call(
                "climate",
                "set_temperature",
                {"entity_id": "climate.bathroom", "temperature": 20, "hvac_mode": "heat"},
                blocking=True,
            )
        )
        await fake.message_starting_with(
            dominion.write_byte(Code.SCHEDULER_CONTROL_MODE, ControlMode.FROST_PROTECTION_OFF)
        )
        # As on hardware: the read-back with the old state, the base mode, then manual
        for state in (ControlState.PAUSE, ControlState.AT_HOME):
            await fake.push(_packet(Code.SCHEDULER_CONTROL_INFO, bytes([state])))
        await asyncio.sleep(0.1)
        assert not call.done()
        await fake.push(_packet(Code.SCHEDULER_CONTROL_INFO, bytes([ControlState.MANUAL])))
        async with asyncio.timeout(5):
            await call
        setpoint = dominion.write_decimal(Code.SCHEDULER_SETPOINT_MANUAL, 20)
        assert (await fake.message_starting_with(setpoint)).startswith(setpoint)


async def test_a_temperature_is_not_sent_when_auto_is_not_confirmed_from_a_pause(
    hass: HomeAssistant, socket_enabled
) -> None:
    """During a pause the card already shows Auto: the mode itself must be confirmed."""
    async with house_with(hass, ControlState.PAUSE) as fake:
        with pytest.raises(HomeAssistantError) as err:
            await hass.services.async_call(
                "climate",
                "set_temperature",
                {"entity_id": "climate.bathroom", "temperature": 20, "hvac_mode": "auto"},
                blocking=True,
            )
        assert not isinstance(err.value, ServiceValidationError)
        await asyncio.sleep(0.1)
        mode = ControlMode
        assert _writes(fake) == [
            b"".join(
                dominion.write_byte(Code.SCHEDULER_CONTROL_MODE, c)
                for c in (mode.FROST_PROTECTION_OFF, mode.TEMPORARY_HOME_OFF, mode.WEEKLY_SCHEDULE_ON)
            )
            + STATE_READ_BACK
        ]


async def test_a_temperature_with_off_is_refused_before_turning_off(
    hass: HomeAssistant, socket_enabled
) -> None:
    async with house_with(hass, ControlState.AT_HOME) as fake:
        with pytest.raises(ServiceValidationError) as err:
            await hass.services.async_call(
                "climate",
                "set_temperature",
                {"entity_id": "climate.bathroom", "temperature": 20, "hvac_mode": "off"},
                blocking=True,
            )
        assert err.value.translation_key == "temperature_while_off"
        await asyncio.sleep(0.1)
        assert _writes(fake) == []


async def test_a_temperature_with_an_unsupported_mode_is_refused(
    hass: HomeAssistant, socket_enabled
) -> None:
    async with house_with(hass, ControlState.AT_HOME) as fake:
        with pytest.raises(ServiceValidationError):
            await hass.services.async_call(
                "climate",
                "set_temperature",
                {"entity_id": "climate.bathroom", "temperature": 20, "hvac_mode": "cool"},
                blocking=True,
            )
        await asyncio.sleep(0.1)
        assert _writes(fake) == []


async def test_a_temperature_is_not_sent_when_the_mode_is_not_confirmed(
    hass: HomeAssistant, socket_enabled
) -> None:
    """The fake thermostat never answers: the setpoint would go to the old mode."""
    async with house_with(hass, ControlState.AT_HOME) as fake:
        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(
                "climate",
                "set_temperature",
                {"entity_id": "climate.bathroom", "temperature": 20, "hvac_mode": "heat"},
                blocking=True,
            )
        await asyncio.sleep(0.1)
        writes = _writes(fake)
        assert writes == [
            dominion.write_byte(Code.SCHEDULER_CONTROL_MODE, ControlMode.WEEKLY_SCHEDULE_OFF)
            + STATE_READ_BACK
        ]

"""Pairing an existing house again, and deleting thermostats that left it."""

from __future__ import annotations

from unittest.mock import patch

from homeassistant import config_entries
from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.devireg.api import AppClosedConnection, PairingResult, Room
from custom_components.devireg.const import (
    CONF_HOUSE_NAME,
    CONF_NAME,
    CONF_PEER_ID,
    CONF_PRIVATE_KEY,
    CONF_ROOMS,
    DOMAIN,
)
from custom_components.devireg.sdg import generate_private_key, public_key

KEY = generate_private_key()
BATH, KITCHEN, OFFICE = "ab" * 32, "cd" * 32, "ef" * 32
USER_INPUT = {"otp": "123-456-789", "user_name": "HA"}


def make_entry(
    hass: HomeAssistant,
    rooms: list[str] = [BATH, KITCHEN],  # noqa: B006
    key: bytes = KEY,
    title: str = "My house",
):
    entry = MockConfigEntry(
        domain=DOMAIN,
        title=title,
        unique_id=public_key(key).hex(),
        data={
            CONF_PRIVATE_KEY: key.hex(),
            CONF_HOUSE_NAME: "Flat",
            CONF_ROOMS: [{CONF_PEER_ID: peer, CONF_NAME: peer[:2]} for peer in rooms],
        },
    )
    entry.add_to_hass(hass)
    return entry


def house(*peers: str) -> PairingResult:
    return PairingResult(
        private_key=KEY.hex(), house_name="Flat 2", rooms=[Room(peer, peer[:2]) for peer in peers]
    )


def patched_setup():
    return (
        patch("custom_components.devireg.async_setup_entry", return_value=True),
        patch("custom_components.devireg.async_unload_entry", return_value=True),
    )


async def reconfigure(hass: HomeAssistant, entry: MockConfigEntry, **pair_kwargs) -> dict:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_RECONFIGURE, "entry_id": entry.entry_id}
    )
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "reconfigure"
    with patch("custom_components.devireg.config_flow.pair", **pair_kwargs):
        result = await hass.config_entries.flow.async_configure(result["flow_id"], USER_INPUT)
    await hass.async_block_till_done()
    return result


async def test_reconfigure_refreshes_the_rooms_with_the_same_key(hass: HomeAssistant) -> None:
    entry = make_entry(hass)
    states: list[ConfigEntryState] = []

    async def fake_pair(otp, user_name, private_key=None):
        # The house is stopped meanwhile, and pairs with its own key
        states.append(entry.state)
        assert private_key == KEY
        return house(BATH, KITCHEN, OFFICE)

    setup, unload = patched_setup()
    with setup as setup_mock, unload:
        await hass.config_entries.async_setup(entry.entry_id)
        assert entry.state is ConfigEntryState.LOADED
        result = await reconfigure(hass, entry, side_effect=fake_pair)
        assert entry.state is ConfigEntryState.LOADED
        assert setup_mock.call_count == 2
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "reconfigure_successful"
    assert states == [ConfigEntryState.NOT_LOADED]
    assert entry.title == "My house"
    assert entry.unique_id == public_key(KEY).hex()
    assert entry.data[CONF_PRIVATE_KEY] == KEY.hex()
    assert entry.data[CONF_HOUSE_NAME] == "Flat 2"
    assert [room[CONF_PEER_ID] for room in entry.data[CONF_ROOMS]] == [BATH, KITCHEN, OFFICE]


async def test_the_title_follows_the_house_name_unless_renamed(hass: HomeAssistant) -> None:
    entry = make_entry(hass, title="Flat")
    setup, unload = patched_setup()
    with setup, unload:
        result = await reconfigure(hass, entry, return_value=house(BATH))
    assert result["reason"] == "reconfigure_successful"
    assert entry.title == "Flat 2"


async def test_a_failed_pairing_starts_the_house_again(hass: HomeAssistant) -> None:
    entry = make_entry(hass)
    data = dict(entry.data)
    setup, unload = patched_setup()
    with setup as setup_mock, unload:
        await hass.config_entries.async_setup(entry.entry_id)
        result = await reconfigure(hass, entry, side_effect=AppClosedConnection("closed"))
        assert entry.state is ConfigEntryState.LOADED
        assert setup_mock.call_count == 2
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "app_refused"}
    assert dict(entry.data) == data


async def test_another_house_is_refused(hass: HomeAssistant) -> None:
    entry = make_entry(hass)
    data = dict(entry.data)
    setup, unload = patched_setup()
    with setup, unload:
        await hass.config_entries.async_setup(entry.entry_id)
        result = await reconfigure(hass, entry, return_value=house("99" * 32))
        assert entry.state is ConfigEntryState.LOADED
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "wrong_house"
    assert dict(entry.data) == data


async def test_a_thermostat_of_another_entry_is_refused(hass: HomeAssistant) -> None:
    entry = make_entry(hass)
    make_entry(hass, rooms=[OFFICE], key=generate_private_key())
    setup, unload = patched_setup()
    with setup, unload:
        result = await reconfigure(hass, entry, return_value=house(BATH, OFFICE))
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"
    assert [room[CONF_PEER_ID] for room in entry.data[CONF_ROOMS]] == [BATH, KITCHEN]


async def test_a_house_not_loaded_is_set_up_with_its_new_rooms(hass: HomeAssistant) -> None:
    entry = make_entry(hass)
    setup, unload = patched_setup()
    with setup, unload:
        result = await reconfigure(hass, entry, return_value=house(BATH))
        assert entry.state is ConfigEntryState.LOADED
    assert result["reason"] == "reconfigure_successful"
    assert [room[CONF_PEER_ID] for room in entry.data[CONF_ROOMS]] == [BATH]


async def test_only_a_thermostat_gone_from_the_house_can_be_deleted(hass: HomeAssistant) -> None:
    from custom_components.devireg import async_remove_config_entry_device

    entry = make_entry(hass)
    registry = dr.async_get(hass)
    listed = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, BATH)}
    )
    gone = registry.async_get_or_create(
        config_entry_id=entry.entry_id, identifiers={(DOMAIN, "99" * 32)}
    )
    # One still listed would come back at the next reload
    assert not await async_remove_config_entry_device(hass, entry, listed)
    assert await async_remove_config_entry_device(hass, entry, gone)

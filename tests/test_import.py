"""Tests for importing the identity of the Devismart MQTT add-on."""

from __future__ import annotations

import json
import logging
from unittest.mock import patch

from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.devireg.const import DOMAIN
from custom_components.devireg.sdg import generate_private_key, public_key

KEY = generate_private_key()
ROOMS = [
    {"name": "Bathroom", "devicePeerID": "AB" * 32, "serialNumber": 12345678},
    {"name": "Kitchen", "devicePeerID": "CD" * 32, "serialNumber": 12345679},
]


def addon_config(**changes) -> str:
    """A devi_config.json as the add-on writes it: upper-case hex."""
    config = {
        "privateKey": KEY.hex().upper(),
        "peerId": public_key(KEY).hex().upper(),
        "userName": "Home Assistant",
        "houseName": "My Flat",
        "homePeerId": "EF" * 32,
        "rooms": ROOMS,
    }
    config.update(changes)
    return json.dumps(config, indent=2)


async def start_import(hass: HomeAssistant) -> dict:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    return await hass.config_entries.flow.async_configure(
        result["flow_id"], {"next_step_id": "import_addon"}
    )


async def submit(hass: HomeAssistant, result: dict, text: str) -> dict:
    with patch("custom_components.devireg.async_setup_entry", return_value=True):
        return await hass.config_entries.flow.async_configure(
            result["flow_id"], {"addon_config": text}
        )


async def test_user_step_offers_pairing_and_import(hass: HomeAssistant) -> None:
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": config_entries.SOURCE_USER}
    )
    assert result["type"] is FlowResultType.MENU
    assert result["menu_options"] == ["pair", "import_addon"]


async def test_import_creates_the_house(hass: HomeAssistant) -> None:
    result = await start_import(hass)
    assert result["type"] is FlowResultType.FORM
    assert result["step_id"] == "import_addon"

    result = await submit(hass, result, addon_config())

    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "My Flat"
    assert result["data"] == {
        "private_key": KEY.hex(),
        "house_name": "My Flat",
        "rooms": [
            {"peer_id": "ab" * 32, "name": "Bathroom"},
            {"peer_id": "cd" * 32, "name": "Kitchen"},
        ],
    }
    assert result["result"].unique_id == public_key(KEY).hex()


async def test_import_rejects_text_that_is_not_json(hass: HomeAssistant) -> None:
    result = await submit(hass, await start_import(hass), "privateKey: nope")
    assert result["type"] is FlowResultType.FORM
    assert result["errors"] == {"base": "invalid_json"}


async def test_import_rejects_a_malformed_private_key(hass: HomeAssistant) -> None:
    result = await submit(hass, await start_import(hass), addon_config(privateKey="12AB"))
    assert result["errors"] == {"base": "invalid_key"}


async def test_import_rejects_a_key_that_does_not_match_the_peer_id(
    hass: HomeAssistant, caplog
) -> None:
    caplog.set_level(logging.DEBUG)
    other = generate_private_key()
    text = addon_config(privateKey=other.hex().upper())

    result = await submit(hass, await start_import(hass), text)

    assert result["errors"] == {"base": "key_mismatch"}
    assert other.hex() not in caplog.text.lower()


async def test_import_rejects_a_malformed_thermostat_peer_id(hass: HomeAssistant) -> None:
    rooms = [{"name": "Bathroom", "devicePeerID": "AB" * 31}]  # truncated paste
    result = await submit(hass, await start_import(hass), addon_config(rooms=rooms))
    assert result["errors"] == {"base": "invalid_rooms"}


async def test_import_rejects_a_house_without_thermostats(hass: HomeAssistant) -> None:
    result = await submit(hass, await start_import(hass), addon_config(rooms=[]))
    assert result["errors"] == {"base": "no_thermostats"}


async def test_import_aborts_when_a_thermostat_is_already_configured(
    hass: HomeAssistant,
) -> None:
    MockConfigEntry(
        domain=DOMAIN,
        unique_id="11" * 32,
        data={
            "private_key": generate_private_key().hex(),
            "house_name": "My Flat",
            "rooms": [{"peer_id": "ab" * 32, "name": "Bathroom"}],
        },
    ).add_to_hass(hass)

    result = await submit(hass, await start_import(hass), addon_config())

    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "already_configured"


async def test_import_rejects_a_file_without_peer_id(hass: HomeAssistant) -> None:
    config = json.loads(addon_config())
    del config["peerId"]
    result = await submit(hass, await start_import(hass), json.dumps(config))
    assert result["errors"] == {"base": "key_mismatch"}


async def test_import_rejects_a_peer_id_with_a_trailing_newline(hass: HomeAssistant) -> None:
    rooms = [{"name": "Bathroom", "devicePeerID": "AB" * 32 + "\n"}]
    result = await submit(hass, await start_import(hass), addon_config(rooms=rooms))
    assert result["errors"] == {"base": "invalid_rooms"}

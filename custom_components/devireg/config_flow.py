"""Config flow for DEVIreg Smart."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from homeassistant.config_entries import (
    ConfigEntry,
    ConfigEntryState,
    ConfigFlow,
    ConfigFlowResult,
    OptionsFlow,
)
from homeassistant.core import callback
from homeassistant.helpers.selector import TextSelector, TextSelectorConfig
import voluptuous as vol

from .api import (
    AppClosedConnection,
    CannotConnect,
    DeviRegError,
    InvalidOtp,
    PairingResult,
    Room,
    pair,
)
from .const import (
    CONF_ADDON_CONFIG,
    CONF_HOUSE_NAME,
    CONF_NAME,
    CONF_OTP,
    CONF_PEER_ID,
    CONF_PRIVATE_KEY,
    CONF_ROOMS,
    CONF_SCHEDULE_RANGE,
    CONF_USER_NAME,
    DOMAIN,
)
from .sdg import generate_private_key, public_key

_LOGGER = logging.getLogger(__name__)

STEP_PAIR_SCHEMA = vol.Schema(
    {
        vol.Required(CONF_OTP): str,
        vol.Optional(CONF_USER_NAME, default="Home Assistant"): str,
    }
)
STEP_IMPORT_ADDON_SCHEMA = vol.Schema(
    {vol.Required(CONF_ADDON_CONFIG): TextSelector(TextSelectorConfig(multiline=True))}
)

_KEY = re.compile(r"[0-9a-fA-F]{64}")


class InvalidAddonConfig(Exception):
    """The pasted devi_config.json is unusable; args[0] is the error key."""


def _parse_addon_config(text: str) -> tuple[str, str, list[Room]]:
    """Check a devi_config.json from the Devismart MQTT add-on.

    Returns (private key, house name, rooms). Only local checks: the key must
    give the public key the add-on recorded, so a pasting mistake is caught
    without touching the network.
    """
    try:
        config = json.loads(text)
    except ValueError:
        raise InvalidAddonConfig("invalid_json") from None
    if not isinstance(config, dict):
        raise InvalidAddonConfig("invalid_json")

    private_key = config.get("privateKey")
    if not isinstance(private_key, str) or not _KEY.fullmatch(private_key):
        raise InvalidAddonConfig("invalid_key")
    private_key = private_key.lower()
    peer_id = config.get("peerId")
    if str(peer_id).lower() != public_key(bytes.fromhex(private_key)).hex():
        raise InvalidAddonConfig("key_mismatch")

    rooms_config = config.get("rooms")
    if not isinstance(rooms_config, list):
        raise InvalidAddonConfig("invalid_rooms")
    rooms = []
    for room in rooms_config:
        device = room.get("devicePeerID") if isinstance(room, dict) else None
        if not isinstance(device, str) or not _KEY.fullmatch(device):
            raise InvalidAddonConfig("invalid_rooms")
        name = room.get("name") or f"DEVIreg {room.get('serialNumber', device[:8])}"
        rooms.append(Room(device.lower(), str(name)))
    if not rooms:
        raise InvalidAddonConfig("no_thermostats")
    return private_key, str(config.get("houseName") or "DEVIreg"), rooms


def _rooms_data(rooms: list[Room]) -> list[dict[str, str]]:
    return [{CONF_PEER_ID: room.peer_id, CONF_NAME: room.name} for room in rooms]


class DeviRegConfigFlow(ConfigFlow, domain=DOMAIN):
    """Pair Home Assistant with a house shared from the DEVIsmart app."""

    VERSION = 1

    def __init__(self) -> None:
        # One key for every attempt in this flow, so the app sees the same
        # client when the user tries again with a fresh code
        self._private_key = generate_private_key()

    @staticmethod
    @callback
    def async_get_options_flow(config_entry: ConfigEntry) -> DeviRegOptionsFlow:
        return DeviRegOptionsFlow()

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        return self.async_show_menu(step_id="user", menu_options=["pair", "import_addon"])

    async def async_step_pair(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        errors: dict[str, str] = {}
        if user_input is not None:
            result, error = await self._pair(user_input, self._private_key)
            if result is not None:
                return await self._create_house(
                    result.private_key, result.house_name, result.rooms
                )
            errors["base"] = error

        return self.async_show_form(
            step_id="pair", data_schema=STEP_PAIR_SCHEMA, errors=errors
        )

    async def _pair(
        self, user_input: dict[str, Any], private_key: bytes
    ) -> tuple[PairingResult | None, str]:
        """Pair with the code entered: (result, "") or (None, error key)."""
        try:
            result = await pair(
                user_input[CONF_OTP], user_input[CONF_USER_NAME], private_key=private_key
            )
        except InvalidOtp:
            return None, "invalid_otp"
        except AppClosedConnection as err:
            _LOGGER.warning("Pairing failed: %s (%s)", err, err.__cause__)
            return None, "app_refused"
        except CannotConnect as err:
            _LOGGER.warning("Pairing failed: %s", err)
            return None, "cannot_connect"
        except DeviRegError:
            return None, "no_thermostats"
        except Exception:
            _LOGGER.exception("Unexpected error while pairing")
            return None, "unknown"
        return result, ""

    async def async_step_reconfigure(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Pair a house again with its own key, to refresh its thermostats."""
        entry = self._get_reconfigure_entry()
        errors: dict[str, str] = {}
        if user_input is not None:
            # A house waiting to retry its setup would connect mid-pairing: stop it too
            loaded = entry.state in (ConfigEntryState.LOADED, ConfigEntryState.SETUP_RETRY)
            updated = False
            if loaded:
                # Same key: the house's own grid connection could get the app's
                # call or the registration meant for this pairing
                await self.hass.config_entries.async_unload(entry.entry_id)
            try:
                result, error = await self._pair(
                    user_input, bytes.fromhex(entry.data[CONF_PRIVATE_KEY])
                )
                if result is None:
                    errors["base"] = error
                else:
                    if reason := self._reconfigure_refusal(entry, result.rooms):
                        return self.async_abort(reason=reason)
                    # The title follows the house name unless the user renamed it
                    renamed = entry.title != entry.data.get(CONF_HOUSE_NAME)
                    self.hass.config_entries.async_update_entry(
                        entry,
                        title=entry.title if renamed else result.house_name,
                        data={
                            **entry.data,
                            CONF_HOUSE_NAME: result.house_name,
                            CONF_ROOMS: _rooms_data(result.rooms),
                        },
                    )
                    updated = True
                    return self.async_abort(reason="reconfigure_successful")
            finally:
                # Back on line whatever happened, even if the flow was
                # cancelled, with the new list when there is one
                if loaded or updated:
                    self.hass.config_entries.async_schedule_reload(entry.entry_id)

        return self.async_show_form(
            step_id="reconfigure", data_schema=STEP_PAIR_SCHEMA, errors=errors
        )

    def _reconfigure_refusal(self, entry: ConfigEntry, rooms: list[Room]) -> str | None:
        """Why the house received cannot replace the entry's, if it cannot."""
        own = {room[CONF_PEER_ID] for room in entry.data[CONF_ROOMS]}
        if not own & {room.peer_id for room in rooms}:
            return "wrong_house"
        others = {
            room[CONF_PEER_ID]
            for other in self._async_current_entries()
            if other.entry_id != entry.entry_id
            for room in other.data.get(CONF_ROOMS, [])
        }
        if any(room.peer_id in others for room in rooms):
            return "already_configured"
        return None

    async def async_step_import_addon(
        self, user_input: dict[str, Any] | None = None
    ) -> ConfigFlowResult:
        """Reuse the key the Devismart MQTT add-on paired with: no new code needed."""
        errors: dict[str, str] = {}
        if user_input is not None:
            try:
                private_key, house_name, rooms = _parse_addon_config(
                    user_input[CONF_ADDON_CONFIG]
                )
            except InvalidAddonConfig as err:
                errors["base"] = err.args[0]
            else:
                return await self._create_house(private_key, house_name, rooms)

        return self.async_show_form(
            step_id="import_addon", data_schema=STEP_IMPORT_ADDON_SCHEMA, errors=errors
        )

    async def _create_house(
        self, private_key: str, house_name: str, rooms: list[Room]
    ) -> ConfigFlowResult:
        configured = {
            room[CONF_PEER_ID]
            for entry in self._async_current_entries()
            for room in entry.data.get(CONF_ROOMS, [])
        }
        if any(room.peer_id in configured for room in rooms):
            return self.async_abort(reason="already_configured")

        # The key identifies the entry: a new one per pairing, the add-on's on import
        await self.async_set_unique_id(public_key(bytes.fromhex(private_key)).hex())
        self._abort_if_unique_id_configured()
        return self.async_create_entry(
            title=house_name,
            data={
                CONF_PRIVATE_KEY: private_key,
                CONF_HOUSE_NAME: house_name,
                CONF_ROOMS: _rooms_data(rooms),
            },
        )


class DeviRegOptionsFlow(OptionsFlow):
    """Options of a house."""

    async def async_step_init(self, user_input: dict[str, Any] | None = None) -> ConfigFlowResult:
        if user_input is not None:
            return self.async_create_entry(data=user_input)
        current = self.config_entry.options.get(CONF_SCHEDULE_RANGE, False)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema({vol.Optional(CONF_SCHEDULE_RANGE, default=current): bool}),
        )

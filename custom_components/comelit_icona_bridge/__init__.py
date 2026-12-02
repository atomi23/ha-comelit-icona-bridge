"""Companion integration: camera + ring/talk controls for the ICONA Bridge add-on."""

from __future__ import annotations

import json

import voluptuous as vol
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, ServiceCall, SupportsResponse
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import config_validation as cv, entity_registry

from .button import async_post_control
from .const import CONF_API_URL, DOMAIN

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.BUTTON,
    Platform.CAMERA,
    Platform.EVENT,
]


async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Register session-scoped preview actions."""

    def bridge_url(call: ServiceCall) -> str:
        entity_id = call.data["button_entity"]
        button = entity_registry.async_get(hass).async_get(entity_id)
        if button and entity_id.startswith("button.") and button.platform == DOMAIN:
            if entry_data := hass.data.get(DOMAIN, {}).get(button.config_entry_id):
                return entry_data[CONF_API_URL]
        raise HomeAssistantError("The preview requires a button from a loaded ICONA Bridge entry")

    async def start_preview(call: ServiceCall) -> dict:
        body = await async_post_control(hass, bridge_url(call), "preview/start")
        try:
            result = json.loads(body)
            if isinstance(result, dict) and result.get("ok") is True:
                if result.get("already") is True:
                    return {"session_id": None}
                session_id = result.get("session_id")
                if isinstance(session_id, str) and session_id:
                    return {"session_id": session_id}
        except ValueError:
            pass
        raise HomeAssistantError("Invalid ICONA Bridge preview start response")

    async def stop_preview(call: ServiceCall) -> None:
        await async_post_control(
            hass, bridge_url(call), "preview/stop", params={"session_id": call.data["session_id"]}
        )

    hass.services.async_register(
        DOMAIN, "start_preview", start_preview,
        schema=vol.Schema({vol.Required("button_entity"): cv.entity_id}),
        supports_response=SupportsResponse.ONLY,
    )
    hass.services.async_register(
        DOMAIN, "stop_preview", stop_preview,
        schema=vol.Schema({
            vol.Required("button_entity"): cv.entity_id,
            vol.Required("session_id"): vol.All(str, vol.Length(min=1)),
        }),
    )
    return True


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up from a config entry."""
    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = entry.data
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        hass.data[DOMAIN].pop(entry.entry_id, None)
        hass.data[DOMAIN].pop(f"{entry.entry_id}_coord", None)
    return unload_ok

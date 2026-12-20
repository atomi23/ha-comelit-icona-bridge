"""Doorbell event entity fed from the ICONA Bridge add-on /events feed."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

import aiohttp
from homeassistant.components.event import EventEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import async_track_time_interval

from .const import CONF_API_URL, DOMAIN, MODEL

_LOGGER = logging.getLogger(__name__)
POLL = timedelta(seconds=2)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the doorbell event entity."""
    async_add_entities([IconaDoorbellEvent(entry)])


def _async_start_polling(entity: IconaDoorbellEvent, api: str) -> None:
    session = async_get_clientsession(entity.hass)
    active = True
    poll_lock = asyncio.Lock()

    async def _poll(_now=None) -> None:
        if not active or poll_lock.locked():
            return
        async with poll_lock:
            try:
                async with session.get(f"{api}/events", timeout=aiohttp.ClientTimeout(total=5)) as resp:
                    if resp.status >= 400:
                        return
                    payload = await resp.json()
            except Exception:  # noqa: BLE001
                return
        if not active:
            return
        entity._process_events(payload)

    cancel = async_track_time_interval(entity.hass, _poll, POLL)

    def stop() -> None:
        nonlocal active
        active = False
        cancel()

    entity.async_on_remove(stop)
    entity.hass.async_create_task(_poll())


class IconaDoorbellEvent(EventEntity):
    """Fires when the add-on reports a doorbell / call event."""

    _attr_has_entity_name = True
    _attr_translation_key = "doorbell"
    _attr_event_types = [
        "ring",
        "missed_call",
        "door_opened",
        "answered",
        "video_started",
        "video_stopped",
    ]
    _attr_unique_id = "comelit_icona_bridge_doorbell"

    def __init__(self, entry: ConfigEntry) -> None:
        # HA reuses this instance on rename, but creates a new one on entry reload.
        self._last_generation: str | None = None
        self._last_seen: int | float | None = None
        self._api = entry.data[CONF_API_URL].rstrip("/")
        self.entity_id = "event.comelit_icona_bridge_klingel"
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "Comelit ICONA Bridge",
            "manufacturer": "Comelit",
            "model": MODEL,
        }

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        _async_start_polling(self, self._api)

    def _process_events(self, payload: dict) -> None:
        events = payload.get("events") or []
        generation = payload.get("generation")
        if generation is None:
            positions = (float(evt.get("ts") or 0) for evt in events)
        else:
            positions = (evt["seq"] for evt in events)
        if self._last_seen is None or (generation is None) != (self._last_generation is None):
            self._last_generation = generation
            self._last_seen = max(positions, default=0)
            return
        if generation != self._last_generation:
            self._last_generation = generation
            self._last_seen = 0
        for evt, position in zip(events, positions):
            if position <= self._last_seen:
                continue
            self._last_seen = position
            etype = str(evt.get("type") or "unknown")
            if etype in ("ring", "missed_call", "door_opened", "answered", "video_started", "video_stopped"):
                self._trigger(etype, evt)

    def _trigger(self, event_type: str, data: dict) -> None:
        self._trigger_event(event_type, data)
        self.async_write_ha_state()

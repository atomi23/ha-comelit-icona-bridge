"""Camera entity backed by the ICONA Bridge add-on RTSP URL."""

from __future__ import annotations

import asyncio
import logging
from contextvars import ContextVar
from typing import TYPE_CHECKING, Any

import aiohttp
from homeassistant.components.camera import Camera, CameraEntityFeature
from homeassistant.components.ffmpeg import async_get_image
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.aiohttp_client import async_get_clientsession
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .button import error_detail
from .const import CONF_API_URL, CONF_RTSP_URL, DOMAIN, MODEL

if TYPE_CHECKING:
    from homeassistant.components.stream import Stream

_LOGGER = logging.getLogger(__name__)

# Set while HA only inspects the stream source (e.g. WebRTC provider lookup on
# startup), so stream_source() must not wake up the panel.
_PROBING_PROVIDERS: ContextVar[bool] = ContextVar("icona_probing_providers", default=False)
# Set while Core creates a stream after async_create_stream() already started
# video, so stream_source() runs within Core's 10 s source timeout.
_VIDEO_STARTED: ContextVar[bool] = ContextVar("icona_video_started", default=False)


async def async_setup_entry(
    hass: HomeAssistant,
    entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the camera entity."""
    async_add_entities([IconaBridgeCamera(entry)])


class IconaBridgeCamera(Camera):
    """Doorbell camera via local RTSP from the ICONA Bridge add-on."""

    _attr_has_entity_name = True
    _attr_translation_key = "doorbell"
    _attr_supported_features = CameraEntityFeature.STREAM
    _attr_unique_id = "comelit_icona_bridge_klingelkamera"

    def __init__(self, entry: ConfigEntry) -> None:
        super().__init__()
        self.entity_id = "camera.comelit_icona_bridge_klingelkamera"
        self._entry = entry
        self._last_image: bytes | None = None
        self._stream_start_lock = asyncio.Lock()
        self._attr_device_info = {
            "identifiers": {(DOMAIN, entry.entry_id)},
            "name": "Comelit ICONA Bridge",
            "manufacturer": "Comelit",
            "model": MODEL,
        }

    @property
    def _api(self) -> str:
        return self._entry.data[CONF_API_URL].rstrip("/")

    async def async_refresh_providers(self, *args: Any, **kwargs: Any) -> None:
        """Look up WebRTC providers without starting ICONA video."""
        token = _PROBING_PROVIDERS.set(True)
        try:
            await super().async_refresh_providers(*args, **kwargs)
        finally:
            _PROBING_PROVIDERS.reset(token)

    async def async_create_stream(self) -> Stream | None:
        """Start ICONA video before Core times out the stream source lookup.

        Core allows stream_source() 10 s, but a slow panel needs up to the
        45 s /start timeout.
        """
        async with self._stream_start_lock:
            if self.stream:
                return self.stream
            await self._start_video()
            token = _VIDEO_STARTED.set(True)
            try:
                return await super().async_create_stream()
            finally:
                _VIDEO_STARTED.reset(token)

    async def stream_source(self) -> str | None:
        """Start ICONA video via the add-on API, then return the RTSP URL."""
        if not (_PROBING_PROVIDERS.get() or _VIDEO_STARTED.get()):
            await self._start_video()
        return self._entry.data[CONF_RTSP_URL]

    async def async_camera_image(
        self, width: int | None = None, height: int | None = None
    ) -> bytes | None:
        """Return a frame while video runs, otherwise the last captured frame.

        Never starts video itself: dashboards poll stills, and starting ICONA
        video switches on the outdoor panel LEDs.
        """
        if await self._video_active():
            image = await async_get_image(
                self.hass,
                f"-rtsp_transport tcp -i {self._entry.data[CONF_RTSP_URL]}",
                width=width,
                height=height,
            )
            if image:
                self._last_image = image
        return self._last_image

    async def _start_video(self) -> None:
        session = async_get_clientsession(self.hass)
        try:
            # 45 s like the buttons: a slow panel plus one reconnect-and-retry
            # in the add-on can take longer than 30 s.
            async with session.post(
                f"{self._api}/start", timeout=aiohttp.ClientTimeout(total=45)
            ) as resp:
                if resp.status >= 400:
                    body = await resp.text()
                    raise HomeAssistantError(
                        translation_domain=DOMAIN,
                        translation_key="request_rejected",
                        translation_placeholders={
                            "action": "start",
                            "status": str(resp.status),
                            "error": error_detail(body) or resp.reason or str(resp.status),
                        },
                    )
        except (aiohttp.ClientError, TimeoutError) as err:
            raise HomeAssistantError(
                translation_domain=DOMAIN,
                translation_key="request_failed",
                translation_placeholders={"action": "start", "error": str(err) or type(err).__name__},
            ) from err

    async def _video_active(self) -> bool:
        session = async_get_clientsession(self.hass)
        try:
            async with session.get(
                f"{self._api}/status", timeout=aiohttp.ClientTimeout(total=5)
            ) as resp:
                resp.raise_for_status()
                data = await resp.json()
        except Exception:  # noqa: BLE001
            _LOGGER.debug("ICONA bridge /status request failed", exc_info=True)
            return False
        return bool(data.get("video_active"))

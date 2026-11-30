"""Config flow for the companion ICONA bridge camera."""

from __future__ import annotations

import logging
from urllib.parse import urlparse

import aiohttp
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResult
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .const import (
    CONF_API_URL,
    CONF_RTSP_URL,
    DEFAULT_API_PORT,
    DEFAULT_API_URL,
    DEFAULT_RTSP_PATH,
    DEFAULT_RTSP_PORT,
    DEFAULT_RTSP_URL,
    DISCOVERY_HOSTS,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)


def _host_from_ha_url(url: str | None) -> str | None:
    """Extract hostname from a HA base URL."""
    if not url:
        return None
    try:
        host = urlparse(url).hostname
    except ValueError:
        return None
    return host or None


def _candidate_hosts(hass: HomeAssistant) -> list[str]:
    """Build ordered unique host candidates for :8099/status discovery."""
    hosts: list[str] = []

    for attr in ("internal_url", "external_url"):
        host = _host_from_ha_url(getattr(hass.config, attr, None))
        if host:
            hosts.append(host)

    try:
        from homeassistant.helpers.network import get_url

        host = _host_from_ha_url(
            get_url(hass, prefer_external=False, allow_cloud=False)
        )
        if host:
            hosts.append(host)
    except Exception:  # noqa: BLE001 — helpers vary by HA version
        _LOGGER.debug("get_url host detection skipped", exc_info=True)

    hosts.extend(DISCOVERY_HOSTS)

    # Preserve order, drop empties / duplicates (case-insensitive).
    seen: set[str] = set()
    ordered: list[str] = []
    for host in hosts:
        key = host.strip().lower()
        if not key or key in seen:
            continue
        seen.add(key)
        ordered.append(host.strip())
    return ordered


def _rtsp_for_api(api_url: str, status: dict | None = None) -> str:
    """Derive a matching RTSP URL; prefer loopback when API is on this HA host."""
    host = urlparse(api_url).hostname or "127.0.0.1"
    if host.lower() in {"127.0.0.1", "localhost", "homeassistant.local", "supervisor", "homeassistant", "hassio"}:
        host = "127.0.0.1"
    port = status.get("rtsp_port") if status is not None else None
    if type(port) is not int or not 1 <= port <= 65535:
        port = DEFAULT_RTSP_PORT
    return f"rtsp://{host}:{port}/{DEFAULT_RTSP_PATH}"


async def _probe_status(
    hass: HomeAssistant, api_url: str, *, timeout: float
) -> dict | None:
    """Return a bridge status response even if the panel is disconnected."""
    session = async_get_clientsession(hass)
    url = api_url.rstrip("/") + "/status"
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=timeout)) as resp:
            if resp.status != 200:
                return None
            status = await resp.json(content_type=None)
    except (aiohttp.ClientError, TimeoutError, ValueError):
        return None

    if (
        isinstance(status, dict)
        and isinstance(status.get("connected"), bool)
        and isinstance(status.get("video_active"), bool)
        and isinstance(status.get("rtsp_url"), str)
    ):
        return status
    return None


async def _discover_api(hass: HomeAssistant) -> tuple[str, dict] | None:
    """Probe common hosts for a live add-on control API."""
    for host in _candidate_hosts(hass):
        api_url = f"http://{host}:{DEFAULT_API_PORT}"
        status = await _probe_status(hass, api_url, timeout=2)
        if status is not None:
            _LOGGER.info("Discovered ICONA Bridge API at %s", api_url)
            return api_url, status
    return None


def _valid_rtsp_url(url: str) -> bool:
    try:
        parsed = urlparse(url)
        _ = parsed.port
        return parsed.scheme in {"rtsp", "rtsps"} and bool(parsed.hostname)
    except ValueError:
        return False


def _schema(rtsp_default: str, api_default: str) -> vol.Schema:
    return vol.Schema(
        {
            vol.Required(CONF_API_URL, default=api_default): str,
            vol.Required(CONF_RTSP_URL, default=rtsp_default): str,
        }
    )


async def _validate_urls(hass: HomeAssistant, user_input: dict) -> dict[str, str]:
    if not _valid_rtsp_url(user_input[CONF_RTSP_URL]):
        return {CONF_RTSP_URL: "invalid_rtsp_url"}
    if await _probe_status(hass, user_input[CONF_API_URL], timeout=5) is None:
        return {"base": "cannot_connect"}
    return {}


class ConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handle a config flow with optional :8099 discovery."""

    VERSION = 1

    def __init__(self) -> None:
        self._suggested_api = DEFAULT_API_URL
        self._suggested_rtsp = DEFAULT_RTSP_URL
        self._discovered = False

    async def async_step_user(self, user_input: dict | None = None) -> FlowResult:
        """Discover a live add-on when possible, then confirm / edit URLs."""
        if user_input is not None:
            return await self._async_create(user_input)

        discovered = await _discover_api(self.hass)
        if discovered:
            self._suggested_api, status = discovered
            self._suggested_rtsp = _rtsp_for_api(self._suggested_api, status)
            self._discovered = True
            return await self.async_step_confirm()

        return await self.async_step_manual()

    async def async_step_confirm(self, user_input: dict | None = None) -> FlowResult:
        """Confirm auto-detected URLs (still editable)."""
        errors: dict[str, str] = {}
        if user_input is not None:
            return await self._async_create(user_input)

        return self.async_show_form(
            step_id="confirm",
            data_schema=_schema(self._suggested_rtsp, self._suggested_api),
            errors=errors,
            description_placeholders={
                "api_url": self._suggested_api,
                "rtsp_url": self._suggested_rtsp,
            },
        )

    async def async_step_manual(self, user_input: dict | None = None) -> FlowResult:
        """Manual entry with HA-friendly defaults when discovery finds nothing."""
        errors: dict[str, str] = {}
        if user_input is not None:
            return await self._async_create(user_input)

        # Prefer HA-configured host in the default API URL even without a live probe.
        hosts = _candidate_hosts(self.hass)
        if hosts:
            preferred = next(
                (h for h in hosts if h.lower() not in {"supervisor", "homeassistant", "hassio"}),
                hosts[0],
            )
            self._suggested_api = f"http://{preferred}:{DEFAULT_API_PORT}"
            self._suggested_rtsp = _rtsp_for_api(self._suggested_api)

        return self.async_show_form(
            step_id="manual",
            data_schema=_schema(self._suggested_rtsp, self._suggested_api),
            errors=errors,
        )

    async def async_step_reconfigure(self, user_input: dict | None = None) -> FlowResult:
        """Update the bridge URLs on the existing entry."""
        entries = self.hass.config_entries
        entry_id = self.context["entry_id"]
        if (entry := entries.async_get_entry(entry_id)) is None:
            raise config_entries.UnknownEntry(entry_id)

        errors: dict[str, str] = {}
        urls = entry.data
        if self.cur_step is not None and user_input is not None:
            errors = await _validate_urls(self.hass, user_input)
            if not errors:
                entries.async_update_entry(entry, data={**entry.data, **user_input})
                self.hass.async_create_task(entries.async_reload(entry_id))
                return self.async_abort(reason="reconfigure_successful")
            urls = user_input

        return self.async_show_form(
            step_id="reconfigure",
            data_schema=_schema(urls[CONF_RTSP_URL], urls[CONF_API_URL]),
            errors=errors,
        )

    async def _async_create(self, user_input: dict) -> FlowResult:
        """Validate and create the config entry."""
        await self.async_set_unique_id("comelit_icona_bridge")
        self._abort_if_unique_id_configured()
        errors = await _validate_urls(self.hass, user_input)
        if errors:
            step_id = "confirm" if self._discovered else "manual"
            return self.async_show_form(
                step_id=step_id,
                data_schema=_schema(
                    user_input.get(CONF_RTSP_URL, self._suggested_rtsp),
                    user_input.get(CONF_API_URL, self._suggested_api),
                ),
                errors=errors,
                description_placeholders={
                    "api_url": user_input.get(CONF_API_URL, self._suggested_api),
                    "rtsp_url": user_input.get(CONF_RTSP_URL, self._suggested_rtsp),
                },
            )

        return self.async_create_entry(
            title="Comelit ICONA Bridge Camera",
            data=user_input,
        )

"""Live camera requests must not return a source when the bridge fails."""

import asyncio
import sys
import unittest
from importlib.util import module_from_spec, spec_from_file_location
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

from aiohttp import ClientConnectionError


class HomeAssistantError(Exception):
    def __init__(self, **translation):
        self.translation = translation


class CoreCamera:
    """Core's Camera.async_create_stream: stream_source() under a source timeout."""

    source_timeout = 0.05

    def __init__(self):
        self.stream = None

    async def async_create_stream(self):
        if not self.stream:
            source = await asyncio.wait_for(self.stream_source(), self.source_timeout)
            if not source:
                return None
            self.stream = SimpleNamespace(source=source)
        return self.stream


def load_camera():
    package = "custom_components.comelit_icona_bridge"
    directory = Path(__file__).resolve().parents[1].joinpath(*package.split("."))
    modules = {
        "homeassistant.components.button": SimpleNamespace(ButtonEntity=object),
        "homeassistant.components.camera": SimpleNamespace(
            Camera=CoreCamera, CameraEntityFeature=SimpleNamespace(STREAM=1)
        ),
        "homeassistant.components.ffmpeg": SimpleNamespace(async_get_image=AsyncMock()),
        "homeassistant.config_entries": SimpleNamespace(ConfigEntry=object),
        "homeassistant.core": SimpleNamespace(HomeAssistant=object),
        "homeassistant.exceptions": SimpleNamespace(HomeAssistantError=HomeAssistantError),
        "homeassistant.helpers.aiohttp_client": SimpleNamespace(async_get_clientsession=MagicMock()),
        "homeassistant.helpers.entity_platform": SimpleNamespace(AddEntitiesCallback=object),
    }
    with patch.dict(sys.modules, modules):
        for name in ("const", "button", "camera"):
            spec = spec_from_file_location(f"{package}.{name}", directory / f"{name}.py")
            module = module_from_spec(spec)
            sys.modules[spec.name] = module
            spec.loader.exec_module(module)
    return module


class CameraStartTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.module = load_camera()
        self.camera = self.module.IconaBridgeCamera(
            SimpleNamespace(
                entry_id="test",
                data={
                    "api_url": "http://bridge",
                    "rtsp_url": "rtsp://bridge/intercom",
                },
            )
        )
        self.camera.hass = object()
        self.session = self.module.async_get_clientsession.return_value
        self.response = self.session.post.return_value.__aenter__.return_value

    async def test_rejected_start_does_not_return_source_and_next_request_retries(self):
        self.response.status = 503
        self.response.text = AsyncMock(return_value="")
        self.response.reason = "Service Unavailable"
        with self.assertRaises(HomeAssistantError) as raised:
            await self.camera.stream_source()
        self.assertEqual(raised.exception.translation["translation_key"], "request_rejected")
        self.assertEqual(
            raised.exception.translation["translation_placeholders"],
            {"action": "start", "status": "503", "error": "Service Unavailable"},
        )

        self.response.status = 200
        self.assertEqual(await self.camera.stream_source(), "rtsp://bridge/intercom")
        self.assertEqual(
            [call.args for call in self.session.post.call_args_list],
            [("http://bridge/start",), ("http://bridge/start",)],
        )

    async def test_rejected_start_excludes_panel_status_from_error(self):
        self.response.status = 500
        self.response.text = AsyncMock(
            return_value='{"ok": false, "error": "boom", "host": "10.0.0.5", "port": 64100}'
        )
        with self.assertRaises(HomeAssistantError) as raised:
            await self.camera.stream_source()
        self.assertEqual(raised.exception.translation["translation_placeholders"]["error"], "boom")

    async def test_transport_failure_does_not_return_source(self):
        for failure in (ClientConnectionError("unreachable"), TimeoutError()):
            with self.subTest(failure=type(failure).__name__):
                self.session.post.return_value.__aenter__.side_effect = failure
                with self.assertRaises(HomeAssistantError) as raised:
                    await self.camera.stream_source()
                self.assertEqual(raised.exception.translation["translation_key"], "request_failed")
                self.assertIs(raised.exception.__cause__, failure)


    async def test_slow_start_completes_before_core_source_timeout(self):
        async def slow_start():
            await asyncio.sleep(CoreCamera.source_timeout * 3)
            return self.response

        self.response.status = 200
        self.session.post.return_value.__aenter__.side_effect = slow_start
        stream = await self.camera.async_create_stream()
        self.assertEqual(stream.source, "rtsp://bridge/intercom")
        self.assertEqual(self.session.post.call_count, 1)

    async def test_existing_stream_does_not_restart_video(self):
        self.response.status = 200
        first = await self.camera.async_create_stream()
        self.assertIs(await self.camera.async_create_stream(), first)
        self.assertEqual(self.session.post.call_count, 1)

    async def test_rejected_start_creates_no_stream_and_next_request_retries(self):
        self.response.status = 503
        self.response.text = AsyncMock(return_value="")
        self.response.reason = "Service Unavailable"
        with self.assertRaises(HomeAssistantError):
            await self.camera.async_create_stream()
        self.assertIsNone(self.camera.stream)

        self.response.status = 200
        stream = await self.camera.async_create_stream()
        self.assertEqual(stream.source, "rtsp://bridge/intercom")
        self.assertEqual(self.session.post.call_count, 2)

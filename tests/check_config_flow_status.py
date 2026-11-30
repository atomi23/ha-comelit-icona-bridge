"""Check bridge discovery and entry validation in Home Assistant Core."""

import unittest
from inspect import signature
from tempfile import TemporaryDirectory
from types import MappingProxyType
from unittest.mock import patch

from aiohttp import ClientSession, web
from homeassistant import config_entries
from homeassistant.config_entries import (
    SOURCE_RECONFIGURE,
    SOURCE_USER,
    ConfigEntries,
    ConfigEntry,
)
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType

from custom_components.comelit_icona_bridge import config_flow
from custom_components.comelit_icona_bridge.const import (
    CONF_API_URL,
    CONF_RTSP_URL,
    DOMAIN,
)


class BridgeStatusConfigFlowTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.hass = HomeAssistant(directory.name)
        self.hass.config_entries = ConfigEntries(self.hass, {})
        self.addAsyncCleanup(self.hass.async_stop, force=True)
        session = await self.enterAsyncContext(ClientSession())
        self.enterContext(
            patch.object(config_flow, "async_get_clientsession", return_value=session)
        )

        self.bridge_status = {
            "connected": False,
            "video_active": False,
            "rtsp_url": "rtsp://127.0.0.1:18557/intercom",
            "rtsp_port": 18557,
        }
        app = web.Application()
        self.requests: list[tuple[str, str]] = []
        app.middlewares.append(self.record_request)
        app.router.add_get("/{kind}/status", self.status)
        app.router.add_get("/status", self.status)
        runner = web.AppRunner(app)
        await runner.setup()
        self.addAsyncCleanup(runner.cleanup)
        await web.TCPSite(runner, "127.0.0.1", 0).start()
        self.port = runner.addresses[0][1]

    @web.middleware
    async def record_request(self, request: web.Request, handler) -> web.StreamResponse:
        self.requests.append((request.method, request.path))
        return await handler(request)

    async def status(self, request: web.Request) -> web.Response:
        kind = request.match_info.get("kind", request.host.partition(":")[0])
        if kind == "text":
            return web.Response(text="OK")
        if kind in ("json", "127.0.0.1"):
            return web.json_response({"status": "ok"})
        if kind == "unavailable":
            return web.json_response(self.bridge_status, status=503)
        return web.json_response(self.bridge_status)

    def flow(self) -> config_flow.ConfigFlow:
        flow = config_flow.ConfigFlow()
        flow.hass = self.hass
        flow.handler = DOMAIN
        flow.context = {"source": SOURCE_USER}
        flow.flow_id = "test"
        return flow

    async def reconfigure_flow(self) -> tuple[dict, ConfigEntry]:
        extra = (
            {"subentries_data": None}
            if "subentries_data" in signature(ConfigEntry).parameters
            else {}
        )
        entry = ConfigEntry(
            data={
                CONF_API_URL: "http://old-bridge:8099",
                CONF_RTSP_URL: "rtsp://old-bridge:8557/intercom",
                "other_setting": "keep",
            },
            discovery_keys=MappingProxyType({}),
            domain=DOMAIN,
            minor_version=1,
            options=None,
            pref_disable_new_entities=None,
            pref_disable_polling=None,
            source=SOURCE_USER,
            title="Comelit ICONA Bridge Camera",
            unique_id=DOMAIN,
            version=1,
            **extra,
        )
        with patch.object(self.hass.config_entries, "async_setup"):
            await self.hass.config_entries.async_add(entry)
        with patch.object(
            config_entries, "_async_get_flow_handler", return_value=config_flow.ConfigFlow
        ):
            result = await self.hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": SOURCE_RECONFIGURE, "entry_id": entry.entry_id},
                data=dict(entry.data),
            )
        return result, entry

    async def test_discovery_skips_unrelated_json_and_uses_bridge_rtsp_port(
        self,
    ) -> None:
        with (
            patch.object(config_flow, "DEFAULT_API_PORT", self.port),
            patch.object(
                config_flow, "_candidate_hosts", return_value=["127.0.0.1", "localhost"]
            ),
        ):
            result = await self.flow().async_step_user()

        self.assertEqual(result["step_id"], "confirm")
        self.assertEqual(
            result["description_placeholders"],
            {
                "api_url": f"http://localhost:{self.port}",
                "rtsp_url": "rtsp://127.0.0.1:18557/intercom",
            },
        )

    async def test_manual_setup_rejects_unrelated_or_failed_responses(self) -> None:
        for kind in ("text", "json", "unavailable"):
            with self.subTest(kind=kind):
                result = await self.flow().async_step_manual(
                    {
                        CONF_API_URL: f"http://127.0.0.1:{self.port}/{kind}",
                        CONF_RTSP_URL: self.bridge_status["rtsp_url"],
                    }
                )
                self.assertEqual(result["type"], FlowResultType.FORM)
                self.assertEqual(result["errors"], {"base": "cannot_connect"})

    async def test_manual_setup_accepts_disconnected_bridge_without_rtsp_port(
        self,
    ) -> None:
        self.bridge_status.pop("rtsp_port")
        result = await self.flow().async_step_manual(
            {
                CONF_API_URL: f"http://127.0.0.1:{self.port}/bridge/",
                CONF_RTSP_URL: self.bridge_status["rtsp_url"],
            }
        )
        self.assertEqual(result["type"], FlowResultType.CREATE_ENTRY)

    async def test_manual_setup_rejects_invalid_rtsp_urls(self) -> None:
        for url in (
            "not-a-url",
            "rtsp://",
            "https://localhost/intercom",
            "rtsp://[::1",
            "rtsp://host:abc",
            "rtsp://host:99999",
        ):
            with self.subTest(url=url):
                result = await self.flow().async_step_manual(
                    {
                        CONF_API_URL: f"http://127.0.0.1:{self.port}/bridge",
                        CONF_RTSP_URL: url,
                    }
                )
                self.assertEqual(result["type"], FlowResultType.FORM)
                self.assertEqual(result["step_id"], "manual")
                self.assertEqual(result["errors"], {CONF_RTSP_URL: "invalid_rtsp_url"})

    async def test_discovered_setup_allows_correcting_the_rtsp_url(self) -> None:
        flow = self.flow()
        with (
            patch.object(config_flow, "DEFAULT_API_PORT", self.port),
            patch.object(config_flow, "_candidate_hosts", return_value=["localhost"]),
        ):
            discovered = await flow.async_step_user()
        self.assertEqual(discovered["step_id"], "confirm")

        user_input = {
            CONF_API_URL: f"http://localhost:{self.port}",
            CONF_RTSP_URL: "not-a-url",
        }
        result = await flow.async_step_confirm(user_input)
        self.assertEqual(result["type"], FlowResultType.FORM)
        self.assertEqual(result["step_id"], "confirm")
        self.assertEqual(result["errors"], {CONF_RTSP_URL: "invalid_rtsp_url"})
        self.assertEqual(result["data_schema"]({}), user_input)

        user_input[CONF_RTSP_URL] = "rtsps://localhost/intercom"
        result = await flow.async_step_confirm(user_input)
        self.assertEqual(result["type"], FlowResultType.CREATE_ENTRY)
        self.assertEqual(result["data"], user_input)

    async def test_reconfigure_prefills_and_updates_existing_entry(self) -> None:
        result, entry = await self.reconfigure_flow()
        entry_id = entry.entry_id
        flow_id = result["flow_id"]
        self.assertEqual(result["type"], FlowResultType.FORM)
        self.assertEqual(result["step_id"], "reconfigure")
        self.assertEqual(
            result["data_schema"]({}),
            {key: entry.data[key] for key in (CONF_API_URL, CONF_RTSP_URL)},
        )
        self.assertEqual(self.requests, [])

        urls = {
            CONF_API_URL: f"http://127.0.0.1:{self.port}/bridge",
            CONF_RTSP_URL: "rtsps://new-bridge/intercom",
        }
        with patch.object(self.hass.config_entries, "async_reload") as reload:
            result = await self.hass.config_entries.flow.async_configure(flow_id, urls)
            await self.hass.async_block_till_done()

        self.assertEqual(result["type"], FlowResultType.ABORT)
        self.assertEqual(result["reason"], "reconfigure_successful")
        self.assertEqual(self.hass.config_entries.async_entries(DOMAIN), [entry])
        self.assertEqual(entry.entry_id, entry_id)
        self.assertEqual(entry.data, {**urls, "other_setting": "keep"})
        reload.assert_awaited_once_with(entry_id)
        self.assertEqual(self.requests, [("GET", "/bridge/status")])

    async def test_reconfigure_rejects_invalid_urls_without_updating(self) -> None:
        result, entry = await self.reconfigure_flow()
        flow_id = result["flow_id"]
        original_data = dict(entry.data)
        cases = (
            (
                {CONF_API_URL: entry.data[CONF_API_URL], CONF_RTSP_URL: "invalid"},
                {CONF_RTSP_URL: "invalid_rtsp_url"},
            ),
            (
                {CONF_API_URL: "invalid", CONF_RTSP_URL: entry.data[CONF_RTSP_URL]},
                {"base": "cannot_connect"},
            ),
        )
        with patch.object(self.hass.config_entries, "async_reload") as reload:
            for urls, errors in cases:
                with self.subTest(urls=urls):
                    result = await self.hass.config_entries.flow.async_configure(
                        flow_id, urls
                    )
                    self.assertEqual(result["type"], FlowResultType.FORM)
                    self.assertEqual(result["step_id"], "reconfigure")
                    self.assertEqual(result["errors"], errors)
                    self.assertEqual(result["data_schema"]({}), urls)
                    self.assertEqual(entry.data, original_data)
        reload.assert_not_called()
        self.assertEqual(self.requests, [])


if __name__ == "__main__":
    unittest.main(verbosity=2)

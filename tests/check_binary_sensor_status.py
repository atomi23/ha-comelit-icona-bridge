"""Check bridge binary sensor availability in a Home Assistant Core runtime."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp import web
from aiohttp.test_utils import TestServer
from homeassistant import core, loader
from homeassistant.bootstrap import async_from_config_dict
from homeassistant.const import STATE_OFF, STATE_ON, STATE_UNAVAILABLE, __version__

from custom_components.comelit_icona_bridge.const import (
    CONF_API_URL,
    CONF_RTSP_URL,
    DOMAIN,
)


async def check(config_dir: Path) -> None:
    repo = Path(__file__).resolve().parents[1]
    (config_dir / "custom_components").symlink_to(
        repo / "custom_components", target_is_directory=True
    )
    hass = core.HomeAssistant(str(config_dir))
    loader.async_setup(hass)
    payload = {
        "connected": True,
        "ringing": True,
        "video_active": False,
        "rtsp_url": "rtsp://127.0.0.1:1/intercom",
    }
    http_status = 200
    malformed = False
    failures = []

    async def status(_: web.Request) -> web.Response:
        if malformed:
            return web.Response(text="not JSON", content_type="application/json")
        return web.json_response(payload, status=http_status)

    async def events(_: web.Request) -> web.Response:
        return web.json_response({"events": []})

    def bridge() -> web.Application:
        app = web.Application()
        app.router.add_get("/status", status)
        app.router.add_get("/events", events)
        return app

    def states() -> list[str]:
        return [
            hass.states.get(f"binary_sensor.{DOMAIN}_{object_id}").state
            for object_id in ("klingelt", "icona_verbindung")
        ]

    def expect(label: str, expected: str) -> None:
        actual = states()
        passed = actual == [expected, expected]
        print(f"{label}: {actual} (expected {expected}) [{'PASS' if passed else 'FAIL'}]", flush=True)
        if not passed:
            failures.append(label)

    try:
        assert await async_from_config_dict({"homeassistant": {}}, hass) is not None
        print(f"Home Assistant Core {__version__} (ringing, connectivity)", flush=True)

        async with TestServer(bridge()) as server:
            result = await hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": "user"},
                data={CONF_API_URL: str(server.make_url("/")), CONF_RTSP_URL: payload["rtsp_url"]},
            )
            assert result["type"] == "create_entry", result
            entry = result["result"]
            port = server.port
            await hass.async_block_till_done()
            await hass.async_start()
            coordinator = hass.data[DOMAIN][f"{entry.entry_id}_coord"]
            expect("HTTP 200, true flags", STATE_ON)

            http_status = 503
            await coordinator.async_refresh()
            expect("HTTP 503", STATE_UNAVAILABLE)

            http_status = 200
            malformed = True
            await coordinator.async_refresh()
            expect("HTTP 200, invalid JSON", STATE_UNAVAILABLE)
            malformed = False

            payload.pop("ringing")
            await coordinator.async_refresh()
            expect("HTTP 200, missing flag", STATE_UNAVAILABLE)

            payload.update(connected=False, ringing=False)
            await coordinator.async_refresh()
            expect("HTTP 200, disconnected panel", STATE_OFF)

            payload.update(connected=True, ringing=True)
            await coordinator.async_refresh()
            expect("HTTP 200, recovered", STATE_ON)

        await coordinator.async_refresh()
        expect("Transport failure (bridge stopped)", STATE_UNAVAILABLE)

        assert await hass.config_entries.async_unload(entry.entry_id)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        for entity_id in (
            f"camera.{DOMAIN}_klingelkamera",
            f"button.{DOMAIN}_start_klingelvideo",
            f"event.{DOMAIN}_klingel",
        ):
            assert hass.states.get(entity_id) is not None, f"{entity_id} did not load offline"
        print("Camera, button and event entities loaded with bridge offline [PASS]", flush=True)
        expect("Entry set up with bridge offline", STATE_UNAVAILABLE)

        async with TestServer(bridge(), port=port):
            async with asyncio.timeout(10):
                while states() != [STATE_ON, STATE_ON]:
                    await asyncio.sleep(0.05)
            expect("Scheduled poll after bridge restart", STATE_ON)
    finally:
        await hass.async_stop(force=True)

    assert not failures, f"Incorrect binary sensor states: {', '.join(failures)}"


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        asyncio.run(check(Path(directory)))

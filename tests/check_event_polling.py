"""Measure doorbell HTTP polling through real HA registry and entry changes."""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from aiohttp import web
from aiohttp.test_utils import TestServer
from homeassistant import core, loader
from homeassistant.bootstrap import async_from_config_dict
from homeassistant.const import __version__
from homeassistant.helpers import entity_registry as er

from custom_components.comelit_icona_bridge.const import (
    CONF_API_URL,
    CONF_RTSP_URL,
    DOMAIN,
)


async def check(config_dir: Path) -> None:
    (config_dir / "custom_components").symlink_to(
        Path(__file__).resolve().parents[1] / "custom_components"
    )
    hass = core.HomeAssistant(str(config_dir))
    loader.async_setup(hass)
    entity_id = f"event.{DOMAIN}_klingel"
    rtsp = "rtsp://127.0.0.1:1/intercom"
    rings = [{"type": "ring", "seq": 1}]
    requests = 0
    counts = {}

    async def status(_: web.Request) -> web.Response:
        return web.json_response(
            {
                "connected": True,
                "ringing": False,
                "video_active": False,
                "rtsp_url": rtsp,
            }
        )

    async def events(_: web.Request) -> web.Response:
        nonlocal requests
        requests += 1
        return web.json_response({"generation": "test", "events": rings})

    async def measure(label: str) -> None:
        start = requests
        await asyncio.sleep(4.5)
        counts[label] = requests - start
        print(f"{label}: {counts[label]} GET /events in 4.5 s", flush=True)

    app = web.Application()
    app.router.add_get("/status", status)
    app.router.add_get("/events", events)
    try:
        assert await async_from_config_dict({"homeassistant": {}}, hass) is not None
        print(f"Home Assistant Core {__version__}", flush=True)
        async with TestServer(app) as server:
            result = await hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": "user"},
                data={CONF_API_URL: str(server.make_url("/")), CONF_RTSP_URL: rtsp},
            )
            assert result["type"] == "create_entry", result
            entry_id = result["result"].entry_id
            await hass.async_block_till_done()
            await hass.async_start()
            registry = er.async_get(hass)
            assert requests == 1
            rings.append({"type": "ring", "seq": 2})
            await measure("enabled")
            assert hass.states.get(entity_id).attributes["seq"] == 2

            rings.append({"type": "ring", "seq": 3})
            renamed = "event.renamed_doorbell"
            registry.async_update_entity(entity_id, new_entity_id=renamed)
            await hass.async_block_till_done()
            entity_id = renamed
            await asyncio.sleep(2.5)
            assert hass.states.get(entity_id).attributes["seq"] == 3

            registry.async_update_entity(
                entity_id, disabled_by=er.RegistryEntryDisabler.USER
            )
            await hass.async_block_till_done()
            assert hass.states.get(entity_id) is None
            await measure("disabled")
            start = requests
            assert await hass.config_entries.async_reload(entry_id)
            await hass.async_block_till_done()
            counts["disabled setup"] = requests - start
            print(f"disabled setup: {counts['disabled setup']} GET /events", flush=True)
            await measure("disabled after reload")

            rings.append({"type": "ring", "seq": 4})
            registry.async_update_entity(entity_id, disabled_by=None)
            async with asyncio.timeout(45):
                while hass.states.get(entity_id) is None:
                    await asyncio.sleep(0.1)
            await hass.async_block_till_done()
            await measure("re-enabled")
            assert hass.states.get(entity_id).attributes.get("seq") != 4
            rings.append({"type": "ring", "seq": 5})
            await asyncio.sleep(2.5)
            assert hass.states.get(entity_id).attributes["seq"] == 5
            assert await hass.config_entries.async_unload(entry_id)
            await measure("unloaded")
            assert counts == {
                "enabled": 2,
                "disabled": 0,
                "disabled setup": 0,
                "disabled after reload": 0,
                "re-enabled": 2,
                "unloaded": 0,
            }, counts
    finally:
        await hass.async_stop(force=True)


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        asyncio.run(check(Path(directory)))

"""Check doorbell replay suppression in a Home Assistant Core runtime."""

import asyncio
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer
from homeassistant import loader
from homeassistant.bootstrap import async_from_config_dict
from homeassistant.const import __version__
from homeassistant.core import HomeAssistant

from custom_components.comelit_icona_bridge.const import CONF_API_URL
from custom_components.comelit_icona_bridge.event import (
    IconaDoorbellEvent,
    async_setup_entry,
)

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "comelit_icona_bridge/rootfs/opt/icona_bridge"))

import main as bridge


async def check_clock_jump(hass: HomeAssistant) -> None:
    def ring(service, ts, ring_ts):
        with patch.object(bridge, "time", SimpleNamespace(time=lambda: ts)):
            service._publish_inbound_ring("SB100001", ring_ts)

    service = bridge.IconaBridgeService({"host": "fake-panel"})
    ring(service, 1000, 1)
    entities = []
    with (
        patch("custom_components.comelit_icona_bridge.event.async_track_time_interval") as track,
        patch.object(IconaDoorbellEvent, "async_write_ha_state"),
    ):
        async with TestServer(bridge.build_app(service)) as server:
            entry = SimpleNamespace(
                entry_id="test-clock-jump", data={CONF_API_URL: str(server.make_url(""))},
            )
            await async_setup_entry(hass, entry, entities.extend)
            (entity,) = entities
            entity.hass = hass
            await entity.async_added_to_hass()
            await hass.async_block_till_done()
            assert entity.state is None, "Replayed the buffered ts=1000 ring on setup"
            poll = track.call_args.args[1]
            ring(service, 900, 2)
            ring(service, 901, 3)
            with patch.object(entity, "_trigger_event", wraps=entity._trigger_event) as trigger:
                await poll()
                await poll()
                timestamps = [call.args[1]["ts"] for call in trigger.call_args_list]
                assert timestamps == [900, 901], f"Expected new rings at ts=900/901, got {timestamps}"
                assert [call.args[1]["seq"] for call in trigger.call_args_list] == [2, 3]
            print("Bridge HTTP feed: ts=1000 baseline suppressed; ts=900/901 fired once each [PASS]", flush=True)
            port = server.port

        restarted = bridge.IconaBridgeService({"host": "fake-panel"})
        ring(restarted, 899, 4)
        async with TestServer(bridge.build_app(restarted), port=port):
            with patch.object(entity, "_trigger_event", wraps=entity._trigger_event) as trigger:
                await poll()
                await poll()
                trigger.assert_called_once_with(
                    "ring", {"type": "ring", "ts": 899, "seq": 1, "entrance": "SB100001", "ring_ts": 4},
                )
            print("Bridge restart: new generation with ts=899, seq=1 fired once [PASS]", flush=True)


async def check(config_dir: Path) -> None:
    hass = HomeAssistant(str(config_dir))
    loader.async_setup(hass)
    events = [{"type": "ring", "ts": time.time() - 3600}]
    status = 200

    async def feed(_: web.Request) -> web.Response:
        return web.json_response({"events": events}, status=status)

    app = web.Application()
    app.router.add_get("/events", feed)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    entry = SimpleNamespace(
        entry_id="test", data={CONF_API_URL: f"http://127.0.0.1:{port}"},
    )
    try:
        if await async_from_config_dict({"homeassistant": {}}, hass) is None:
            raise RuntimeError("Home Assistant Core setup failed")
        print(f"Home Assistant Core {__version__}", flush=True)
        for label, initial_status, initial_events in (
            ("buffered ring", 200, events.copy()),
            ("empty feed", 200, []),
            ("failed initial poll", 500, events.copy()),
        ):
            status = initial_status
            events = initial_events
            entities = []
            with (
                patch("custom_components.comelit_icona_bridge.event.async_track_time_interval") as track,
                patch.object(IconaDoorbellEvent, "async_write_ha_state"),
            ):
                await async_setup_entry(hass, entry, entities.extend)
                (entity,) = entities
                assert isinstance(entity, IconaDoorbellEvent)
                entity.hass = hass
                await entity.async_added_to_hass()
                await hass.async_block_till_done()
                assert entity.state is None, f"{label}: replayed an old ring on setup"
                poll = track.call_args.args[1]
                if status == 500:
                    status = 200
                    await poll()
                    assert entity.state is None, "First successful poll replayed history"
                new_ring = {"type": "ring", "ts": time.time()}
                events.append(new_ring)
                with patch.object(entity, "_trigger_event", wraps=entity._trigger_event) as trigger:
                    await poll()
                    await poll()
                    trigger.assert_called_once_with("ring", new_ring)
                assert entity.state_attributes["event_type"] == "ring"
                print(f"{label}: no replay; new ring fired exactly once [PASS]", flush=True)
        await check_clock_jump(hass)
    finally:
        await hass.async_stop(force=True)
        await runner.cleanup()


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        asyncio.run(check(Path(directory)))

"""Exercise consecutive HLS WebSocket requests in Core with a failing, then slow bridge."""

import asyncio
import socket
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace

from aiohttp import ClientSession, web
from aiohttp.test_utils import TestServer
from homeassistant import loader
from homeassistant.auth.const import GROUP_ID_ADMIN
from homeassistant.bootstrap import async_from_config_dict
from homeassistant.components.camera import DATA_COMPONENT
from homeassistant.components.camera.const import CAMERA_STREAM_SOURCE_TIMEOUT
from homeassistant.const import __version__
from homeassistant.core import HomeAssistant

from custom_components.comelit_icona_bridge.camera import IconaBridgeCamera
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
    hass = HomeAssistant(str(config_dir))
    loader.async_setup(hass)
    starts = []

    # A slow panel answers /start after Core's stream source timeout, but well
    # within the companion's 45 s request timeout.
    slow_start = CAMERA_STREAM_SOURCE_TIMEOUT + 2

    async def start(_: web.Request) -> web.Response:
        status = 200 if starts else 503
        starts.append(status)
        if status == 200:
            await asyncio.sleep(slow_start)
        return web.Response(status=status)

    bridge = web.Application()
    bridge.router.add_post("/start", start)
    outcomes = []
    async with TestServer(bridge) as mock_bridge:
        try:
            with socket.socket() as sock:
                sock.bind(("127.0.0.1", 0))
                port = sock.getsockname()[1]
            config = {
                "homeassistant": {},
                "http": {"server_host": "127.0.0.1", "server_port": port},
                "camera": {},
                "stream": {},
                "websocket_api": {},
            }
            assert await async_from_config_dict(config, hass) is not None
            hass.config.components.add(DOMAIN)
            camera = IconaBridgeCamera(
                SimpleNamespace(
                    entry_id="test",
                    data={
                        CONF_API_URL: str(mock_bridge.make_url("/")),
                        CONF_RTSP_URL: "rtsp://127.0.0.1:1/intercom",
                    },
                )
            )
            await hass.data[DATA_COMPONENT].async_add_entities([camera])
            await hass.async_start()
            assert not starts, "Provider discovery must not start bridge video"

            user = await hass.auth.async_create_user("HLS check", group_ids=[GROUP_ID_ADMIN])
            refresh = await hass.auth.async_create_refresh_token(user, client_id="http://localhost")
            token = hass.auth.async_create_access_token(refresh)
            print(f"Home Assistant Core {__version__}", flush=True)
            async with (
                ClientSession() as client,
                client.ws_connect(f"http://127.0.0.1:{port}/api/websocket") as ws,
            ):
                assert (await ws.receive_json())["type"] == "auth_required"
                await ws.send_json({"type": "auth", "access_token": token})
                assert (await ws.receive_json())["type"] == "auth_ok"
                for attempt in (1, 2):
                    began = time.monotonic()
                    await ws.send_json({
                        "id": attempt,
                        "type": "camera/stream",
                        "format": "hls",
                        "entity_id": camera.entity_id,
                    })
                    result = await ws.receive_json(timeout=60)
                    elapsed = time.monotonic() - began
                    assert result["id"] == attempt, result
                    endpoint = bool((result.get("result") or {}).get("url"))
                    error_code = result.get("error", {}).get("code")
                    outcomes.append((result["success"], endpoint, error_code, starts.copy()))
                    print(
                        f"HLS {attempt}: success={result['success']} endpoint={endpoint} "
                        f"error={error_code} POST /start statuses={starts} "
                        f"elapsed={elapsed:.1f}s",
                        flush=True,
                    )
        finally:
            await hass.async_stop(force=True)

    assert outcomes == [
        (False, False, "start_stream_failed", [503]),
        (True, True, None, [503, 200]),
    ], outcomes


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        asyncio.run(check(Path(directory)))

"""Exercise the hourly preview automations in a Home Assistant Core runtime."""

import asyncio
import json
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from aiohttp import web
from aiohttp.test_utils import TestServer
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant import loader
from homeassistant.bootstrap import async_from_config_dict
from homeassistant.config import async_hass_config_yaml
from homeassistant.const import __version__
from homeassistant.exceptions import HomeAssistantError

repo = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(repo / "comelit_icona_bridge/rootfs/opt/icona_bridge"))

from icona.models import DeviceConfig
from icona.video_call import VideoCallSession
from main import IconaBridgeService, build_app

from custom_components.comelit_icona_bridge.const import CONF_API_URL, CONF_RTSP_URL, DOMAIN


async def check(config_dir: Path) -> None:
    for folder in ("packages", "blueprints", "custom_components"):
        (config_dir / folder).symlink_to(repo / folder, target_is_directory=True)
    (config_dir / "configuration.yaml").write_text(
        """homeassistant:
  packages: !include_dir_named packages
automation:
  - id: preview_from_blueprint
    alias: Preview from blueprint
    use_blueprint:
      path: comelit_icona_bridge/hourly_klingel_preview.yaml
      input: {}
""",
        encoding="utf-8",
    )

    hass = HomeAssistant(str(config_dir))
    loader.async_setup(hass)
    calls = []
    stopped = []
    scenario = ""
    bridge = IconaBridgeService({"host": "fake-panel", "enable_vip_listener": False})
    bridge.client = SimpleNamespace(connected=True, get_channel=lambda _: None)
    bridge._connected = True
    bridge.device_config = DeviceConfig(apt_address="SB000006", caller_address="SB100001")

    async def start_session(session, *_args, **_kwargs):
        session._active = True

    async def stop_session(session, **_kwargs):
        stopped.append(session)
        session._active = False

    @web.middleware
    async def log_control(request, handler):
        response = await handler(request)
        if request.method == "POST":
            result = json.loads(response.text)
            if request.path.endswith("/start"):
                calls.append("START(already)" if result.get("already") else "START(fresh)")
            elif request.path.endswith("/stop"):
                calls.append("STOP(kept active)" if result["video_active"] else "STOP")
        return response

    async def snapshot(_call: ServiceCall) -> None:
        calls.append("SNAPSHOT(fail)" if scenario == "snapshot fails" else "SNAPSHOT(ok)")
        if scenario == "session replaced":
            await bridge._finish_session(bridge.session)
            await bridge.start_inbound("SB100001", 123)
        if scenario == "snapshot fails":
            raise HomeAssistantError("Simulated snapshot failure")

    failures = []
    app = build_app(bridge)
    app.middlewares.append(log_control)
    async def run_cases(server):
        nonlocal scenario
        try:
            config = await async_hass_config_yaml(hass)
            if await async_from_config_dict(config, hass) is None:
                raise RuntimeError("Home Assistant Core setup failed")
            entry = await hass.config_entries.flow.async_init(
                DOMAIN,
                context={"source": "user"},
                data={CONF_API_URL: str(server.make_url("/")), CONF_RTSP_URL: bridge.rtsp_url},
            )
            assert entry["type"] == "create_entry", entry
            await hass.async_block_till_done()
            hass.services.async_register("camera", "snapshot", snapshot)

            print(f"Home Assistant Core {__version__}", flush=True)
            for source, entity_id in (
                ("package", "automation.icona_hourly_klingel_preview_short_led_window"),
                ("blueprint", "automation.preview_from_blueprint"),
            ):
                for scenario in ("already active", "snapshot succeeds", "snapshot fails", "session replaced"):
                    await bridge.stop_video()
                    calls.clear()
                    stopped.clear()
                    existing = None
                    if scenario == "already active":
                        await bridge.start_inbound("SB100001", 123)
                        existing = bridge.session

                    await hass.services.async_call(
                        "automation",
                        "trigger",
                        target={"entity_id": entity_id},
                        blocking=True,
                    )

                    if existing is not None:
                        passed = calls == ["START(already)"] and bridge.session is existing and not stopped
                    elif scenario == "session replaced":
                        passed = (
                            calls == ["START(fresh)", "SNAPSHOT(ok)", "STOP(kept active)"]
                            and bridge.status["video_active"]
                            and bridge._session_ring == ("SB100001", 123)
                            and len(stopped) == 1
                        )
                    else:
                        expected_snapshot = "SNAPSHOT(fail)" if scenario == "snapshot fails" else "SNAPSHOT(ok)"
                        passed = (
                            calls == ["START(fresh)", expected_snapshot, "STOP"]
                            and bridge.session is None
                            and len(stopped) == 1
                        )
                    result = "PASS" if passed else "FAIL"
                    steps = " → ".join(calls)
                    print(
                        f"{source}, {scenario}: {steps}; "
                        f"active={bridge.status['video_active']}, sessions stopped={len(stopped)} [{result}]",
                        flush=True,
                    )
                    if not passed:
                        failures.append((source, scenario))
        finally:
            await hass.async_stop(force=True)

    with (
        patch.object(IconaBridgeService, "ensure_rtsp"),
        patch.object(VideoCallSession, "start", start_session),
        patch.object(VideoCallSession, "start_inbound", start_session),
        patch.object(VideoCallSession, "stop", stop_session),
    ):
        async with TestServer(app) as server:
            await run_cases(server)

    if failures:
        raise AssertionError(f"Preview ownership regressions: {failures}")


if __name__ == "__main__":
    with TemporaryDirectory() as directory:
        asyncio.run(check(Path(directory)))

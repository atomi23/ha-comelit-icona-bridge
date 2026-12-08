import asyncio
from pathlib import Path
import sys
import unittest
from unittest.mock import patch

from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "comelit_icona_bridge/rootfs/opt/icona_bridge"))

from icona.client import IconaBridgeClient
from icona.models import DeviceConfig
from icona.protocol import encode_call_init, encode_header
from main import IconaBridgeService, build_app


class PanelReconnectTests(unittest.IsolatedAsyncioTestCase):
    async def test_stop_does_not_reopen_ctpp_during_connection_setup(self):
        service = IconaBridgeService({"host": "fake-panel", "token": "0" * 32})
        client = IconaBridgeClient(service.host, service.port)
        ctpp_pending = asyncio.Event()
        ctpp_ack = asyncio.Event()
        opened = []

        async def open_tcp():
            client._connected = True

        async def wait_open(channel):
            opened.append(channel.name)
            if opened == ["CTPP"]:
                ctpp_pending.set()
                await ctpp_ack.wait()
            channel.is_open = True

        self.addAsyncCleanup(service.shutdown)
        api = await self.enterAsyncContext(TestClient(TestServer(build_app(service))))
        config = DeviceConfig(apt_address="SB000006", caller_address="SB100001")
        with (
            patch("main.IconaBridgeClient", return_value=client),
            patch.object(client, "connect", open_tcp),
            patch.object(client, "_send"),
            patch.object(client, "_wait_open_or_lost", wait_open),
            patch("main.authenticate"),
            patch("main.get_device_config", return_value=config),
            patch("main.ctpp_init_sequence"),
        ):
            async with asyncio.timeout(3), asyncio.TaskGroup() as tasks:
                tasks.create_task(service._ensure_connected())
                await ctpp_pending.wait()
                async with api.post("/stop") as response:
                    self.assertEqual(response.status, 200)
                    self.assertFalse((await response.json())["vip_listener"])
                self.assertEqual(opened, ["CTPP"])
                ctpp_ack.set()

        self.assertEqual(opened, ["CTPP", "CSPB"])
        self.assertTrue(service.status["vip_listener"])

    async def wait_for_status(self, api, predicate):
        async with asyncio.timeout(3):
            while True:
                async with api.get("/status") as response:
                    self.assertEqual(response.status, 200)
                    status = await response.json()
                if predicate(status):
                    return status
                await asyncio.sleep(0.01)

    async def test_tcp_eof_clears_live_ring_and_preserves_history_after_reconnect(self):
        ctpp_id = 1
        entrance = "SB100001"
        ring_ts = 123
        connections = asyncio.Queue()

        async def close_panel(writer):
            writer.close()
            await writer.wait_closed()

        def accept_panel(_reader, writer):
            self.addAsyncCleanup(close_panel, writer)
            connections.put_nowait(writer)

        async def get_device_config(client):
            ctpp = client.register_placeholder_channel("CTPP")
            ctpp.server_channel_id = ctpp_id
            ctpp.is_open = True
            return DeviceConfig(apt_address="SB000006", caller_address=entrance)

        server = await self.enterAsyncContext(await asyncio.start_server(accept_panel, "127.0.0.1", 0))
        service = IconaBridgeService({
            "host": "127.0.0.1",
            "port": server.sockets[0].getsockname()[1],
            "token": "0" * 32,
            "auto_start_on_ring": False,
        })
        self.addAsyncCleanup(service.shutdown)
        api = await self.enterAsyncContext(TestClient(TestServer(build_app(service))))

        with (
            patch("main.authenticate"),
            patch("main.get_device_config", get_device_config),
            patch("main.RECONNECT_MIN_DELAY", 0.01),
        ):
            await service.connect()
            panel = await asyncio.wait_for(connections.get(), timeout=3)
            baseline = await self.wait_for_status(api, lambda status: status["connected"])
            self.assertFalse(baseline["ringing"])
            self.assertFalse(baseline["pending_inbound"])

            frame = encode_call_init(entrance, "SB0000060", ring_ts)
            panel.write(encode_header(len(frame), ctpp_id) + frame)
            await panel.drain()
            ringing = await self.wait_for_status(api, lambda status: status["pending_inbound"])
            self.assertTrue(ringing["ringing"])
            last_ring = ringing["last_ring"]
            self.assertEqual(last_ring["ring_ts"], ring_ts)
            self.assertEqual(last_ring["entrance"], entrance)

            await close_panel(panel)
            disconnected = await self.wait_for_status(api, lambda status: not status["connected"])
            self.assertEqual(disconnected["last_error"], "tcp_disconnected")

            reconnect = asyncio.create_task(service.reconnect_loop())
            try:
                await asyncio.wait_for(connections.get(), timeout=3)
                reconnected = await self.wait_for_status(
                    api,
                    lambda status: status["connected"]
                    and any(event["type"] == "reconnected" for event in status["recent_events"]),
                )
                self.assertTrue(reconnected["vip_listener"])
            finally:
                reconnect.cancel()
                await asyncio.gather(reconnect, return_exceptions=True)

        for phase, status in (("disconnected", disconnected), ("reconnected", reconnected)):
            with self.subTest(phase=phase):
                self.assertEqual(status["last_ring"], last_ring)
                self.assertEqual(
                    (status["ringing"], status["pending_inbound"]),
                    (False, False),
                )

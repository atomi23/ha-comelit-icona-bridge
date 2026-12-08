import asyncio
from pathlib import Path
import signal
import sys
import unittest
from unittest.mock import patch

from aiohttp import ClientSession
from aiohttp.web import AppRunner

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "comelit_icona_bridge/rootfs/opt/icona_bridge"))

from icona.protocol import HEADER_SIZE, decode_header
from main import IconaBridgeService, amain


class StartupTests(unittest.IsolatedAsyncioTestCase):
    async def test_status_is_available_while_initial_uaut_open_is_pending(self):
        connections = asyncio.Queue()

        async def close_panel(writer):
            writer.close()
            await writer.wait_closed()

        def accept_panel(reader, writer):
            self.addAsyncCleanup(close_panel, writer)
            connections.put_nowait(reader)

        server = await self.enterAsyncContext(await asyncio.start_server(accept_panel, "127.0.0.1", 0))
        opts = {
            "host": "127.0.0.1",
            "port": server.sockets[0].getsockname()[1],
            "token": "0" * 32,
            "rtsp_port": 0,
            "api_port": 0,
        }
        runner = None

        def capture_runner(app):
            nonlocal runner
            runner = AppRunner(app)
            return runner

        door_requested = asyncio.Event()
        open_named_door = IconaBridgeService.open_named_door

        async def track_door_request(service, name):
            door_requested.set()
            return await open_named_door(service, name)

        signals = {}
        loop = asyncio.get_running_loop()
        with (
            patch("main.load_options", return_value=opts),
            patch("main.web.AppRunner", side_effect=capture_runner),
            patch.object(IconaBridgeService, "open_named_door", track_door_request),
            patch.object(loop, "add_signal_handler", side_effect=signals.__setitem__),
        ):
            bridge = asyncio.create_task(amain())
            try:
                async with asyncio.timeout(3):
                    panel = await connections.get()
                    size, _ = decode_header(await panel.readexactly(HEADER_SIZE))
                    self.assertIn(b"UAUT", await panel.readexactly(size))
                    self.assertTrue(runner and runner.addresses, "HTTP must be listening before UAUT")
                    port = runner.addresses[0][1]
                    url = f"http://127.0.0.1:{port}"
                    async with ClientSession() as api:
                        async with asyncio.TaskGroup() as requests:
                            door = requests.create_task(api.post(f"{url}/door"))
                            await door_requested.wait()
                            async with api.get(f"{url}/status") as response:
                                self.assertEqual(response.status, 200)
                                self.assertIs((await response.json())["connected"], False)
                            self.assertFalse(door.done())
                            self.assertTrue(connections.empty())

                            signals[signal.SIGTERM]()
                            async with await door as response:
                                self.assertEqual(response.status, 500)
                                self.assertEqual((await response.json())["error"], "Bridge is shutting down")
                        await bridge
                    self.assertEqual(await panel.read(), b"")
                    self.assertTrue(connections.empty())
            finally:
                if not bridge.done():
                    bridge.cancel()
                    await asyncio.gather(bridge, return_exceptions=True)

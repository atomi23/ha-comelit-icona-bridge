import asyncio
import sys
import unittest
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "comelit_icona_bridge/rootfs/opt/icona_bridge"))

from icona.rtsp_server import LocalRtspServer


class RtspShutdownTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = LocalRtspServer(port=0)
        self.url = await self.server.start()
        self.addAsyncCleanup(self.server.stop)

    async def connect(self):
        parsed = urlsplit(self.url)
        reader, writer = await asyncio.open_connection(parsed.hostname, parsed.port)
        self.addAsyncCleanup(self.close_client, writer)
        return reader, writer

    async def close_client(self, writer):
        writer.close()
        await writer.wait_closed()

    async def test_stop_closes_open_clients(self):
        idle, _ = await self.connect()
        reader, writer = await self.connect()
        writer.write(f"OPTIONS {self.url} RTSP/1.0\r\nCSeq: 1\r\n\r\n".encode())
        async with asyncio.timeout(2):
            self.assertTrue((await reader.readuntil(b"\r\n\r\n")).startswith(b"RTSP/1.0 200 OK"))
        async with asyncio.timeout(2):
            await self.server.stop()
            self.assertEqual(await idle.read(), b"")
            self.assertEqual(await reader.read(), b"")

    async def test_stop_without_clients(self):
        async with asyncio.timeout(2):
            await self.server.stop()

    async def test_stop_after_client_protocol_error(self):
        reader, writer = await self.connect()
        writer.write(f"OPTIONS {self.url} RTSP/1.0\r\nCSeq: 1\r\nContent-Length: invalid\r\n\r\n".encode())
        async with asyncio.timeout(2):
            self.assertEqual(await reader.read(), b"")
            await self.server.stop()

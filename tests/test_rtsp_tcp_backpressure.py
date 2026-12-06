import asyncio
import socket
import struct
import sys
import unittest
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "comelit_icona_bridge/rootfs/opt/icona_bridge"))

from icona.rtsp_server import LocalRtspServer


class RtspTcpBackpressureTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = LocalRtspServer(port=0)
        self.url = await self.server.start()
        self.addAsyncCleanup(self.server.stop)

    async def connect_viewer(self, *, stalled=False):
        parsed = urlsplit(self.url)
        if stalled:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, 4096)
                sock.setblocking(False)
                await asyncio.get_running_loop().sock_connect(sock, (parsed.hostname, parsed.port))
                reader, writer = await asyncio.open_connection(sock=sock)
            except BaseException:
                sock.close()
                raise
        else:
            reader, writer = await asyncio.open_connection(parsed.hostname, parsed.port)
        self.addAsyncCleanup(self.close_viewer, writer)

        writer.write(
            f"SETUP {self.url}/video RTSP/1.0\r\nCSeq: 1\r\n"
            "Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n\r\n".encode()
        )
        setup = await reader.readuntil(b"\r\n\r\n")
        self.assertTrue(setup.startswith(b"RTSP/1.0 200 OK"), setup)
        session = next(line for line in setup.split(b"\r\n") if line.startswith(b"Session: "))
        writer.write(f"PLAY {self.url} RTSP/1.0\r\nCSeq: 2\r\n".encode() + session + b"\r\n\r\n")
        play = await reader.readuntil(b"\r\n\r\n")
        self.assertTrue(play.startswith(b"RTSP/1.0 200 OK"), play)

        client = self.server._active_clients[-1]
        if stalled:
            client.writer.get_extra_info("socket").setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 4096)
            writer.transport.pause_reading()
        return reader, client

    async def close_viewer(self, writer):
        writer.close()
        await writer.wait_closed()

    async def test_stalled_viewer_is_dropped_without_interrupting_healthy_viewer(self):
        async with asyncio.timeout(5):
            _, stalled = await self.connect_viewer(stalled=True)
            healthy_reader, healthy = await self.connect_viewer()
            self.assertEqual(self.server.client_count, 2)

            stalled_transport = stalled.writer.transport
            max_buffered = 0
            payload_tail = b"x" * 1387
            for start in range(0, 768, 32):
                for seq in range(start, start + 32):
                    self.server.rtp_queue.put_nowait(
                        struct.pack("!BBHII", 0x80, 96, seq, seq * 3000, 1)
                        + b"\x65" + struct.pack("!I", seq) + payload_tail
                    )
                received = []
                while len(received) < 32:
                    magic, channel, length = struct.unpack("!BBH", await healthy_reader.readexactly(4))
                    self.assertEqual(magic, ord("$"))
                    pkt = await healthy_reader.readexactly(length)
                    if channel == 0 and pkt[12:13] == b"\x65":
                        received.append(struct.unpack_from("!I", pkt, 13)[0])
                self.assertEqual(received, list(range(start, start + 32)))
                max_buffered = max(max_buffered, stalled_transport.get_write_buffer_size())

            self.assertLessEqual(max_buffered, 512 * 1024)
            self.assertTrue(stalled_transport.is_closing())
            self.assertEqual(stalled_transport.get_write_buffer_size(), 0)
            self.assertNotIn(stalled.writer, self.server._client_writers)
            self.assertEqual(self.server._active_clients, [healthy])
            self.assertFalse(healthy.writer.is_closing())

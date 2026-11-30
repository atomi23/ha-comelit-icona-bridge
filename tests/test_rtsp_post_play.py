import asyncio
from pathlib import Path
import struct
import sys
import unittest
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "comelit_icona_bridge/rootfs/opt/icona_bridge"))

from icona.rtsp_server import LocalRtspServer


def interleaved(channel, packet):
    return struct.pack("!BBH", ord("$"), channel, len(packet)) + packet


def rtp(payload_type, payload):
    return struct.pack("!BBHII", 0x80, payload_type, 1, 9000, 1) + payload


class RtspPostPlayTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = LocalRtspServer(port=0)
        url = await self.server.start()
        self.addAsyncCleanup(self.server.stop)
        parsed = urlsplit(url)
        self.url = url
        self.reader, self.writer = await asyncio.open_connection(parsed.hostname, parsed.port)
        self.addAsyncCleanup(self.close_client)

    async def close_client(self):
        self.writer.close()
        await self.writer.wait_closed()

    def request(self, method, cseq, path="", headers=""):
        return f"{method} {self.url}{path} RTSP/1.0\r\nCSeq: {cseq}\r\n{headers}\r\n".encode()

    async def send(self, data):
        self.writer.write(data)
        await self.writer.drain()

    async def read_message(self):
        first = await self.reader.readexactly(1)
        if first == b"$":
            channel, length = struct.unpack("!BH", await self.reader.readexactly(3))
            return channel, await self.reader.readexactly(length)
        return None, first + await self.reader.readuntil(b"\r\n\r\n")

    async def expect_response(self, cseq, status=b"200 OK"):
        async with asyncio.timeout(1):
            while True:
                channel, message = await self.read_message()
                if channel is None:
                    break
        self.assertTrue(message.startswith(b"RTSP/1.0 " + status + b"\r\n"), message)
        self.assertIn(f"\r\nCSeq: {cseq}\r\n".encode(), message)
        return message

    async def test_method_not_allowed_before_play(self):
        await self.send(self.request("PAUSE", 1))
        response = await self.expect_response(1, b"405 Method Not Allowed")
        self.assertIn(b"\r\nAllow: OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN\r\n", response)

    async def test_control_requests_with_interleaved_media_after_play(self):
        await self.send(self.request("OPTIONS", 1))
        await self.expect_response(1)
        await self.send(self.request("SETUP", 2, "/video", "Transport: RTP/AVP/TCP;unicast;interleaved=0-1\r\n"))
        setup = await self.expect_response(2)
        session = next(line for line in setup.split(b"\r\n") if line.startswith(b"Session: "))
        session_header = session.decode() + "\r\n"
        await self.send(self.request("SETUP", 3, "/backchannel",
                                     "Transport: RTP/AVP/TCP;unicast;interleaved=2-3\r\n" + session_header))
        await self.expect_response(3)
        await self.send(self.request("PLAY", 4, headers=session_header))
        await self.expect_response(4)

        mic = b"\xd5\x55"
        await self.send(interleaved(2, rtp(8, mic)) + self.request("OPTIONS", 5, headers=session_header))
        options = await self.expect_response(5)
        self.assertIn(b"\r\nPublic: OPTIONS, DESCRIBE, SETUP, PLAY, TEARDOWN\r\n", options)
        self.assertIn(session + b"\r\n", options)
        self.assertEqual(self.server.backchannel_queue.get_nowait(), mic)

        video = b"\x65test-video"
        self.server.rtp_queue.put_nowait(rtp(96, video))
        async with asyncio.timeout(1):
            while True:
                channel, packet = await self.read_message()
                if channel == 0 and packet[12:] == video:
                    break

        body = b"TEARDOWN\r\n\r\n" + interleaved(2, rtp(8, b"not-mic"))
        request = self.request("DESCRIBE", 6, headers=f"Content-Length: {len(body)}\r\n")
        await self.send(request + body[:1])
        await self.send(body[1:] + interleaved(2, rtp(8, mic))
                        + self.request("TEARDOWN", 7, headers=session_header))
        response = await self.expect_response(6, b"405 Method Not Allowed")
        self.assertIn(b"\r\nAllow: OPTIONS, TEARDOWN\r\n", response)
        teardown = await self.expect_response(7)
        self.assertIn(session + b"\r\n", teardown)
        self.assertEqual(self.server.backchannel_queue.get_nowait(), mic)
        self.assertTrue(self.server.backchannel_queue.empty())
        self.assertEqual(await asyncio.wait_for(self.reader.read(), 1), b"")
        self.assertEqual(self.server.client_count, 0)

import asyncio
import socket
import struct
import sys
import unittest
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "comelit_icona_bridge/rootfs/opt/icona_bridge"))

from icona.rtsp_server import LocalRtspServer


class RtspUdpTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = LocalRtspServer(port=0)
        self.url = await self.server.start()
        self.addAsyncCleanup(self.server.stop)

    async def connect(self):
        parsed = urlsplit(self.url)
        reader, writer = await asyncio.open_connection(parsed.hostname, parsed.port)
        self.addAsyncCleanup(self.close, writer)
        return reader, writer

    async def close(self, writer):
        writer.close()
        await writer.wait_closed()

    def udp_socket(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(sock.close)
        sock.bind(("127.0.0.1", 0))
        sock.setblocking(False)
        return sock

    async def request(self, connection, method, cseq, path="", headers=""):
        reader, writer = connection
        writer.write(f"{method} {self.url}{path} RTSP/1.0\r\nCSeq: {cseq}\r\n{headers}\r\n".encode())
        await writer.drain()
        response = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 1)
        self.assertTrue(response.startswith(b"RTSP/1.0 200 OK\r\n"), response)
        self.assertIn(f"\r\nCSeq: {cseq}\r\n".encode(), response)
        return response

    async def play(self, video, audio=None):
        connection = await self.connect()
        session = ""
        tracks = [("/video", video)]
        if audio is not None:
            tracks.append(("/audio", audio))
        for cseq, (track, sock) in enumerate(tracks, start=1):
            port = sock.getsockname()[1]
            response = await self.request(
                connection, "SETUP", cseq, track,
                f"Transport: RTP/AVP;unicast;client_port={port}-{port + 1}\r\n{session}",
            )
            session = next(line.decode() + "\r\n" for line in response.split(b"\r\n") if line.startswith(b"Session: "))
        await self.request(connection, "PLAY", len(tracks) + 1, headers=session)
        return connection, session

    async def feed_video(self, payload):
        self.server._first_media_event.clear()
        self.server.rtp_queue.put_nowait(struct.pack("!BBHII", 0x80, 96, 1, 9000, 1) + payload)
        await asyncio.wait_for(self.server._first_media_event.wait(), 1)

    async def teardown(self, connection, session):
        await self.request(connection, "TEARDOWN", 4, headers=session)
        self.assertEqual(await asyncio.wait_for(connection[0].read(), 1), b"")

    async def assert_udp_target_cleared(self, teardown):
        self.server.mark_ready()
        video = self.udp_socket()
        connection, session = await self.play(video, self.udp_socket())
        await self.feed_video(b"\x65before-close")
        self.assertEqual(video.recv(2048)[12:], b"\x65before-close")

        if teardown:
            await self.teardown(connection, session)
        else:
            await self.close(connection[1])
            async with asyncio.timeout(1):
                while self.server.client_count:
                    await asyncio.sleep(0.001)
        self.assertEqual(self.server.client_count, 0)

        await self.feed_video(b"\x65after-close")
        with self.assertRaises(BlockingIOError, msg="video RTP reached the UDP socket after RTSP closed"):
            video.recv(2048)
        self.assertIsNone(self.server._udp_host)
        self.assertEqual((self.server._udp_video_port, self.server._udp_audio_port), (0, 0))

    async def test_udp_rtp_stops_after_teardown(self):
        await self.assert_udp_target_cleared(teardown=True)

    async def test_udp_rtp_stops_after_disconnect(self):
        await self.assert_udp_target_cleared(teardown=False)

    async def test_udp_video_rtp_waits_for_own_play(self):
        self.server.mark_ready()
        for already_playing in (False, True):
            with self.subTest(already_playing=already_playing):
                video = self.udp_socket()
                connection = await self.connect()
                port = video.getsockname()[1]
                response = await self.request(
                    connection, "SETUP", 1, "/video",
                    f"Transport: RTP/AVP;unicast;client_port={port}-{port + 1}\r\n",
                )
                session = next(line.decode() + "\r\n" for line in response.split(b"\r\n") if line.startswith(b"Session: "))
                await self.feed_video(b"\x65before-play")
                try:
                    before_play = video.recv(2048)[12:]
                except BlockingIOError:
                    before_play = None

                await self.request(connection, "PLAY", 2, headers=session)
                await self.feed_video(b"\x65after-play")
                self.assertEqual(video.recv(2048)[12:], b"\x65after-play")
                self.assertIsNone(before_play, "video RTP reached the UDP socket before PLAY")

    async def test_old_udp_client_teardown_preserves_new_target(self):
        self.server.mark_ready()
        old_connection, old_session = await self.play(self.udp_socket(), self.udp_socket())
        new_video = self.udp_socket()
        await self.play(new_video)
        await self.teardown(old_connection, old_session)

        await self.feed_video(b"\x65new-client")
        self.assertEqual(new_video.recv(2048)[12:], b"\x65new-client")
        self.assertEqual(self.server._udp_audio_port, 0)

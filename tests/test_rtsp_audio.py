import asyncio
import socket
import struct
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "comelit_icona_bridge/rootfs/opt/icona_bridge"))

from icona.models import DeviceConfig
from icona.rtsp_server import LocalRtspServer
from icona.video_call import VideoCallSession
from main import IconaBridgeService


class RtspAudioTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.server = LocalRtspServer(port=0)
        self.url = await self.server.start()
        self.addAsyncCleanup(self.server.stop)

    async def connect(self):
        port = int(self.url.split(":")[-1].split("/")[0])
        reader, writer = await asyncio.open_connection("127.0.0.1", port)

        async def close():
            writer.close()
            await writer.wait_closed()

        self.addAsyncCleanup(close)
        return reader, writer

    async def request(self, reader, writer, method, url_suffix="", transport=""):
        writer.write(f"{method} {self.url}{url_suffix} RTSP/1.0\r\nCSeq: 1\r\n{transport}\r\n".encode())
        await writer.drain()
        response = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 1)
        self.assertTrue(response.startswith(b"RTSP/1.0 200 OK"), response)

    async def read_tcp_audio(self, reader):
        async with asyncio.timeout(1):
            while True:
                magic, channel, size = struct.unpack("!BBH", await reader.readexactly(4))
                self.assertEqual(magic, 0x24)
                packet = await reader.readexactly(size)
                if channel == 2:
                    return packet

    async def play_both_tracks(self):
        reader, writer = await self.connect()
        for track, channels in (("video", "0-1"), ("audio", "2-3")):
            await self.request(
                reader, writer, "SETUP", f"/{track}",
                f"Transport: RTP/AVP/TCP;interleaved={channels}\r\n",
            )
        await self.request(reader, writer, "PLAY")
        return reader

    async def read_sender_report(self, reader):
        async with asyncio.timeout(1):
            while True:
                magic, channel, size = struct.unpack("!BBH", await reader.readexactly(4))
                self.assertEqual(magic, 0x24)
                packet = await reader.readexactly(size)
                if channel in (1, 3) and packet[1] == 200:
                    return channel, *struct.unpack_from("!III", packet, 16)

    async def test_idle_sender_report_only_for_audio_keepalive(self):
        reader = await self.play_both_tracks()

        report = await self.read_sender_report(reader)

        self.assertEqual(report[0], 3, report)
        self.assertGreater(report[2], 0)

    async def test_periodic_sender_report_omits_audio_after_reset(self):
        self.server.mark_ready()
        with patch("icona.rtsp_server._RTCP_SR_INTERVAL_S", 0.1):
            reader = await self.play_both_tracks()
            self.server.audio_queue.put_nowait(b"\xd5" * 160)
            report = await self.read_sender_report(reader)
            while report[0] != 3:
                report = await self.read_sender_report(reader)
            self.assertGreater(report[2], 0)

            self.server.reset()
            video = struct.pack("!BBHII", 0x80, 96, 1, 9000, 1) + b"\x65\x01"
            self.server.rtp_queue.put_nowait(video)

            for _ in range(2):
                report = await self.read_sender_report(reader)
                self.assertEqual((report[0], report[2], report[3]), (1, 1, 2), report)

    async def assert_silence_cadence(self, receive):
        loop = asyncio.get_running_loop()
        packet = await receive()
        start = loop.time()
        for _ in range(7):
            self.assertEqual(packet[1] & 0x7F, 8)
            self.assertEqual(packet[12:], b"\xd5" * 160)
            next_packet = await receive()
            seq, ts = struct.unpack_from("!HI", packet, 2)
            self.assertEqual(struct.unpack_from("!HI", next_packet, 2), (seq + 1, ts + 160))
            packet = next_packet
        self.assertAlmostEqual(loop.time() - start, 7 * 0.020, delta=0.095)
        self.assertEqual(packet[12:], b"\xd5" * 160)
        return packet

    async def assert_audio_queue_idle(self):
        queue = self.server.audio_queue
        with (
            patch.object(queue, "get", wraps=queue.get) as get,
            patch.object(queue, "get_nowait", wraps=queue.get_nowait) as get_nowait,
        ):
            await asyncio.sleep(0.16)
        self.assertEqual(get.await_count + get_nowait.call_count, 0)
        self.assertEqual(self.server._audio_pkt_count, 0)

    async def test_no_queue_poll_without_clients(self):
        await self.assert_audio_queue_idle()

    async def test_no_queue_poll_for_video_only_client(self):
        reader, writer = await self.connect()
        await self.request(reader, writer, "SETUP", "/video", "Transport: RTP/AVP/TCP;interleaved=0-1\r\n")
        await self.request(reader, writer, "PLAY")
        await self.assert_audio_queue_idle()

    async def test_tcp_silence_and_real_audio_after_live_pause(self):
        reader, writer = await self.connect()
        await self.request(reader, writer, "SETUP", "/audio", "Transport: RTP/AVP/TCP;interleaved=2-3\r\n")
        await self.request(reader, writer, "PLAY")
        last_silence = await self.assert_silence_cadence(lambda: self.read_tcp_audio(reader))

        self.server.mark_ready()
        with self.assertRaises(TimeoutError):
            await asyncio.wait_for(self.read_tcp_audio(reader), 0.55)
        payload = b"\x28" * 160
        self.server.audio_queue.put_nowait(payload)
        packet = await self.read_tcp_audio(reader)
        self.assertEqual(packet[12:], payload)
        self.assertEqual(packet[1], 0x80 | 8)
        last_seq, last_ts = struct.unpack_from("!HI", last_silence, 2)
        seq, ts = struct.unpack_from("!HI", packet, 2)
        self.assertEqual(seq, last_seq + 1)
        self.assertGreaterEqual(ts - last_ts, 4000)

        self.server.mark_not_ready()
        self.assertEqual((await self.read_tcp_audio(reader))[12:], b"\xd5" * 160)

    async def test_udp_silence_and_real_audio(self):
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self.addCleanup(sock.close)
        sock.setblocking(False)
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        reader, writer = await self.connect()
        await self.request(reader, writer, "SETUP", "/audio", f"Transport: RTP/AVP;unicast;client_port={port}\r\n")
        await self.request(reader, writer, "PLAY")

        async def receive():
            async with asyncio.timeout(1):
                return await asyncio.get_running_loop().sock_recv(sock, 2048)

        await self.assert_silence_cadence(receive)
        self.server.mark_ready()
        payload = b"\x29" * 160
        await self.server.audio_queue.put(payload)
        self.assertEqual((await receive())[12:], payload)

    async def play_call_audio(self, *, inbound):
        service = IconaBridgeService({"host": "fake-panel", "enable_vip_listener": False})
        service.client = SimpleNamespace(
            connected=True, get_channel=lambda name: None, remove_channel=lambda name: None
        )
        service.device_config = DeviceConfig(apt_address="SB000006", caller_address="SB100001")
        service.rtsp = self.server
        self.addAsyncCleanup(service.stop_video)

        async def start(session, *args, **kwargs):
            session._active = True

        if inbound:
            with patch.object(VideoCallSession, "start_inbound", start):
                result = await service.start_inbound("SB100001", 123)
        else:
            with patch.object(VideoCallSession, "start", start):
                result = await service.start_video()
        self.assertTrue(result["video_active"])

        reader, writer = await self.connect()
        await self.request(reader, writer, "SETUP", "/audio", "Transport: RTP/AVP/TCP;interleaved=2-3\r\n")
        await self.request(reader, writer, "PLAY")
        return service, reader

    async def call_audio_burst_counts(self):
        service, reader = await self.play_call_audio(inbound=True)
        frames = (b"\x28" * 160, b"\x29" * 160)
        self.server.audio_queue.put_nowait(frames[0])
        real = silence = 0
        async with asyncio.timeout(2):
            while real < len(frames):
                payload = (await self.read_tcp_audio(reader))[12:]
                if payload == b"\xd5" * 160:
                    silence += 1
                else:
                    self.assertEqual(payload, frames[real])
                    real += 1
                    if real == 1:
                        await asyncio.sleep(0.12)
                        self.server.audio_queue.put_nowait(frames[1])

        await service.stop_video()
        self.assertEqual((await self.read_tcp_audio(reader))[12:], b"\xd5" * 160)
        return real, silence

    async def test_tcp_no_silence_in_inbound_call_burst_gap(self):
        self.assertEqual(await self.call_audio_burst_counts(), (2, 0), "(real packets, injected silence packets)")

    async def test_tcp_outbound_call_keeps_sending_silence(self):
        _, reader = await self.play_call_audio(inbound=False)
        await self.assert_silence_cadence(lambda: self.read_tcp_audio(reader))

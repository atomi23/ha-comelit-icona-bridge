"""Regression tests for skipping unused H.264 decoding in RTSP passthrough."""

import asyncio
import struct
import sys
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "comelit_icona_bridge/rootfs/opt/icona_bridge"))

from icona.exceptions import VideoCallError
from icona.models import DeviceConfig
from icona.rtp_receiver import RtpReceiver
from icona.rtsp_server import LocalRtspServer
from icona.video_call import VideoCallSession
from main import IconaBridgeService


def _rtp_packet(payload_type: int, seq: int, ts: int, payload: bytes, *, marker: bool = False) -> bytes:
    byte1 = (0x80 if marker else 0x00) | (payload_type & 0x7F)
    return struct.pack("!BBHII", 0x80, byte1, seq & 0xFFFF, ts & 0xFFFFFFFF, 0x11223344) + payload


def _icona_udp_packet(req_id: int, raw_rtp: bytes) -> bytes:
    header = struct.pack("<BBHH2s", 0x00, 0x06, len(raw_rtp), req_id, b"\x00\x00")
    return header + raw_rtp + b"\x00\x00"


async def _rtsp_request(
    reader: asyncio.StreamReader,
    writer: asyncio.StreamWriter,
    method: str,
    url: str,
    cseq: int,
    extra_headers: list[str] | None = None,
) -> tuple[str, dict[str, str]]:
    lines = [f"{method} {url} RTSP/1.0", f"CSeq: {cseq}"]
    if extra_headers:
        lines.extend(extra_headers)
    writer.write(("\r\n".join(lines) + "\r\n\r\n").encode())
    await writer.drain()
    raw = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=3)
    text = raw.decode()
    head, *hdr_lines = text.split("\r\n")
    headers: dict[str, str] = {}
    for line in hdr_lines:
        if ":" in line:
            k, v = line.split(":", 1)
            headers[k.strip().lower()] = v.strip()
    content_len = int(headers.get("content-length", "0"))
    if content_len:
        await asyncio.wait_for(reader.readexactly(content_len), timeout=3)
    return head, headers


class FakeClient:
    def __init__(self) -> None:
        self.host = "127.0.0.1"
        self.port = 64100
        self.connected = True
        self.disconnect = AsyncMock()

    def get_channel(self, name: str):
        return None

    def remove_channel(self, name: str) -> None:
        pass


class RtpPassthroughDecodeTests(unittest.IsolatedAsyncioTestCase):
    async def test_passthrough_skips_decode_task_and_nal_queue_while_forwarding_rtp_and_audio(self) -> None:
        rtsp = LocalRtspServer()
        receiver = RtpReceiver("127.0.0.1", media_req_id=0x606E, decode_jpeg=False)
        receiver._running = True
        receiver.attach_rtsp_queues(rtsp.nal_queue, rtsp.audio_queue, rtp_queue=rtsp.rtp_queue)
        self.addAsyncCleanup(receiver.stop)

        await receiver.start_media()
        self.assertFalse(receiver.decode_jpeg)
        self.assertIsNone(receiver._decode_task)

        sps = _rtp_packet(96, 1, 90000, b"\x67\x42\x00\x1e\xab\x40")
        pps = _rtp_packet(96, 2, 90000, b"\x68\xce\x3c\x80")
        fua_start = _rtp_packet(96, 3, 93600, bytes([0x60 | 28, 0x80 | 5]) + b"\xaa" * 20)
        fua_end = _rtp_packet(96, 4, 93600, bytes([0x60 | 28, 0x40 | 5]) + b"\xbb" * 20, marker=True)
        audio_pcma = _rtp_packet(8, 10, 160, bytes([0x55]) * 160)
        audio_pcmu = _rtp_packet(0, 11, 320, bytes([0x7F]) * 160)

        # Feed via both TCP and UDP entry points
        receiver.receive_tcp_rtp(sps)
        receiver.receive_tcp_rtp(pps)
        receiver._on_udp_packet(_icona_udp_packet(0x606E, fua_start))
        receiver._on_udp_packet(_icona_udp_packet(0x606E, fua_end))
        receiver.receive_tcp_rtp(audio_pcma)
        receiver._on_udp_packet(_icona_udp_packet(0x606E, audio_pcmu))

        await asyncio.wait_for(receiver.wait_for_first_video(), timeout=1.0)

        forwarded = [rtsp.rtp_queue.get_nowait() for _ in range(4)]
        self.assertEqual(forwarded, [sps, pps, fua_start, fua_end])
        self.assertTrue(rtsp.rtp_queue.empty())
        self.assertTrue(rtsp.nal_queue.empty())
        self.assertTrue(receiver._nal_queue.empty())
        self.assertEqual(receiver._pyav_nal_drops, 0)
        self.assertIsNone(receiver.latest_frame)

        audio_out = [rtsp.audio_queue.get_nowait(), rtsp.audio_queue.get_nowait()]
        self.assertEqual(audio_out, [bytes([0x55]) * 160, bytes([0x7F]) * 160])

    async def test_passthrough_delivers_video_end_to_end_through_local_rtsp_server(self) -> None:
        rtsp = LocalRtspServer(bind_host="127.0.0.1", port=0)
        await rtsp.start()
        self.addAsyncCleanup(rtsp.stop)
        port = rtsp._server.sockets[0].getsockname()[1]

        receiver = RtpReceiver("127.0.0.1", decode_jpeg=False)
        receiver._running = True
        receiver.attach_rtsp_queues(rtsp.nal_queue, rtsp.audio_queue, rtp_queue=rtsp.rtp_queue)
        self.addAsyncCleanup(receiver.stop)
        await receiver.start_media()
        self.assertIsNone(receiver._decode_task)

        reader, writer = await asyncio.open_connection("127.0.0.1", port)
        self.addCleanup(writer.close)
        url = f"rtsp://127.0.0.1:{port}/live"

        status, _ = await _rtsp_request(reader, writer, "DESCRIBE", url, 1)
        self.assertIn("200 OK", status)
        status, headers = await _rtsp_request(
            reader,
            writer,
            "SETUP",
            f"{url}/track0",
            2,
            ["Transport: RTP/AVP/TCP;unicast;interleaved=0-1"],
        )
        self.assertIn("200 OK", status)
        session_id = headers["session"].split(";")[0]
        status, _ = await _rtsp_request(reader, writer, "PLAY", url, 3, [f"Session: {session_id}"])
        self.assertIn("200 OK", status)

        tagged_payload = b"\x65DEADBEEF_PASSTHROUGH"
        receiver.receive_tcp_rtp(_rtp_packet(96, 1, 90000, tagged_payload, marker=True))
        await asyncio.wait_for(receiver.wait_for_first_video(), timeout=1.0)

        # Read interleaved RTSP TCP frames (skipping initial SPS/PPS priming)
        # until we see our tagged video payload on channel 0.
        received_payloads: list[bytes] = []
        for _ in range(10):
            prefix = await asyncio.wait_for(reader.readexactly(4), timeout=2.0)
            self.assertEqual(prefix[0], ord("$"))
            channel = prefix[1]
            length = struct.unpack("!H", prefix[2:4])[0]
            body = await asyncio.wait_for(reader.readexactly(length), timeout=2.0)
            if channel == 0:
                payload = body[12:]
                received_payloads.append(payload)
                if payload == tagged_payload:
                    break

        self.assertIn(tagged_payload, received_payloads)
        self.assertIsNone(receiver._decode_task)
        self.assertTrue(receiver._nal_queue.empty())

    async def test_legacy_nal_only_rtsp_with_decode_disabled_skips_decoder_queue(self) -> None:
        rtsp = LocalRtspServer()
        receiver = RtpReceiver("127.0.0.1", decode_jpeg=False)
        receiver._running = True
        receiver.attach_rtsp_queues(rtsp.nal_queue, rtsp.audio_queue, rtp_queue=None)
        self.addAsyncCleanup(receiver.stop)

        await receiver.start_media()
        self.assertIsNone(receiver._decode_task)

        receiver.receive_tcp_rtp(_rtp_packet(96, 1, 90000, b"\x67\x42\x00\x1e"))
        await asyncio.wait_for(receiver.wait_for_first_video(), timeout=1.0)

        self.assertEqual(rtsp.nal_queue.get_nowait(), (90000, b"\x00\x00\x00\x01\x67\x42\x00\x1e"))
        self.assertTrue(receiver._nal_queue.empty())

    async def test_standalone_default_keeps_decode_task_and_nal_queue_intact(self) -> None:
        receiver = RtpReceiver("127.0.0.1")
        receiver._running = True
        self.addAsyncCleanup(receiver.stop)

        self.assertTrue(receiver.decode_jpeg)

        started = asyncio.Event()

        async def fake_decode_loop() -> None:
            started.set()
            await asyncio.Future()

        with patch.object(receiver, "_decode_loop", side_effect=fake_decode_loop):
            await receiver.start_media()
            self.assertIsNotNone(receiver._decode_task)
            await asyncio.wait_for(started.wait(), timeout=1.0)

        sps = _rtp_packet(96, 1, 90000, b"\x67\x42\x00\x1e")
        fua_start = _rtp_packet(96, 2, 93600, bytes([0x60 | 28, 0x80 | 5]) + b"\x11\x22")
        fua_end = _rtp_packet(96, 3, 93600, bytes([0x60 | 28, 0x40 | 5]) + b"\x33\x44", marker=True)
        receiver.receive_tcp_rtp(sps)
        receiver.receive_tcp_rtp(fua_start)
        receiver.receive_tcp_rtp(fua_end)

        await asyncio.wait_for(receiver.wait_for_first_video(), timeout=1.0)
        self.assertEqual(receiver._nal_queue.get_nowait(), (90000, b"\x00\x00\x00\x01\x67\x42\x00\x1e"))
        self.assertEqual(
            receiver._nal_queue.get_nowait(),
            (93600, b"\x00\x00\x00\x01\x65\x11\x22\x33\x44"),
        )


class AddonSessionDecodeFlagTests(unittest.IsolatedAsyncioTestCase):
    def test_video_call_session_defaults_by_rtsp_mode(self) -> None:
        client = FakeClient()
        cfg = DeviceConfig()
        rtsp = LocalRtspServer()

        standalone = VideoCallSession(client, cfg)
        self.assertTrue(standalone._decode_jpeg)

        addon = VideoCallSession(client, cfg, rtsp_server=rtsp)
        self.assertFalse(addon._decode_jpeg)

        explicit = VideoCallSession(client, cfg, rtsp_server=rtsp, decode_jpeg=True)
        self.assertTrue(explicit._decode_jpeg)

    async def test_addon_outbound_and_inbound_sessions_disable_jpeg_decoding(self) -> None:
        svc = IconaBridgeService({
            "host": "127.0.0.1",
            "bind_host": "127.0.0.1",
            "rtsp_port": 0,
            "enable_vip_listener": False,
        })
        svc.client = FakeClient()
        svc.device_config = DeviceConfig()
        svc._connected = True
        self.addAsyncCleanup(svc.shutdown)

        seen_outbound: list[bool] = []
        seen_inbound: list[bool] = []

        async def fake_start(self_session: VideoCallSession):
            seen_outbound.append(self_session._decode_jpeg)
            self_session._active = True

        async def fake_start_inbound(self_session: VideoCallSession, entrance_addr: str, ring_ts: int, renewal_ack_ts: int = 0):
            seen_inbound.append(self_session._decode_jpeg)
            self_session._active = True

        with patch.object(VideoCallSession, "start", fake_start):
            res = await svc.start_video()
            self.assertTrue(res["ok"])
        await svc.stop_video()

        with patch.object(VideoCallSession, "start_inbound", fake_start_inbound):
            res = await svc.start_inbound("SB100001", 0x12345678)
            self.assertTrue(res["ok"])
        await svc.stop_video()

        self.assertEqual(seen_outbound, [False])
        self.assertEqual(seen_inbound, [False])

    async def test_start_and_start_inbound_construct_receiver_with_decode_jpeg_flag(self) -> None:
        class _Sentinel(RuntimeError):
            pass

        class StubClient(FakeClient):
            def __init__(self) -> None:
                super().__init__()
                self.ctpp = SimpleNamespace(
                    name="CTPP",
                    server_channel_id=0x1000,
                    response_queue=asyncio.Queue(),
                    open_event=asyncio.Event(),
                )
                self.send_binary = AsyncMock()
                self.register_placeholder_channel = lambda *a, **kw: SimpleNamespace(
                    open_event=asyncio.Event(), server_channel_id=0x2000
                )
                self.remove_channel = lambda name: None

            def get_channel(self, name: str):
                return self.ctpp if name == "CTPP" else None

            async def open_channel(self, name: str, *args, **kwargs):
                return SimpleNamespace(
                    name=name,
                    server_channel_id=0x606C,
                    request_id=1,
                    open_response_body=b"\x00" * 18,
                    response_queue=asyncio.Queue(),
                )

        rtsp = LocalRtspServer(bind_host="127.0.0.1", port=0)
        cfg = DeviceConfig(apt_address="SB000006", apt_subaddress=0)

        created: list[RtpReceiver] = []
        orig_init = RtpReceiver.__init__

        def spy_init(self_r, *args, **kwargs):
            orig_init(self_r, *args, **kwargs)
            created.append(self_r)

        with (
            patch.object(RtpReceiver, "__init__", spy_init),
            patch.object(RtpReceiver, "start_control", AsyncMock(side_effect=_Sentinel("stop"))),
            patch.object(LocalRtspServer, "start", AsyncMock(return_value="rtsp://127.0.0.1:0/live")),
        ):
            outbound = VideoCallSession(StubClient(), cfg, rtsp_server=rtsp)
            with self.assertRaises(VideoCallError) as ctx1:
                await outbound.start()
            self.assertIsInstance(ctx1.exception.__cause__, _Sentinel)

            inbound = VideoCallSession(StubClient(), cfg, rtsp_server=rtsp)
            with self.assertRaises(VideoCallError) as ctx2:
                await inbound.start_inbound("SB100001", 0x12345678)
            self.assertIsInstance(ctx2.exception.__cause__, _Sentinel)

            standalone = VideoCallSession(StubClient(), cfg)
            with self.assertRaises(VideoCallError) as ctx3:
                await standalone.start()
            self.assertIsInstance(ctx3.exception.__cause__, _Sentinel)

        self.assertEqual([r.decode_jpeg for r in created], [False, False, True])


if __name__ == "__main__":
    unittest.main()

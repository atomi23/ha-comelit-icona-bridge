"""Regression tests for the answer endpoint."""

import asyncio
from pathlib import Path
import struct
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, Mock, patch

from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "comelit_icona_bridge/rootfs/opt/icona_bridge"))

from main import IconaBridgeService, build_app
from icona.models import DeviceConfig
from icona.video_call import VideoCallSession


class AnswerOutboundTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        service = IconaBridgeService({"host": "fake-panel", "auto_start_on_ring": False})
        ctpp = SimpleNamespace(response_queue=asyncio.Queue())
        self.send_binary = AsyncMock()
        service.client = SimpleNamespace(
            connected=True,
            get_channel=lambda name: ctpp if name == "CTPP" else None,
            send_binary=self.send_binary,
        )
        service.device_config = DeviceConfig(apt_address="SB000006", caller_address="SB100001")
        service._connected = True
        self.service = service
        self.api = await self.enterAsyncContext(TestClient(TestServer(build_app(service))))

    async def test_answer_leaves_active_outbound_session_and_pending_ring_untouched(self):
        service = self.service

        async def start_outbound(session):
            session._rtp_receiver = SimpleNamespace(udp_media_packet_count=1, tcp_media_packet_count=0)
            session._active = True
            return session._rtp_receiver

        with patch.object(service, "ensure_rtsp"), patch.object(VideoCallSession, "start", start_outbound):
            await service.start_video()
        session = service.session
        service._on_mid_call_ring("SB100001", 123, False)

        loop = asyncio.get_running_loop()
        started = loop.time()
        response = await self.api.post("/answer")
        elapsed = loop.time() - started

        self.assertEqual(response.status, 200)
        self.assertEqual(
            (self.send_binary.await_count, elapsed < 1),
            (0, True),
            f"POST /answer sent {self.send_binary.await_count} CTPP frames in {elapsed:.3f}s",
        )
        self.assertEqual(await response.json(), {"ok": True, **service.status})
        self.assertIs(service.session, session)
        self.assertTrue(service.status["video_active"])
        self.assertTrue(service.status["pending_inbound"])
        self.assertEqual([event["type"] for event in service.status["recent_events"]], ["video_started", "ring"])

    async def test_answer_starts_and_answers_pending_inbound_call(self):
        service = self.service
        service._on_mid_call_ring("SB100001", 123, False)

        async def start_inbound(session, *args, **kwargs):
            session._active = True

        with (
            patch.object(service, "ensure_rtsp"),
            patch.object(VideoCallSession, "start_inbound", start_inbound),
            patch.object(VideoCallSession, "answer_inbound") as answer_inbound,
        ):
            response = await self.api.post("/answer")

        answer_inbound.assert_awaited_once()
        self.assertEqual(response.status, 200)
        self.assertEqual(await response.json(), {"ok": True, **service.status})
        self.assertTrue(service.status["video_active"])
        self.assertFalse(service.status["pending_inbound"])
        self.assertEqual(
            [event["type"] for event in service.status["recent_events"]],
            ["ring", "video_started", "answered"],
        )

    async def _assert_repeated_answer(self, *, already_passive, retry_audio=False):
        service = self.service
        service._on_mid_call_ring("SB100001", 123, False)
        rtpc = SimpleNamespace(open_event=asyncio.Event(), server_channel_id=42)
        if not retry_audio:
            rtpc.open_event.set()
        receiver = SimpleNamespace(
            udp_media_packet_count=0, tcp_media_packet_count=1, start_audio_sender=Mock(),
        )

        async def start_inbound(session, *args, **kwargs):
            session._active = True
            session._rtp_receiver = receiver
            session._inbound_device_rtpc = rtpc

        async def send_binary(_channel, _data):
            if self.send_binary.await_count == 2:
                for action in (0x000A, 0x000E):
                    ack = struct.pack("<HI", 0x1840, 1) + struct.pack(">H", action)
                    service.session._answer_handoff.put_nowait(ack)

        self.send_binary.side_effect = send_binary
        service.video_response_timeout = 0.1
        with (
            patch.object(service, "ensure_rtsp"),
            patch.object(VideoCallSession, "start_inbound", start_inbound),
        ):
            if already_passive:
                await service.start_inbound()
            first = await self.api.post("/answer")
            self.assertEqual(first.status, 200)
            self.assertFalse((await first.json())["pending_inbound"])
            first_events = await self.api.get("/events")
            self.assertEqual(
                [event["type"] for event in (await first_events.json())["events"]],
                ["ring", "video_started", "answered"],
            )
            self.assertEqual(self.send_binary.await_count, 4)
            self.assertEqual(receiver.start_audio_sender.call_count, 0 if retry_audio else 1)

            session = service.session
            self.send_binary.reset_mock()
            rtpc.open_event.set()
            second = await self.api.post("/answer")
            self.assertEqual(second.status, 200)
            self.assertTrue((await second.json())["ok"])
            self.assertIs(service.session, session)
            self.assertEqual(self.send_binary.await_count, 4 if retry_audio else 0)
            receiver.start_audio_sender.assert_called_once()

            events = await self.api.get("/events")
            self.assertEqual(
                [event["type"] for event in (await events.json())["events"]],
                ["ring", "video_started", "answered"],
            )

    async def test_repeated_answer_on_active_passive_session(self):
        await self._assert_repeated_answer(already_passive=True)

    async def test_repeated_answer_when_first_answer_starts_passive_video(self):
        await self._assert_repeated_answer(already_passive=False)

    async def test_repeated_answer_can_retry_audio_without_emitting_another_event(self):
        await self._assert_repeated_answer(already_passive=True, retry_audio=True)

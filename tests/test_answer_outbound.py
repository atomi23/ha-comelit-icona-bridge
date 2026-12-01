"""Regression tests for answering an active outbound video session."""

import asyncio
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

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

"""Regression repro: python -m unittest discover -s tests -p test_vip_video_recovery.py -v."""

import asyncio
from pathlib import Path
import struct
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "comelit_icona_bridge/rootfs/opt/icona_bridge"))

from main import IconaBridgeService, build_app
from icona.client import IconaBridgeClient
from icona.exceptions import ComelitError, DoorOpenError, VideoCallError
from icona.models import DeviceConfig, Door
from icona.video_call import VideoCallSession


def call_frame(prefix, timestamp, action):
    return struct.pack("<HI", prefix, timestamp) + struct.pack(">HH", action, 0) + b"SB100001\x00SB0000060\x00"


class FakePanelTransport:
    """Shared CTPP queue with a panel that rejects video signaling."""

    connected = _connected = True

    def __init__(self):
        self.ctpp = SimpleNamespace(name="CTPP", response_queue=asyncio.Queue(), server_channel_id=1)
        self._connection_lost = asyncio.Event()

    def get_channel(self, name):
        return self.ctpp if name in ("CTPP", "CSPB") else None

    def register_placeholder_channel(self, name):
        return SimpleNamespace()

    def remove_channel(self, name):
        pass

    read_response = IconaBridgeClient.read_response
    read_control_response = IconaBridgeClient.read_control_response

    async def send_binary(self, channel, payload):
        raise ConnectionError("Simulated panel rejected video signaling")

    def ring(self):
        self.ctpp.response_queue.put_nowait(
            struct.pack("<HI", 0x18C0, 123) + b"\x00\x01\x00\x00SB100001\x00SB0000060\x00"
        )


class VipVideoRecoveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.service = IconaBridgeService({
            "host": "fake-panel", "auto_start_on_ring": False, "bind_host": "127.0.0.1", "rtsp_port": 0,
        })
        self.panel = FakePanelTransport()
        self.service.client = self.panel
        self.service.device_config = DeviceConfig(apt_address="SB000006", caller_address="SB100001")
        await self.service.ensure_rtsp()
        self.addAsyncCleanup(self.service.rtsp.stop)
        self.service._ctpp_init_ts = 1
        await self.service._start_vip_listener()

    async def asyncTearDown(self):
        if self.service.session:
            await self.service.session.stop()
        if self.service._vip:
            await self.service._vip.stop()

    async def assert_next_ring_received(self):
        self.panel.ring()
        for _ in range(30):
            if self.service._pending_inbound:
                break
            await asyncio.sleep(0.01)
        self.assertIsNotNone(self.service._pending_inbound, "VIP did not process the next panel ring")

    async def test_outgoing_http_500_restores_vip(self):
        async with TestClient(TestServer(build_app(self.service))) as api:
            response = await api.post("/start")
            self.assertEqual(response.status, 500)
            status = await (await api.get("/status")).json()
            self.assertTrue(status["vip_listener"])
            self.assertFalse(status["video_active"])
            self.assertFalse(self.service.rtsp._ready_event.is_set())
            await self.assert_next_ring_received()

    async def test_incoming_video_error_restores_vip(self):
        with self.assertRaises(VideoCallError):
            await self.service.start_inbound("SB100001", 123)
        self.assertFalse(self.service.rtsp._ready_event.is_set())
        await self.assert_next_ring_received()

    async def test_idle_door_preserves_ring_during_ctpp_drain(self):
        self.service.device_config.doors.append(Door(1, 1, "Front", "SB100001", 1))
        listener = self.service._vip._task
        await asyncio.sleep(0)
        replies = [call_frame(prefix, 123, 0) for prefix in (0x1800, 0x1820)]
        ring = call_frame(0x18C0, 123, 1)
        sent = []
        drained = []
        listener_running = []
        read_response = self.panel.read_control_response

        async def send_binary(channel, payload):
            sent.append(payload)
            if len(sent) == 3:
                for frame in (ring, *replies):
                    channel.response_queue.put_nowait(frame)

        async def record_read(channel):
            listener_running.append(not listener.done())
            frame = await read_response(channel)
            drained.append(frame)
            return frame

        with (
            patch.object(self.panel, "send_binary", send_binary),
            patch.object(self.panel, "read_control_response", record_read),
        ):
            result = await asyncio.wait_for(self.service.open_named_door("front"), 1)
        await asyncio.sleep(0)

        self.assertTrue(result["ok"])
        self.assertEqual(len(sent), 5)
        self.assertEqual(self.service._pending_inbound, ("SB100001", 123), "Door drain swallowed the ring")
        self.assertEqual(drained[-2:], replies)
        self.assertFalse(any(listener_running), "VIP and door read the shared CTPP queue concurrently")
        self.assertTrue(result["vip_listener"])

    async def test_idle_door_error_restores_vip(self):
        self.service.device_config.doors.append(Door(1, 1, "Front", "SB100001", 1))
        listener = self.service._vip._task
        with self.assertRaises(DoorOpenError):
            await self.service.open_named_door()
        self.assertTrue(listener.done())
        await self.assert_next_ring_received()

    async def test_idle_door_preserves_alert_dedup_after_call_idle(self):
        self.service.device_config.doors.append(Door(1, 1, "Front", "SB100001", 1))
        queue = self.panel.ctpp.response_queue
        alert = call_frame(0x1860, 123, 1)
        idle = call_frame(0x1840, 123, 0)
        sent = []

        async def send_binary(channel, payload):
            sent.append(payload)
            if len(sent) == 5:
                for prefix in (0x1800, 0x1820):
                    queue.put_nowait(call_frame(prefix, 123, 0))

        with patch.object(self.panel, "send_binary", send_binary):
            queue.put_nowait(alert)
            await asyncio.sleep(0)
            self.assertTrue(self.service.status["ringing"])
            queue.put_nowait(idle)
            await asyncio.sleep(0)
            self.assertFalse(self.service.status["ringing"])
            await asyncio.wait_for(self.service.open_named_door(), 1)
            queue.put_nowait(alert)
            await asyncio.sleep(0)

        ring_events = [event for event in self.service.status["recent_events"] if event["type"] == "ring"]
        self.assertEqual(len(ring_events), 1, "An idle door open erased VIP alert deduplication history")
        self.assertFalse(self.service.status["ringing"])

    async def test_active_video_door_uses_video_channel(self):
        self.service.device_config.doors.append(Door(1, 1, "Front", "SB100001", 2))
        session = await self.start_successfully()
        with patch.object(session, "async_open_door_on_ctpp", new_callable=AsyncMock) as open_video_door:
            result = await self.service.open_named_door()
        open_video_door.assert_awaited_once_with("SB0000060", "SB100001", 2)
        self.assertTrue(result["ok"])
        self.assertTrue(session.active)
        self.assertIsNone(self.service._vip._task)

    async def test_disconnect_clears_active_video(self):
        self.service._connected = True
        session = await self.start_successfully()
        self.panel.connected = False
        with patch.object(session, "stop", wraps=session.stop) as stop:
            self.service._on_disconnect()
            self.assertFalse(self.service.status["video_active"])
            self.assertIsNone(self.service.session)
            events = self.service.status["recent_events"]
            self.assertEqual([event["type"] for event in events], ["video_started", "video_stopped"])
            await asyncio.sleep(0)
            stop.assert_awaited_once()
            self.assertFalse(session.active)

    async def test_disconnect_during_answer_returns_structured_error(self):
        self.service._connected = True
        session = await self.start_inbound_successfully()
        session._rtp_receiver = AsyncMock()
        send_started = asyncio.Event()
        resume_send = asyncio.Event()
        stopped = asyncio.Event()
        stop = session.stop

        async def send_binary(*args):
            if send_started.is_set():
                await resume_send.wait()
            send_started.set()

        async def stop_and_signal(*args, **kwargs):
            await stop(*args, **kwargs)
            stopped.set()

        async with TestClient(TestServer(build_app(self.service))) as api, asyncio.timeout(1):
            with (
                patch.object(self.panel, "send_binary", send_binary),
                patch.object(session, "stop", stop_and_signal),
            ):
                async with asyncio.TaskGroup() as tasks:
                    answer = tasks.create_task(api.post("/answer"))
                    await send_started.wait()
                    self.panel.connected = False
                    self.service._on_disconnect()
                    await stopped.wait()
                    resume_send.set()
                async with answer.result() as response:
                    self.assertEqual(response.status, 500)
                    result = await response.json()
                self.assertFalse(result["ok"])
                self.assertEqual(result["error"], "tcp_disconnected")
                self.assertFalse(result["video_active"])
                self.assertNotIn("answered", [event["type"] for event in result["recent_events"]])

    async def test_outbound_start_after_disconnect_uses_a_new_session(self):
        await self.check_start_after_disconnect("start_video")

    async def test_inbound_start_after_disconnect_uses_a_new_session(self):
        await self.check_start_after_disconnect("start_inbound", "SB100001", 123)

    async def test_disconnect_during_start_does_not_publish_dead_session(self):
        self.service.video_start_retries = 0  # retry is covered in test_video_start_retry.py
        for method, args in (("start_video", ()), ("start_inbound", ("SB100001", 123))):
            with self.subTest(method=method):
                self.panel.connected = self.service._connected = True

                async def start(session, *args, **kwargs):
                    self.panel.connected = False
                    self.service._on_disconnect()
                    session._active = True

                with (
                    patch.object(VideoCallSession, "start", start),
                    patch.object(VideoCallSession, "start_inbound", start),
                    self.assertRaisesRegex(ComelitError, "tcp_disconnected"),
                ):
                    await getattr(self.service, method)(*args)
                self.assertIsNone(self.service.session)
                self.assertFalse(self.service.status["video_active"])

    async def check_start_after_disconnect(self, method, *args):
        async def start(session, *args, **kwargs):
            session._active = True

        async def reconnect():
            self.service.client = FakePanelTransport()
            self.service._connected = True

        self.service._connected = True
        old = await self.start_successfully()
        self.panel.connected = False
        self.service._on_disconnect()
        with (
            patch.object(self.service, "connect", side_effect=reconnect) as connect,
            patch.object(self.panel, "disconnect", new_callable=AsyncMock, create=True),
            patch.object(VideoCallSession, "start", start),
            patch.object(VideoCallSession, "start_inbound", start),
        ):
            result = await getattr(self.service, method)(*args)
            self.assertFalse(result.get("already", False))
            connect.assert_awaited_once()
            self.assertTrue(result["connected"])
            self.assertTrue(result["video_active"])
            self.assertIsNot(self.service.session, old)
            self.assertFalse(old.active)

    async def start_successfully(self, timeout=False):
        async def start(session):
            session._active = True
            session._owns_ctpp = False
            if timeout:
                session._timeout_task = asyncio.create_task(session._auto_timeout_loop())

        with patch.object(VideoCallSession, "start", start):
            await self.service.start_video()
        return self.service.session

    async def test_auto_timeout_restores_vip(self):
        with patch("icona.video_call.VIDEO_SESSION_TIMEOUT", 0.01):
            session = await self.start_successfully(timeout=True)
            await asyncio.wait_for(asyncio.shield(session._timeout_task), 1)
        await self.assert_next_ring_received()
        self.assertIsNone(self.service.session)
        self.assertFalse(self.service.rtsp._ready_event.is_set())

    async def test_stale_call_end_does_not_clobber_new_session(self):
        await self.check_stale_callback("_on_call_end")

    async def test_stale_timeout_does_not_clobber_new_session(self):
        await self.check_stale_callback("_on_timeout")

    async def test_queued_outbound_start_retires_failed_renewal(self):
        await self.check_queued_start_after_failed_renewal(inbound=False)

    async def test_queued_inbound_start_retires_failed_renewal(self):
        await self.check_queued_start_after_failed_renewal(inbound=True)

    async def check_queued_start_after_failed_renewal(self, *, inbound):
        self.service._connected = True
        self.service.device_config.doors.append(Door(1, 1, "Front", "SB100001", 2))
        old = await self.start_successfully()
        receiver = SimpleNamespace(stop=AsyncMock(), udp_media_packet_count=0, tcp_media_packet_count=0)
        old._rtp_receiver = receiver
        replacement_channel = object()
        channels = {"RTPC": object()}
        renewal_started, fail_renewal = asyncio.Event(), asyncio.Event()
        door_waiting, start_waiting, callback_done = asyncio.Event(), asyncio.Event(), asyncio.Event()
        acquire_ctpp = old._ctpp_lock.acquire
        acquire_session = self.service._session_lock.acquire
        finish_session = self.service._finish_session
        cleanup_before_allocation = None

        async def renew(*args, **kwargs):
            renewal_started.set()
            await fail_renewal.wait()
            raise TimeoutError("Simulated call renewal timeout")

        async def acquire_ctpp_for_door():
            if old._ctpp_lock.locked():
                door_waiting.set()
            return await acquire_ctpp()

        async def acquire_session_for_start():
            if self.service._session_lock.locked():
                start_waiting.set()
            return await acquire_session()

        async def finish(session):
            await finish_session(session)
            callback_done.set()

        async def start_replacement(session, *args, **kwargs):
            nonlocal cleanup_before_allocation
            cleanup_before_allocation = (receiver.stop.await_count, "RTPC" not in channels)
            channels["RTPC"] = replacement_channel
            session._active = True

        async with TestClient(TestServer(build_app(self.service))) as api, asyncio.timeout(2):
            with (
                patch.object(old, "_inline_reestablish", renew),
                patch.object(old._ctpp_lock, "acquire", acquire_ctpp_for_door),
                patch.object(self.service._session_lock, "acquire", acquire_session_for_start),
                patch.object(self.service, "_finish_session", finish),
                patch.object(self.panel, "send_binary", new_callable=AsyncMock),
                patch.object(self.panel, "remove_channel", side_effect=lambda name: channels.pop(name, None)),
                patch.object(VideoCallSession, "start_inbound" if inbound else "start", start_replacement),
            ):
                ctpp = self.panel.ctpp
                old._ctpp_task = asyncio.create_task(
                    old._ctpp_monitor_loop(self.panel, ctpp, "SB0000060", "SB100001", 0, 1, 1)
                )
                ctpp.response_queue.put_nowait(call_frame(0x1840, 123, 3))
                async with asyncio.TaskGroup() as tasks:
                    await renewal_started.wait()
                    door = tasks.create_task(api.post("/door"))
                    await door_waiting.wait()
                    start = tasks.create_task(
                        self.service.start_inbound("SB100001", 456) if inbound else api.post("/start")
                    )
                    await start_waiting.wait()
                    fail_renewal.set()
                    await callback_done.wait()

                async with door.result() as response:
                    self.assertEqual(response.status, 200)
                if inbound:
                    self.assertTrue(start.result()["ok"])
                else:
                    async with start.result() as response:
                        self.assertEqual(response.status, 200)

        self.assertEqual(cleanup_before_allocation, (1, True), "Old receiver and channel were not retired before start")
        receiver.stop.assert_awaited_once()
        self.assertIsNot(self.service.session, old)
        self.assertTrue(self.service.session.active)
        self.assertIs(channels.get("RTPC"), replacement_channel)
        self.assertIsNone(self.service._vip._task, "VIP stole CTPP from the newer session")

    async def check_stale_callback(self, name):
        old = await self.start_successfully()
        callback = getattr(old, name)
        self.assertIsNotNone(callback, "Session completion callback is not wired")
        old._active = False
        async with self.service._session_lock:
            callback()
            self.assertIs(self.service.session, old, "Callback bypassed session lock")
        new = await self.start_inbound_successfully()
        await asyncio.sleep(0.02)
        self.assertIs(self.service.session, new, "Old callback cleared the newer session")
        self.assertTrue(new.active)
        self.assertTrue(self.service.rtsp._ready_event.is_set())
        self.assertIsNone(self.service._vip._task, "VIP stole CTPP from the newer session")

    async def test_explicit_stop_restores_vip(self):
        await self.start_successfully()
        await self.service.stop_video()
        self.assertFalse(self.service.rtsp._ready_event.is_set())
        await self.assert_next_ring_received()

    async def test_idle_http_stops_do_not_publish_video_stopped(self):
        async with TestClient(TestServer(build_app(self.service))) as api:
            for _ in range(2):
                response = await api.post("/stop")
                self.assertEqual(response.status, 200)
                self.assertFalse((await response.json())["video_active"])
            events = (await (await api.get("/events")).json())["events"]
            self.assertEqual([event["type"] for event in events], [])

    async def test_repeated_http_stop_publishes_one_video_stopped(self):
        await self.start_successfully()
        async with TestClient(TestServer(build_app(self.service))) as api:
            for _ in range(2):
                response = await api.post("/stop")
                self.assertEqual(response.status, 200)
                self.assertFalse((await response.json())["video_active"])
            events = (await (await api.get("/events")).json())["events"]
            self.assertEqual([event["type"] for event in events], ["video_started", "video_stopped"])

    async def test_panel_disconnect_resumes_audio_keepalive(self):
        await self.start_inbound_successfully()
        self.assertTrue(self.service.rtsp._ready_event.is_set())
        self.panel.connected = False
        self.service._on_disconnect()
        self.assertFalse(self.service.rtsp._ready_event.is_set())

    async def test_start_returning_after_panel_disconnect_does_not_pause_keepalive(self):
        async def start(session, *args, **kwargs):
            session._active = True
            self.panel.connected = False
            self.service._on_disconnect()

        with (
            patch.object(VideoCallSession, "start_inbound", start),
            self.assertRaisesRegex(ComelitError, "tcp_disconnected"),
        ):
            await self.service.start_inbound("SB100001", 123)
        self.assertFalse(self.service.rtsp._ready_event.is_set())

    async def assert_ring_status(self, api, *, ringing, pending, ring_ts=None):
        status = await (await api.get("/status")).json()
        self.assertEqual(
            (status["ringing"], status["pending_inbound"]),
            (ringing, pending),
            f"/status: ringing={status['ringing']}, pending_inbound={status['pending_inbound']}",
        )
        if ring_ts is not None:
            self.assertEqual(status["last_ring"]["ring_ts"], ring_ts)
        return status

    async def panel_frame(self, prefix, timestamp, action):
        with patch.object(self.panel, "send_binary", new_callable=AsyncMock):
            await self.service._vip._process_message(call_frame(prefix, timestamp, action))

    async def test_alerting_after_call_init_publishes_one_ring(self):
        async with TestClient(TestServer(build_app(self.service))) as api:
            await self.panel_frame(0x18C0, 0x01010001, 1)
            await self.panel_frame(0x1860, 0x02020001, 1)

            events = (await (await api.get("/events")).json())["events"]
            self.assertEqual([event["type"] for event in events], ["ring"])
            await self.assert_ring_status(api, ringing=True, pending=True, ring_ts=0x01010001)

            await self.panel_frame(0x1860, 0x02020002, 1)
            events = (await (await api.get("/events")).json())["events"]
            self.assertEqual([event["type"] for event in events], ["ring", "ring"])

    async def test_late_alerting_does_not_republish_an_interleaved_call(self):
        async with TestClient(TestServer(build_app(self.service))) as api:
            await self.panel_frame(0x18C0, 0x01010001, 1)
            await self.panel_frame(0x18C0, 0x01010002, 1)
            await self.panel_frame(0x1860, 0x02020001, 1)

            events = (await (await api.get("/events")).json())["events"]
            self.assertEqual([event["type"] for event in events], ["ring", "ring"])
            await self.assert_ring_status(api, ringing=True, pending=True, ring_ts=0x01010002)

    async def test_idle_clears_only_matching_ring(self):
        async with TestClient(TestServer(build_app(self.service))) as api:
            await self.panel_frame(0x18C0, 0x01010001, 1)
            await self.panel_frame(0x18C0, 0x01010002, 1)
            await self.panel_frame(0x1840, 0x02020001, 0)
            await self.assert_ring_status(api, ringing=True, pending=True, ring_ts=0x01010002)
            await self.panel_frame(0x1840, 0x02020002, 0)
            await self.assert_ring_status(api, ringing=False, pending=False, ring_ts=0x01010002)

    async def test_idle_clears_alerting_without_call_init(self):
        async with TestClient(TestServer(build_app(self.service))) as api:
            await self.panel_frame(0x1860, 0x01010001, 1)
            await self.assert_ring_status(api, ringing=True, pending=False)
            await self.panel_frame(0x1840, 0x02020001, 0)
            await self.assert_ring_status(api, ringing=False, pending=False)

    async def test_second_alerting_ring_after_idle_is_not_suppressed(self):
        async with TestClient(TestServer(build_app(self.service))) as api:
            with patch("icona.vip_listener.time") as clock:
                clock.time.return_value = 100.0
                await self.panel_frame(0x1860, 0x01010001, 1)
                await self.assert_ring_status(api, ringing=True, pending=False)
                await self.panel_frame(0x1840, 0x02020001, 0)
                await self.assert_ring_status(api, ringing=False, pending=False)

                clock.time.return_value = 101.0
                await self.panel_frame(0x1860, 0x01010002, 1)
                await self.assert_ring_status(api, ringing=True, pending=False)
                await self.panel_frame(0x1860, 0x01010002, 1)
                await self.panel_frame(0x1860, 0x01010002, 3)
                await self.panel_frame(0x1860, 0x01010002, 3)
                await self.panel_frame(0x1840, 0x02020002, 0)
                await self.panel_frame(0x1860, 0x01010001, 1)
                await self.assert_ring_status(api, ringing=False, pending=False)

            events = (await (await api.get("/events")).json())["events"]
            self.assertEqual([event["type"] for event in events], ["ring", "ring", "door_opened"])

    async def test_stop_clears_pending_ring_without_video(self):
        async with TestClient(TestServer(build_app(self.service))) as api:
            await self.panel_frame(0x18C0, 123, 1)
            await self.assert_ring_status(api, ringing=True, pending=True)
            self.assertEqual((await api.post("/stop")).status, 200)
            await self.assert_ring_status(api, ringing=False, pending=False, ring_ts=123)
            events = (await (await api.get("/events")).json())["events"]
            self.assertEqual([event["type"] for event in events], ["ring"])

    async def start_inbound_successfully(self):
        async def start(session, *args, **kwargs):
            session._active = True

        await self.panel_frame(0x18C0, 123, 1)
        with patch.object(VideoCallSession, "start_inbound", start):
            await self.service.start_inbound()
        return self.service.session

    async def check_inbound_timeout(self, *, newer_ring):
        async with TestClient(TestServer(build_app(self.service))) as api:
            session = await self.start_inbound_successfully()
            self.assertTrue(self.service.rtsp._ready_event.is_set())
            await self.assert_ring_status(api, ringing=True, pending=True, ring_ts=123)
            if newer_ring:
                session._forward_ring(call_frame(0x18C0, 124, 1))
            with patch("icona.video_call.VIDEO_SESSION_TIMEOUT", 0):
                await session._auto_timeout_loop()
            status = await self.assert_ring_status(
                api, ringing=newer_ring, pending=newer_ring, ring_ts=124 if newer_ring else 123,
            )
            self.assertFalse(status["video_active"])
            self.assertIsNone(self.service.session)
            self.assertFalse(self.service.rtsp._ready_event.is_set())

    async def test_timeout_clears_its_inbound_ring(self):
        await self.check_inbound_timeout(newer_ring=False)

    async def test_old_timeout_keeps_newer_ring(self):
        await self.check_inbound_timeout(newer_ring=True)

    async def test_old_stop_keeps_newer_ring(self):
        async with TestClient(TestServer(build_app(self.service))) as api:
            session = await self.start_inbound_successfully()
            session._forward_ring(call_frame(0x18C0, 124, 1))
            self.assertEqual((await api.post("/stop")).status, 200)
            await self.assert_ring_status(api, ringing=True, pending=True, ring_ts=124)

    async def test_idle_during_live_view_clears_only_its_ring(self):
        async with TestClient(TestServer(build_app(self.service))) as api:
            session = await self.start_successfully()

            async def process_frames(*frames):
                read_response = AsyncMock(side_effect=[*frames, asyncio.CancelledError])
                with (
                    patch.object(self.panel, "read_response", read_response, create=True),
                    patch.object(self.panel, "send_binary", new_callable=AsyncMock),
                ):
                    await session._ctpp_monitor_loop(
                        self.panel, self.panel.ctpp, "SB0000060", "SB100001", 0, 0, 0,
                    )

            await process_frames(call_frame(0x18C0, 0x01010002, 1), call_frame(0x1840, 0x02020001, 0))
            await process_frames(call_frame(0x1860, 0x02020002, 1))
            status = await self.assert_ring_status(api, ringing=True, pending=True, ring_ts=0x01010002)
            self.assertTrue(status["video_active"])
            events = (await (await api.get("/events")).json())["events"]
            self.assertEqual([event["type"] for event in events].count("ring"), 1)

            await process_frames(call_frame(0x1840, 0x02020002, 0))
            self.assertTrue(session.active)
            self.assertEqual((await api.post("/stop")).status, 200)
            await self.assert_ring_status(api, ringing=False, pending=False, ring_ts=0x01010002)


if __name__ == "__main__":
    unittest.main()

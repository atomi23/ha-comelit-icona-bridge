"""Slow-panel video start: fail fast on TCP loss, retry, tunable timeouts.

Repro of the 6741W/ICONA-extender log (2026-12-07): a TCP reset during
POST /start left `open_channel` waiting the full 30 s ("Timeout waiting for
channel UDPM to open") and the request failed with a bare
"video_call_failed".
"""

import asyncio
import logging
from pathlib import Path
import struct
import sys
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from aiohttp.test_utils import TestClient, TestServer

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "comelit_icona_bridge/rootfs/opt/icona_bridge"))

from icona.channels import Channel, ChannelType
from icona.client import IconaBridgeClient
from icona.exceptions import ConnectionComelitError, ProtocolError, VideoCallError
from icona.models import DeviceConfig
from icona.protocol import (
    ACTION_CODEC_NEG,
    ACTION_RTPC_LINK,
    ACTION_VIDEO_CONFIG,
    HEADER_SIZE,
    decode_header,
    decode_json_body,
    encode_call_accepted,
    encode_call_response_ack,
    encode_channel_open,
    encode_channel_open_response,
    encode_header,
    encode_rtpc_link,
)
from icona.video_call import VIDEO_READY_TIMEOUT, VIDEO_RESPONSE_TIMEOUT, VideoCallSession
import main
from main import IconaBridgeService, build_app


def video_call_failed(cause: Exception) -> VideoCallError:
    try:
        raise VideoCallError(translation_key="video_call_failed") from cause
    except VideoCallError as exc:
        return exc


class FakeClient:
    def __init__(self):
        self.connected = True
        self.disconnect = AsyncMock(side_effect=self._disconnect)

    async def _disconnect(self):
        self.connected = False

    def get_channel(self, name):
        return None


class ChannelOpenFailFastTests(unittest.IsolatedAsyncioTestCase):
    async def test_timed_out_channel_does_not_steal_next_open_response(self):
        accepted = asyncio.Queue()
        server = await self.enterAsyncContext(
            await asyncio.start_server(lambda *streams: accepted.put_nowait(streams), "127.0.0.1", 0)
        )
        client = IconaBridgeClient("127.0.0.1", server.sockets[0].getsockname()[1])
        self.addAsyncCleanup(client.disconnect)
        await client.connect()
        reader, panel = await asyncio.wait_for(accepted.get(), timeout=3)
        self.addAsyncCleanup(panel.wait_closed)
        self.addCleanup(panel.close)

        async def read_open():
            length, request_id = decode_header(await reader.readexactly(HEADER_SIZE))
            self.assertEqual(request_id, 0)
            return await reader.readexactly(length)

        with patch("icona.client.READ_TIMEOUT", 0.2):
            with self.assertRaisesRegex(ProtocolError, "Timeout waiting for channel CSPB to open"):
                await client.open_channel("CSPB", ChannelType.UAUT)
        self.assertIn(b"CSPB", await asyncio.wait_for(read_open(), timeout=3))
        self.assertTrue(client.connected)

        async def answer_next_open():
            self.assertIn(b"CTPP", await read_open())
            panel.write(encode_channel_open_response(42))
            await panel.drain()

        with patch("icona.client.READ_TIMEOUT", 1):
            channel, _ = await asyncio.wait_for(
                asyncio.gather(client.open_channel("CTPP", ChannelType.UAUT), answer_next_open()),
                timeout=3,
            )
        self.assertNotIn("CSPB", client._channels)
        self.assertIs(client.get_channel("CTPP"), channel)
        self.assertEqual(channel.server_channel_id, 42)

    async def test_send_failure_removes_unopened_channel(self):
        client = IconaBridgeClient("127.0.0.1", 1)
        client._writer = SimpleNamespace(
            write=lambda data: None, drain=AsyncMock(side_effect=OSError("test send failure"))
        )
        with self.assertRaisesRegex(ConnectionComelitError, "Send failed: test send failure"):
            await client.open_channel("CSPB", ChannelType.UAUT)
        self.assertNotIn("CSPB", client._channels)

    async def test_open_channel_fails_fast_when_panel_drops_tcp(self):
        accepted = asyncio.Queue()

        def on_connect(reader, writer):
            accepted.put_nowait(writer)

        server = await asyncio.start_server(on_connect, "127.0.0.1", 0)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        client = IconaBridgeClient("127.0.0.1", server.sockets[0].getsockname()[1])
        await client.connect()
        self.addAsyncCleanup(client.disconnect)
        panel = await asyncio.wait_for(accepted.get(), timeout=3)

        opening = asyncio.create_task(client.open_channel("UDPM", ChannelType.UAUT, trailing_byte=1))
        await asyncio.sleep(0.05)
        self.assertFalse(opening.done())
        started = time.monotonic()
        panel.close()  # the panel goes away without answering the open

        with self.assertRaisesRegex(ConnectionComelitError, "Connection lost while opening channel UDPM"):
            await asyncio.wait_for(opening, timeout=3)
        self.assertLess(time.monotonic() - started, 2.0)
        self.assertFalse(client.connected)

    async def test_open_channel_on_dead_connection_fails_immediately(self):
        client = IconaBridgeClient("127.0.0.1", 1)
        client._writer = SimpleNamespace(write=lambda data: None, drain=AsyncMock())
        client._connection_lost.set()
        with self.assertRaises(ConnectionComelitError):
            await asyncio.wait_for(client.open_channel("RTPC", ChannelType.UAUT), timeout=1)


class SendJsonFailFastTests(unittest.IsolatedAsyncioTestCase):
    async def test_send_json_fails_fast_when_panel_drops_tcp(self):
        accepted = asyncio.Queue()

        def on_connect(reader, writer):
            accepted.put_nowait((reader, writer))

        async def read_panel_frame(reader):
            header = await asyncio.wait_for(reader.readexactly(HEADER_SIZE), timeout=3)
            length, request_id = decode_header(header)
            body = await asyncio.wait_for(reader.readexactly(length), timeout=3)
            return request_id, body

        server = await asyncio.start_server(on_connect, "127.0.0.1", 0)
        self.addAsyncCleanup(server.wait_closed)
        self.addCleanup(server.close)
        client = IconaBridgeClient("127.0.0.1", server.sockets[0].getsockname()[1])
        await client.connect()
        self.addAsyncCleanup(client.disconnect)
        reader, panel = await asyncio.wait_for(accepted.get(), timeout=3)
        self.addAsyncCleanup(panel.wait_closed)
        self.addCleanup(panel.close)

        opening = asyncio.create_task(client.open_channel("UAUT", ChannelType.UAUT))
        request_id, body = await read_panel_frame(reader)
        self.assertEqual(request_id, 0)
        self.assertIn(b"UAUT", body)
        panel.write(encode_channel_open_response(7))
        await panel.drain()
        channel = await asyncio.wait_for(opening, timeout=3)

        message = {"message": "access"}
        with patch("icona.client.READ_TIMEOUT", 1.5):
            sending = asyncio.create_task(client.send_json(channel, message))
            request_id, body = await read_panel_frame(reader)
            self.assertEqual(request_id, 7)
            self.assertEqual(decode_json_body(body), message)
            self.assertFalse(sending.done())

            started = time.monotonic()
            panel.close()
            with self.assertRaisesRegex(ConnectionComelitError, "Connection lost"):
                await asyncio.wait_for(sending, timeout=3)
            self.assertLess(time.monotonic() - started, 0.2)

        self.assertFalse(client.connected)
        self.assertFalse(client._callbacks)

        with patch.object(client, "_send", new_callable=AsyncMock) as send:
            with self.assertRaises(ConnectionComelitError):
                await client.send_json(channel, message)
            send.assert_not_awaited()

    async def test_send_json_clears_callback_when_write_fails(self):
        client = IconaBridgeClient("127.0.0.1", 1)
        client._connected = True
        channel = Channel("UAUT", ChannelType.UAUT, 1, server_channel_id=7, is_open=True)

        with patch.object(client, "_send", side_effect=ConnectionComelitError("Send failed")):
            with self.assertRaisesRegex(ConnectionComelitError, "Send failed"):
                await client.send_json(channel, {"message": "access"})

        self.assertFalse(client._callbacks)


class VideoTimeoutOptionTests(unittest.IsolatedAsyncioTestCase):
    def test_session_defaults_and_overrides(self):
        default = VideoCallSession(FakeClient(), DeviceConfig())
        self.assertEqual(default._response_timeout, VIDEO_RESPONSE_TIMEOUT)
        self.assertEqual(default._ready_timeout, VIDEO_READY_TIMEOUT)
        tuned = VideoCallSession(FakeClient(), DeviceConfig(), response_timeout=9, ready_timeout=15.5)
        self.assertEqual(tuned._response_timeout, 9.0)
        self.assertEqual(tuned._ready_timeout, 15.5)

    def test_service_reads_add_on_options(self):
        svc = IconaBridgeService({
            "host": "x",
            "video_response_timeout": 8,
            "video_ready_timeout": "12.5",
            "video_start_retries": 2,
        })
        self.assertEqual((svc.video_response_timeout, svc.video_ready_timeout, svc.video_start_retries), (8.0, 12.5, 2))
        plain = IconaBridgeService({"host": "x", "video_ready_timeout": 0})
        self.assertIsNone(plain.video_response_timeout)
        self.assertIsNone(plain.video_ready_timeout)
        self.assertEqual(plain.video_start_retries, 1)

    async def test_session_uses_configured_timeouts(self):
        svc = IconaBridgeService({
            "host": "x", "bind_host": "127.0.0.1", "rtsp_port": 0, "enable_vip_listener": False,
            "video_response_timeout": 9, "video_ready_timeout": 14,
        })
        svc.client = FakeClient()
        svc._connected = True
        svc.device_config = DeviceConfig(apt_address="SB000006", caller_address="SB100001")
        await svc.ensure_rtsp()
        self.addAsyncCleanup(svc.rtsp.stop)
        seen = []

        async def start(session):
            seen.append((session._response_timeout, session._ready_timeout))
            session._active = True

        with patch.object(VideoCallSession, "start", start), patch.object(VideoCallSession, "stop", AsyncMock()):
            await svc.start_video()
        self.assertEqual(seen, [(9.0, 14.0)])

    async def test_late_media_is_logged(self):
        arrived = asyncio.Event()
        receiver = SimpleNamespace(
            wait_for_first_video=arrived.wait, udp_media_packet_count=3, tcp_media_packet_count=0
        )
        asyncio.get_running_loop().call_later(0.05, arrived.set)
        with self.assertLogs("icona.video_call", logging.WARNING) as logs:
            await VideoCallSession._watch_late_media(receiver, 6.0)
        self.assertIn("Media arrived late", logs.output[0])
        self.assertIn("via UDP", logs.output[0])


class VideoStartRetryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.svc = IconaBridgeService({
            "host": "fake-panel", "bind_host": "127.0.0.1", "rtsp_port": 0, "enable_vip_listener": False,
        })
        self.svc.client = FakeClient()
        self.svc._connected = True
        self.svc.device_config = DeviceConfig(apt_address="SB000006", caller_address="SB100001")
        await self.svc.ensure_rtsp()
        self.addAsyncCleanup(self.svc.rtsp.stop)
        self.connects = 0

        async def reconnect():
            self.connects += 1
            self.svc.client = FakeClient()
            self.svc._connected = True

        patcher = patch.object(self.svc, "connect", side_effect=reconnect)
        patcher.start()
        self.addCleanup(patcher.stop)
        stop = patch.object(VideoCallSession, "stop", AsyncMock())
        stop.start()
        self.addCleanup(stop.stop)

    def drop_tcp(self):
        self.svc.client.connected = False
        self.svc._on_disconnect()

    async def test_retries_once_after_tcp_drop(self):
        attempts = []

        async def start(session):
            attempts.append(session)
            if len(attempts) == 1:
                self.drop_tcp()
                raise video_call_failed(ConnectionComelitError("Connection lost while opening channel UDPM"))
            session._active = True

        with patch.object(VideoCallSession, "start", start):
            result = await self.svc.start_video(preview=True)
        self.assertTrue(result["ok"])
        self.assertTrue(result["session_id"])
        self.assertEqual(len(attempts), 2)
        self.assertEqual(self.connects, 1)
        self.assertIs(self.svc.session, attempts[1])

    async def test_no_retry_when_disabled(self):
        self.svc.video_start_retries = 0

        async def start(session):
            self.drop_tcp()
            raise video_call_failed(ConnectionComelitError("Connection lost while opening channel UDPM"))

        with patch.object(VideoCallSession, "start", start), self.assertRaises(VideoCallError):
            await self.svc.start_video()
        self.assertEqual(self.connects, 0)

    async def test_no_retry_after_retry_window(self):
        calls = 0

        async def start(session):
            nonlocal calls
            calls += 1
            self.drop_tcp()
            raise video_call_failed(ConnectionComelitError("lost"))

        with (
            patch.object(VideoCallSession, "start", start),
            patch.object(main, "VIDEO_RETRY_WINDOW_S", 0),
            self.assertRaises(VideoCallError),
        ):
            await self.svc.start_video()
        self.assertEqual(calls, 1)

    async def test_wedged_channel_open_drops_connection_without_retry(self):
        old_client = self.svc.client
        calls = 0

        async def start(session):
            nonlocal calls
            calls += 1
            raise video_call_failed(ProtocolError("Timeout waiting for channel RTPC to open"))

        with patch.object(VideoCallSession, "start", start), self.assertRaises(VideoCallError):
            await self.svc.start_video()
        self.assertEqual(calls, 1)
        old_client.disconnect.assert_awaited_once()
        self.assertFalse(self.svc.connected)

    async def test_http_error_names_root_cause(self):
        self.svc.video_start_retries = 0

        async def start(session):
            raise video_call_failed(ProtocolError("Timeout waiting for channel RTPC to open"))

        with patch.object(VideoCallSession, "start", start):
            async with TestClient(TestServer(build_app(self.svc))) as api:
                response = await api.post("/start")
                body = await response.json()
        self.assertEqual(response.status, 500)
        self.assertEqual(body["error"], "video_call_failed: Timeout waiting for channel RTPC to open")
        self.assertEqual(body["last_error"], body["error"])


class DeviceRtpcStartTests(unittest.IsolatedAsyncioTestCase):
    async def start_with_panel(self, *, drop_first_connection, response_timeout):
        apt = "SB000006"
        entrance = "SB100001"
        ctpp_id = 1
        connections = []
        config_times = []
        panel_tasks = []
        loop = asyncio.get_running_loop()

        async def panel_session(reader, writer, attempt):
            async def read_frame():
                length, request_id = decode_header(await reader.readexactly(HEADER_SIZE))
                return request_id, await reader.readexactly(length)

            async def answer_open(name, channel_id):
                request_id, payload = await read_frame()
                self.assertEqual(request_id, 0)
                self.assertEqual(payload[8:12], name)
                writer.write(encode_channel_open_response(channel_id))
                await writer.drain()

            async def read_ctpp(action=None):
                request_id, payload = await read_frame()
                self.assertEqual(request_id, ctpp_id)
                if action is not None:
                    self.assertEqual(struct.unpack_from(">H", payload, 6)[0], action)

            def send_ctpp(payload):
                writer.write(encode_header(len(payload), ctpp_id) + payload)

            async with asyncio.timeout(3):
                await answer_open(b"CTPP", ctpp_id)
                await answer_open(b"CSPB", 2)
                await read_ctpp()  # CTPP init
                ack = encode_call_response_ack(entrance, apt, 123)
                send_ctpp(ack)
                send_ctpp(ack)
                await read_ctpp()  # init ACK pair
                await read_ctpp()
                await read_ctpp()  # call init
                await answer_open(b"UDPM", 3)
                send_ctpp(ack)
                await read_ctpp(ACTION_CODEC_NEG)
                send_ctpp(encode_call_accepted(entrance, apt, 123))
                await read_ctpp()  # call accepted ACK
                await answer_open(b"RTPC", 4)
                await answer_open(b"RTPC", 5)
                await read_ctpp(ACTION_RTPC_LINK)
                await read_ctpp(ACTION_VIDEO_CONFIG)
                config_times.append(loop.time())

                if drop_first_connection and attempt == 1:
                    writer.close()
                    await writer.wait_closed()
                elif drop_first_connection:
                    writer.write(encode_channel_open("RTPC", ChannelType.UAUT, 1, 6, trailing_byte=1))
                    send_ctpp(encode_rtpc_link(entrance, apt, 6, 123))
                    await writer.drain()

        async def close_panel(writer):
            writer.close()
            await writer.wait_closed()

        def accept_panel(reader, writer):
            connections.append(loop.time())
            self.addAsyncCleanup(close_panel, writer)
            panel_tasks.append(asyncio.create_task(panel_session(reader, writer, len(connections))))

        server = await self.enterAsyncContext(await asyncio.start_server(accept_panel, "127.0.0.1", 0))
        svc = IconaBridgeService({
            "host": "127.0.0.1", "port": server.sockets[0].getsockname()[1], "token": "0" * 32,
            "bind_host": "127.0.0.1", "rtsp_port": 0, "enable_vip_listener": False,
            "video_response_timeout": response_timeout, "video_ready_timeout": 0.01,
        })
        self.addAsyncCleanup(svc.shutdown)
        api = await self.enterAsyncContext(TestClient(TestServer(build_app(svc))))

        with (
            patch("main.authenticate", new_callable=AsyncMock),
            patch("main.get_device_config", new_callable=AsyncMock,
                  return_value=DeviceConfig(apt_address=apt, caller_address=entrance)),
        ):
            async with asyncio.timeout(VIDEO_RESPONSE_TIMEOUT + 3):
                async with api.post("/start") as response:
                    body = await response.json()
                    finished = loop.time()
                await asyncio.gather(*panel_tasks)
        return response.status, body, connections, config_times, finished

    async def test_retries_promptly_when_panel_closes_after_video_config(self):
        status, body, connections, config_times, _ = await self.start_with_panel(
            drop_first_connection=True, response_timeout=VIDEO_RESPONSE_TIMEOUT,
        )
        self.assertEqual(status, 200, body.get("error"))
        self.assertTrue(body["ok"])
        self.assertEqual(len(connections), 2)
        self.assertEqual(len(config_times), 2)
        self.assertLess(connections[1] - config_times[0], VIDEO_RESPONSE_TIMEOUT / 2)

    async def test_waits_for_device_rtpc_timeout_when_panel_keeps_socket_open(self):
        timeout = 0.2
        status, body, connections, config_times, finished = await self.start_with_panel(
            drop_first_connection=False, response_timeout=timeout,
        )
        self.assertEqual(status, 500)
        self.assertEqual(body["error"], "video_call_failed: video_rtpc_not_received")
        self.assertTrue(body["connected"])
        self.assertEqual(len(connections), 1)
        self.assertEqual(len(config_times), 1)
        self.assertGreaterEqual(finished - config_times[0], timeout * 0.9)


if __name__ == "__main__":
    unittest.main()

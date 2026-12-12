#!/usr/bin/env python3
"""Standalone Comelit ICONA → local RTSP bridge for Home Assistant add-on.

Opens an ICONA session to the outdoor panel (TCP :64100) and republishes the
doorbell camera as a local RTSP stream (default :8557/intercom) plus a small HTTP
control API for start/stop/status, VIP ring events, answer/talk, and door open.

Verified against Comelit 6741W (VIPER :64100). Protocol core adapted from
mnestrud/comelit-man (Apache-2.0).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import signal
import time
from collections import deque
from pathlib import Path
from typing import Any
from uuid import uuid4

from aiohttp import web

from icona.auth import authenticate
from icona.channels import ChannelType
from icona.client import IconaBridgeClient
from icona.config_reader import get_device_config
from icona.ctpp import ctpp_init_sequence
from icona.door import open_door
from icona.exceptions import ComelitError, ConnectionComelitError, ProtocolError, TokenExtractionError
from icona.models import PushEvent
from icona.rtsp_server import LocalRtspServer
from icona.token import extract_token
from icona.video_call import VideoCallSession
from icona.vip_listener import VipEventListener, address_matches

LOG = logging.getLogger("icona_bridge")

RECONNECT_MIN_DELAY = 5.0
RECONNECT_MAX_DELAY = 300.0
# A start that fails within this many seconds of the request is retried
# (video_start_retries) after a reconnect. Later failures are not: HA's callers give up after 30-45 s, and a
# session started after that would run unattended until its 120 s timeout.
VIDEO_RETRY_WINDOW_S = 10.0


def _optional_seconds(value: Any) -> float | None:
    """Parse an optional positive number of seconds (None/0/'' = default)."""
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None
    return seconds if seconds > 0 else None


def _caused_by(exc: BaseException, kind: type[BaseException]) -> bool:
    """True if *exc* or anything in its cause/context chain is a *kind*."""
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        if isinstance(current, kind):
            return True
        seen.add(id(current))
        current = current.__cause__ or current.__context__
    return False

OPTIONS_PATHS = (
    Path("/data/options.json"),
    Path(os.environ.get("ICONA_OPTIONS", "")),
    Path(__file__).resolve().parent / "options.json",
)


def load_options() -> dict[str, Any]:
    """Load add-on options (HA Supervisor writes /data/options.json)."""
    for path in OPTIONS_PATHS:
        if path and path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            LOG.info("Loaded options from %s", path)
            return data
    return {
        "host": os.environ.get("ICONA_HOST", "192.168.1.111"),
        "port": int(os.environ.get("ICONA_PORT", "64100")),
        "http_port": int(os.environ.get("ICONA_HTTP_PORT", "8080")),
        "token": os.environ.get("ICONA_TOKEN", ""),
        "password": os.environ.get("ICONA_PASSWORD", ""),
        "rtsp_port": int(os.environ.get("ICONA_RTSP_PORT", "8557")),
        "api_port": int(os.environ.get("ICONA_API_PORT", "8099")),
        "stream_path": os.environ.get("ICONA_STREAM_PATH", "live"),
        "auto_start_on_rtsp": bool(os.environ.get("ICONA_AUTO_START", "1") != "0"),
        "auto_start_on_ring": bool(os.environ.get("ICONA_AUTO_START_ON_RING", "1") != "0"),
        "enable_vip_listener": bool(os.environ.get("ICONA_VIP_LISTENER", "1") != "0"),
        "log_level": os.environ.get("ICONA_LOG_LEVEL", "info"),
        "model": os.environ.get("ICONA_MODEL", "6741W"),
    }


class IconaBridgeService:
    """Keep ICONA auth/config + VIP listener + optional video session + RTSP."""

    def __init__(self, opts: dict[str, Any]) -> None:
        self.opts = opts
        self.host: str = opts["host"]
        self.port: int = int(opts.get("port", 64100))
        self.http_port: int = int(opts.get("http_port", 8080))
        self.rtsp_port: int = int(opts.get("rtsp_port", 8557))
        self.bind_host: str = str(opts.get("bind_host", "0.0.0.0"))
        self.auto_start_on_rtsp: bool = bool(opts.get("auto_start_on_rtsp", True))
        self.auto_start_on_ring: bool = bool(opts.get("auto_start_on_ring", True))
        self.enable_vip_listener: bool = bool(opts.get("enable_vip_listener", True))
        self.model: str = str(opts.get("model", "6741W"))
        # Tuning for slow panels/extenders (None → video_call defaults).
        self.video_response_timeout = _optional_seconds(opts.get("video_response_timeout"))
        self.video_ready_timeout = _optional_seconds(opts.get("video_ready_timeout"))
        self.video_start_retries: int = max(0, int(opts.get("video_start_retries", 1) or 0))
        self.token: str = (opts.get("token") or "").strip()
        self.password: str = (opts.get("password") or "").strip()
        self.client: IconaBridgeClient | None = None
        self.device_config = None
        self.rtsp: LocalRtspServer | None = None
        self.session: VideoCallSession | None = None
        self._preview_session_id: str | None = None
        self._session_ring: tuple[str, int] | None = None
        self._inbound_answer_recorded = False
        self._session_cleanup: asyncio.Task[None] | None = None
        self._vip: VipEventListener | None = None
        self._ctpp_init_ts: int = 0
        self._session_lock = asyncio.Lock()
        self._connect_lock = asyncio.Lock()
        self.closing = False
        self._connected = False
        self.last_error: str | None = None
        self._event_generation = uuid4().hex
        self._event_seq = 0
        self._events: deque[dict[str, Any]] = deque(maxlen=50)
        self._recent_inbound_rings: deque[tuple[str, int]] = deque(maxlen=50)
        self._last_ring: dict[str, Any] | None = None
        self._pending_inbound: tuple[str, int] | None = None  # entrance, ring_ts
        self._alerting: tuple[str, int] | None = None
        self._ring_task: asyncio.Task[None] | None = None

    @property
    def _current_ring(self) -> tuple[str, int] | None:
        return self._pending_inbound or self._alerting

    @property
    def _ringing(self) -> bool:
        return self._current_ring is not None

    @property
    def rtsp_url(self) -> str:
        host = "127.0.0.1" if self.bind_host in ("0.0.0.0", "::") else self.bind_host
        return f"rtsp://{host}:{self.rtsp_port}/intercom"

    @property
    def connected(self) -> bool:
        return self._connected and bool(self.client and self.client.connected)

    @property
    def status(self) -> dict[str, Any]:
        media = {}
        if self.session and self.session.rtp_receiver:
            rx = self.session.rtp_receiver
            media = {
                "udp_packets": rx.udp_media_packet_count,
                "tcp_packets": rx.tcp_media_packet_count,
            }
        return {
            "host": self.host,
            "port": self.port,
            "model": self.model,
            "connected": self.connected,
            "vip_listener": self._vip is not None,
            "video_active": self.session is not None and bool(getattr(self.session, "active", False)),
            "ringing": self._ringing,
            "last_ring": self._last_ring,
            "pending_inbound": bool(self._pending_inbound),
            "rtsp_url": self.rtsp_url,
            "rtsp_port": self.rtsp_port,
            "stream_path": "intercom",
            "has_token": bool(self.token),
            "doors": [d.name for d in (self.device_config.doors if self.device_config else [])],
            "apt_address": getattr(self.device_config, "apt_address", "") if self.device_config else "",
            "entrance_address": getattr(self.device_config, "caller_address", "") if self.device_config else "",
            "media": media,
            "last_error": self.last_error,
            "recent_events": list(self._events)[-10:],
        }

    def _record_event(self, event_type: str, **extra: Any) -> None:
        self._event_seq += 1
        evt = {"type": event_type, "ts": time.time(), **extra, "seq": self._event_seq}
        self._events.append(evt)
        LOG.info("Event %s %s", event_type, extra)

    async def resolve_token(self) -> str:
        if self.token:
            return self.token
        if not self.password:
            raise TokenExtractionError(
                "Missing credentials: set add-on option 'token' (32-char hex ICONA "
                "user-token) OR 'password' (device web UI password on :8080 used to "
                "extract the token from a configuration backup)."
            )
        LOG.info("Extracting ICONA token via device web UI backup on %s:%s", self.host, self.http_port)
        token = await extract_token(self.host, self.password, self.http_port)
        if not token:
            raise TokenExtractionError("Token extraction returned empty token")
        self.token = token
        LOG.info("Token extracted (%s…%s)", token[:4], token[-4:])
        return token

    async def connect(self) -> None:
        token = await self.resolve_token()
        client = IconaBridgeClient(self.host, self.port)
        try:
            await client.connect()
            await authenticate(client, token)
            config = await get_device_config(client)
            self.client = client
            self.device_config = config
            client.set_disconnect_callback(self._on_disconnect)
            if self.enable_vip_listener:
                await self._start_vip_listener()
        except BaseException:
            self.client = None
            self._vip = None
            with contextlib.suppress(Exception):
                await client.disconnect()
            raise
        self._connected = True
        self.last_error = None
        LOG.info(
            "ICONA connected host=%s model=%s apt=%s entrance=%s doors=%d",
            self.host,
            self.model,
            config.apt_address,
            config.caller_address,
            len(config.doors),
        )

    def _on_disconnect(self) -> None:
        LOG.warning("ICONA TCP dropped unexpectedly")
        self._connected = False
        self._clear_ring(self._current_ring)
        self._discard_disconnected_session()
        if self._vip is not None:
            asyncio.get_running_loop().create_task(self._vip.stop())
        self._vip = None
        self.last_error = "tcp_disconnected"

    def _discard_disconnected_session(self) -> None:
        session = self._detach_session()
        if session is not None:
            self._record_event("video_stopped")
            self._session_cleanup = asyncio.create_task(self._stop_disconnected_session(session))

    async def _stop_disconnected_session(self, session: VideoCallSession) -> None:
        try:
            await session.stop(reason="TCP disconnected")
        except Exception:
            LOG.exception("Failed to stop disconnected video session")
        finally:
            self._session_cleanup = None

    async def _start_vip_listener(self) -> None:
        assert self.client is not None
        assert self.device_config is not None
        # Stop previous listener task if any
        if self._vip is not None:
            with contextlib.suppress(Exception):
                await self._vip.stop()
            self._vip = None

        cfg = self.device_config
        our_addr = f"{cfg.apt_address}{cfg.apt_subaddress}"
        ctpp = self.client.get_channel("CTPP")
        if ctpp is None:
            ctpp = await self.client.open_channel("CTPP", ChannelType.UAUT, extra_data=our_addr)
            if self.client.get_channel("CSPB") is None:
                await self.client.open_channel("CSPB", ChannelType.UAUT)
            self._ctpp_init_ts = int(time.time()) & 0xFFFFFFFF
            await ctpp_init_sequence(
                self.client,
                ctpp,
                cfg.apt_address,
                cfg.apt_subaddress,
                our_addr,
                self._ctpp_init_ts,
            )
        elif self._ctpp_init_ts == 0:
            self._ctpp_init_ts = int(time.time()) & 0xFFFFFFFF

        def _on_push(event: PushEvent) -> None:
            if event.event_type == "ring":
                if event.raw is not None:
                    ring_ts = event.raw["ctpp_ts"]
                    if self._is_duplicate_alerting(event.apt_address, ring_ts):
                        return
                    if self._pending_inbound is None:
                        self._alerting = (event.apt_address, ring_ts)
                self._last_ring = {
                    "ts": event.timestamp,
                    "apt_address": event.apt_address,
                }
            self._record_event(event.event_type, apt_address=event.apt_address)

        def _on_inbound_ring(entrance_addr: str, ring_ts: int) -> None:
            self._publish_inbound_ring(entrance_addr, ring_ts)
            if self.auto_start_on_ring and (self._ring_task is None or self._ring_task.done()):
                self._ring_task = asyncio.create_task(self._auto_inbound(entrance_addr, ring_ts))

        self._vip = VipEventListener(
            self.client,
            cfg,
            callback=_on_push,
            init_ts=self._ctpp_init_ts,
            on_inbound_ring=_on_inbound_ring,
            on_call_idle=self._on_call_idle,
        )
        await self._vip.start()
        LOG.info("VIP listener active (doorbell rings on CTPP)")

    async def _auto_inbound(self, entrance_addr: str, ring_ts: int) -> None:
        try:
            await self.start_inbound(entrance_addr, ring_ts)
        except Exception as exc:  # noqa: BLE001
            self.last_error = f"auto_inbound: {exc}"
            LOG.exception("Auto inbound video on ring failed")

    async def ensure_rtsp(self) -> None:
        if self.rtsp is not None:
            return
        self.rtsp = LocalRtspServer(bind_host=self.bind_host, port=self.rtsp_port)
        await self.rtsp.start()
        LOG.info("Local RTSP listening on %s", self.rtsp_url)

    def _set_rtsp_ready(self, ready: bool) -> None:
        if self.rtsp is not None:
            if ready:
                self.rtsp.mark_ready()
            else:
                self.rtsp.mark_not_ready()

    async def _ensure_connected(self) -> None:
        # Initial startup also connects outside _session_lock.
        async with self._connect_lock:
            if self.closing:
                raise ConnectionComelitError("Bridge is shutting down")
            needs_connect = (
                self.client is None
                or self.device_config is None
                or not getattr(self.client, "connected", False)
            )
            if needs_connect:
                self._discard_disconnected_session()
                if self._session_cleanup is not None:
                    await asyncio.shield(self._session_cleanup)
                if self.client is not None:
                    with contextlib.suppress(Exception):
                        if self._vip is not None:
                            await self._vip.stop()
                        await self.client.disconnect()
                    self.client = None
                    self._vip = None
                    self._connected = False
                await self.connect()

    async def reconnect_loop(self) -> None:
        """Reconnect after the panel drops TCP so ring events keep arriving."""
        delay = RECONNECT_MIN_DELAY
        while not self.closing:
            await asyncio.sleep(delay)
            if self.connected:
                delay = RECONNECT_MIN_DELAY
                continue
            async with self._session_lock:
                if self.closing or self.connected:
                    continue
                LOG.info("Reconnecting to ICONA panel %s:%s", self.host, self.port)
                try:
                    await self._ensure_connected()
                except Exception as exc:  # noqa: BLE001
                    self.last_error = f"reconnect: {exc}"
                    delay = min(delay * 2, RECONNECT_MAX_DELAY)
                    LOG.warning("ICONA reconnect failed, retry in %.0fs: %s", delay, exc)
                    continue
            self._record_event("reconnected")
            delay = RECONNECT_MIN_DELAY

    async def start_video(self, *, preview: bool = False) -> dict[str, Any]:
        """Outbound live view (HA-initiated, no doorbell ring required).

        Slow panels (ICONA extenders) drop TCP every few minutes; a start that
        races such a drop fails fast and is retried on a fresh connection, up
        to ``video_start_retries`` times. A channel that never opens on a
        connection that still looks alive means the panel session is wedged:
        drop it so the next start and the ring listener get a clean one.
        """
        async with self._session_lock:
            loop = asyncio.get_running_loop()
            started = loop.time()  # window spans all attempts (caller timeouts)
            attempt = 0
            while True:
                try:
                    return await self._start_video_locked(preview=preview)
                except Exception as exc:
                    lost = _caused_by(exc, ConnectionComelitError)
                    if not lost and _caused_by(exc, ProtocolError):
                        await self._drop_connection(f"video start: {exc.__cause__ or exc}")
                    retry = (
                        lost
                        and attempt < self.video_start_retries
                        and loop.time() - started < VIDEO_RETRY_WINDOW_S
                        and not self.closing
                    )
                    if not retry:
                        raise
                    attempt += 1
                    LOG.warning(
                        "Video start failed (%s) — panel connection lost; retry %d/%d on a fresh connection",
                        exc.__cause__ or exc,
                        attempt,
                        self.video_start_retries,
                    )

    async def _drop_connection(self, reason: str) -> None:
        """Close a connection the panel stopped answering on (reconnect follows)."""
        client = self.client
        if client is None or not client.connected:
            return
        LOG.warning("Dropping ICONA connection (%s); reconnecting", reason)
        self._connected = False
        self._clear_ring(self._current_ring)
        if self._vip is not None:
            with contextlib.suppress(Exception):
                await self._vip.stop()
            self._vip = None
        with contextlib.suppress(Exception):
            await client.disconnect()

    async def _start_video_locked(self, *, preview: bool) -> dict[str, Any]:
        """One outbound start attempt; the caller holds ``_session_lock``."""
        if self.connected and self.session and self.session.active:
            return {"ok": True, "already": True, **self.status}
        self._set_rtsp_ready(False)
        await self._ensure_connected()
        client = self.client
        assert client is not None
        assert self.device_config is not None
        await self.ensure_rtsp()
        # Pause VIP listen task so video owns CTPP reads; keep channels.
        if self._vip is not None:
            await self._vip.stop_task()
        # Drop stale VIP renewals so outbound call_init reads clean responses.
        ctpp = client.get_channel("CTPP")
        if ctpp is not None:
            while not ctpp.response_queue.empty():
                try:
                    ctpp.response_queue.get_nowait()
                except Exception:
                    break
        await self._retire_inactive_session_locked()
        session = VideoCallSession(
            client,
            self.device_config,
            auto_timeout=True,
            rtsp_server=self.rtsp,
            on_call_end=lambda: self._on_call_end(session),
            on_timeout=lambda: self._on_call_end(session),
            on_ring=self._on_mid_call_ring,
            on_call_idle=self._on_call_idle,
            response_timeout=self.video_response_timeout,
            ready_timeout=self.video_ready_timeout,
            decode_jpeg=False,
        )
        try:
            await session.start()
        except Exception:
            await self._resume_vip()
            raise
        if not client.connected:
            await session.stop(reason="TCP disconnected")
            raise ConnectionComelitError("tcp_disconnected")
        self.session = session
        self._preview_session_id = str(uuid4()) if preview else None
        self._session_ring = None
        self.last_error = None
        self._record_event("video_started", mode="outbound")
        LOG.info("Video session started → %s", self.rtsp_url)
        result = {"ok": True, **self.status}
        if preview:
            result["session_id"] = self._preview_session_id
        return result

    async def start_inbound(self, entrance_addr: str | None = None, ring_ts: int | None = None) -> dict[str, Any]:
        """Passive inbound video after a doorbell ring (other phones still ring)."""
        async with self._session_lock:
            if self.connected and self.session and self.session.active:
                return {"ok": True, "already": True, **self.status}
            self._set_rtsp_ready(False)
            await self._ensure_connected()
            client = self.client
            assert client is not None
            assert self.device_config is not None
            if entrance_addr is None or ring_ts is None:
                if not self._pending_inbound:
                    raise ComelitError("No pending inbound ring — wait for doorbell or pass entrance/ring_ts")
                entrance_addr, ring_ts = self._pending_inbound
            await self.ensure_rtsp()
            if self._vip is not None:
                await self._vip.stop_task()
            await self._retire_inactive_session_locked()
            renewal = (self._ctpp_init_ts + 0x01010000) & 0xFFFFFFFF
            session = VideoCallSession(
                client,
                self.device_config,
                auto_timeout=True,
                rtsp_server=self.rtsp,
                on_call_end=lambda: self._on_call_end(session),
                on_timeout=lambda: self._on_call_end(session),
                on_ring=self._on_mid_call_ring,
                on_call_idle=self._on_call_idle,
                response_timeout=self.video_response_timeout,
                ready_timeout=self.video_ready_timeout,
                decode_jpeg=False,
            )
            try:
                await session.start_inbound(entrance_addr, ring_ts, renewal_ack_ts=renewal)
            except Exception:
                await self._resume_vip()
                raise
            if not client.connected:
                await session.stop(reason="TCP disconnected")
                raise ComelitError("tcp_disconnected")
            self.session = session
            self._preview_session_id = None
            self._set_rtsp_ready(session.active)
            self._session_ring = (entrance_addr, ring_ts)
            self._inbound_answer_recorded = False
            self.last_error = None
            self._record_event("video_started", mode="inbound", entrance=entrance_addr)
            return {"ok": True, **self.status}

    async def answer(self) -> dict[str, Any]:
        """Answer / talk path.

        If a ring is pending and no session: start inbound then answer.
        If a passive inbound session is active: answer_inbound (opens audio TX).
        If an outbound session is active: answer peer sequence already runs after
        first frame; this is a no-op success.
        """
        async with self._session_lock:
            if self.session and self.session.active and self._session_ring is None:
                return {"ok": True, **self.status}
            await self._ensure_connected()
            if self.session and self.session.active:
                await self._answer_inbound_locked(self.session)
                return {"ok": True, **self.status}

        # Outside lock for start_inbound which takes the lock
        if self._pending_inbound:
            entrance, ring_ts = self._pending_inbound
            await self.start_inbound(entrance, ring_ts)
        elif self.session is None or not self.session.active:
            # No ring — start outbound live then rely on answer sequence
            await self.start_video()
            return {"ok": True, "note": "outbound_live_no_ring", **self.status}

        async with self._session_lock:
            if self.session and self.session.active and self._session_ring is not None:
                await self._answer_inbound_locked(self.session)
            return {"ok": True, **self.status}

    async def _answer_inbound_locked(self, session: VideoCallSession) -> None:
        await session.answer_inbound()
        self._clear_ring(self._session_ring)
        if not self._inbound_answer_recorded:
            self._record_event("answered")
            self._inbound_answer_recorded = True

    def _is_duplicate_alerting(self, entrance_addr: str, ring_ts: int) -> bool:
        return any(
            ring is not None
            and (ring[1] & 0xFFFF) == (ring_ts & 0xFFFF)
            and (ring[0] == entrance_addr or address_matches(ring[0], entrance_addr))
            for ring in (*self._recent_inbound_rings, self._session_ring)
        )

    def _on_mid_call_ring(self, entrance_addr: str, ring_ts: int, is_alerting: bool) -> None:
        if is_alerting and self._is_duplicate_alerting(entrance_addr, ring_ts):
            return
        self._publish_inbound_ring(entrance_addr, ring_ts, mid_call=True)

    def _publish_inbound_ring(self, entrance_addr: str, ring_ts: int, *, mid_call: bool = False) -> None:
        ring = (entrance_addr, ring_ts)
        if ring in self._recent_inbound_rings:
            return
        self._recent_inbound_rings.append(ring)
        self._pending_inbound = ring
        self._last_ring = {"ts": time.time(), "ring_ts": ring_ts, "entrance": entrance_addr}
        extra = {"mid_call": True} if mid_call else {}
        self._record_event("ring", entrance=entrance_addr, ring_ts=ring_ts, **extra)

    def _clear_ring(self, ring: tuple[str, int] | None) -> None:
        if ring is not None and ring == self._current_ring:
            self._pending_inbound = None
            self._alerting = None

    def _on_call_idle(self, addresses: list[str], idle_ts: int) -> None:
        ring = self._current_ring
        if ring is None:
            return
        entrance, ring_ts = ring
        # The upper two bytes are message counters; the low two identify the CTPP session.
        if (idle_ts & 0xFFFF) != (ring_ts & 0xFFFF):
            return
        if entrance and addresses and not any(address_matches(entrance, addr) for addr in addresses):
            return
        self._clear_ring(ring)

    def _on_call_end(self, session: VideoCallSession) -> None:
        asyncio.create_task(self._finish_session(session))

    def _detach_session(self) -> VideoCallSession | None:
        session = self.session
        self._set_rtsp_ready(False)
        self._clear_ring(self._session_ring)
        self.session = None
        self._preview_session_id = None
        self._session_ring = None
        return session

    async def _retire_inactive_session_locked(self) -> None:
        session = self.session
        if session is not None and not session.active:
            self._detach_session()
            await session.stop()
            self._record_event("video_stopped")

    async def _finish_session(self, session: VideoCallSession) -> None:
        async with self._session_lock:
            if self.session is not session:
                return
            LOG.info("Video session ended")
            self._detach_session()
            await session.stop()
            self._record_event("video_stopped")
            await self._resume_vip()

    async def _resume_vip(self, *, paused_listener: VipEventListener | None = None) -> None:
        if self.closing or self._connect_lock.locked():
            return
        if not (self.enable_vip_listener and self.client and self.client.connected):
            return
        try:
            if (
                paused_listener is not None
                and self._vip is paused_listener
                and self.client.get_channel("CTPP") is not None
            ):
                await paused_listener.start()
            else:
                await self._start_vip_listener()
        except Exception:  # noqa: BLE001
            LOG.exception("Failed to resume VIP listener")

    async def stop_video(self, *, preview_session_id: str | None = None) -> dict[str, Any]:
        async with self._session_lock:
            if preview_session_id is not None and preview_session_id != self._preview_session_id:
                return {"ok": True, **self.status}
            session = self._detach_session()
            if session is not None:
                await session.stop()
                self._record_event("video_stopped")
            else:
                self._clear_ring(self._current_ring)
            await self._resume_vip()
            return {"ok": True, **self.status}

    async def open_named_door(self, name: str | None = None) -> dict[str, Any]:
        async with self._session_lock:
            await self._ensure_connected()
            client = self.client
            config = self.device_config
            assert client is not None
            assert config is not None
            doors = config.doors
            if not doors:
                raise ComelitError("No doors in device config")
            door = None
            if name:
                for d in doors:
                    if d.name.lower() == name.lower():
                        door = d
                        break
                if door is None:
                    raise ComelitError(f"Door not found: {name}")
            else:
                door = doors[0]
            if self.session and self.session.active:
                our = f"{config.apt_address}{config.apt_subaddress}"
                entrance = config.caller_address or our
                await self.session.async_open_door_on_ctpp(our, entrance, door.output_index or door.index)
            else:
                vip = self._vip
                try:
                    if vip is not None:
                        await vip.stop_task()
                    await open_door(
                        self.host, self.port, self.token, client, config, door,
                        preserve_vip_events=vip is not None,
                    )
                finally:
                    await self._resume_vip(paused_listener=vip)
            self._record_event("door_opened", door=door.name)
            return {"ok": True, "door": door.name, **self.status}

    async def shutdown(self) -> None:
        await self.stop_video()
        if self._session_cleanup is not None:
            await asyncio.shield(self._session_cleanup)
        if self._vip is not None:
            with contextlib.suppress(Exception):
                await self._vip.stop()
            self._vip = None
        if self.rtsp is not None:
            await self.rtsp.stop()
            self.rtsp = None
        if self.client is not None:
            await self.client.disconnect()
            self.client = None
        self._connected = False


def build_app(svc: IconaBridgeService) -> web.Application:
    app = web.Application()

    async def health(_: web.Request) -> web.Response:
        return web.json_response({"ok": True, **svc.status})

    async def status(_: web.Request) -> web.Response:
        return web.json_response(svc.status)

    async def events(_: web.Request) -> web.Response:
        return web.json_response({
            "generation": svc._event_generation,
            "events": list(svc._events),
            "ringing": svc._ringing,
        })

    async def start(request: web.Request) -> web.Response:
        try:
            result = await svc.start_video(preview=request.path == "/preview/start")
            return web.json_response(result)
        except ComelitError as exc:
            # "video_call_failed" alone hides why; append the root cause
            # (e.g. "Timeout waiting for channel RTPC to open").
            error = f"{exc}: {exc.__cause__}" if exc.__cause__ is not None else str(exc)
            svc.last_error = error
            LOG.exception("start_video failed")
            return web.json_response({"ok": False, "error": error, **svc.status}, status=500)

    async def stop(_: web.Request) -> web.Response:
        result = await svc.stop_video()
        return web.json_response(result)

    async def stop_preview(request: web.Request) -> web.Response:
        session_id = request.query.get("session_id")
        if not session_id:
            raise web.HTTPBadRequest()
        return web.json_response(await svc.stop_video(preview_session_id=session_id))

    async def answer(_: web.Request) -> web.Response:
        try:
            result = await svc.answer()
            return web.json_response(result)
        except ComelitError as exc:
            svc.last_error = str(exc)
            LOG.exception("answer failed")
            return web.json_response({"ok": False, "error": str(exc), **svc.status}, status=500)

    async def door(request: web.Request) -> web.Response:
        try:
            name = request.query.get("name") or request.query.get("door")
            if request.can_read_body and request.content_type == "application/json":
                body = await request.json()
                name = body.get("name") or body.get("door") or name
            result = await svc.open_named_door(name)
            return web.json_response(result)
        except ComelitError as exc:
            svc.last_error = str(exc)
            LOG.exception("door open failed")
            return web.json_response({"ok": False, "error": str(exc), **svc.status}, status=500)

    app.router.add_get("/", health)
    app.router.add_get("/health", health)
    app.router.add_get("/status", status)
    app.router.add_get("/events", events)
    app.router.add_post("/start", start)
    app.router.add_post("/stop", stop)
    app.router.add_post("/preview/start", start)
    app.router.add_post("/preview/stop", stop_preview)
    app.router.add_post("/answer", answer)
    app.router.add_post("/door", door)
    app.router.add_get("/start", start)
    app.router.add_get("/stop", stop)
    app.router.add_get("/answer", answer)
    app.router.add_get("/door", door)
    return app


async def amain() -> None:
    opts = load_options()
    level = str(opts.get("log_level", "info")).upper()
    logging.basicConfig(
        level=getattr(logging, level, logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    svc = IconaBridgeService(opts)
    api_port = int(opts.get("api_port", 8099))

    await svc.ensure_rtsp()

    app = build_app(svc)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "0.0.0.0", api_port)
    await site.start()
    LOG.info(
        "Control API on http://0.0.0.0:%s (POST /start /stop /answer /door, GET /status /events)",
        api_port,
    )

    stop_event = asyncio.Event()

    def _stop(*_: Any) -> None:
        stop_event.set()

    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib_suppress():
            loop.add_signal_handler(sig, _stop)

    async def maintain_connection() -> None:
        try:
            await svc._ensure_connected()
        except Exception as exc:  # noqa: BLE001 — surface in /status for operators
            svc.last_error = str(exc)
            LOG.error("Initial ICONA connect failed: %s", exc)
        await svc.reconnect_loop()

    reconnect_task = asyncio.create_task(maintain_connection())

    try:
        await stop_event.wait()
    finally:
        # Session cleanup swallows cancellation, so also flag and bound the wait.
        svc.closing = True
        reconnect_task.cancel()
        await asyncio.wait({reconnect_task}, timeout=5)
        await runner.cleanup()
        await svc.shutdown()


class contextlib_suppress:
    """Tiny helper so signal handlers don't crash on Windows."""

    def __enter__(self) -> contextlib_suppress:
        return self

    def __exit__(self, *exc: object) -> bool:
        return True


if __name__ == "__main__":
    asyncio.run(amain())

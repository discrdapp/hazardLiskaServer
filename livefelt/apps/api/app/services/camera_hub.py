"""In-memory camera session hub: latest-frame-wins slots, rate limiting, and calibration push."""

from __future__ import annotations

import asyncio
import logging
import uuid
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass, field
from typing import Any

from fastapi import WebSocket

logger = logging.getLogger(__name__)

_IDLE_FSM_STATES = frozenset({"IDLE", "WAITING_FOR_BETS", "SETTLEMENT", "ROUND_CLEANUP"})

DEFAULT_FRAMING_ZONES: list[dict[str, Any]] = [
    {
        "zone_id": "DEALER",
        "polygon_norm": [[0.08, 0.08], [0.68, 0.08], [0.68, 0.44], [0.08, 0.44]],
        "homography": None,
        "rotation_deg": 0,
        "mirror_x": False,
        "mirror_y": False,
    },
    {
        "zone_id": "DISCARD",
        "polygon_norm": [[0.72, 0.08], [0.94, 0.08], [0.94, 0.44], [0.72, 0.44]],
        "homography": None,
        "rotation_deg": 0,
        "mirror_x": False,
        "mirror_y": False,
    },
    {
        "zone_id": "PLAYER_1",
        "polygon_norm": [[0.08, 0.50], [0.94, 0.50], [0.94, 0.90], [0.08, 0.90]],
        "homography": None,
        "rotation_deg": 0,
        "mirror_x": False,
        "mirror_y": False,
    },
]


def target_fps_for_fsm(fsm_state: str | None) -> int:
    """Adaptive streaming rate: 2 fps idle/betting/cleanup, 8 fps during active play."""
    if not fsm_state or fsm_state in _IDLE_FSM_STATES:
        return 2
    return 8


def clone_default_zones() -> list[dict[str, Any]]:
    return [
        {
            "zone_id": z["zone_id"],
            "polygon_norm": [list(pt) for pt in z["polygon_norm"]],
            "homography": z["homography"],
            "rotation_deg": z["rotation_deg"],
            "mirror_x": z["mirror_x"],
            "mirror_y": z["mirror_y"],
        }
        for z in DEFAULT_FRAMING_ZONES
    ]


@dataclass(slots=True)
class PendingCameraFrame:
    frame_seq: int
    width: int | None
    height: int | None
    orientation_deg: int
    client_ts: int | None
    received_at: float
    jpeg_bytes: bytes


class LatestFrameSlot:
    """Single-slot latest-frame-wins backpressure buffer (never accumulates stale frames)."""

    def __init__(self) -> None:
        self._pending: PendingCameraFrame | None = None
        self._event = asyncio.Event()
        self.dropped_count: int = 0
        self.received_count: int = 0
        self.processed_count: int = 0

    def put(self, frame: PendingCameraFrame) -> bool:
        """Store frame, dropping any unconsumed previous frame. Returns True if superseded one."""
        superseded = self._pending is not None
        if superseded:
            self.dropped_count += 1
        self._pending = frame
        self.received_count += 1
        self._event.set()
        return superseded

    def peek(self) -> PendingCameraFrame | None:
        """Read the latest replacement without consuming the next scan."""
        return self._pending

    def freshest(self, selected: PendingCameraFrame) -> PendingCameraFrame:
        # The context query can outlast several camera uploads.
        if self._pending is None:
            return selected
        self.dropped_count += 1
        latest, self._pending = self._pending, None
        self._event.clear()
        return latest

    async def get(self) -> PendingCameraFrame:
        while self._pending is None:
            self._event.clear()
            await self._event.wait()
        frame = self._pending
        self._pending = None
        self._event.clear()
        return frame


class PreviewViewer(LatestFrameSlot):
    """Signaling and fallback media are scoped to this authenticated socket."""

    def __init__(self, socket: WebSocket) -> None:
        super().__init__()
        self.id = uuid.uuid4().hex
        self.socket = socket
        self.direct = False
        self.adaptive = socket.query_params.get("mode") == "adaptive"
        self.require_receipt = self.adaptive
        self.unconfirmed = 0
        self.send_lock = asyncio.Lock()


@dataclass(slots=True)
class CameraConnection:
    table_id: str
    pairing_id: str
    websocket: WebSocket
    send_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    slot: LatestFrameSlot = field(default_factory=LatestFrameSlot)
    device_label: str = "Companion Phone"
    connected_at: float = field(default_factory=time.time)
    last_frame_at: float | None = None
    last_frame_seq: int = 0
    width: int | None = None
    height: int | None = None
    orientation_deg: int = 0
    fps: float = 0.0
    rtt_ms: int | None = None
    inference_ms: float | None = None
    target_fps: int = 2
    glare_zones: list[dict[str, Any]] = field(default_factory=list)
    blur_score: float | None = None
    paused: bool = False
    verification_timing: dict = field(default_factory=dict)
    gpu_stable: tuple[float,list] | None = None
    gpu_sample: tuple[float,list] | None = None
    last_preview_relay_at: float = 0.0
    last_status_relay_at: float = 0.0
    last_db_seen_at: float = 0.0
    frame_timestamps: deque[float] = field(default_factory=lambda: deque(maxlen=24))
    closed_by_revoke: bool = False
    reviewed_tracks: deque[tuple[str,str,str]] = field(default_factory=lambda: deque(maxlen=128))

    async def send_json(self, payload: dict[str, Any]) -> bool:
        try:
            async with self.send_lock:
                await self.websocket.send_json(payload)
            return True
        except Exception:
            return False

    def record_frame_timing(self, *, now: float, client_ts: int | None) -> None:
        self.frame_timestamps.append(now)
        self.last_frame_at = now
        if len(self.frame_timestamps) >= 2:
            span = self.frame_timestamps[-1] - self.frame_timestamps[0]
            if span > 0.05:
                self.fps = round((len(self.frame_timestamps) - 1) / span, 1)
        if client_ts is not None and client_ts > 0:
            rtt = int(round(time.time() * 1000 - client_ts))
            if 0 <= rtt <= 15_000:
                self.rtt_ms = rtt

    def to_status_payload(self) -> dict[str, Any]:
        mode = "PAUSED" if self.paused else ("STREAMING" if self.last_frame_at else "CONNECTED")
        label = (
            f"{self.device_label} (Paused)"
            if self.paused
            else f"{self.device_label} · {self.fps:.1f} FPS"
            if self.last_frame_at
            else f"{self.device_label} connected"
        )
        return {
            "connected": True,
            "mode": mode,
            "label": label,
            "pairingId": self.pairing_id,
            "deviceLabel": self.device_label,
            "fps": self.fps,
            "rttMs": self.rtt_ms,
            "orientationDeg": self.orientation_deg,
            "width": self.width,
            "height": self.height,
            "inferenceMs": self.inference_ms,
            "verification": self.verification_timing,
            "targetFps": self.target_fps,
            "droppedFrames": self.slot.dropped_count,
            "lastFrameSeq": self.last_frame_seq,
            "lastFrameAt": int(self.last_frame_at * 1000) if self.last_frame_at else None,
            "glareZones": list(self.glare_zones),
            "blurScore": self.blur_score,
            "paused": self.paused,
        }


@dataclass(slots=True)
class StoredLatestFrame:
    jpeg_bytes: bytes
    frame_seq: int
    width: int | None
    height: int | None
    orientation_deg: int
    captured_at_ms: int
    inference_ms: float
    glare_zones: list[dict[str, Any]]
    blur_score: float | None


class SlidingWindowRateLimiter:
    """Thread-safe in-memory sliding-window rate limiter keyed by client IP."""

    def __init__(self, window_seconds: int = 60) -> None:
        self._window_seconds = window_seconds
        self._lock = threading.Lock()
        self._hits: dict[str, deque[float]] = defaultdict(deque)

    def allow(self, key: str, limit: int) -> tuple[bool, int]:
        now = time.monotonic()
        cutoff = now - self._window_seconds
        with self._lock:
            bucket = self._hits[key]
            while bucket and bucket[0] <= cutoff:
                bucket.popleft()
            if len(bucket) >= limit:
                retry_after = max(1, int(round(self._window_seconds - (now - bucket[0]))))
                return (False, retry_after)
            bucket.append(now)
            return (True, 0)

    def reset(self) -> None:
        with self._lock:
            self._hits.clear()


class CameraHub:
    """Coordinates live mobile camera WebSockets, latest preview frames, and calibration push."""

    def __init__(self) -> None:
        self._loop: asyncio.AbstractEventLoop | None = None
        self._connections: dict[str, CameraConnection] = {}
        self._viewers: dict[str, set[PreviewViewer]] = {}
        self._latest_frames: dict[str, StoredLatestFrame] = {}
        self._lock = threading.Lock()
        self.claim_limiter = SlidingWindowRateLimiter(window_seconds=60)

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    async def register(self, conn: CameraConnection) -> None:
        old: CameraConnection | None = None
        with self._lock:
            old = self._connections.get(conn.table_id)
            self._connections[conn.table_id] = conn
        if old is not None and old is not conn:
            try:
                await old.websocket.close(code=4409, reason="Replaced by newer camera session.")
            except Exception:
                pass

    def unregister(self, conn: CameraConnection) -> None:
        with self._lock:
            if self._connections.get(conn.table_id) is conn:
                self._connections.pop(conn.table_id, None)

    def get_connection(self, table_id: str) -> CameraConnection | None:
        with self._lock:
            return self._connections.get(table_id)

    # Preview subscribers run on the camera WebSocket event loop. Each slow
    # viewer can retain only the newest frame, independent of the inference slot.
    def subscribe_preview(self, table_id: str, socket: WebSocket) -> PreviewViewer:
        slot = PreviewViewer(socket)
        self._viewers.setdefault(table_id, set()).add(slot)
        return slot

    def unsubscribe_preview(self, table_id: str, slot: PreviewViewer) -> None:
        viewers = self._viewers.get(table_id)
        if viewers:
            viewers.discard(slot)
            if not viewers:
                del self._viewers[table_id]

    def has_viewers(self, table_id: str) -> bool:
        # Only legacy JPEG-only clients require a dedicated high-rate upload.
        return any(not v.direct and not v.adaptive for v in self._viewers.get(table_id, ()))

    def fallback_viewers(self, table_id: str) -> list[PreviewViewer]:
        return [
            v for v in self._viewers.get(table_id, ())
            if v.adaptive and not v.direct and v.unconfirmed < 2
        ]

    def find_viewer(self, conn: CameraConnection, viewer_id: str) -> PreviewViewer | None:
        if conn.closed_by_revoke or self.get_connection(conn.table_id) is not conn:
            return None
        return next((v for v in self._viewers.get(conn.table_id, ()) if v.id == viewer_id), None)

    def relay_preview(self, conn: CameraConnection, frame: PendingCameraFrame) -> None:
        if conn.closed_by_revoke or self.get_connection(conn.table_id) is not conn:
            return
        for slot in self._viewers.get(conn.table_id, ()):
            if not slot.direct and not slot.adaptive:
                slot.put(frame)

    def store_latest_frame(self, table_id: str, frame: StoredLatestFrame) -> None:
        with self._lock:
            self._latest_frames[table_id] = frame

    def get_latest_frame(self, table_id: str) -> StoredLatestFrame | None:
        with self._lock:
            return self._latest_frames.get(table_id)

    def clear_latest_frame(self, table_id: str) -> None:
        with self._lock:
            self._latest_frames.pop(table_id, None)

    def get_phone_status(self, table_id: str) -> dict[str, Any]:
        conn = self.get_connection(table_id)
        if conn is not None:
            return conn.to_status_payload()
        return {
            "connected": False,
            "mode": "SIMULATOR_READY",
            "label": "No phone connected",
            "fps": 0.0,
            "rttMs": None,
            "orientationDeg": 0,
            "glareZones": [],
            "blurScore": None,
        }

    async def push_calibration(self, table_id: str, payload: dict[str, Any]) -> bool:
        conn = self.get_connection(table_id)
        if conn is None:
            return False
        message = {"type": "CALIBRATION_UPDATE", **payload}
        return await conn.send_json(message)

    def push_calibration_sync(self, table_id: str, payload: dict[str, Any]) -> bool:
        conn = self.get_connection(table_id)
        loop = self._loop
        if conn is None or loop is None or not loop.is_running():
            return False
        try:
            future = asyncio.run_coroutine_threadsafe(
                self.push_calibration(table_id, payload),
                loop,
            )
            return bool(future.result(timeout=2.0))
        except Exception as exc:
            logger.debug("push_calibration_sync failed for table %s: %s", table_id, exc)
            return False

    async def revoke_pairing(self, table_id: str, pairing_id: str) -> bool:
        conn = self.get_connection(table_id)
        if conn is None or conn.pairing_id != pairing_id:
            return False
        conn.closed_by_revoke = True
        self.unregister(conn)
        try:
            await conn.websocket.close(code=4401, reason="Pairing revoked by host.")
        except Exception:
            pass
        return True

    def revoke_pairing_sync(self, table_id: str, pairing_id: str) -> bool:
        conn = self.get_connection(table_id)
        if conn is None or conn.pairing_id != pairing_id:
            return False
        loop = self._loop
        if loop is None or not loop.is_running():
            conn.closed_by_revoke = True
            self.unregister(conn)
            return True
        try:
            future = asyncio.run_coroutine_threadsafe(
                self.revoke_pairing(table_id, pairing_id),
                loop,
            )
            return bool(future.result(timeout=2.0))
        except Exception as exc:
            logger.debug("revoke_pairing_sync failed for table %s: %s", table_id, exc)
            return False


_CAMERA_HUB: CameraHub | None = None


def get_camera_hub() -> CameraHub:
    global _CAMERA_HUB
    if _CAMERA_HUB is None:
        _CAMERA_HUB = CameraHub()
    return _CAMERA_HUB


def reset_camera_hub() -> CameraHub:
    global _CAMERA_HUB
    _CAMERA_HUB = CameraHub()
    return _CAMERA_HUB

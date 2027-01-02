"""Authenticated real-time WebSocket endpoint: WS /ws/tables/{table_id}."""

from __future__ import annotations

import asyncio
from dataclasses import replace
import cv2
import logging
from urllib.parse import urlparse

from fastapi import APIRouter, WebSocket, WebSocketDisconnect
from pydantic import ValidationError
from sqlalchemy import select
import base64
import json
import struct
import time

from app.api.deps import ensure_utc, user_can_access_table
from app.core.config import Settings, get_settings
from app.core.dealer import confirmed_admin, can_deal
from app.core.security import hash_token_sha256, verify_session_token
from app.db.models import BlackjackTable, CameraPairing, TableZone, User, utcnow
from app.db.session import get_session_factory
from app.engine import EngineError
from app.services.round_clock import expired
from app.schemas.api import PlayerActionRequest, ZoneCalibrationSchema
from app.schemas.ws import (
    VisionDetectionEvent,
    WSClientMessage,
    WSClientPingPayload,
    WSPlayerActionPayload,
    WSRequestSnapshotPayload,
)
from app.services.camera_hub import (
    CameraConnection,
    PendingCameraFrame,
    StoredLatestFrame,
    clone_default_zones,
    get_camera_hub,
    target_fps_for_fsm,
)
from app.services.event_bus import epoch_ms, get_event_bus
from app.services.frame_processor import available
from app.services.live_vision import VisionSession, flush_metrics
from app.services.media_comparison import MediaComparison, comparison_path
from app.services.game_service import player_view, build_table_detail, get_latest_round, get_latest_shoe
from app.services.ledger import InsufficientFundsError
from app.services.vision_intake import (
    apply_player_action_atomic,
    ingest_vision_detection,
    list_pending_vision_events,
)

logger = logging.getLogger(__name__)

# Single engine process. Count table connections, not preview or camera sockets.
_presence = {}
_departures = set()


def _release_seats(key):
    from app.api.routes.tables import leave_seat
    from app.db.models import TableSeat
    from app.schemas.api import LeaveSeatRequest

    table_id, user_id = key
    with get_session_factory()() as db:
        table = db.get(BlackjackTable, table_id)
        user = db.get(User, user_id)
        if not table or not user or table.status == "ARCHIVED":
            return
        seats = list(db.scalars(select(TableSeat.seat_id).filter_by(
            table_id=table_id, occupant_user_id=user_id)))
        for seat in seats:
            db.execute(select(BlackjackTable.id).filter_by(id=table_id).with_for_update())
            if key in _presence:
                return
            if db.scalar(select(TableSeat.id).filter_by(table_id=table_id, seat_id=seat,
                                                       occupant_user_id=user_id)) is None:
                continue
            leave_seat(seat, LeaveSeatRequest(sit_out_next_round=True), table, db, user)


async def _expire_presence(key, marker):
    await asyncio.sleep(10)
    if _presence.get(key) is not marker or marker:
        return
    _presence.pop(key)
    try:
        await asyncio.to_thread(_release_seats, key)
    except Exception:
        logger.exception("Could not release disconnected player's seats")


def dealer_connected(table_id, user_id):
    return bool(_presence.get((table_id,user_id)))


def _connected(key, queue):
    _presence.setdefault(key, set()).add(queue)


def _disconnected(key, queue):
    sockets = _presence[key]
    sockets.discard(queue)
    if not sockets:
        marker = _presence[key] = set()
        task = asyncio.create_task(_expire_presence(key, marker))
        _departures.add(task)
        task.add_done_callback(_departures.discard)

router = APIRouter(tags=["websocket"])


@router.websocket("/ws/vision-worker")
async def vision_worker(websocket: WebSocket):
    from app.services.vision_worker import worker
    await worker.serve(websocket)



def _origin_is_allowed(websocket: WebSocket, settings: Settings) -> bool:
    origin = websocket.headers.get("origin")
    if not origin:
        return True
    normalized_origin = origin.rstrip("/")
    allowed = {o.rstrip("/") for o in settings.cors_origin_list}
    if settings.public_base_url:
        allowed.add(settings.public_base_url.rstrip("/"))
    if normalized_origin in allowed:
        return True
    # Also allow same-host origin (useful behind single-origin proxies/tunnels).
    parsed = urlparse(normalized_origin)
    host_header = websocket.headers.get("x-forwarded-host") or websocket.headers.get("host")
    if parsed.netloc and host_header and parsed.netloc.lower() == host_header.lower():
        return True
    return False


def _authenticate_ws(
    websocket: WebSocket,
    table_id: str,
    settings: Settings,
) -> tuple[str | None, str | None, int | None, str | None]:
    """Return (user_id, table_id, close_code, reason)."""
    token = websocket.cookies.get(settings.session_cookie_name)
    if not token:
        return None, None, 4401, "Authentication required."
    payload = verify_session_token(token, secret=settings.session_secret, hazard_token=websocket.cookies.get("token"))
    if payload is None or (settings.hazard_identity_url and not payload.get("hazard")):
        return None, None, 4401, "Invalid or expired session."

    session_factory = get_session_factory()
    with session_factory() as db:
        user = db.execute(select(User).where(User.id == payload["sub"])).scalar_one_or_none()
        if user is None:
            return None, None, 4401, "Session user no longer exists."
        table = db.execute(select(BlackjackTable).where(BlackjackTable.id == table_id)).scalar_one_or_none()
        if table is None:
            return None, None, 4404, "Table not found."
        if settings.hazard_identity_url and user.role == "ADMIN" and not confirmed_admin(
            settings, websocket.cookies.get("token"), user.id
        ):
            return None, None, 4403, "Administrator access could not be verified."
        invite = websocket.query_params.get("invite")
        if not user_can_access_table(db, table, user, invite_code=invite):
            return None, None, 4403, "You do not have access to this table."
        return user.id, table.id, None, None


def _build_snapshot_payload(
    table_id: str,
    *,
    last_seq: int | None = None,
    latest_seq: int = 0,
    missed_events: list[dict] | None = None,
    gap_detected: bool = False,
) -> dict:
    session_factory = get_session_factory()
    with session_factory() as db:
        table = db.execute(select(BlackjackTable).where(BlackjackTable.id == table_id)).scalar_one()
        detail = build_table_detail(db, table)
        pending = list_pending_vision_events(db, table)
        return {
            "table": detail.model_dump(mode="json"),
            "pending_events": [p.model_dump() for p in pending],
            "latest_seq": latest_seq,
            "recovered_from_seq": last_seq,
            "gap_detected": gap_detected,
            "missed_events_count": len(missed_events) if missed_events else 0,
            "phone_status": get_camera_hub().get_phone_status(table_id),
        }


async def _send_envelope(
    websocket: WebSocket,
    event_type: str,
    seq: int,
    payload: dict,
) -> None:
    await websocket.send_json(
        {
            "type": event_type,
            "seq": seq,
            "ts": epoch_ms(),
            "payload": payload,
        }
    )


@router.websocket("/ws/tables/{table_id}")
async def table_websocket(websocket: WebSocket, table_id: str) -> None:
    settings = get_settings()
    app_settings = getattr(websocket.app.state, "settings", None)
    if isinstance(app_settings, Settings):
        settings = app_settings

    if not _origin_is_allowed(websocket, settings):
        await websocket.close(code=1008, reason="Origin not allowed.")
        return

    user_id, owned_table_id, close_code, close_reason = await asyncio.to_thread(_authenticate_ws, websocket, table_id, settings)
    if close_code is not None or user_id is None or owned_table_id is None:
        await websocket.close(code=close_code or 4401, reason=close_reason or "Unauthorized.")
        return

    await websocket.accept()
    bus = get_event_bus(settings)
    bus.bind_loop(asyncio.get_running_loop())
    queue = await bus.subscribe(owned_table_id)

    def is_dealer():
        with get_session_factory()() as db:
            return can_deal(db.get(BlackjackTable, table_id), db.get(User, user_id))

    dealer = await asyncio.to_thread(is_dealer)

    def audience(payload):
        if "dataUrl" in payload and websocket.query_params.get("frames") == "metadata":
            return {**payload, "dataUrl": ""}
        if dealer:
            # Shared broadcasts lack viewer context. Project the authenticated
            # role per socket so a bet or card cannot stop the dealer worker.
            if "table" in payload:
                return {**payload, "table": {**payload["table"], "viewer_is_host": True}}
            return payload
        if "table" in payload:
            return {**payload, "pending_events": [], "table": player_view(payload["table"], user_id)}
        return payload

    send_lock = asyncio.Lock()

    async def safe_send(envelope: dict) -> None:
        if not dealer and envelope["type"] in ("RECONCILIATION_REQUIRED", "VISION_OVERLAY"):
            return
        async with send_lock:
            await websocket.send_json({**envelope, "payload": audience(envelope["payload"])})

    async def safe_send_parts(event_type: str, seq: int, payload: dict) -> None:
        async with send_lock:
            await _send_envelope(websocket, event_type, seq, audience(payload))

    # Send initial authoritative snapshot immediately on connect.
    initial_seq = bus.latest_seq(owned_table_id)
    snapshot_payload = await asyncio.to_thread(_build_snapshot_payload, owned_table_id, latest_seq=initial_seq)
    snapshot_payload["gpu_corners"] = dealer
    await safe_send_parts("TABLE_SNAPSHOT", initial_seq, snapshot_payload)

    async def _forward_bus_events() -> None:
        try:
            while True:
                envelope = await queue.get()
                await safe_send(envelope)
        except asyncio.CancelledError:
            pass
        except Exception:
            logger.debug("WebSocket forward loop ended for table %s", owned_table_id)

    forward_task = asyncio.create_task(_forward_bus_events())
    _connected((owned_table_id, user_id), queue)

    try:
        while True:
            raw_msg = await websocket.receive_json()
            if isinstance(raw_msg,dict) and raw_msg.get("type") == "GPU_CORNERS":
                from app.services.gpu_assist import accept_points
                accept_points(get_camera_hub().get_connection(owned_table_id),raw_msg,dealer)
                continue
            try:
                msg = WSClientMessage.model_validate(raw_msg)
            except ValidationError as exc:
                await safe_send_parts(
                    "ERROR",
                    bus.latest_seq(owned_table_id),
                    {"code": "INVALID_MESSAGE", "message": str(exc.errors()[0]["msg"])},
                )
                continue

            if dealer and settings.hazard_identity_url and msg.type in ("PING", "SIMULATE_DETECTION", "PLAYER_ACTION"):
                if not await asyncio.to_thread(confirmed_admin, settings, websocket.cookies.get("token"), user_id):
                    await websocket.close(code=4403)
                    return

            if msg.type == "PING":
                ping_payload = WSClientPingPayload.model_validate(msg.payload)
                await safe_send_parts(
                    "PONG",
                    bus.latest_seq(owned_table_id),
                    {"client_ts": ping_payload.client_ts, "server_ts": epoch_ms()},
                )
                continue

            if msg.type == "REQUEST_SNAPSHOT":
                try:
                    req = WSRequestSnapshotPayload.model_validate(msg.payload)
                except ValidationError as exc:
                    await safe_send_parts(
                        "ERROR",
                        bus.latest_seq(owned_table_id),
                        {"code": "INVALID_SNAPSHOT_REQUEST", "message": str(exc.errors()[0]["msg"])},
                    )
                    continue
                current_seq = bus.latest_seq(owned_table_id)
                missed, gap = bus.events_since(owned_table_id, req.last_seq)
                snap = _build_snapshot_payload(
                    owned_table_id,
                    last_seq=req.last_seq,
                    latest_seq=current_seq,
                    missed_events=missed,
                    gap_detected=gap,
                )
                await safe_send_parts("TABLE_SNAPSHOT", current_seq, snap)
                continue

            if msg.type == "SIMULATE_DETECTION":
                if not settings.enable_simulator:
                    await safe_send_parts(
                        "ERROR",
                        bus.latest_seq(owned_table_id),
                        {
                            "code": "SIMULATOR_DISABLED",
                            "message": "Simulator detection intake is disabled (ENABLE_SIMULATOR=false).",
                        },
                    )
                    continue

                try:
                    detection = VisionDetectionEvent.model_validate(msg.payload)
                except ValidationError as exc:
                    await safe_send_parts(
                        "ERROR",
                        bus.latest_seq(owned_table_id),
                        {"code": "INVALID_DETECTION", "message": str(exc.errors()[0]["msg"])},
                    )
                    continue

                session_factory = get_session_factory()
                with session_factory() as db:
                    table = db.execute(
                        select(BlackjackTable).where(BlackjackTable.id == owned_table_id).with_for_update()
                    ).scalar_one()
                    if table.status == "ARCHIVED" or not can_deal(table, db.get(User, user_id)):
                        await safe_send_parts("ERROR", bus.latest_seq(owned_table_id),
                                              {"code":"HOST_ONLY","message":"Only the host can simulate cards."})
                        continue
                    detection.source = "SIMULATOR"
                    result = ingest_vision_detection(
                        db,
                        table=table,
                        event=detection,
                        actor_user_id=user_id,
                    )

                if result.outcome == "DUPLICATE":
                    # Acknowledge idempotent no-op cleanly without mutating state.
                    await safe_send_parts(
                        "VISION_OVERLAY",
                        bus.latest_seq(owned_table_id),
                        {
                            "event_id": result.event_id,
                            "disposition": "DUPLICATE_IGNORED",
                            "reason": result.reason,
                            "message": result.message,
                        },
                    )
                    continue

                for ev_type, ev_payload in result.outbound_events:
                    await bus.publish(owned_table_id, ev_type, ev_payload)
                continue

            if msg.type == "PLAYER_ACTION":
                try:
                    action_req = WSPlayerActionPayload.model_validate(msg.payload)
                except ValidationError as exc:
                    await safe_send_parts(
                        "ERROR",
                        bus.latest_seq(owned_table_id),
                        {"code": "INVALID_ACTION", "message": str(exc.errors()[0]["msg"])},
                    )
                    continue

                session_factory = get_session_factory()
                try:
                    with session_factory() as db:
                        table = db.execute(
                            select(BlackjackTable).where(BlackjackTable.id == owned_table_id).with_for_update()
                        ).scalar_one()
                        if table.status == "ARCHIVED":
                            raise EngineError("Table archived.")
                        shoe = get_latest_shoe(db, table.id)
                        current_round = get_latest_round(db, table.id)
                        if current_round is None:
                            raise EngineError("No active round.")
                        if expired(current_round):
                            raise EngineError("Time expired. Wait for the next turn.")
                        if action_req.card_code and not can_deal(table, db.get(User, user_id)):
                            raise PermissionError("Only the dealer can supply a card.")
                        detail = apply_player_action_atomic(
                            db,
                            table=table,
                            current_round=current_round,
                            shoe=shoe,
                            payload=PlayerActionRequest(
                                action=action_req.action,
                                card_code=action_req.card_code,
                                insurance_amount=action_req.insurance_amount,
                            ),
                            actor_user_id=user_id,
                            source="WS_MANUAL",
                        )
                        detail = build_table_detail(db, table)
                        pending = list_pending_vision_events(db, table)
                except PermissionError as exc:
                    await safe_send_parts(
                        "ERROR",
                        bus.latest_seq(owned_table_id),
                        {"code": "FORBIDDEN", "message": str(exc)},
                    )
                    continue
                except (EngineError, InsufficientFundsError) as exc:
                    await safe_send_parts(
                        "ERROR",
                        bus.latest_seq(owned_table_id),
                        {"code": "ACTION_REJECTED", "message": str(exc)},
                    )
                    continue

                await bus.publish(
                    owned_table_id,
                    "STATE_UPDATED",
                    {
                        "table": detail.model_dump(mode="json"),
                        "pending_events": [p.model_dump() for p in pending],
                        "trigger": f"PLAYER_ACTION:{action_req.action.value}",
                    },
                )
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.exception("WebSocket error on table %s: %s", owned_table_id, exc)
    finally:
        _disconnected((owned_table_id, user_id), queue)
        forward_task.cancel()
        try:
            await forward_task
        except asyncio.CancelledError:
            pass
        await bus.unsubscribe(owned_table_id, queue)


# ---------------------------------------------------------------------------
# Mobile Camera Ingestion WebSocket: WS /ws/camera/{table_id}?sessionToken=...
# ---------------------------------------------------------------------------
def _extract_ws_camera_token(websocket: WebSocket) -> str | None:
    q = websocket.query_params.get("sessionToken") or websocket.query_params.get("cameraSessionToken")
    if q and q.strip():
        return q.strip()
    hdr = websocket.headers.get("x-camera-session-token")
    if hdr and hdr.strip():
        return hdr.strip()
    auth = websocket.headers.get("authorization")
    if auth:
        parts = auth.strip().split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
            return parts[1].strip()
    return None


def _authenticate_camera_ws(
    websocket: WebSocket,
    table_id: str,
) -> tuple[str | None, str | None, int | None, str | None]:
    """Return (pairing_id, device_label, close_code, close_reason)."""
    raw_token = _extract_ws_camera_token(websocket)
    if not raw_token:
        return None, None, 4401, "Camera session token required."
    digest = hash_token_sha256(raw_token)
    with get_session_factory()() as db:
        pairing = db.execute(
            select(CameraPairing).where(CameraPairing.session_token_hash == digest)
        ).scalar_one_or_none()
        if pairing is None or pairing.status != "ACTIVE":
            return None, None, 4401, "Invalid or revoked camera session token."
        exp = ensure_utc(pairing.session_expires_at or pairing.expires_at)
        if exp is None or exp <= utcnow():
            return None, None, 4401, "Camera session token expired."
        if pairing.table_id != table_id:
            return None, None, 4403, "Camera session token is scoped to another table."
        return pairing.id, (pairing.device_label or "Companion Phone"), None, None


def _load_camera_calibration_payload(table_id: str, internal: bool = False, pairing_id: str | None = None):
    from app.db.models import Round
    # A single snapshot and database round trip for frame authorization,
    # calibration and turn state, even when PostgreSQL is in another region.
    with get_session_factory()() as db:
        latest = (select(Round.id).where(Round.table_id == table_id)
                  .order_by(Round.round_number.desc()).limit(1).correlate(None).scalar_subquery())
        query = (select(BlackjackTable, TableZone, Round).select_from(BlackjackTable)
                 .outerjoin(TableZone, TableZone.table_id == BlackjackTable.id)
                 .outerjoin(Round, Round.id == latest)
                 .where(BlackjackTable.id == table_id).order_by(TableZone.zone_id))
        if pairing_id:
            query = query.join(CameraPairing, CameraPairing.table_id == BlackjackTable.id).where(
                CameraPairing.id == pairing_id, CameraPairing.status == "ACTIVE").add_columns(CameraPairing)
        rows = db.execute(query).all()
        if pairing_id:
            if not rows:
                return None
            pairing = rows[0][3]
            expiry = ensure_utc(pairing.session_expires_at or pairing.expires_at)
            if not expiry or expiry <= utcnow():
                return None
        table, latest_round = (rows[0][0], rows[0][2]) if rows else (None, None)
        zones_rows = [r[1] for r in rows if r[1] is not None]
        if zones_rows:
            zones = [
                ZoneCalibrationSchema(
                    zone_id=r.zone_id,
                    polygon_norm=r.polygon_norm_json,
                    homography=r.homography_json,
                    rotation_deg=r.rotation_deg,  # type: ignore[arg-type]
                    mirror_x=r.mirror_x,
                    mirror_y=r.mirror_y,
                ).model_dump()
                for r in zones_rows
            ]
        else:
            zones = clone_default_zones()
        target_fps = target_fps_for_fsm(latest_round.fsm_state if latest_round else None)
        thresholds = dict(table.thresholds_json or {}) if table else {}
        return (
            {
                "tableId": table_id,
                "zones": zones,
                "thresholds": thresholds,
                **({"validUntil":expiry.timestamp() if pairing_id else 0,
                    "phase":latest_round.fsm_state if latest_round else "IDLE",
                    "state":(latest_round.state_json or {}) if latest_round else {},
                    "round_id":latest_round.id if latest_round else None} if internal else {}),
                "targetFps": target_fps,
            },
            target_fps,
        )


def _unpack_camera_binary_frame(
    data: bytes,
    fallback_header: dict | None,
) -> tuple[dict, bytes]:
    """Decode either a length-prefixed packed [u32_be len][json][jpeg] or raw JPEG + prior header."""
    if len(data) >= 6 and not (data[0] == 0xFF and data[1] == 0xD8):
        header_len = struct.unpack(">I", data[:4])[0]
        if 2 <= header_len <= 16_384 and 4 + header_len <= len(data):
            header_raw = data[4 : 4 + header_len]
            jpeg_bytes = data[4 + header_len :]
            try:
                parsed = json.loads(header_raw.decode("utf-8"))
                if isinstance(parsed, dict):
                    return parsed, jpeg_bytes
            except Exception:
                pass
    return (fallback_header or {}), data


def _touch_pairing_last_seen(pairing_id: str) -> bool:
    """Refresh last_seen_at and verify pairing is still ACTIVE."""
    with get_session_factory()() as db:
        pairing = db.execute(select(CameraPairing).where(CameraPairing.id == pairing_id)).scalar_one_or_none()
        if pairing is None or pairing.status != "ACTIVE":
            return False
        exp = ensure_utc(pairing.session_expires_at or pairing.expires_at)
        if exp is None or exp <= utcnow():
            return False
        pairing.last_seen_at = utcnow()
        db.commit()
        return True


def _small_preview(image, frame: PendingCameraFrame, viewers: int):
    """Encode once per sample for the whole room, outside the event loop."""
    h, w = image.shape[:2]
    edge = 640 if viewers <= 2 else 480
    scale = min(1.0, edge / max(h, w))
    if scale < 1:
        image = cv2.resize(image, (max(1, round(w * scale)), max(1, round(h * scale))))
    ok, jpeg = cv2.imencode(".jpg", image, [cv2.IMWRITE_JPEG_QUALITY, 55])
    if not ok:
        return None
    return replace(frame, jpeg_bytes=jpeg.tobytes(), width=image.shape[1], height=image.shape[0])


@router.websocket("/ws/preview/{table_id}")
async def preview_websocket(websocket: WebSocket, table_id: str) -> None:
    """Viewer signaling and JPEG fallback. Never replay SDP or frames as game events."""
    settings = getattr(websocket.app.state, "settings", None) or get_settings()
    if not _origin_is_allowed(websocket, settings):
        await websocket.close(code=1008)
        return
    user_id, room, code, reason = await asyncio.to_thread(_authenticate_ws, websocket, table_id, settings)
    if code or not user_id or not room:
        await websocket.close(code=code or 4401, reason=reason or "Unauthorized.")
        return

    hub = get_camera_hub()
    slot = hub.subscribe_preview(room, websocket)
    last_join = -10.0

    async def send_latest() -> None:
        while True:
            frame = await slot.get()
            async with slot.send_lock:
                if not slot.direct and slot.unconfirmed < 2:
                    if slot.require_receipt:
                        slot.unconfirmed += 1
                    await websocket.send_bytes(frame.jpeg_bytes)

    sender = None
    try:
        await websocket.accept()
        sender = asyncio.create_task(send_latest())
        while True:
            message = await websocket.receive()
            if message["type"] == "websocket.disconnect":
                break
            raw = message.get("text")
            if not raw or len(raw) > 65536:
                continue
            try:
                data = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(data, dict):
                continue
            kind = data.get("type")
            camera = hub.get_connection(room)
            if kind == "PREVIEW_ACK":
                slot.unconfirmed = max(0, slot.unconfirmed - 1)
            elif kind == "RTC_LIVE":
                slot.direct = True
            elif kind == "RTC_JOIN" and time.monotonic() - last_join >= 2:
                last_join = time.monotonic()
                slot.adaptive = True
                slot.direct = False
                if camera:
                    await camera.send_json({"type": kind, "viewer": slot.id})
            elif kind == "RTC_ANSWER" and camera and isinstance(data.get("sdp"), str):
                await camera.send_json({"type": kind, "viewer": slot.id, "sdp": data["sdp"]})
    finally:
        hub.unsubscribe_preview(room, slot)
        camera = hub.get_connection(room)
        if sender:
            sender.cancel()
        try:
            if camera and last_join >= 0:
                await camera.send_json({"type": "RTC_LEAVE", "viewer": slot.id})
        finally:
            if sender:
                await asyncio.gather(sender, return_exceptions=True)


@router.websocket("/ws/camera/{table_id}")
async def camera_websocket(websocket: WebSocket, table_id: str) -> None:
    settings = get_settings()
    app_settings = getattr(websocket.app.state, "settings", None)
    if isinstance(app_settings, Settings):
        settings = app_settings

    if not _origin_is_allowed(websocket, settings):
        await websocket.close(code=1008, reason="Origin not allowed.")
        return

    pairing_id, device_label, close_code, close_reason = _authenticate_camera_ws(websocket, table_id)
    if close_code is not None or pairing_id is None:
        await websocket.close(code=close_code or 4401, reason=close_reason or "Unauthorized.")
        return

    await websocket.accept()
    loop = asyncio.get_running_loop()
    hub = get_camera_hub()
    hub.bind_loop(loop)
    bus = get_event_bus(settings)
    bus.bind_loop(loop)

    cal_payload, initial_target_fps = _load_camera_calibration_payload(table_id)
    conn = CameraConnection(
        table_id=table_id,
        pairing_id=pairing_id,
        websocket=websocket,
        device_label=device_label or "Companion Phone",
        target_fps=initial_target_fps,
        last_db_seen_at=time.monotonic(),
    )
    await hub.register(conn)

    # Push initial zone outlines & adaptive FPS to the phone immediately.
    await conn.send_json({"type": "CALIBRATION_UPDATE", **cal_payload})
    await bus.publish(table_id, "PHONE_STATUS", conn.to_status_payload())

    relay_interval_s = settings.camera_preview_relay_interval_ms / 1000.0

    vision = VisionSession()

    async def _frame_worker() -> None:
        context = None
        next_preview = 0.0
        revision, refresh_at = -1, 0.0
        try:
            while True:
                pending = await conn.slot.get()
                started = time.monotonic()
                if conn.closed_by_revoke or hub.get_connection(table_id) is not conn:
                    return
                if (context is None or revision != bus.camera_revision(table_id)
                        or time.monotonic() >= refresh_at or time.time() >= context[0]["validUntil"]):
                    revision = bus.camera_revision(table_id)
                    refresh_at = time.monotonic() + 0.85
                    context = await asyncio.to_thread(_load_camera_calibration_payload, table_id, True, conn.pairing_id)
                    pending = conn.slot.freshest(pending)
                if context is None:
                    conn.closed_by_revoke = True
                    try:
                        await websocket.close(code=4401, reason="Pairing revoked by host.")
                    except Exception:
                        pass
                    return

                cal_data, target_fps = context
                conn.target_fps = target_fps

                scan_start = time.monotonic()
                try:
                    result, events = await asyncio.to_thread(vision.live, pending, conn, cal_data)
                except Exception:
                    logger.exception("Vision frame failed for %s", table_id)
                    await conn.send_json({"type":"ERROR","message":"Frame analysis failed"})
                    continue
                elapsed = time.monotonic()
                committed = any(kind == "CARD_COMMITTED" for kind, _ in events)
                conn.verification_timing = {
                    "contextMs": round((scan_start-started)*1000),
                    "scanMs": round(result.inference_ms),
                    "otherMs": max(0, round((elapsed-scan_start)*1000-result.inference_ms)),
                    "lastCommitMs": (round((elapsed-pending.received_at)*1000) if committed
                                     else conn.verification_timing.get("lastCommitMs")),
                }
                diagnostics = {"mountShiftWarning":result.shifted, "warnings":result.warnings,
                               "zoneQuality":result.stats, "modelAvailable":available()}
                for kind, data in events:
                    if kind != "VISION_OVERLAY":
                        context = None
                    await bus.publish(table_id, kind, data)
                conn.slot.processed_count += 1
                conn.inference_ms = result.inference_ms
                conn.glare_zones = result.glare_zones
                conn.blur_score = result.blur_score
                conn.last_frame_seq = pending.frame_seq
                conn.orientation_deg = pending.orientation_deg
                conn.width = result.width or pending.width
                conn.height = result.height or pending.height
                conn.paused = False

                now_mono = time.monotonic()
                now_ms = epoch_ms()
                conn.record_frame_timing(now=now_mono, client_ts=pending.client_ts)

                hub.store_latest_frame(
                    table_id,
                    StoredLatestFrame(
                        jpeg_bytes=pending.jpeg_bytes,
                        frame_seq=pending.frame_seq,
                        width=conn.width,
                        height=conn.height,
                        orientation_deg=conn.orientation_deg,
                        captured_at_ms=now_ms,
                        inference_ms=result.inference_ms,
                        glare_zones=result.glare_zones,
                        blur_score=result.blur_score,
                    ),
                )

                await conn.send_json(
                    {
                        "type": "FRAME_ACK",
                        **diagnostics,
                        "previewFps": 30 if hub.has_viewers(table_id) else 0,
                        "frameSeq": pending.frame_seq,
                        "inferenceMs": result.inference_ms,
                        "targetFps": target_fps,
                        "glareZones": result.glare_zones,
                        "blurScore": result.blur_score,
                        "width": conn.width,
                        "height": conn.height,
                        "droppedFrames": conn.slot.dropped_count,
                        "serverTs": now_ms,
                    }
                )

                # Fallback shares AI samples. A slow viewer never increases camera
                # uploads or queues old pictures behind the game controls.
                if now_mono >= next_preview and result.image is not None:
                    viewers = hub.fallback_viewers(table_id)
                    if viewers:
                        next_preview = now_mono + (0.115 if len(viewers) <= 2 else 0.24)
                        preview = await asyncio.to_thread(_small_preview, result.image, pending, len(viewers))
                        if preview and hub.get_connection(table_id) is conn:
                            for viewer in viewers:
                                if not viewer.direct:
                                    viewer.put(preview)

                # Calibration clients still need full-resolution samples.
                if (
                    conn.last_preview_relay_at == 0.0
                    or (now_mono - conn.last_preview_relay_at) >= relay_interval_s
                ):
                    conn.last_preview_relay_at = now_mono
                    b64 = base64.b64encode(pending.jpeg_bytes).decode("ascii")
                    await bus.publish(
                        table_id,
                        "PHONE_FRAME",
                        {
                            "frameSeq": pending.frame_seq,
                            "width": conn.width,
                            "height": conn.height,
                            "orientationDeg": conn.orientation_deg,
                            "inferenceMs": result.inference_ms,
                            "targetFps": target_fps,
                            "glareZones": result.glare_zones,
                            "blurScore": result.blur_score,
                            "fps": conn.fps,
                            "rttMs": conn.rtt_ms,
                            **diagnostics,
                            "dataUrl": f"data:image/jpeg;base64,{b64}",
                        },
                    )

                if conn.last_status_relay_at == 0.0 or (now_mono - conn.last_status_relay_at) >= 1.0:
                    conn.last_status_relay_at = now_mono
                    await bus.publish(table_id, "PHONE_STATUS", conn.to_status_payload())

                if (now_mono - conn.last_db_seen_at) >= 10.0:
                    conn.last_db_seen_at = now_mono
                    still_active = await asyncio.to_thread(_touch_pairing_last_seen, conn.pairing_id)
                    if not still_active:
                        conn.closed_by_revoke = True
                        try:
                            await websocket.close(code=4401, reason="Pairing revoked.")
                        except Exception:
                            pass
                        return
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.debug("Camera frame worker ended for table %s: %s", table_id, exc)

    worker_task = asyncio.create_task(_frame_worker())
    next_sample_at = 0.0
    pending_header: dict | None = None

    try:
        while True:
            message = await websocket.receive()
            if message.get("type") == "websocket.disconnect":
                break

            text_data = message.get("text")
            if text_data is not None:
                try:
                    parsed = json.loads(text_data)
                except Exception:
                    continue
                if not isinstance(parsed, dict):
                    continue
                msg_type = parsed.get("type")
                if msg_type == "RTC_OFFER":
                    viewer = hub.find_viewer(conn, parsed.get("viewer"))
                    sdp = parsed.get("sdp")
                    if viewer and isinstance(sdp, str) and len(sdp) <= 64000:
                        try:
                            async with viewer.send_lock:
                                await viewer.socket.send_json({"type": "RTC_OFFER", "sdp": sdp})
                        except (RuntimeError, WebSocketDisconnect, OSError):
                            pass  # The viewer left during negotiation.
                    continue
                if msg_type == "PING":
                    client_ts = parsed.get("clientTs")
                    if isinstance(client_ts, (int, float)) and client_ts > 0:
                        rtt = int(round(time.time() * 1000 - client_ts))
                        if 0 <= rtt <= 15_000:
                            conn.rtt_ms = rtt
                    await conn.send_json(
                        {
                            "type": "PONG",
                            "clientTs": client_ts,
                            "serverTs": epoch_ms(),
                            "targetFps": conn.target_fps,
                        }
                    )
                    continue
                if msg_type == "STATUS":
                    if isinstance(parsed.get("orientationDeg"), (int, float)):
                        conn.orientation_deg = int(parsed["orientationDeg"]) % 360
                    if isinstance(parsed.get("paused"), bool):
                        conn.paused = parsed["paused"]
                        if conn.paused:
                            conn.fps = 0.0
                    if isinstance(parsed.get("rttMs"), (int, float)) and 0 <= parsed["rttMs"] <= 15_000:
                        conn.rtt_ms = int(round(parsed["rttMs"]))
                    if isinstance(parsed.get("deviceLabel"), str) and parsed["deviceLabel"].strip():
                        conn.device_label = parsed["deviceLabel"].strip()[:120]
                    await bus.publish(table_id, "PHONE_STATUS", conn.to_status_payload())
                    continue
                # Otherwise treat JSON text message as lightweight frame header preceding binary JPEG.
                pending_header = parsed
                continue

            raw_bytes = message.get("bytes")
            if raw_bytes is None:
                continue
            if len(raw_bytes) > settings.camera_max_frame_bytes:
                await conn.send_json(
                    {
                        "type": "ERROR",
                        "code": "FRAME_TOO_LARGE",
                        "message": f"Frame exceeded {settings.camera_max_frame_bytes} bytes.",
                    }
                )
                pending_header = None
                continue

            header, jpeg_bytes = _unpack_camera_binary_frame(raw_bytes, pending_header)
            pending_header = None
            if not jpeg_bytes:
                continue

            frame_seq = int(header.get("frameSeq", conn.last_frame_seq + 1))
            width = int(header["width"]) if isinstance(header.get("width"), (int, float)) else None
            height = int(header["height"]) if isinstance(header.get("height"), (int, float)) else None
            orientation_deg = (
                int(header["orientationDeg"]) % 360
                if isinstance(header.get("orientationDeg"), (int, float))
                else conn.orientation_deg
            )
            client_ts = (
                int(header["clientTs"])
                if isinstance(header.get("clientTs"), (int, float))
                else None
            )

            frame = PendingCameraFrame(
                frame_seq=frame_seq,
                width=width,
                height=height,
                orientation_deg=orientation_deg,
                client_ts=client_ts,
                received_at=time.monotonic(),
                jpeg_bytes=jpeg_bytes,
            )
            if header.get("livePreview") is True:
                if not jpeg_bytes.startswith(b"\xff\xd8"):
                    continue
                hub.relay_preview(conn, frame)
                now = frame.received_at
                if now < next_sample_at:
                    continue
                period = 1.0 / max(1, conn.target_fps)
                next_sample_at = next_sample_at + period if now - next_sample_at < period else now + period
            conn.slot.put(frame)
    except WebSocketDisconnect:
        pass
    except Exception as exc:
        logger.debug("Camera WS error on table %s: %s", table_id, exc)
    finally:
        worker_task.cancel()
        try:
            await worker_task
        except asyncio.CancelledError:
            pass
        hub.unregister(conn)
        await asyncio.to_thread(flush_metrics, table_id)
        if not conn.closed_by_revoke:
            await bus.publish(
                table_id,
                "PHONE_STATUS",
                {
                    "connected": False,
                    "mode": "DISCONNECTED",
                    "label": f"{conn.device_label} disconnected",
                    "pairingId": conn.pairing_id,
                    "deviceLabel": conn.device_label,
                    "fps": 0.0,
                    "rttMs": None,
                    "orientationDeg": conn.orientation_deg,
                    "glareZones": [],
                    "blurScore": None,
                },
            )


@router.websocket("/ws/vision-test/{table_id}")
async def vision_test(websocket: WebSocket, table_id: str) -> None:
    """Host-only media sandbox. One JPEG per reply. No writes or game events."""
    settings = websocket.app.state.settings
    if not settings.enable_simulator or not _origin_is_allowed(websocket,settings):
        await websocket.close(code=1008)
        return
    user_id, room, code, _ = await asyncio.to_thread(_authenticate_ws, websocket, table_id, settings)
    with get_session_factory()() as db:
        if code or not room or not can_deal(db.get(BlackjackTable,room), db.get(User,user_id)):
            await websocket.close(code=4403)
            return
    await websocket.accept()
    cal,_ = await asyncio.to_thread(_load_camera_calibration_payload,room)
    session = VisionSession()
    comparison = None
    if websocket.query_params.get("compare") == "1":
        path = comparison_path(settings)
        if path is None or not available():
            await websocket.close(code=1008, reason="Both models must be available.")
            return
        try:
            comparison = await asyncio.to_thread(MediaComparison, path)
        except Exception:
            logger.exception("Could not load comparison detector")
            await websocket.close(code=1011, reason="Comparison unavailable.")
            return
    zones = {z["zone_id"] for z in cal["zones"]}
    try:
        for index in range(2400):
            packet = await websocket.receive()
            if packet["type"] == "websocket.disconnect":
                return
            jpeg = packet.get("bytes")
            if not jpeg:
                await websocket.close(code=1003)
                return
            if len(jpeg)>settings.camera_max_frame_bytes:
                await websocket.close(code=1009)
                return
            result,tracks = await asyncio.to_thread(session.analyze,jpeg,cal,index/8,
                                                     "INITIAL_DEAL",zones,"dry-run")
            response = {
                "tracks": tracks, "warnings": result.warnings, "model": available(),
                "inferenceMs": result.inference_ms, "valid": result.format_valid,
            }
            if comparison and result.image is not None:
                response["comparison"] = await asyncio.to_thread(
                    comparison.analyze, result.image, cal, index / 8, zones
                )
            await websocket.send_json(response)
    except WebSocketDisconnect:
        pass

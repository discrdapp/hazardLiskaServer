"""Camera pairing lifecycle, least-privilege overlay read, and latest preview frame routes."""

from __future__ import annotations

import hmac
import secrets
from datetime import timedelta
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.orm import Session

from app.api.deps import (
    ensure_utc,
    get_camera_pairing_for_table,
    get_current_user,
    get_owned_table,
)
from app.core.config import Settings, get_settings
from app.core.security import hash_token_sha256
from app.db.models import BlackjackTable, CameraPairing, TableZone, User, utcnow
from app.db.session import get_db
from app.schemas.api import (
    CameraOverlayResponse,
    CameraPairingActiveResponse,
    CameraPairingClaimRequest,
    CameraPairingClaimResponse,
    CameraPairingCreateRequest,
    CameraPairingCreateResponse,
    CameraPairingRevokeResponse,
    CameraPairingSummary,
    ZoneCalibrationSchema,
)
from app.services.camera_hub import clone_default_zones, get_camera_hub, target_fps_for_fsm
from app.services.event_bus import get_event_bus
from app.services.game_service import get_latest_round, write_audit_log

router = APIRouter(tags=["camera"])

_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"


def _generate_unique_pairing_code(db: Session, length: int = 6) -> str:
    for _ in range(32):
        candidate = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(length))
        exists = db.execute(
            select(CameraPairing.id).where(CameraPairing.pairing_code == candidate)
        ).scalar_one_or_none()
        if exists is None:
            return candidate
    raise HTTPException(
        status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
        detail="Unable to allocate a unique pairing code.",
    )


def _derive_ws_base(public_base_url: str) -> str:
    base = public_base_url.rstrip("/")
    if base.startswith("https://"):
        return "wss://" + base[len("https://") :]
    if base.startswith("http://"):
        return "ws://" + base[len("http://") :]
    return base


def _client_ip(request: Request) -> str:
    forwarded = request.headers.get("x-forwarded-for")
    if forwarded:
        first = forwarded.split(",", 1)[0].strip()
        if first:
            return first
    if request.client and request.client.host:
        return request.client.host
    return "unknown"


def _to_summary(row: CameraPairing) -> CameraPairingSummary:
    return CameraPairingSummary(
        pairingId=row.id,
        tableId=row.table_id,
        pairingCode=row.pairing_code,
        status=row.status,
        deviceLabel=row.device_label,
        expiresAt=ensure_utc(row.expires_at) or row.expires_at,
        sessionExpiresAt=ensure_utc(row.session_expires_at),
        lastSeenAt=ensure_utc(row.last_seen_at),
        createdAt=ensure_utc(row.created_at) or row.created_at,
    )


def load_table_zones(db: Session, table_id: str) -> list[ZoneCalibrationSchema]:
    rows = db.execute(
        select(TableZone).where(TableZone.table_id == table_id).order_by(TableZone.zone_id.asc())
    ).scalars().all()
    if not rows:
        return [ZoneCalibrationSchema.model_validate(z) for z in clone_default_zones()]
    return [
        ZoneCalibrationSchema(
            zone_id=r.zone_id,
            polygon_norm=r.polygon_norm_json,
            homography=r.homography_json,
            rotation_deg=r.rotation_deg,  # type: ignore[arg-type]
            mirror_x=r.mirror_x,
            mirror_y=r.mirror_y,
        )
        for r in rows
    ]


def _current_target_fps(db: Session, table_id: str) -> int:
    latest_round = get_latest_round(db, table_id)
    return target_fps_for_fsm(latest_round.fsm_state if latest_round else None)


@router.post(
    "/tables/{table_id}/camera-pairings",
    response_model=CameraPairingCreateResponse,
    status_code=status.HTTP_201_CREATED,
)
def create_camera_pairing(
    payload: CameraPairingCreateRequest | None = None,
    table: BlackjackTable = Depends(get_owned_table),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> CameraPairingCreateResponse:
    now = utcnow()
    # Invalidate older unclaimed PENDING codes for this table so refreshing QR rotates cleanly.
    stale_pending = db.execute(
        select(CameraPairing).where(
            CameraPairing.table_id == table.id,
            CameraPairing.status == "PENDING",
        )
    ).scalars().all()
    for old in stale_pending:
        old.status = "REVOKED"

    pairing_code = _generate_unique_pairing_code(db, length=6)
    pairing_token = secrets.token_urlsafe(32)
    token_hash = hash_token_sha256(pairing_token)
    expires_at = now + timedelta(minutes=settings.camera_pairing_ttl_minutes)

    pairing = CameraPairing(
        table_id=table.id,
        pairing_code=pairing_code,
        token_hash=token_hash,
        session_token_hash=None,
        device_label=(payload.deviceLabel.strip() if payload and payload.deviceLabel else None),
        status="PENDING",
        expires_at=expires_at,
        session_expires_at=None,
        last_seen_at=None,
        created_at=now,
    )
    db.add(pairing)
    db.flush()

    write_audit_log(
        db,
        table_id=table.id,
        actor_user_id=current_user.id,
        action="CAMERA_PAIRING_CREATED",
        before_json=None,
        after_json={
            "pairing_id": pairing.id,
            "pairing_code": pairing_code,
            "expires_at": expires_at.isoformat(),
        },
    )
    db.commit()

    base = settings.public_base_url.rstrip("/")
    pairing_url = f"{base}/camera?code={quote(pairing_code)}&token={quote(pairing_token)}"
    return CameraPairingCreateResponse(
        pairingId=pairing.id,
        pairingCode=pairing_code,
        pairingUrl=pairing_url,
        expiresAt=expires_at,
    )


@router.get(
    "/tables/{table_id}/camera-pairings/active",
    response_model=CameraPairingActiveResponse,
)
def get_active_camera_pairing(
    table: BlackjackTable = Depends(get_owned_table),
    db: Session = Depends(get_db),
) -> CameraPairingActiveResponse:
    now = utcnow()
    rows = db.execute(
        select(CameraPairing)
        .where(
            CameraPairing.table_id == table.id,
            CameraPairing.status.in_(("ACTIVE", "PENDING")),
        )
        .order_by(CameraPairing.created_at.desc())
    ).scalars().all()

    active_row: CameraPairing | None = None
    pending_row: CameraPairing | None = None
    for row in rows:
        if row.status == "ACTIVE" and active_row is None:
            exp = ensure_utc(row.session_expires_at or row.expires_at)
            if exp and exp > now:
                active_row = row
        elif row.status == "PENDING" and pending_row is None:
            exp = ensure_utc(row.expires_at)
            if exp and exp > now:
                pending_row = row

    phone_status = get_camera_hub().get_phone_status(table.id)
    return CameraPairingActiveResponse(
        active=_to_summary(active_row) if active_row is not None else None,
        pending=_to_summary(pending_row) if pending_row is not None else None,
        phoneStatus=phone_status,
    )


@router.delete(
    "/tables/{table_id}/camera-pairings/{pairing_id}",
    response_model=CameraPairingRevokeResponse,
)
def revoke_camera_pairing(
    pairing_id: str,
    table: BlackjackTable = Depends(get_owned_table),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> CameraPairingRevokeResponse:
    pairing = db.execute(
        select(CameraPairing).where(
            CameraPairing.id == pairing_id,
            CameraPairing.table_id == table.id,
        )
    ).scalar_one_or_none()
    if pairing is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Camera pairing not found.",
        )

    before_status = pairing.status
    pairing.status = "REVOKED"
    write_audit_log(
        db,
        table_id=table.id,
        actor_user_id=current_user.id,
        action="CAMERA_PAIRING_REVOKED",
        before_json={"pairing_id": pairing.id, "status": before_status},
        after_json={"pairing_id": pairing.id, "status": "REVOKED"},
    )
    db.commit()

    hub = get_camera_hub()
    ws_closed = hub.revoke_pairing_sync(table.id, pairing.id)
    hub.clear_latest_frame(table.id)

    get_event_bus().publish_sync(
        table.id,
        "PHONE_STATUS",
        {
            "connected": False,
            "mode": "DISCONNECTED",
            "label": "Phone disconnected by host",
            "pairingId": pairing.id,
            "fps": 0.0,
            "rttMs": None,
            "orientationDeg": 0,
            "glareZones": [],
            "blurScore": None,
        },
    )
    return CameraPairingRevokeResponse(
        pairingId=pairing.id,
        status="REVOKED",
        wsClosed=ws_closed,
    )


@router.post(
    "/camera-pairings/claim",
    response_model=CameraPairingClaimResponse,
)
def claim_camera_pairing(
    payload: CameraPairingClaimRequest,
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> CameraPairingClaimResponse:
    hub = get_camera_hub()
    if settings.hazard_identity_url and request.cookies.get("token"):
        from app.core.dealer import confirmed_admin
        if not confirmed_admin(settings, request.cookies["token"], None):
            raise HTTPException(status_code=403, detail="Only administrators can pair a camera while signed in.")
    ip_key = _client_ip(request)
    allowed, retry_after = hub.claim_limiter.allow(ip_key, settings.camera_claim_rate_limit_per_min)
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_429_TOO_MANY_REQUESTS,
            detail="Too many pairing attempts. Please wait and try again.",
            headers={"Retry-After": str(retry_after)},
        )

    now = utcnow()
    raw_token = payload.pairingToken.strip() if payload.pairingToken else None
    norm_code = payload.pairingCode.strip().upper().replace(" ", "") if payload.pairingCode else None

    pairing: CameraPairing | None = None
    if raw_token:
        token_hash = hash_token_sha256(raw_token)
        pairing = db.execute(
            select(CameraPairing).where(CameraPairing.token_hash == token_hash)
        ).scalar_one_or_none()
        if pairing is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid pairing token.",
            )
        if norm_code and not hmac.compare_digest(pairing.pairing_code.upper(), norm_code):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Pairing code does not match token.",
            )
    elif norm_code:
        pairing = db.execute(
            select(CameraPairing).where(CameraPairing.pairing_code == norm_code)
        ).scalar_one_or_none()
        if pairing is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid pairing code.",
            )

    assert pairing is not None
    if pairing.status == "REVOKED":
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="This pairing link has been revoked.",
        )
    if pairing.status == "ACTIVE":
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="This pairing code has already been claimed. Generate a new QR code.",
        )
    exp = ensure_utc(pairing.expires_at)
    if exp is None or exp <= now:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="This pairing code has expired. Generate a new QR code.",
        )

    table = db.execute(
        select(BlackjackTable).where(BlackjackTable.id == pairing.table_id)
    ).scalar_one_or_none()
    if table is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Paired table no longer exists.",
        )

    # Revoke any older active pairing on the same table so only one camera owns the slot cleanly.
    older_actives = db.execute(
        select(CameraPairing).where(
            CameraPairing.table_id == table.id,
            CameraPairing.status == "ACTIVE",
            CameraPairing.id != pairing.id,
        )
    ).scalars().all()
    for old_active in older_actives:
        old_active.status = "REVOKED"
        hub.revoke_pairing_sync(table.id, old_active.id)

    camera_session_token = secrets.token_urlsafe(32)
    session_expires_at = now + timedelta(hours=settings.camera_session_ttl_hours)
    sanitized_label = (
        payload.deviceLabel.strip()[:120]
        if payload.deviceLabel and payload.deviceLabel.strip()
        else pairing.device_label or "Companion Phone"
    )

    pairing.status = "ACTIVE"
    pairing.session_token_hash = hash_token_sha256(camera_session_token)
    pairing.device_label = sanitized_label
    pairing.session_expires_at = session_expires_at
    pairing.last_seen_at = now

    write_audit_log(
        db,
        table_id=table.id,
        actor_user_id=None,
        action="CAMERA_PAIRING_CLAIMED",
        before_json={"pairing_id": pairing.id, "status": "PENDING"},
        after_json={
            "pairing_id": pairing.id,
            "status": "ACTIVE",
            "device_label": sanitized_label,
            "session_expires_at": session_expires_at.isoformat(),
        },
    )
    db.commit()

    zones = load_table_zones(db, table.id)
    target_fps = _current_target_fps(db, table.id)
    ws_url = f"{_derive_ws_base(settings.public_base_url)}/ws/camera/{table.id}"

    get_event_bus().publish_sync(
        table.id,
        "PHONE_STATUS",
        {
            "connected": False,
            "mode": "PAIRED",
            "label": f"{sanitized_label} paired — awaiting stream",
            "pairingId": pairing.id,
            "deviceLabel": sanitized_label,
            "fps": 0.0,
            "rttMs": None,
            "orientationDeg": 0,
            "glareZones": [],
            "blurScore": None,
        },
    )

    return CameraPairingClaimResponse(
        cameraSessionToken=camera_session_token,
        tableId=table.id,
        pairingId=pairing.id,
        tableName=table.name,
        zones=zones,
        thresholds=dict(table.thresholds_json or {}),
        wsUrl=ws_url,
        expiresAt=session_expires_at,
        targetFps=target_fps,
    )


@router.get(
    "/tables/{table_id}/camera-overlay",
    response_model=CameraOverlayResponse,
)
def get_camera_overlay(
    table_id: str,
    pairing: CameraPairing = Depends(get_camera_pairing_for_table),
    db: Session = Depends(get_db),
) -> CameraOverlayResponse:
    """Least-privilege endpoint allowing a paired camera session to read ONLY its table's overlay zones."""
    table = db.execute(
        select(BlackjackTable).where(BlackjackTable.id == pairing.table_id)
    ).scalar_one_or_none()
    if table is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Table not found.")
    return CameraOverlayResponse(
        tableId=table_id,
        zones=load_table_zones(db, table_id),
        thresholds=dict(table.thresholds_json or {}),
        targetFps=_current_target_fps(db, table_id),
    )


@router.get("/tables/{table_id}/camera-frame/latest")
def get_latest_camera_frame(
    table: BlackjackTable = Depends(get_owned_table),
) -> Response:
    """Return the latest in-memory JPEG frame from the paired phone (204 when none received yet)."""
    latest = get_camera_hub().get_latest_frame(table.id)
    if latest is None:
        return Response(status_code=status.HTTP_204_NO_CONTENT, headers={"Cache-Control": "no-store"})
    return Response(
        content=latest.jpeg_bytes,
        media_type="image/jpeg",
        headers={
            "Cache-Control": "no-store",
            "X-Frame-Seq": str(latest.frame_seq),
            "X-Frame-Width": str(latest.width or 0),
            "X-Frame-Height": str(latest.height or 0),
            "X-Orientation-Deg": str(latest.orientation_deg),
            "X-Captured-At-Ms": str(latest.captured_at_ms),
            "X-Inference-Ms": str(latest.inference_ms),
        },
    )

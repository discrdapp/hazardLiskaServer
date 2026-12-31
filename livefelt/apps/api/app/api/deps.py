"""FastAPI dependencies for authentication, table ownership, and least-privilege camera tokens."""

from __future__ import annotations

from datetime import datetime, timezone

from fastapi import Depends, HTTPException, Request, Response, status
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from app.core.config import Settings, get_settings
from app.core.dealer import confirmed_admin, can_deal, listed
from app.core.security import create_session_token, hash_token_sha256, verify_session_token
from app.db.models import BlackjackTable, CameraPairing, TableMember, TableSeat, User, utcnow
from app.db.session import get_db


def ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def extract_camera_token_from_request(request: Request) -> str | None:
    """Extract a camera session token from X-Camera-Session-Token, Bearer header, or query param."""
    hdr = request.headers.get("x-camera-session-token")
    if hdr and hdr.strip():
        return hdr.strip()
    auth_hdr = request.headers.get("authorization")
    if auth_hdr:
        parts = auth_hdr.strip().split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
            return parts[1].strip()
    q_token = request.query_params.get("sessionToken") or request.query_params.get("cameraSessionToken")
    if q_token and q_token.strip():
        return q_token.strip()
    return None


def _is_known_camera_token(db: Session, raw_token: str) -> bool:
    digest = hash_token_sha256(raw_token)
    found = db.execute(
        select(CameraPairing.id).where(
            or_(
                CameraPairing.session_token_hash == digest,
                CameraPairing.token_hash == digest,
            )
        )
    ).scalar_one_or_none()
    return found is not None


def set_session_cookie(response: Response, user: User, settings: Settings, *,
                       hazard_token: str | None = None, lifetime: int | None = None) -> None:
    ttl = min(lifetime or settings.session_ttl_hours * 3600, settings.session_ttl_hours * 3600)
    token = create_session_token(
        user_id=user.id,
        role=user.role,
        secret=settings.session_secret,
        ttl_seconds=ttl, hazard_token=hazard_token,
    )
    response.set_cookie(
        key=settings.session_cookie_name,
        value=token,
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
        max_age=ttl,
        path="/",
    )


def clear_session_cookie(response: Response, settings: Settings) -> None:
    response.delete_cookie(
        key=settings.session_cookie_name,
        path="/",
        httponly=True,
        samesite="lax",
        secure=settings.cookie_secure,
    )


def get_current_user(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> User:
    # Least-privilege hard boundary: camera session tokens MUST return 403 on all user/host routes.
    if request.headers.get("x-camera-session-token") or request.query_params.get(
        "sessionToken"
    ) or request.query_params.get("cameraSessionToken"):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Camera session tokens are restricted to frame upload and calibration overlay reads.",
        )
    auth_hdr = request.headers.get("authorization")
    if auth_hdr:
        parts = auth_hdr.strip().split(" ", 1)
        if len(parts) == 2 and parts[0].lower() == "bearer" and parts[1].strip():
            bearer = parts[1].strip()
            if _is_known_camera_token(db, bearer):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Camera session tokens cannot access player, wallet, rule, or table endpoints.",
                )

    token = request.cookies.get(settings.session_cookie_name)
    if not token:
        if auth_hdr:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Bearer tokens are not authorized for host/player endpoints.",
            )
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
        )
    if _is_known_camera_token(db, token):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Camera session tokens cannot access player, wallet, rule, or table endpoints.",
        )

    payload = verify_session_token(token, secret=settings.session_secret, hazard_token=request.cookies.get("token"))
    if payload is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or expired session.",
        )
    user = db.execute(select(User).where(User.id == payload["sub"])).scalar_one_or_none()
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Session user no longer exists.",
        )
    if settings.hazard_identity_url:
        if not payload.get("hazard"):
            raise HTTPException(403, "HazardLiska account required.")
        user._integrated = True
        if user.role == "ADMIN" and not confirmed_admin(settings, request.cookies.get("token"), user.id):
            raise HTTPException(403, "Administrator access could not be verified.")
    return user


def user_can_access_table(
    db: Session,
    table: BlackjackTable,
    user: User,
    invite_code: str | None = None,
) -> bool:
    if table.status == "ARCHIVED":
        return False
    if listed(table) or table.owner_id == user.id or user.role == "ADMIN":
        return True
    if invite_code and table.invite_code and invite_code.strip().upper() == table.invite_code.upper():
        return True
    seated = db.execute(
        select(TableSeat.id).where(
            TableSeat.table_id == table.id,
            TableSeat.occupant_user_id == user.id,
        ).limit(1)
    ).scalar_one_or_none()
    if seated is not None:
        return True
    member = db.execute(
        select(TableMember.id).where(
            TableMember.table_id == table.id,
            TableMember.user_id == user.id,
        )
    ).scalar_one_or_none()
    return member is not None


def get_accessible_table(
    table_id: str,
    request: Request,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> BlackjackTable:
    table = db.execute(
        select(BlackjackTable).where(BlackjackTable.id == table_id)
    ).scalar_one_or_none()
    if table is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Table not found.")
    invite = request.query_params.get("invite") or request.headers.get("x-invite-code")
    if table.status == "ARCHIVED" and request.method == "GET" and current_user.role == "ADMIN":
        return table
    if not user_can_access_table(db, table, current_user, invite_code=invite):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have access to this table. Use a valid invite link.",
        )
    return table


def get_owned_table(
    request: Request,
    table_id: str,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> BlackjackTable:
    table = db.execute(
        select(BlackjackTable).where(BlackjackTable.id == table_id)
    ).scalar_one_or_none()
    if table is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Table not found.")
    if table.status == "ARCHIVED" and not (
        current_user.role == "ADMIN" and request.method == "GET" and request.url.path.endswith("/history")
    ):
        raise HTTPException(404, "Table archived.")
    if not can_deal(table, current_user):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="You do not have access to this table.",
        )
    return table


def get_camera_pairing_for_table(
    table_id: str,
    request: Request,
    db: Session = Depends(get_db),
) -> CameraPairing:
    """Validate least-privilege cameraSessionToken scoped strictly to one tableId."""
    raw_token = extract_camera_token_from_request(request)
    if not raw_token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Camera session token required.",
        )
    digest = hash_token_sha256(raw_token)
    pairing = db.execute(
        select(CameraPairing).where(CameraPairing.session_token_hash == digest)
    ).scalar_one_or_none()
    if pairing is None or pairing.status != "ACTIVE":
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid or revoked camera session token.",
        )
    expiry = ensure_utc(pairing.session_expires_at or pairing.expires_at)
    if expiry is None or expiry <= utcnow():
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Camera session token has expired.",
        )
    if pairing.table_id != table_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Camera session token is not authorized for this table.",
        )
    return pairing

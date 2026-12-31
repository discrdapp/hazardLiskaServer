"""Authentication endpoints (guest session, register, login, logout, me)."""

from __future__ import annotations

import time
import re
import uuid
import httpx

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from app.services.shared_wallet import available
from app.api.deps import clear_session_cookie, get_current_user, set_session_cookie
from app.core.config import Settings, get_settings
from app.core.security import hash_password, verify_password, verify_session_token
from app.db.models import BankrollLedger, User, Wallet
from app.db.session import get_db
from app.schemas.api import GuestAuthRequest, LoginRequest, RegisterRequest, UserProfileResponse

router = APIRouter(prefix="/auth", tags=["auth"])


def _to_profile(user: User, chip_balance: int) -> UserProfileResponse:
    return UserProfileResponse(
        id=user.id,
        display_name=user.display_name,
        role=user.role,
        email=user.email,
        chip_balance=chip_balance,
        created_at=user.created_at,
    )


@router.post("/guest", response_model=UserProfileResponse, status_code=status.HTTP_201_CREATED)
def guest_auth(
    response: Response,
    payload: GuestAuthRequest | None = None,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> UserProfileResponse:
    if settings.wallet_service_url:
        raise HTTPException(403, "Use your HazardLiska account.")
    display_name = (payload.display_name if payload is not None else "Guest Player").strip() or "Guest Player"
    initial_chips = settings.default_faucet_chips
    user = User(display_name=display_name, role="PLAYER", email=None, password_hash=None)
    db.add(user)
    db.flush()

    wallet = Wallet(user_id=user.id, chip_balance=initial_chips)
    db.add(wallet)
    db.add(
        BankrollLedger(
            user_id=user.id,
            round_id=None,
            delta_amount=initial_chips,
            balance_after=initial_chips,
            reason="FAUCET_RESET",
        )
    )
    db.commit()
    db.refresh(user)

    set_session_cookie(response, user, settings)
    return _to_profile(user, initial_chips)


@router.post("/register", response_model=UserProfileResponse, status_code=status.HTTP_201_CREATED)
def register(
    payload: RegisterRequest,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> UserProfileResponse:
    if settings.wallet_service_url:
        raise HTTPException(403, "Use your HazardLiska account.")
    existing = db.execute(select(User.id).where(User.email == payload.email)).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists.",
        )

    initial_chips = settings.default_faucet_chips
    user = User(
        display_name=payload.display_name.strip(),
        role="PLAYER",
        email=payload.email,
        password_hash=hash_password(payload.password),
    )
    db.add(user)
    try:
        db.flush()
    except IntegrityError as exc:
        db.rollback()
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="An account with this email already exists.",
        ) from exc

    db.add(Wallet(user_id=user.id, chip_balance=initial_chips))
    db.add(
        BankrollLedger(
            user_id=user.id,
            round_id=None,
            delta_amount=initial_chips,
            balance_after=initial_chips,
            reason="FAUCET_RESET",
        )
    )
    db.commit()
    db.refresh(user)

    set_session_cookie(response, user, settings)
    return _to_profile(user, initial_chips)


@router.post("/login", response_model=UserProfileResponse)
def login(
    payload: LoginRequest,
    response: Response,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> UserProfileResponse:
    if settings.wallet_service_url:
        raise HTTPException(403, "Use your HazardLiska account.")
    user = db.execute(select(User).where(User.email == payload.email)).scalar_one_or_none()
    if user is None or not user.password_hash or not verify_password(payload.password, user.password_hash):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid email or password.",
        )

    balance = db.execute(
        select(Wallet.chip_balance).where(Wallet.user_id == user.id)
    ).scalar_one_or_none() or 0

    set_session_cookie(response, user, settings)
    return _to_profile(user, int(balance))


@router.post("/logout")
def logout(
    response: Response,
    settings: Settings = Depends(get_settings),
) -> dict[str, str]:
    clear_session_cookie(response, settings)
    return {"status": "logged_out"}


me_router = APIRouter(tags=["auth"])


@router.get("/session")
def get_session_status(
    request: Request,
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> dict[str, object]:
    """Non-401 session probe for initial frontend lobby hydration."""
    token = request.cookies.get(settings.session_cookie_name)
    if not token:
        return {"authenticated": False, "user": None}
    payload = verify_session_token(token, secret=settings.session_secret, hazard_token=request.cookies.get("token"))
    if payload is None:
        return {"authenticated": False, "user": None}
    user = db.execute(select(User).where(User.id == payload["sub"])).scalar_one_or_none()
    if user is None:
        return {"authenticated": False, "user": None}
    balance = db.execute(
        select(Wallet.chip_balance).where(Wallet.user_id == user.id)
    ).scalar_one_or_none() or 0
    if user.hazard_id:
        balance = available(user.hazard_id)
    return {"authenticated": True, "user": _to_profile(user, int(balance)).model_dump(mode="json")}


@me_router.get("/me", response_model=UserProfileResponse)
def get_me(
    current_user: User = Depends(get_current_user),
    db: Session = Depends(get_db),
) -> UserProfileResponse:
    balance = db.execute(
        select(Wallet.chip_balance).where(Wallet.user_id == current_user.id)
    ).scalar_one_or_none() or 0
    return _to_profile(current_user, available(current_user.hazard_id) if current_user.hazard_id else int(balance))


@router.post("/hazard", response_model=UserProfileResponse)
def hazard_login(request: Request, response: Response, db: Session = Depends(get_db),
                 settings: Settings = Depends(get_settings)) -> UserProfileResponse:
    token = request.cookies.get("token")
    if not token or not re.fullmatch(r"[a-zA-Z0-9_.-]{1,4096}", token):
        raise HTTPException(401, "Please sign in again.")
    if not settings.hazard_identity_url:
        raise HTTPException(503, "Account service is not configured.")
    try:
        result = httpx.post(settings.hazard_identity_url, headers={"Authorization": "Bearer " + token},
                            timeout=4, follow_redirects=False, trust_env=False)
        if result.status_code in (401, 403):
            raise HTTPException(401, "Please sign in again.")
        result.raise_for_status()
        data = result.json()
        if not re.fullmatch(r"[a-f0-9]{24}", data["id"]) or not isinstance(data["name"], str):
            raise ValueError()
        name = data["name"].strip()[:80] or "Player"
        ttl = int(data["expires"]) - int(time.time())
        if ttl <= 0:
            raise HTTPException(401, "Please sign in again.")
    except (httpx.HTTPError, ValueError, TypeError, KeyError):
        raise HTTPException(503, "HazardLiska is unavailable.") from None

    # Permanent mapping by Mongo account ID. Neither nickname nor email identifies a player.
    uid = str(uuid.uuid5(uuid.NAMESPACE_URL, "hazardliska:users:" + data["id"]))
    shared = bool(settings.wallet_service_url)
    initial = available(data["id"]) if shared else settings.default_faucet_chips
    user = db.get(User, uid)
    if user is None:
        try:
            user = User(id=uid, display_name=name, role="PLAYER")
            db.add(user)
            db.flush()
            db.add(Wallet(user_id=uid, chip_balance=initial))
            if not shared:
                db.add(BankrollLedger(user_id=uid, delta_amount=initial, balance_after=initial,
                                      reason="FAUCET_RESET"))
            else:
                user.hazard_id = data["id"]
            db.commit()
        except IntegrityError:
            db.rollback()
            user = db.get(User, uid)
            if user is None:
                raise
    # The Node identity service derives this boolean from MongoDB, never a browser claim.
    user.role = "ADMIN" if data.get("dealer") is True else "PLAYER"
    db.commit()
    if shared:
        user.hazard_id = data["id"]
        db.get(Wallet, uid).chip_balance = initial
        db.commit()
    if user.display_name != name:
        user.display_name = name
        db.commit()
    balance = db.scalar(select(Wallet.chip_balance).where(Wallet.user_id == uid))
    set_session_cookie(response, user, settings, hazard_token=token, lifetime=ttl)
    response.headers["Cache-Control"] = "no-store"
    return _to_profile(user, int(balance or 0))

"""Table lifecycle, rules, calibration, gameplay, vision review, undo, faucet & history routes."""

from __future__ import annotations

import secrets
import time
import uuid
from collections import defaultdict
from typing import Any

from app.services.live_vision import get_crop, metrics
from app.services.frame_processor import available
from fastapi import Response, APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import func, select
from sqlalchemy.orm import Session

from app.api.deps import get_accessible_table, get_current_user, get_owned_table
from app.core.config import Settings, get_settings
from app.core.dealer import can_deal, listed
from app.db.models import (
    CameraPairing,
    BankrollLedger,
    BlackjackTable,
    Hand,
    HandCard,
    Round,
    Shoe,
    TableMember,
    TableSeat,
    TableZone,
    User,
    VisionEvent,
    utcnow,
)
from app.db.session import get_db
from app.services.round_clock import expired
from app.engine import (
    DEALER_ZONE,
    HIDDEN_CARD,
    BetValidationError,
    DuplicateCardError,
    EngineError,
    FSMState,
    IllegalActionError,
    InvalidCardError,
    InvalidRuleError,
    InvalidStateTransitionError,
    PlayerAction,
    TableRules,
    UndoError,
)
from app.engine.shoe import ShoeTracker
from app.schemas.api import (
    BetRequest,
    ReduceBetRequest,
    CalibrationResponse,
    CalibrationUpdateRequest,
    CardView,
    CreateTableRequest,
    FaucetResetResponse,
    HistoryRoundItem,
    JoinTableRequest,
    LeaveSeatRequest,
    ManualCardRequest,
    PlayerActionRequest,
    SideBetRequest,
    SitSeatRequest,
    TableDetailResponse,
    TableHistoryResponse,
    TableRulesPatchSchema,
    TableRulesSchema,
    TableSummaryResponse,
    UndoResponse,
    VisionEventResponse,
    VisionEventReviewRequest,
    ZoneCalibrationSchema,
)
from app.engine.cards import validate_seat_id
from app.services.camera_hub import get_camera_hub, target_fps_for_fsm
from app.services.event_bus import get_event_bus
from app.services.game_service import (
    append_hand_card,
    build_table_detail,
    check_action_authorization,
    get_latest_round,
    get_latest_shoe,
    load_engine,
    next_round_number,
    reconcile_split_hand_cards,
    record_hole_card_reveal,
    resolve_wallet_user_for_hand,
    settle_round_atomic,
    soft_remove_last_card_row,
    sync_round_and_hands,
    sync_shoe,
    write_audit_log,
)
from app.services.ledger import InsufficientFundsError, apply_wallet_delta, reset_wallet_balance
from app.services.vision_intake import apply_card_or_reveal_to_db, list_pending_vision_events
from app.schemas.ws import PendingVisionEventView

router = APIRouter(prefix="/tables", tags=["tables"])


def _generate_unique_invite_code(db: Session) -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    for _ in range(20):
        code = "".join(secrets.choice(alphabet) for _ in range(6))
        exists = db.execute(
            select(BlackjackTable.id).where(BlackjackTable.invite_code == code)
        ).scalar_one_or_none()
        if exists is None:
            return code
    return secrets.token_hex(4).upper()


def _broadcast_state_updated(
    db: Session,
    table: BlackjackTable,
    *,
    trigger: str,
    viewer_user: User | None = None,
) -> TableDetailResponse:
    detail = build_table_detail(db, table)
    pending = list_pending_vision_events(db, table)
    conn = get_camera_hub().get_connection(table.id)
    if conn is not None:
        conn.target_fps = target_fps_for_fsm(
            detail.current_round.fsm_state.value if detail.current_round else None
        )
    get_event_bus().publish_sync(
        table.id,
        "STATE_UPDATED",
        {
            "table": detail.model_dump(mode="json"),
            "pending_events": [p.model_dump() for p in pending],
            "trigger": trigger,
        },
    )
    if viewer_user is not None:
        return build_table_detail(db, table, viewer_user=viewer_user)
    return detail


def _engine_error_to_http(exc: Exception) -> HTTPException:
    if isinstance(exc, InsufficientFundsError):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if isinstance(exc, (InvalidCardError, InvalidRuleError, BetValidationError)):
        return HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc))
    if isinstance(exc, (DuplicateCardError, InvalidStateTransitionError, IllegalActionError, UndoError)):
        return HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc))
    if isinstance(exc, EngineError):
        return HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc))
    return HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc))


# ---------------------------------------------------------------------------
# Table CRUD & Rules
# ---------------------------------------------------------------------------
@router.post("", response_model=TableDetailResponse, status_code=status.HTTP_201_CREATED)
def create_table(
    payload: CreateTableRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> TableDetailResponse:
    integrated = getattr(current_user, "_integrated", False)
    if integrated and current_user.role != "ADMIN":
        raise HTTPException(403, "Only administrators can create tables.")
    rules_dict = payload.rules.model_dump()
    table = BlackjackTable(
        name=payload.name.strip(),
        listed=integrated,
        owner_id=current_user.id,
        invite_code=_generate_unique_invite_code(db),
        rules_json=rules_dict,
        thresholds_json=dict(payload.thresholds),
        status="ACTIVE",
    )
    db.add(table)
    db.flush()

    tracker = ShoeTracker(
        deck_count=payload.rules.deck_count,
        penetration_threshold=payload.rules.penetration_threshold,
    )
    shoe = Shoe(
        table_id=table.id,
        deck_count=tracker.deck_count,
        remaining_counts_json=dict(tracker.remaining_counts),
        cards_dealt=0,
        needs_reshuffle=False,
    )
    db.add(shoe)
    db.flush()

    write_audit_log(
        db,
        table_id=table.id,
        actor_user_id=current_user.id,
        action="TABLE_CREATED",
        before_json=None,
        after_json={"name": table.name, "rules": rules_dict},
    )
    db.commit()
    db.refresh(table)
    return _broadcast_state_updated(db, table, trigger="RULES_UPDATED")


@router.get("", response_model=list[TableSummaryResponse])
def list_tables(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> list[TableSummaryResponse]:
    stmt = select(BlackjackTable).where(BlackjackTable.status != "ARCHIVED")
    player = getattr(current_user, "_integrated", False) and current_user.role != "ADMIN"
    if player:
        stmt = stmt.where(BlackjackTable.listed.is_(True), BlackjackTable.status == "ACTIVE")
    elif current_user.role != "ADMIN":
        stmt = stmt.where(BlackjackTable.owner_id == current_user.id)
    stmt = stmt.order_by(BlackjackTable.created_at.desc())
    tables = db.execute(stmt).scalars().all()
    occupied, mine = defaultdict(list), defaultdict(list)
    for tid, seat, uid in db.execute(
        select(TableSeat.table_id, TableSeat.seat_id, TableSeat.occupant_user_id)
        .where(TableSeat.table_id.in_([t.id for t in tables]))
    ):
        occupied[tid].append(seat)
        if uid == current_user.id:
            mine[tid].append(seat)
    return [
        TableSummaryResponse(
            id=t.id,
            name=t.name,
            owner_id=t.owner_id,
            status=t.status,
            listed=listed(t), occupied=occupied[t.id], my_seats=mine[t.id],
            camera_live=_has_preview(t.id),
            invite_code=None if player else t.invite_code,
            max_seats=int((t.rules_json or {}).get("max_seats", 5)),
            rules=TableRulesSchema.model_validate(t.rules_json),
            thresholds={} if player else dict(t.thresholds_json or {}),
            created_at=t.created_at,
        )
        for t in tables
    ]


def _has_preview(table_id: str) -> bool:
    hub = get_camera_hub()
    conn = hub.get_connection(table_id)
    return bool(conn and not conn.paused and conn.last_frame_at is not None
                and time.monotonic() - conn.last_frame_at < 10 and hub.get_latest_frame(table_id))


@router.delete("/{table_id}")
def archive_table(table_id: str, db: Session = Depends(get_db),
                  current_user: User = Depends(get_current_user)):
    if current_user.role != "ADMIN":
        raise HTTPException(403, "Administrator required.")
    table = db.scalar(select(BlackjackTable).where(BlackjackTable.id == table_id).with_for_update())
    if not table or table.status == "ARCHIVED":
        raise HTTPException(404, "Table not found.")
    row = get_latest_round(db, table.id)
    if row and row.fsm_state == "WAITING_FOR_BETS":
        state = load_engine(table, get_latest_shoe(db, table.id), row).state
        if any(s.hands for s in state.seats) or any(b.status == "ACTIVE" for b in state.side_bets):
            raise HTTPException(409, "Najpierw rozlicz przyjęte zakłady.")
    elif row and row.fsm_state not in ("IDLE", "SETTLEMENT", "ROUND_CLEANUP"):
        raise HTTPException(409, "Najpierw zakończ rozdanie.")
    revoked = []
    for pairing in db.scalars(select(CameraPairing).filter_by(table_id=table.id)):
        if pairing.status != "REVOKED":
            pairing.status = "REVOKED"
            revoked.append(pairing.id)
    write_audit_log(db, table_id=table.id, actor_user_id=current_user.id,
                    action="TABLE_ARCHIVED", before_json={"status": table.status},
                    after_json={"status": "ARCHIVED"})
    table.status = "ARCHIVED"
    table.listed = False
    db.commit()
    hub = get_camera_hub()
    for pairing_id in revoked:
        hub.revoke_pairing_sync(table_id, pairing_id)
    hub.clear_latest_frame(table_id)
    return {"archived": True}


@router.patch("/{table_id}/listing")
def set_listing(visible: bool, table: BlackjackTable = Depends(get_owned_table),
                db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    if current_user.role != "ADMIN":
        raise HTTPException(403, "Only administrators can publish tables.")
    table.listed = visible
    db.commit()
    return {"listed": table.listed}


@router.get("/{table_id}/preview")
def lobby_preview(table: BlackjackTable = Depends(get_accessible_table),
                  current_user: User = Depends(get_current_user)):
    if not listed(table) and not can_deal(table, current_user):
        raise HTTPException(403, "Preview not available.")
    headers = {"Cache-Control": "private, no-store"}
    latest = get_camera_hub().get_latest_frame(table.id)
    if not latest or not _has_preview(table.id):
        return Response(status_code=204, headers=headers)
    import cv2
    import numpy as np
    frame = cv2.imdecode(np.frombuffer(latest.jpeg_bytes, dtype=np.uint8), cv2.IMREAD_REDUCED_COLOR_2)
    if frame is None:
        return Response(status_code=204, headers=headers)
    h, w = frame.shape[:2]
    if w > 480:
        frame = cv2.resize(frame, (480, max(1, round(h*480/w))), interpolation=cv2.INTER_AREA)
    ok, jpeg = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 75])
    return Response(content=jpeg.tobytes() if ok else b"", status_code=200 if ok else 204,
                    media_type="image/jpeg", headers=headers)


@router.get("/{table_id}", response_model=TableDetailResponse)
def get_table(
    table: BlackjackTable = Depends(get_accessible_table),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> TableDetailResponse:
    return build_table_detail(db, table, viewer_user=current_user)


# ---------------------------------------------------------------------------
# Phase 3.5: Invite Links & Multi-Seat Occupancy
# ---------------------------------------------------------------------------
@router.post("/{table_id}/join", response_model=TableDetailResponse)
def join_table_with_invite(
    table_id: str,
    payload: JoinTableRequest,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> TableDetailResponse:
    table = db.execute(select(BlackjackTable).where(BlackjackTable.id == table_id).with_for_update()).scalar_one_or_none()
    if table is None or table.status == "ARCHIVED":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Table not found.")
    if not table.invite_code or payload.invite_code.strip().upper() != table.invite_code.upper():
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Invalid invite code.")
    existing = db.execute(
        select(TableMember).where(
            TableMember.table_id == table.id,
            TableMember.user_id == current_user.id,
        )
    ).scalar_one_or_none()
    if existing is None and table.owner_id != current_user.id:
        db.add(TableMember(table_id=table.id, user_id=current_user.id))
        write_audit_log(
            db,
            table_id=table.id,
            actor_user_id=current_user.id,
            action="FRIEND_JOINED_TABLE",
            before_json=None,
            after_json={"display_name": current_user.display_name},
        )
        db.commit()
    return build_table_detail(db, table, viewer_user=current_user)


@router.post("/{table_id}/seats/{seat_id}/sit", response_model=TableDetailResponse)
def sit_at_seat(
    table_id: str,
    seat_id: str,
    payload: SitSeatRequest | None = None,
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> TableDetailResponse:
    try:
        validate_seat_id(seat_id)
    except EngineError as exc:
        raise _engine_error_to_http(exc) from exc

    table = db.execute(select(BlackjackTable).where(BlackjackTable.id == table_id).with_for_update()).scalar_one_or_none()
    if table is None or table.status == "ARCHIVED":
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Table not found.")

    body = payload or SitSeatRequest()
    is_host = can_deal(table, current_user)
    invite_ok = bool(
        body.invite_code
        and table.invite_code
        and body.invite_code.strip().upper() == table.invite_code.upper()
    )
    is_member = db.execute(
        select(TableMember.id).where(
            TableMember.table_id == table.id,
            TableMember.user_id == current_user.id,
        )
    ).scalar_one_or_none() is not None
    already_seated = db.execute(
        select(TableSeat.id).where(
            TableSeat.table_id == table.id,
            TableSeat.occupant_user_id == current_user.id,
        ).limit(1)
    ).scalar_one_or_none() is not None

    if not (listed(table) or is_host or invite_ok or is_member or already_seated):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Valid invite link required to sit at this table.",
        )

    max_seats = int((table.rules_json or {}).get("max_seats", 5))
    seat_num = int(seat_id.replace("PLAYER_", ""))
    if seat_num > max_seats:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Seat {seat_id} exceeds table max_seats ({max_seats}).",
        )

    if already_seated and not body.is_local_guest and not table.rules_json.get("allow_multiple_seats", True):
        raise HTTPException(status_code=409, detail="Only one seat per player is allowed at this table.")
    if body.is_local_guest and not is_host:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the table host can seat a local Couch/Hot-Seat guest.",
        )

    existing = db.execute(
        select(TableSeat).where(
            TableSeat.table_id == table.id,
            TableSeat.seat_id == seat_id,
        )
    ).scalar_one_or_none()
    if existing is not None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Seat {seat_id} is already occupied by {existing.display_name}.",
        )

    if body.is_local_guest:
        occupant_id = None
        display_name = (body.display_name or f"Friend {seat_num}").strip()[:80]
    else:
        occupant_id = current_user.id
        display_name = (body.display_name or current_user.display_name).strip()[:80]
        if not is_member and not is_host:
            db.add(TableMember(table_id=table.id, user_id=current_user.id))

    db.add(
        TableSeat(
            table_id=table.id,
            seat_id=seat_id,
            occupant_user_id=occupant_id,
            display_name=display_name,
            is_local_guest=body.is_local_guest,
            auto_sit_out=False,
        )
    )
    db.flush()

    # Keep rules active_seats aligned when in IDLE / WAITING_FOR_BETS / ROUND_CLEANUP
    shoe = get_latest_shoe(db, table.id)
    current_round = get_latest_round(db, table.id)
    engine = load_engine(table, shoe, current_round)
    if engine.state.fsm_state in {FSMState.IDLE, FSMState.WAITING_FOR_BETS, FSMState.ROUND_CLEANUP}:
        seat_state = engine.state.get_seat(seat_id)
        seat_state.active = True
        if current_round is not None:
            sync_round_and_hands(db, round_row=current_round, engine=engine)
        if not any(
            engine.state.get_seat(sr.seat_id).hands
            for sr in db.execute(select(TableSeat).where(TableSeat.table_id == table.id)).scalars().all()
        ):
            occupied_ids = sorted(
                db.execute(
                    select(TableSeat.seat_id).where(
                        TableSeat.table_id == table.id,
                        TableSeat.auto_sit_out.is_(False),
                    )
                ).scalars().all()
            )
            if occupied_ids:
                updated_rules = {**dict(table.rules_json), "active_seats": occupied_ids}
                table.rules_json = updated_rules

    write_audit_log(
        db,
        table_id=table.id,
        actor_user_id=current_user.id,
        action="SEAT_CLAIMED",
        before_json=None,
        after_json={
            "seat_id": seat_id,
            "display_name": display_name,
            "is_local_guest": body.is_local_guest,
        },
    )
    db.commit()
    return _broadcast_state_updated(db, table, trigger=f"SEAT_JOINED:{seat_id}", viewer_user=current_user)


@router.post("/{table_id}/seats/{seat_id}/leave", response_model=TableDetailResponse)
def leave_seat(
    seat_id: str,
    payload: LeaveSeatRequest | None = None,
    table: BlackjackTable = Depends(get_accessible_table),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> TableDetailResponse:
    db.execute(select(BlackjackTable.id).filter_by(id=table.id).with_for_update())
    try:
        validate_seat_id(seat_id)
    except EngineError as exc:
        raise _engine_error_to_http(exc) from exc

    seat_row = db.execute(
        select(TableSeat).where(
            TableSeat.table_id == table.id,
            TableSeat.seat_id == seat_id,
        )
    ).scalar_one_or_none()
    if seat_row is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Seat {seat_id} is empty.")

    is_host = can_deal(table, current_user)
    if not is_host and seat_row.occupant_user_id != current_user.id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Only the seat occupant or table host can vacate this seat.",
        )

    current_round = get_latest_round(db, table.id)
    shoe = get_latest_shoe(db, table.id)
    engine = load_engine(table, shoe, current_round)
    seat_state = engine.state.get_seat(seat_id)
    in_active_hand = (
        engine.state.fsm_state
        in {FSMState.WAITING_FOR_BETS, FSMState.INITIAL_DEAL, FSMState.INSURANCE_OFFER, FSMState.PLAYER_TURN, FSMState.DEALER_TURN}
        and bool(seat_state.hands)
    )

    body = payload or LeaveSeatRequest()
    if in_active_hand:
        if not body.sit_out_next_round:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Cannot leave seat mid-hand; flag sit_out_next_round instead.",
            )
        seat_row.auto_sit_out = True
        trigger = f"SEAT_SIT_OUT:{seat_id}"
    else:
        leaving_name = seat_row.display_name
        # A seat with only side bets may leave before any main bet starts the clock.
        # Refund all contributors before another player can take this position.
        if current_round and engine.state.fsm_state == FSMState.WAITING_FOR_BETS:
            for bet in list(engine.state.side_bets):
                if bet.seat_id == seat_id and bet.status == "ACTIVE" and bet.owner_user_id:
                    apply_wallet_delta(db, user_id=bet.owner_user_id, delta_amount=bet.amount,
                                       reason="REFUND", round_id=current_round.id)
                    engine.state.side_bets.remove(bet)
        db.delete(seat_row)
        db.flush()
        if engine.state.fsm_state in {FSMState.IDLE, FSMState.WAITING_FOR_BETS, FSMState.ROUND_CLEANUP}:
            if not seat_state.hands:
                seat_state.active = False
                active = [s for s in engine.state.seats if s.active]
                if (current_round and current_round.fsm_state == "WAITING_FOR_BETS"
                        and not current_round.state_json.get("timed_betting")
                        and active and all(s.hands for s in active)):
                    engine.close_bets()
                if current_round is not None:
                    sync_round_and_hands(db, round_row=current_round, engine=engine)
        write_audit_log(
            db,
            table_id=table.id,
            actor_user_id=current_user.id,
            action="SEAT_LEFT",
            before_json={"seat_id": seat_id, "display_name": leaving_name},
            after_json=None,
        )
        trigger = f"SEAT_LEFT:{seat_id}"

    db.commit()
    return _broadcast_state_updated(db, table, trigger=trigger, viewer_user=current_user)


@router.patch("/{table_id}/rules", response_model=TableDetailResponse)
def patch_table_rules(
    payload: TableRulesPatchSchema,
    table: BlackjackTable = Depends(get_owned_table),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> TableDetailResponse:
    db.execute(select(BlackjackTable.id).filter_by(id=table.id).with_for_update())
    before_rules = dict(table.rules_json)
    updates = payload.model_dump(exclude_unset=True, exclude_none=True)
    merged = {**before_rules, **updates}
    if updates.get("allow_multiple_seats") is False:
        owners = list(db.scalars(select(TableSeat.occupant_user_id).filter_by(table_id=table.id)
                                 .where(TableSeat.occupant_user_id.is_not(None))))
        if len(owners) != len(set(owners)):
            raise HTTPException(status_code=409, detail="Release extra seats before enabling one seat per player.")
    if "max_seats" in updates:
        capacity = updates["max_seats"]
        occupied = db.scalars(select(TableSeat.seat_id).where(TableSeat.table_id == table.id))
        for seat in occupied:
            if int(seat.split("_")[1]) > capacity:
                raise HTTPException(status_code=409, detail=f"Leave seat {seat.split('_')[1]} before reducing capacity.")
        if "active_seats" not in updates:
            merged["active_seats"] = [
                seat for seat in merged.get("active_seats", []) if int(seat.split("_")[1]) <= capacity
            ] or ["PLAYER_1"]

    try:
        validated_schema = TableRulesSchema.model_validate(merged)
        new_rules = TableRules.from_dict(validated_schema.model_dump())
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc

    shoe = get_latest_shoe(db, table.id)
    current_round = get_latest_round(db, table.id)
    engine = load_engine(table, shoe, current_round)
    old_deck_count = engine.rules.deck_count

    try:
        engine.update_rules(new_rules)
    except EngineError as exc:
        raise _engine_error_to_http(exc) from exc

    table.rules_json = new_rules.to_dict()
    if new_rules.deck_count != old_deck_count:
        db.add(
            Shoe(
                table_id=table.id,
                deck_count=engine.shoe.deck_count,
                remaining_counts_json=dict(engine.shoe.remaining_counts),
                cards_dealt=0,
                needs_reshuffle=False,
            )
        )
    else:
        sync_shoe(db, shoe, engine.shoe)

    if current_round is not None:
        sync_round_and_hands(db, round_row=current_round, engine=engine)

    write_audit_log(
        db,
        table_id=table.id,
        actor_user_id=current_user.id,
        action="RULES_UPDATED",
        before_json=before_rules,
        after_json=new_rules.to_dict(),
    )
    db.commit()
    db.refresh(table)
    return _broadcast_state_updated(db, table, trigger="RULES_UPDATED")


# ---------------------------------------------------------------------------
# Calibration
# ---------------------------------------------------------------------------
@router.get("/{table_id}/calibration", response_model=CalibrationResponse)
def get_calibration(
    table: BlackjackTable = Depends(get_owned_table),
    db: Session = Depends(get_db),
) -> CalibrationResponse:
    rows = db.execute(
        select(TableZone).where(TableZone.table_id == table.id).order_by(TableZone.zone_id.asc())
    ).scalars().all()
    zones = [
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
    return CalibrationResponse(
        table_id=table.id,
        zones=zones,
        thresholds=dict(table.thresholds_json or {}),
    )


@router.put("/{table_id}/calibration", response_model=CalibrationResponse)
def update_calibration(
    payload: CalibrationUpdateRequest,
    table: BlackjackTable = Depends(get_owned_table),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> CalibrationResponse:
    existing_rows = {
        r.zone_id: r
        for r in db.execute(select(TableZone).where(TableZone.table_id == table.id)).scalars().all()
    }
    before_json = {
        "zones": [
            {
                "zone_id": r.zone_id,
                "polygon_norm": r.polygon_norm_json,
                "homography": r.homography_json,
                "rotation_deg": r.rotation_deg,
                "mirror_x": r.mirror_x,
                "mirror_y": r.mirror_y,
            }
            for r in existing_rows.values()
        ],
        "thresholds": dict(table.thresholds_json or {}),
    }

    now = utcnow()
    for removed in existing_rows.keys() - {z.zone_id for z in payload.zones}:
        db.delete(existing_rows[removed])
    for z in payload.zones:
        row = existing_rows.get(z.zone_id)
        if row is None:
            row = TableZone(
                table_id=table.id,
                zone_id=z.zone_id,
                polygon_norm_json=z.polygon_norm,
                homography_json=z.homography,
                rotation_deg=z.rotation_deg,
                mirror_x=z.mirror_x,
                mirror_y=z.mirror_y,
                updated_at=now,
            )
            db.add(row)
        else:
            row.polygon_norm_json = z.polygon_norm
            row.homography_json = z.homography
            row.rotation_deg = z.rotation_deg
            row.mirror_x = z.mirror_x
            row.mirror_y = z.mirror_y
            row.updated_at = now

    if payload.thresholds is not None:
        table.thresholds_json = dict(payload.thresholds)

    after_json = {
        "zones": [z.model_dump() for z in payload.zones],
        "thresholds": dict(table.thresholds_json or {}),
    }
    write_audit_log(
        db,
        table_id=table.id,
        actor_user_id=current_user.id,
        action="CALIBRATION_UPDATED",
        before_json=before_json,
        after_json=after_json,
    )
    db.commit()
    response = get_calibration(table=table, db=db)
    latest_round = get_latest_round(db, table.id)
    get_camera_hub().push_calibration_sync(
        table.id,
        {
            "tableId": table.id,
            "zones": [z.model_dump() for z in response.zones],
            "thresholds": dict(response.thresholds),
            "targetFps": target_fps_for_fsm(latest_round.fsm_state if latest_round else None),
        },
    )
    return response


# ---------------------------------------------------------------------------
# Rounds, Shoe, Bet & Actions
# ---------------------------------------------------------------------------
@router.post("/{table_id}/rounds/start", response_model=TableDetailResponse)
def start_round(
    table: BlackjackTable = Depends(get_owned_table),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> TableDetailResponse:
    db.execute(select(BlackjackTable.id).filter_by(id=table.id).with_for_update())
    shoe = get_latest_shoe(db, table.id)
    prev_round = get_latest_round(db, table.id)

    # Clear any seats flagged to auto_sit_out after the previous hand finished
    sit_out_rows = db.execute(
        select(TableSeat).where(
            TableSeat.table_id == table.id,
            TableSeat.auto_sit_out.is_(True),
        )
    ).scalars().all()
    for sr in sit_out_rows:
        db.delete(sr)
    if sit_out_rows:
        db.flush()

    # If friends/guests are seated in table_seats, automatically activate those seats for the round
    active_seat_rows = db.execute(
        select(TableSeat.seat_id)
        .where(TableSeat.table_id == table.id)
        .order_by(TableSeat.seat_id.asc())
    ).scalars().all()
    if active_seat_rows:
        table.rules_json = {**dict(table.rules_json), "active_seats": list(active_seat_rows)}
        db.flush()

    engine = load_engine(table, shoe, prev_round)

    # Allow starting a new round directly from SETTLEMENT (auto-cleanup) as well as IDLE/ROUND_CLEANUP.
    if engine.state.fsm_state == FSMState.SETTLEMENT:
        engine.apply_action(PlayerAction.NEXT_ROUND)

    r_num = next_round_number(db, table.id)
    try:
        engine.start_round(round_number=r_num)
    except EngineError as exc:
        raise _engine_error_to_http(exc) from exc

    round_row = Round(
        table_id=table.id,
        shoe_id=shoe.id,
        round_number=r_num,
        fsm_state=engine.state.fsm_state.value,
        dealer_hole_revealed=False,
        state_json=engine.state.to_dict(),
        side_bets_json={"items": []},
    )
    db.add(round_row)
    db.flush()
    sync_round_and_hands(db, round_row=round_row, engine=engine)
    write_audit_log(
        db,
        table_id=table.id,
        actor_user_id=current_user.id,
        action="ROUND_STARTED",
        before_json={"previous_round_number": prev_round.round_number if prev_round else 0},
        after_json={"round_number": r_num, "fsm_state": engine.state.fsm_state.value},
    )
    db.commit()
    return _broadcast_state_updated(db, table, trigger="ROUND_STARTED", viewer_user=current_user)


@router.post("/{table_id}/rounds/close-bets", response_model=TableDetailResponse)
def close_bets(
    table: BlackjackTable = Depends(get_owned_table),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> TableDetailResponse:
    db.execute(select(BlackjackTable.id).filter_by(id=table.id).with_for_update())
    shoe = get_latest_shoe(db, table.id)
    current_round = get_latest_round(db, table.id)
    if current_round is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No active round. Call /rounds/start first.",
        )

    engine = load_engine(table, shoe, current_round)
    try:
        engine.close_bets()
    except EngineError as exc:
        raise _engine_error_to_http(exc) from exc

    sync_round_and_hands(db, round_row=current_round, engine=engine)
    write_audit_log(
        db,
        table_id=table.id,
        actor_user_id=current_user.id,
        action="BETS_CLOSED",
        before_json={"fsm_state": FSMState.WAITING_FOR_BETS.value},
        after_json={
            "fsm_state": engine.state.fsm_state.value,
            "betting_seats": [s.seat_id for s in engine.state.seats if s.hands],
        },
    )
    db.commit()
    return _broadcast_state_updated(db, table, trigger="BETS_CLOSED", viewer_user=current_user)


@router.post("/{table_id}/shoe/reshuffle", response_model=TableDetailResponse)
def reshuffle_shoe(
    table: BlackjackTable = Depends(get_owned_table),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> TableDetailResponse:
    old_shoe = get_latest_shoe(db, table.id)
    current_round = get_latest_round(db, table.id)
    engine = load_engine(table, old_shoe, current_round)
    before = {
        "shoe_id": old_shoe.id,
        "cards_dealt": old_shoe.cards_dealt,
        "needs_reshuffle": old_shoe.needs_reshuffle,
    }
    try:
        engine.reshuffle_shoe()
    except EngineError as exc:
        raise _engine_error_to_http(exc) from exc

    new_shoe = Shoe(
        table_id=table.id,
        deck_count=engine.shoe.deck_count,
        remaining_counts_json=dict(engine.shoe.remaining_counts),
        cards_dealt=0,
        needs_reshuffle=False,
    )
    db.add(new_shoe)
    db.flush()
    write_audit_log(
        db,
        table_id=table.id,
        actor_user_id=current_user.id,
        action="SHOE_RESHUFFLED",
        before_json=before,
        after_json={"shoe_id": new_shoe.id, "deck_count": new_shoe.deck_count, "cards_dealt": 0},
    )
    db.commit()
    return _broadcast_state_updated(db, table, trigger="SHOE_RESHUFFLED")


@router.post("/{table_id}/bet", response_model=TableDetailResponse)
def place_bet(
    payload: BetRequest,
    table: BlackjackTable = Depends(get_accessible_table),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> TableDetailResponse:
    db.execute(select(BlackjackTable.id).filter_by(id=table.id).with_for_update())
    shoe = get_latest_shoe(db, table.id)
    current_round = get_latest_round(db, table.id)
    if payload.round_id and (not current_round or current_round.id != payload.round_id):
        raise HTTPException(409, "This betting window has ended.")
    if current_round and expired(current_round):
        raise HTTPException(status_code=409, detail="Time expired. Wait for the next turn.")
    if current_round is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No active round. Call /rounds/start first.",
        )

    is_host = can_deal(table, current_user)
    seat_row = db.execute(
        select(TableSeat).where(
            TableSeat.table_id == table.id,
            TableSeat.seat_id == payload.seat_id,
        )
    ).scalar_one_or_none()
    engine = load_engine(table, shoe, current_round)

    # Authorization: seated player can bet only on their own seat; host can bet on own seat, local guest, or override.
    if seat_row is not None:
        if seat_row.is_local_guest:
            if not is_host:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Only the table host can place bets for a local guest seat.",
                )
            if current_user.hazard_id and table.owner_id != current_user.id:
                raise HTTPException(403, "Cannot use another account's virtual balance.")
            wallet_owner_id = table.owner_id
        elif seat_row.occupant_user_id == current_user.id:
            wallet_owner_id = current_user.id
        elif is_host and engine.rules.host_override and not current_user.hazard_id:
            wallet_owner_id = seat_row.occupant_user_id or table.owner_id
        else:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Seat {payload.seat_id} is occupied by {seat_row.display_name}.",
            )
    else:
        # Legacy single-player / unseated fallback (owner only)
        if not is_host:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Claim seat {payload.seat_id} before placing a bet.",
            )
        wallet_owner_id = current_user.id

    # If betting on a seat that was newly claimed or active in rules
    if int(payload.seat_id.split("_")[1]) > engine.rules.max_seats:
        raise HTTPException(status_code=422, detail="Seat exceeds table capacity.")
    seat_state = engine.state.get_seat(payload.seat_id)
    if not seat_state.active and seat_row is not None and not seat_row.auto_sit_out:
        seat_state.active = True

    occupied = set(db.scalars(select(TableSeat.seat_id).filter_by(table_id=table.id, auto_sit_out=False)))
    if occupied or not any(seat.hands for seat in engine.state.seats):
        for seat in engine.state.seats:
            seat.active = bool(seat.hands) or seat.seat_id in occupied or seat.seat_id == payload.seat_id
    try:
        # Older simulator clients use immediate dealing. Once a live client opens
        # a timed window, no later wager may shorten that window.
        if payload.timed:
            current_round.state_json = {**current_round.state_json, "timed_betting": True}
        result = engine.place_bet(
            payload.seat_id,
            payload.amount,
            owner_user_id=wallet_owner_id,
            auto_advance=not current_round.state_json.get("timed_betting"),
            increment=payload.increment,
        )
        apply_wallet_delta(
            db,
            user_id=wallet_owner_id,
            delta_amount=result.wallet_delta,
            reason=result.wallet_reason or "BET",
            round_id=current_round.id,
        )
    except (EngineError, InsufficientFundsError) as exc:
        db.rollback()
        raise _engine_error_to_http(exc) from exc

    sync_round_and_hands(db, round_row=current_round, engine=engine)
    write_audit_log(
        db,
        table_id=table.id,
        actor_user_id=current_user.id,
        action="BET_PLACED",
        before_json=None,
        after_json={
            "round_number": current_round.round_number,
            "seat_id": payload.seat_id,
            "amount": -result.wallet_delta,
            "wallet_owner_id": wallet_owner_id,
            "fsm_state": engine.state.fsm_state.value,
        },
    )
    db.commit()
    return _broadcast_state_updated(db, table, trigger="BET_PLACED", viewer_user=current_user)


@router.post("/{table_id}/side-bet", response_model=TableDetailResponse)
def place_side_bet(
    payload: SideBetRequest,
    table: BlackjackTable = Depends(get_accessible_table),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> TableDetailResponse:
    db.execute(select(BlackjackTable.id).filter_by(id=table.id).with_for_update())
    shoe = get_latest_shoe(db, table.id)
    current_round = get_latest_round(db, table.id)
    if payload.round_id and (not current_round or current_round.id != payload.round_id):
        raise HTTPException(409, "This betting window has ended.")
    if current_round and expired(current_round):
        raise HTTPException(status_code=409, detail="Time expired. Wait for the next turn.")
    if current_round is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No active round. Call /rounds/start first.",
        )

    is_host = can_deal(table, current_user)
    seat_row = db.execute(
        select(TableSeat).where(
            TableSeat.table_id == table.id,
            TableSeat.seat_id == payload.seat_id,
        )
    ).scalar_one_or_none()
    engine = load_engine(table, shoe, current_round)

    # For PLAYER_PAIR / 21_PLUS_3, restrict to seat occupant or host (for local guest / host override).
    # For BET_BEHIND, ANY accessible player or spectator may follow an occupied seat!
    if payload.bet_type in {"PLAYER_PAIR", "21_PLUS_3"}:
        if not is_host and (not seat_row or seat_row.is_local_guest):
            raise HTTPException(status_code=403, detail="Choose your own occupied seat.")
        if seat_row is not None and not seat_row.is_local_guest and seat_row.occupant_user_id != current_user.id:
            if not (is_host and engine.rules.host_override):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Only the seated player can place Perfect Pairs or 21+3 on this seat.",
                )
        wallet_owner_id = table.owner_id if (seat_row is not None and seat_row.is_local_guest) else current_user.id
        if current_user.hazard_id and wallet_owner_id != current_user.id:
            raise HTTPException(403, "Cannot use another account's virtual balance.")
    else:
        wallet_owner_id = current_user.id

    if int(payload.seat_id.split("_")[1]) > engine.rules.max_seats:
        raise HTTPException(status_code=422, detail="Seat exceeds table capacity.")
    seat_state = engine.state.get_seat(payload.seat_id)
    if not seat_state.active and seat_row is not None and not seat_row.auto_sit_out:
        seat_state.active = True

    try:
        if payload.timed:
            current_round.state_json = {**current_round.state_json, "timed_betting": True}
        result = engine.place_side_bet(
            payload.seat_id,
            payload.bet_type,
            payload.amount,
            owner_user_id=wallet_owner_id,
            owner_display_name=current_user.display_name,
        )
        apply_wallet_delta(
            db,
            user_id=wallet_owner_id,
            delta_amount=result.wallet_delta,
            reason=result.wallet_reason or "BET",
            round_id=current_round.id,
        )
    except (EngineError, InsufficientFundsError) as exc:
        db.rollback()
        raise _engine_error_to_http(exc) from exc

    sync_round_and_hands(db, round_row=current_round, engine=engine)
    write_audit_log(
        db,
        table_id=table.id,
        actor_user_id=current_user.id,
        action="SIDE_BET_PLACED",
        before_json=None,
        after_json={
            "round_number": current_round.round_number,
            "seat_id": payload.seat_id,
            "bet_type": payload.bet_type,
            "amount": -result.wallet_delta,
        },
    )
    db.commit()
    return _broadcast_state_updated(db, table, trigger="SIDE_BET_PLACED", viewer_user=current_user)


@router.post("/{table_id}/bets/reduce", response_model=TableDetailResponse)
def reduce_bet(
    payload: ReduceBetRequest,
    table: BlackjackTable = Depends(get_accessible_table),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> TableDetailResponse:
    db.execute(select(BlackjackTable.id).filter_by(id=table.id).with_for_update())
    row = get_latest_round(db, table.id)
    if payload.round_id and (not row or row.id != payload.round_id):
        raise HTTPException(409, "This betting window has ended.")
    if not row or row.fsm_state != "WAITING_FOR_BETS" or expired(row):
        raise HTTPException(409, "Betting is closed.")
    engine = load_engine(table, get_latest_shoe(db, table.id), row)
    if int(payload.seat_id.split("_")[1]) > engine.rules.max_seats:
        raise HTTPException(422, "Seat exceeds table capacity.")
    seat = engine.state.get_seat(payload.seat_id)
    if payload.bet_type == "MAIN":
        if not seat.hands or seat.hands[0].owner_user_id != current_user.id:
            raise HTTPException(409, "No main bet of yours on this seat.")
        hand = seat.hands[0]
        remaining = max(0, hand.bet_amount - payload.amount)
        if remaining < engine.rules.min_bet:
            remaining = 0
        refund = hand.bet_amount - remaining
        if remaining:
            hand.bet_amount = remaining
        else:
            seat.hands.clear()
            stored = db.scalar(select(Hand).filter_by(round_id=row.id, seat_id=payload.seat_id, split_index=0))
            if stored:
                db.delete(stored)
    else:
        bet = next((b for b in engine.state.side_bets if b.owner_user_id == current_user.id
                    and b.seat_id == payload.seat_id and b.bet_type == payload.bet_type
                    and b.status == "ACTIVE"), None)
        if not bet:
            raise HTTPException(409, "No side bet of yours on this spot.")
        refund = min(payload.amount, bet.amount)
        bet.amount -= refund
        if not bet.amount:
            engine.state.side_bets.remove(bet)
    apply_wallet_delta(db, user_id=current_user.id, delta_amount=refund,
                       reason="REFUND", round_id=row.id)
    sync_round_and_hands(db, round_row=row, engine=engine)
    write_audit_log(db, table_id=table.id, actor_user_id=current_user.id,
                    action="BET_REDUCED", before_json=None,
                    after_json={"seat_id": payload.seat_id, "bet_type": payload.bet_type,
                                "refund": refund, "round_number": row.round_number})
    db.commit()
    return _broadcast_state_updated(db, table, trigger="BET_REDUCED", viewer_user=current_user)


@router.post("/{table_id}/action", response_model=TableDetailResponse)
def player_action(
    payload: PlayerActionRequest,
    table: BlackjackTable = Depends(get_accessible_table),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> TableDetailResponse:
    db.execute(select(BlackjackTable.id).filter_by(id=table.id).with_for_update())
    shoe = get_latest_shoe(db, table.id)
    current_round = get_latest_round(db, table.id)
    if current_round and expired(current_round):
        raise HTTPException(status_code=409, detail="Time expired. Wait for the next turn.")
    if current_round is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No active round.",
        )

    engine = load_engine(table, shoe, current_round)
    allowed, err = check_action_authorization(
        db,
        table=table,
        engine=engine,
        action=payload.action,
        actor=current_user,
    )
    if not allowed:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=err or "You are not authorized to act on this seat.",
        )

    if payload.card_code and not can_deal(table, current_user):
        raise HTTPException(status_code=403, detail="Only the dealer can supply a card.")
    before_fsm = engine.state.fsm_state.value
    current_hand = engine.current_hand()
    hand_owner_id = current_hand.owner_user_id if current_hand is not None else None
    hand_seat_id = current_hand.seat_id if current_hand is not None else None

    try:
        result = engine.apply_action(
            payload.action,
            card_code=payload.card_code,
            insurance_amount=payload.insurance_amount,
            source="MANUAL",
        )
        if result.wallet_delta != 0 and result.wallet_reason is not None:
            wallet_owner_id = resolve_wallet_user_for_hand(
                db,
                table,
                result.seat_id or hand_seat_id,
                hand_owner_id,
                current_user.id,
            )
            if current_user.hazard_id and wallet_owner_id != current_user.id and result.wallet_delta < 0:
                raise HTTPException(403, "Only the player may spend their shared chips.")
            apply_wallet_delta(
                db,
                user_id=wallet_owner_id,
                delta_amount=result.wallet_delta,
                reason=result.wallet_reason,
                round_id=current_round.id,
            )
    except (EngineError, InsufficientFundsError) as exc:
        db.rollback()
        raise _engine_error_to_http(exc) from exc

    sync_shoe(db, shoe, engine.shoe)
    hand_rows = sync_round_and_hands(db, round_row=current_round, engine=engine)

    if payload.action == PlayerAction.SPLIT and result.seat_id is not None:
        seat_state = engine.state.get_seat(result.seat_id)
        reconcile_split_hand_cards(
            db,
            hand_rows=hand_rows,
            seat_id=result.seat_id,
            seat_hands=seat_state.hands,
        )
    elif result.revealed_hole_card and result.card_code is not None:
        record_hole_card_reveal(
            db,
            dealer_hand_row=hand_rows[(DEALER_ZONE, 0)],
            revealed_card_code=result.card_code,
            source="MANUAL",
        )
    elif result.card_code is not None and result.seat_id is not None and result.split_index is not None:
        seat_state = engine.state.get_seat(result.seat_id)
        hand_state = seat_state.hands[result.split_index]
        append_hand_card(
            db,
            hand_row=hand_rows[(result.seat_id, result.split_index)],
            position_index=len(hand_state.cards) - 1,
            card_code=result.card_code,
            is_hidden=False,
            source="MANUAL",
        )

    settlements: list[dict[str, Any]] = []
    if engine.state.fsm_state == FSMState.SETTLEMENT:
        settlements = settle_round_atomic(db, round_row=current_round, engine=engine)

    write_audit_log(
        db,
        table_id=table.id,
        actor_user_id=current_user.id,
        action=f"ACTION_{payload.action.value}",
        before_json={"fsm_state": before_fsm},
        after_json={
            "fsm_state": engine.state.fsm_state.value,
            "card_code": result.card_code,
            "wallet_delta": result.wallet_delta,
            "settlements": settlements,
        },
    )
    db.commit()
    return _broadcast_state_updated(
        db,
        table,
        trigger=f"PLAYER_ACTION:{payload.action.value}",
        viewer_user=current_user,
    )


# ---------------------------------------------------------------------------
# Manual Card Injection & Vision Event Review
# ---------------------------------------------------------------------------
def _apply_card_to_db(
    db: Session,
    *,
    table: BlackjackTable,
    current_round: Round,
    shoe: Shoe,
    zone_id: str,
    card_code: str,
    is_hidden: bool,
    source: str,
    actor_user_id: str,
    hand_index: int | None = None,
    vision_event_id: str | None = None,
) -> dict[str, Any]:
    engine = load_engine(table, shoe, current_round)
    before_fsm = engine.state.fsm_state.value

    result = engine.deal_card(
        zone_id,
        card_code,
        is_hidden=is_hidden,
        source=source,
        hand_index=hand_index,
    )
    sync_shoe(db, shoe, engine.shoe)
    hand_rows = sync_round_and_hands(db, round_row=current_round, engine=engine)

    if zone_id == DEALER_ZONE:
        target_row = hand_rows[(DEALER_ZONE, 0)]
        pos = len(engine.state.dealer.cards) - 1
        actual_hidden = engine.state.dealer.cards[pos].is_hidden
    else:
        seat_state = engine.state.get_seat(zone_id)
        split_idx = result.split_index or 0
        target_row = hand_rows[(zone_id, split_idx)]
        pos = len(seat_state.hands[split_idx].cards) - 1
        actual_hidden = False

    append_hand_card(
        db,
        hand_row=target_row,
        position_index=pos,
        card_code=card_code,
        is_hidden=actual_hidden,
        source=source,
        vision_event_id=vision_event_id,
    )

    settlements: list[dict[str, Any]] = []
    if engine.state.fsm_state == FSMState.SETTLEMENT:
        settlements = settle_round_atomic(db, round_row=current_round, engine=engine)

    write_audit_log(
        db,
        table_id=table.id,
        actor_user_id=actor_user_id,
        action="CARD_DEALT",
        before_json={"fsm_state": before_fsm},
        after_json={
            "zone_id": zone_id,
            "card_code": card_code,
            "is_hidden": actual_hidden,
            "source": source,
            "vision_event_id": vision_event_id,
            "fsm_state": engine.state.fsm_state.value,
            "settlements": settlements,
        },
    )
    return {"fsm_state": engine.state.fsm_state.value, "settlements": settlements}


@router.post("/{table_id}/cards/manual", response_model=TableDetailResponse)
def deal_manual_card(
    payload: ManualCardRequest,
    table: BlackjackTable = Depends(get_owned_table),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> TableDetailResponse:
    db.execute(select(BlackjackTable.id).where(BlackjackTable.id == table.id).with_for_update())
    shoe = get_latest_shoe(db, table.id)
    current_round = get_latest_round(db, table.id)
    if current_round is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No active round. Start a round and place bets first.",
        )

    try:
        _apply_card_to_db(
            db,
            table=table,
            current_round=current_round,
            shoe=shoe,
            zone_id=payload.zone_id,
            card_code=payload.card_code,
            is_hidden=payload.is_hidden,
            source="MANUAL",
            actor_user_id=current_user.id,
            hand_index=payload.hand_index,
        )
    except (EngineError, InsufficientFundsError) as exc:
        db.rollback()
        raise _engine_error_to_http(exc) from exc

    db.commit()
    return _broadcast_state_updated(db, table, trigger="MANUAL_CARD")


@router.get("/{table_id}/pending-events", response_model=list[PendingVisionEventView])
def get_pending_vision_events(
    table: BlackjackTable = Depends(get_owned_table),
    db: Session = Depends(get_db),
) -> list[PendingVisionEventView]:
    return list_pending_vision_events(db, table)


@router.patch("/{table_id}/vision-events/{event_id}", response_model=VisionEventResponse)
def review_vision_event(
    event_id: str,
    payload: VisionEventReviewRequest,
    table: BlackjackTable = Depends(get_owned_table),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> VisionEventResponse:
    db.execute(select(BlackjackTable.id).filter_by(id=table.id).with_for_update())
    try:
        normalized_event_id = str(uuid.UUID(event_id))
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid vision event UUID.",
        ) from exc

    event = db.execute(
        select(VisionEvent).where(
            VisionEvent.id == normalized_event_id,
            VisionEvent.table_id == table.id,
        )
    ).scalar_one_or_none()
    if event is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Vision event not found.")

    if event.status in {"APPROVED", "REJECTED", "OVERRIDDEN"}:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=f"Vision event has already been reviewed ({event.status}).",
        )

    before = {"status": event.status, "zone_id": event.zone_id, "card_code": event.card_code}
    applied = False

    if payload.decision == "REJECT":
        event.status = "REJECTED"
    else:
        target_zone = event.zone_id
        target_card = event.card_code
        if payload.decision == "OVERRIDE":
            assert payload.replacement_card_code is not None
            target_card = payload.replacement_card_code
            if payload.replacement_zone_id is not None:
                target_zone = payload.replacement_zone_id
            event.card_code = target_card
            event.zone_id = target_zone
            event.status = "OVERRIDDEN"
        else:
            event.status = "APPROVED"

        if payload.apply_to_round:
            current_round = get_latest_round(db, table.id)
            if current_round is None:
                db.rollback()
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="No active round to apply vision event card.",
                )
            shoe = get_latest_shoe(db, table.id)
            try:
                apply_card_or_reveal_to_db(
                    db,
                    table=table,
                    current_round=current_round,
                    shoe=shoe,
                    zone_id=target_zone,
                    card_code=target_card,
                    is_hidden=(target_card == HIDDEN_CARD),
                    source=f"VISION_{event.status}",
                    actor_user_id=current_user.id,
                    vision_event_id=event.id,
                )
                event.round_id = current_round.id
                applied = True
            except (EngineError, InsufficientFundsError) as exc:
                db.rollback()
                raise _engine_error_to_http(exc) from exc

    write_audit_log(
        db,
        table_id=table.id,
        actor_user_id=current_user.id,
        action=f"VISION_EVENT_{event.status}",
        before_json=before,
        after_json={
            "status": event.status,
            "zone_id": event.zone_id,
            "card_code": event.card_code,
            "applied_to_round": applied,
        },
    )
    db.commit()
    get_crop(table.id, event.id, remove=True)
    conn = get_camera_hub().get_connection(table.id)
    if conn and applied and event.source == "YOLO":
        conn.reviewed_tracks.append((event.track_id, event.status, event.card_code))
    _broadcast_state_updated(db, table, trigger=f"VISION_EVENT_{event.status}")
    return VisionEventResponse(
        id=event.id,
        table_id=event.table_id,
        round_id=event.round_id,
        zone_id=event.zone_id,
        card_code=event.card_code,
        confidence=event.confidence,
        status=event.status,
        applied_to_round=applied,
    )


# ---------------------------------------------------------------------------
# Undo, Faucet Reset & History
# ---------------------------------------------------------------------------
@router.post("/{table_id}/undo", response_model=UndoResponse)
def undo_last_card(
    table: BlackjackTable = Depends(get_owned_table),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
) -> UndoResponse:
    db.execute(select(BlackjackTable.id).filter_by(id=table.id).with_for_update())
    shoe = get_latest_shoe(db, table.id)
    current_round = get_latest_round(db, table.id)
    if current_round is None:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="No round available to undo.",
        )

    engine = load_engine(table, shoe, current_round)
    before_json = {
        "round_id": current_round.id,
        "fsm_state": engine.state.fsm_state.value,
        "dealer_total": engine.state.dealer.score.best_total,
        "dealer_hole_revealed": engine.state.dealer.hole_revealed,
        "cards_dealt": engine.shoe.cards_dealt,
        "settled_at": current_round.settled_at.isoformat() if current_round.settled_at else None,
    }
    was_settled = current_round.settled_at is not None

    try:
        undo_info = engine.undo_last_card()
        # If the undone card had triggered settlement, atomically reverse un-reversed payout/refund entries.
        if was_settled and engine.state.fsm_state != FSMState.SETTLEMENT:
            ledger_rows = db.execute(
                select(BankrollLedger).where(
                    BankrollLedger.round_id == current_round.id,
                    BankrollLedger.reason.in_(("PAYOUT", "REFUND", "UNDO")),
                )
            ).scalars().all()
            net_by_user: dict[str, int] = defaultdict(int)
            for row in ledger_rows:
                net_by_user[row.user_id] += int(row.delta_amount)
            for uid, net_credited in net_by_user.items():
                if net_credited != 0:
                    apply_wallet_delta(
                        db,
                        user_id=uid,
                        delta_amount=-net_credited,
                        reason="UNDO",
                        round_id=current_round.id,
                    )
            current_round.settled_at = None
    except (EngineError, InsufficientFundsError) as exc:
        db.rollback()
        raise _engine_error_to_http(exc) from exc

    removed_card_id = soft_remove_last_card_row(db, round_row=current_round, undo_info=undo_info)
    sync_shoe(db, shoe, engine.shoe)
    sync_round_and_hands(db, round_row=current_round, engine=engine)

    after_json = {
        "round_id": current_round.id,
        "fsm_state": engine.state.fsm_state.value,
        "dealer_total": engine.state.dealer.score.best_total,
        "dealer_hole_revealed": engine.state.dealer.hole_revealed,
        "cards_dealt": engine.shoe.cards_dealt,
        "removed_hand_card_id": removed_card_id,
        "undone_card": undo_info["card_code"],
        "undone_zone": undo_info["zone_id"],
        "settled_at": current_round.settled_at.isoformat() if current_round.settled_at else None,
    }
    write_audit_log(
        db,
        table_id=table.id,
        actor_user_id=current_user.id,
        action="UNDO_LAST_CARD",
        before_json=before_json,
        after_json=after_json,
    )
    db.commit()
    detail = _broadcast_state_updated(db, table, trigger="UNDO_LAST_CARD")
    return UndoResponse(
        undone={**undo_info, "removed_hand_card_id": removed_card_id},
        table=detail,
    )


@router.post("/{table_id}/faucet/reset", response_model=FaucetResetResponse)
def faucet_reset(
    table: BlackjackTable = Depends(get_accessible_table),
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    settings: Settings = Depends(get_settings),
) -> FaucetResetResponse:
    if current_user.hazard_id:
        raise HTTPException(403, "Shared chips cannot be reset.")
    previous, current = reset_wallet_balance(
        db,
        user_id=current_user.id,
        target_balance=settings.default_faucet_chips,
    )
    write_audit_log(
        db,
        table_id=table.id,
        actor_user_id=current_user.id,
        action="FAUCET_RESET",
        before_json={"chip_balance": previous},
        after_json={"chip_balance": current},
    )
    db.commit()
    _broadcast_state_updated(db, table, trigger="FAUCET_RESET")
    return FaucetResetResponse(
        user_id=current_user.id,
        previous_balance=previous,
        chip_balance=current,
    )


@router.get("/{table_id}/history", response_model=TableHistoryResponse)
def get_table_history(
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    table: BlackjackTable = Depends(get_owned_table),
    db: Session = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> TableHistoryResponse:
    total = int(
        db.execute(
            select(func.count(Round.id)).where(Round.table_id == table.id)
        ).scalar_one()
    )
    rounds = db.execute(
        select(Round)
        .where(Round.table_id == table.id)
        .order_by(Round.round_number.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
    ).scalars().all()

    round_ids = [r.id for r in rounds]
    ledger_by_round: dict[str, tuple[int, int | None]] = {}
    if round_ids:
        ledger_rows = db.execute(
            select(BankrollLedger)
            .where(BankrollLedger.round_id.in_(round_ids))
            .order_by(BankrollLedger.created_at.asc(), BankrollLedger.id.asc())
        ).scalars().all()
        grouped_ledger: dict[str, list[BankrollLedger]] = defaultdict(list)
        for lr in ledger_rows:
            if lr.round_id is not None:
                grouped_ledger[lr.round_id].append(lr)
        for rid, entries in grouped_ledger.items():
            net_delta = sum(int(e.delta_amount) for e in entries)
            ending_balance = int(entries[-1].balance_after) if entries else None
            ledger_by_round[rid] = (net_delta, ending_balance)

    items: list[HistoryRoundItem] = []
    for r in rounds:
        hands = db.execute(
            select(Hand)
            .where(Hand.round_id == r.id)
            .order_by(Hand.seat_id.asc(), Hand.split_index.asc())
        ).scalars().all()
        hand_ids = [h.id for h in hands]
        active_cards_map: dict[str, list[CardView]] = defaultdict(list)
        removed_count = 0
        if hand_ids:
            all_cards = db.execute(
                select(HandCard)
                .where(HandCard.hand_id.in_(hand_ids))
                .order_by(HandCard.position_index.asc(), HandCard.added_at.asc())
            ).scalars().all()
            for c in all_cards:
                if c.removed_at is not None:
                    removed_count += 1
                else:
                    display_code = HIDDEN_CARD if (c.is_hidden and not r.dealer_hole_revealed) else c.card_code
                    active_cards_map[c.hand_id].append(
                        CardView(
                            card_code=display_code,
                            position_index=c.position_index,
                            is_hidden=(c.is_hidden and not r.dealer_hole_revealed),
                            source=c.source,
                        )
                    )

        dealer_cards: list[CardView] = []
        dealer_total = 0
        player_hands: list[dict[str, Any]] = []
        for h in hands:
            if h.seat_id == DEALER_ZONE:
                dealer_cards = active_cards_map[h.id]
                dealer_total = h.best_total
            else:
                player_hands.append(
                    {
                        "id": h.id,
                        "seat_id": h.seat_id,
                        "split_index": h.split_index,
                        "bet_amount": h.bet_amount,
                        "insurance_amount": h.insurance_amount,
                        "status": h.status,
                        "outcome": h.outcome,
                        "payout_amount": h.payout_amount,
                        "best_total": h.best_total,
                        "is_soft": h.is_soft,
                        "is_blackjack": h.is_blackjack,
                        "cards": [c.model_dump() for c in active_cards_map[h.id]],
                    }
                )

        r_net_delta, r_ending_balance = ledger_by_round.get(r.id, (0, None))
        items.append(
            HistoryRoundItem(
                id=r.id,
                round_number=r.round_number,
                shoe_id=r.shoe_id,
                fsm_state=r.fsm_state,
                dealer_hole_revealed=r.dealer_hole_revealed,
                started_at=r.started_at,
                settled_at=r.settled_at,
                dealer_cards=dealer_cards,
                dealer_total=dealer_total,
                hands=player_hands,
                removed_cards_count=removed_count,
                net_delta=r_net_delta,
                ending_balance=r_ending_balance,
            )
        )

    vision_rows = db.execute(
        select(VisionEvent.status, VisionEvent.confidence).where(VisionEvent.table_id == table.id)
    ).all()
    total_detections = len(vision_rows)
    auto_accepted_count = sum(1 for st, _ in vision_rows if st == "AUTO_ACCEPTED")
    approved_count = sum(1 for st, _ in vision_rows if st == "APPROVED")
    overridden_count = sum(1 for st, _ in vision_rows if st == "OVERRIDDEN")
    rejected_count = sum(1 for st, _ in vision_rows if st == "REJECTED")
    pending_reviews = sum(1 for st, _ in vision_rows if st == "PENDING_REVIEW")

    auto_accept_rate = round(auto_accepted_count / total_detections, 4) if total_detections > 0 else None
    override_rate = round(overridden_count / total_detections, 4) if total_detections > 0 else None
    avg_confidence = (
        round(sum(float(conf) for _, conf in vision_rows) / total_detections, 4)
        if total_detections > 0
        else None
    )

    telemetry = {
        "mode": "MODEL_AVAILABLE" if available() else "SIMULATOR_ONLY",
        "total_detections": total_detections,
        "auto_accepted_count": auto_accepted_count,
        "approved_count": approved_count,
        "overridden_count": overridden_count,
        "rejected_count": rejected_count,
        "auto_accept_rate": auto_accept_rate,
        "override_rate": override_rate,
        "avg_confidence": avg_confidence,
        "pending_reviews": pending_reviews,
        **metrics(db, table.id),
    }
    return TableHistoryResponse(
        table_id=table.id,
        page=page,
        page_size=page_size,
        total=total,
        items=items,
        telemetry=telemetry,
    )


@router.get("/{table_id}/vision-crops/{event_id}")
def card_crop(event_id: str, table: BlackjackTable = Depends(get_owned_table)):
    jpeg = get_crop(table.id, event_id)
    if jpeg is None:
        raise HTTPException(404, "Expired preview")
    return Response(jpeg, media_type="image/jpeg", headers={"Cache-Control":"no-store"})

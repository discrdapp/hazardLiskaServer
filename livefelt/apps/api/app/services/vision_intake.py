"""VisionDetectionEvent intake, idempotency, confidence routing, and pending queue helpers."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from app.db.models import AuditLog, BlackjackTable, Hand, HandCard, Round, Shoe, User, VisionEvent
from app.engine import (
    DEALER_ZONE,
    HIDDEN_CARD,
    DuplicateCardError,
    EngineError,
    FSMState,
    PlayerAction,
)
from app.schemas.api import PlayerActionRequest, TableDetailResponse
from app.schemas.ws import PendingVisionEventView, VisionDetectionEvent
from app.services.game_service import (
    append_hand_card,
    build_table_detail,
    check_action_authorization,
    get_latest_round,
    get_latest_shoe,
    load_engine,
    reconcile_split_hand_cards,
    record_hole_card_reveal,
    resolve_wallet_user_for_hand,
    settle_round_atomic,
    sync_round_and_hands,
    sync_shoe,
    write_audit_log,
)
from app.services.ledger import InsufficientFundsError, apply_wallet_delta

DEFAULT_AUTO_ACCEPT_THRESHOLD = 0.80
DEFAULT_REVIEW_THRESHOLD = 0.55


def resolve_thresholds(thresholds: dict[str, Any] | None) -> tuple[float, float]:
    """Return (auto_accept_threshold, review_threshold) supporting camelCase & snake_case keys."""
    raw = thresholds or {}
    auto_accept = float(
        raw.get("autoAcceptThreshold", raw.get("auto_accept_confidence", DEFAULT_AUTO_ACCEPT_THRESHOLD))
    )
    review = float(
        raw.get("reviewThreshold", raw.get("review_confidence", DEFAULT_REVIEW_THRESHOLD))
    )
    auto_accept = max(0.0, min(1.0, auto_accept))
    review = max(0.0, min(auto_accept, review))
    return auto_accept, review


@dataclass(slots=True)
class IntakeResult:
    outcome: str  # "DUPLICATE" | "OVERLAY_ONLY" | "AUTO_ACCEPTED" | "RECONCILIATION_REQUIRED"
    event_id: str
    reason: str
    message: str
    table: TableDetailResponse | None = None
    pending_event: PendingVisionEventView | None = None
    outbound_events: list[tuple[str, dict[str, Any]]] = field(default_factory=list)


def _classify_reconciliation_reason(
    *,
    table: BlackjackTable,
    shoe: Shoe,
    current_round: Round | None,
    zone_id: str,
    card_code: str,
    confidence: float,
    is_hidden: bool,
    hand_index: int | None,
    live_consensus: bool = False,
) -> tuple[bool, str, str]:
    """Check whether a detection can legally auto-commit without modifying state.

    Returns (can_commit, reason_code, human_message).
    """
    auto_accept, _ = resolve_thresholds(table.thresholds_json)

    if zone_id == "DISCARD":
        return False, "DISCARD_ZONE", f"Card {card_code} detected in DISCARD pile (ignored for dealing)."

    if current_round is None:
        return False, "UNEXPECTED_PHASE", "No active round started yet."

    engine = load_engine(table, shoe, current_round)
    fsm = engine.state.fsm_state

    # Check shoe duplicate first when card is non-hidden.
    if card_code != HIDDEN_CARD and not engine.shoe.can_deal_card(card_code):
        return (
            False,
            "DUPLICATE_CARD",
            f"Impossible duplicate {card_code}: 0 copies remaining in {engine.shoe.deck_count}-deck shoe.",
        )

    # Check if this detection is a dealer hole-card reveal during DEALER_TURN.
    is_hole_reveal = (
        fsm == FSMState.DEALER_TURN
        and zone_id == DEALER_ZONE
        and not engine.state.dealer.hole_revealed
        and len(engine.state.dealer.cards) >= 2
        and card_code != HIDDEN_CARD
    )

    try:
        if is_hole_reveal:
            engine.apply_action(
                PlayerAction.REVEAL_HOLE_CARD,
                card_code=card_code,
                source="SIMULATOR",
            )
        else:
            engine.deal_card(
                zone_id,
                card_code,
                is_hidden=(is_hidden or card_code == HIDDEN_CARD),
                source="SIMULATOR",
                hand_index=hand_index,
            )
    except DuplicateCardError as exc:
        return False, "DUPLICATE_CARD", str(exc)
    except EngineError as exc:
        msg = str(exc)
        if "state" in msg.lower() or fsm in {
            FSMState.IDLE,
            FSMState.WAITING_FOR_BETS,
            FSMState.INSURANCE_OFFER,
            FSMState.SETTLEMENT,
            FSMState.ROUND_CLEANUP,
        }:
            return False, "UNEXPECTED_PHASE", msg
        return False, "UNEXPECTED_ZONE", msg

    if confidence < auto_accept and not (live_consensus and confidence >= 0.65 - 1e-9 and auto_accept <= 0.8):
        return (
            False,
            "LOW_CONFIDENCE",
            f"Confidence {confidence:.0%} is below auto-accept threshold {auto_accept:.0%}.",
        )

    return True, "OK", "Ready to auto-commit."


def _to_pending_view(
    event: VisionEvent,
    *,
    reason: str,
    message: str,
) -> PendingVisionEventView:
    return PendingVisionEventView(
        crop_url=("/api/v1/tables/" + event.table_id + "/vision-crops/" + event.id) if event.source == "YOLO" else None,
        id=event.id,
        table_id=event.table_id,
        round_id=event.round_id,
        zone_id=event.zone_id,
        card_code=event.card_code,
        confidence=float(event.confidence),
        bbox_norm=[float(v) for v in (event.bbox_norm_json or [0.35, 0.35, 0.65, 0.65])],
        source=event.source,
        status=event.status,
        reason=reason,
        message=message,
        frame_seq=int(event.frame_seq),
        track_id=event.track_id,
        created_at=event.created_at.isoformat(),
    )


def _queue_review(db: Session, event: VisionEvent, reason: str, message: str) -> None:
    db.add(event)
    write_audit_log(
        db, table_id=event.table_id, actor_user_id=None,
        action="VISION_REVIEW_REQUESTED", before_json=None,
        after_json={"vision_event_id": event.id, "reason": reason, "message": message},
    )
    db.commit()


def list_pending_vision_events(db: Session, table: BlackjackTable) -> list[PendingVisionEventView]:
    rows = db.execute(
        select(VisionEvent)
        .where(
            VisionEvent.table_id == table.id,
            VisionEvent.status == "PENDING_REVIEW",
        )
        .order_by(VisionEvent.created_at.asc())
    ).scalars().all()

    if not rows:
        return []
    # A later snapshot cannot reconstruct an occlusion or the original vote.
    reviews = {
        data["vision_event_id"]: data
        for data in db.scalars(select(AuditLog.after_json).where(
            AuditLog.table_id == table.id,
            AuditLog.action == "VISION_REVIEW_REQUESTED",
            AuditLog.after_json["vision_event_id"].as_string().in_([r.id for r in rows]),
        ))
    }
    shoe = get_latest_shoe(db, table.id)
    current_round = get_latest_round(db, table.id)
    items: list[PendingVisionEventView] = []
    for row in rows:
        if original := reviews.get(row.id):
            items.append(_to_pending_view(row, reason=original["reason"], message=original["message"]))
            continue
        _, reason, message = _classify_reconciliation_reason(
            table=table,
            shoe=shoe,
            current_round=current_round,
            zone_id=row.zone_id,
            card_code=row.card_code,
            confidence=float(row.confidence),
            is_hidden=(row.card_code == HIDDEN_CARD),
            hand_index=None,
        )
        if reason == "OK":
            reason = "MANUAL_REVIEW"
            message = f"Queued for manual confirmation ({row.confidence:.0%})."
        items.append(_to_pending_view(row, reason=reason, message=message))
    return items


def apply_card_or_reveal_to_db(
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
    """Apply a dealt card or dealer hole-card reveal transactionally to engine + DB."""
    engine = load_engine(table, shoe, current_round)
    before_fsm = engine.state.fsm_state.value

    is_hole_reveal = (
        engine.state.fsm_state == FSMState.DEALER_TURN
        and zone_id == DEALER_ZONE
        and not engine.state.dealer.hole_revealed
        and len(engine.state.dealer.cards) >= 2
        and card_code != HIDDEN_CARD
    )

    if is_hole_reveal:
        result = engine.apply_action(
            PlayerAction.REVEAL_HOLE_CARD,
            card_code=card_code,
            source=source,
        )
        sync_shoe(db, shoe, engine.shoe)
        hand_rows = sync_round_and_hands(db, round_row=current_round, engine=engine)
        record_hole_card_reveal(
            db,
            dealer_hand_row=hand_rows[(DEALER_ZONE, 0)],
            revealed_card_code=result.card_code or card_code,
            source=source,
        )
        actual_hidden = False
    else:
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
            target_row: Hand = hand_rows[(DEALER_ZONE, 0)]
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
        action="HOLE_CARD_REVEALED" if is_hole_reveal else "CARD_DEALT",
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
    return {
        "fsm_state": engine.state.fsm_state.value,
        "settlements": settlements,
        "revealed_hole_card": is_hole_reveal,
    }


def apply_player_action_atomic(
    db: Session,
    *,
    table: BlackjackTable,
    current_round: Round,
    shoe: Shoe,
    payload: PlayerActionRequest,
    actor_user_id: str,
    source: str = "MANUAL",
) -> TableDetailResponse:
    """Execute an authoritative player action and persist wallet/hand/round updates atomically."""
    engine = load_engine(table, shoe, current_round)
    before_fsm = engine.state.fsm_state.value
    current_hand = engine.current_hand()
    hand_owner_id = current_hand.owner_user_id if current_hand is not None else None
    hand_seat_id = current_hand.seat_id if current_hand is not None else None

    actor = db.execute(select(User).where(User.id == actor_user_id)).scalar_one_or_none()
    if actor is not None:
        allowed, err = check_action_authorization(
            db,
            table=table,
            engine=engine,
            action=payload.action,
            actor=actor,
        )
        if not allowed:
            raise PermissionError(err or "Forbidden.")

    result = engine.apply_action(
        payload.action,
        card_code=payload.card_code,
        insurance_amount=payload.insurance_amount,
        source=source,
    )
    if result.wallet_delta != 0 and result.wallet_reason is not None:
        wallet_user_id = resolve_wallet_user_for_hand(
            db,
            table,
            result.seat_id or hand_seat_id,
            hand_owner_id,
            actor_user_id,
        )
        apply_wallet_delta(
            db,
            user_id=wallet_user_id,
            delta_amount=result.wallet_delta,
            reason=result.wallet_reason,
            round_id=current_round.id,
        )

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
            source=source,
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
            source=source,
        )

    settlements: list[dict[str, Any]] = []
    if engine.state.fsm_state == FSMState.SETTLEMENT:
        settlements = settle_round_atomic(db, round_row=current_round, engine=engine)

    write_audit_log(
        db,
        table_id=table.id,
        actor_user_id=actor_user_id,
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
    return build_table_detail(db, table, viewer_user=actor)


def ingest_vision_detection(
    db: Session,
    *,
    table: BlackjackTable,
    event: VisionDetectionEvent,
    actor_user_id: str,
    force_review: str | None = None,
    live_consensus: bool = False,
    locked_state: tuple[Shoe, Round] | None = None,
) -> IntakeResult:
    """Route a VisionDetectionEvent using idempotent eventId dedup and confidence thresholds."""
    # Idempotent eventId dedup against persisted VisionEvent rows.
    existing = db.execute(
        select(VisionEvent).where(VisionEvent.id == event.event_id)
    ).scalar_one_or_none()
    if existing is not None:
        return IntakeResult(
            outcome="DUPLICATE",
            event_id=event.event_id,
            reason="DUPLICATE_EVENT_ID",
            message=f"Detection event {event.event_id} was already processed ({existing.status}).",
            outbound_events=[],
        )

    auto_accept, review = resolve_thresholds(table.thresholds_json)
    effective_hidden = bool(event.is_hidden or event.card_code == HIDDEN_CARD)

    overlay_payload = {
        "event_id": event.event_id,
        "frame_seq": event.frame_seq,
        "track_id": event.track_id,
        "zone_id": event.zone_id,
        "card_code": event.card_code,
        "confidence": event.confidence,
        "bbox_norm": event.bbox_norm,
        "source": event.source,
        "disposition": "OVERLAY_ONLY",
        "reason": "LOW_CONFIDENCE",
    }

    # Discard zone is non-dealing: emit transient overlay without writing invalid zone to vision_events.
    if event.zone_id == "DISCARD":
        overlay_payload["disposition"] = "DISCARD_ZONE"
        overlay_payload["reason"] = "DISCARD_ZONE"
        return IntakeResult(
            outcome="OVERLAY_ONLY",
            event_id=event.event_id,
            reason="DISCARD_ZONE",
            message=f"Detected {event.card_code} in DISCARD pile ({event.confidence:.0%}).",
            outbound_events=[("VISION_OVERLAY", overlay_payload)],
        )

    # Below review threshold: broadcast transient overlay only.
    if event.confidence < review:
        overlay_payload["disposition"] = "BELOW_THRESHOLD"
        overlay_payload["reason"] = "LOW_CONFIDENCE"
        return IntakeResult(
            outcome="OVERLAY_ONLY",
            event_id=event.event_id,
            reason="LOW_CONFIDENCE",
            message=f"Transient overlay {event.card_code} ({event.confidence:.0%} < {review:.0%}).",
            outbound_events=[("VISION_OVERLAY", overlay_payload)],
        )

    shoe, current_round = locked_state or (get_latest_shoe(db, table.id), get_latest_round(db, table.id))

    can_commit, reason, message = _classify_reconciliation_reason(
        table=table,
        shoe=shoe,
        current_round=current_round,
        zone_id=event.zone_id,
        card_code=event.card_code,
        confidence=event.confidence,
        is_hidden=effective_hidden,
        hand_index=event.hand_index,
        live_consensus=live_consensus and event.source == "YOLO" and not effective_hidden,
    )

    if force_review and reason != "DUPLICATE_CARD":
        can_commit, reason, message = False, "CHECK_TRACK", force_review
    if can_commit and current_round is not None:
        ve = VisionEvent(
            id=event.event_id,
            table_id=table.id,
            round_id=current_round.id,
            camera_session_id=event.camera_session_id,
            frame_seq=event.frame_seq,
            track_id=event.track_id,
            zone_id=event.zone_id,
            card_code=event.card_code,
            confidence=event.confidence,
            bbox_norm_json=event.bbox_norm,
            source=event.source,
            status="AUTO_ACCEPTED",
        )
        db.add(ve)
        db.flush()

        try:
            apply_info = apply_card_or_reveal_to_db(
                db,
                table=table,
                current_round=current_round,
                shoe=shoe,
                zone_id=event.zone_id,
                card_code=event.card_code,
                is_hidden=effective_hidden,
                source=event.source,
                actor_user_id=actor_user_id,
                hand_index=event.hand_index,
                vision_event_id=ve.id,
            )
            # Build under the table lock. Publish only after a successful commit.
            db.flush()
            table_detail = build_table_detail(db, table, locked_state=(shoe, current_round))
            pending_list = list_pending_vision_events(db, table)
            db.commit()
        except (EngineError, InsufficientFundsError) as exc:
            db.rollback()
            # Race/edge fallback: queue as pending review instead of dropping.
            ve_pending = VisionEvent(
                id=event.event_id,
                table_id=table.id,
                round_id=current_round.id,
                camera_session_id=event.camera_session_id,
                frame_seq=event.frame_seq,
                track_id=event.track_id,
                zone_id=event.zone_id,
                card_code=event.card_code,
                confidence=event.confidence,
                bbox_norm_json=event.bbox_norm,
                source=event.source,
                status="PENDING_REVIEW",
            )
            _queue_review(db, ve_pending, "ENGINE_REJECTED", str(exc))
            pending_view = _to_pending_view(
                ve_pending,
                reason="ENGINE_REJECTED",
                message=str(exc),
            )
            overlay_payload["disposition"] = "RECONCILIATION_REQUIRED"
            overlay_payload["reason"] = "ENGINE_REJECTED"
            return IntakeResult(
                outcome="RECONCILIATION_REQUIRED",
                event_id=event.event_id,
                reason="ENGINE_REJECTED",
                message=str(exc),
                pending_event=pending_view,
                outbound_events=[
                    ("VISION_OVERLAY", overlay_payload),
                    ("RECONCILIATION_REQUIRED", {"event": pending_view.model_dump()}),
                ],
            )

        overlay_payload["disposition"] = "AUTO_ACCEPTED"
        overlay_payload["reason"] = "AUTO_ACCEPTED"
        return IntakeResult(
            outcome="AUTO_ACCEPTED",
            event_id=event.event_id,
            reason="AUTO_ACCEPTED",
            message=f"Auto-accepted {event.card_code} into {event.zone_id} ({event.confidence:.0%}).",
            table=table_detail,
            outbound_events=[
                ("VISION_OVERLAY", overlay_payload),
                (
                    "CARD_COMMITTED",
                    {
                        "event_id": event.event_id,
                        "zone_id": event.zone_id,
                        "card_code": event.card_code,
                        "confidence": event.confidence,
                        "source": event.source,
                        "revealed_hole_card": apply_info["revealed_hole_card"],
                        "fsm_state": apply_info["fsm_state"],
                    },
                ),
                (
                    "STATE_UPDATED",
                    {
                        "table": table_detail.model_dump(mode="json"),
                        "pending_events": [p.model_dump() for p in pending_list],
                        "trigger": "VISION_AUTO_ACCEPT",
                    },
                ),
            ],
        )

    # Queue in pending review (confidence between review..autoAccept, unexpected zone/phase, or duplicate card).
    ve_review = VisionEvent(
        id=event.event_id,
        table_id=table.id,
        round_id=current_round.id if current_round is not None else None,
        camera_session_id=event.camera_session_id,
        frame_seq=event.frame_seq,
        track_id=event.track_id,
        zone_id=event.zone_id,
        card_code=event.card_code,
        confidence=event.confidence,
        bbox_norm_json=event.bbox_norm,
        source=event.source,
        status="PENDING_REVIEW",
    )
    _queue_review(db, ve_review, reason, message)
    db.refresh(ve_review)

    pending_view = _to_pending_view(ve_review, reason=reason, message=message)
    overlay_payload["disposition"] = "RECONCILIATION_REQUIRED"
    overlay_payload["reason"] = reason
    return IntakeResult(
        outcome="RECONCILIATION_REQUIRED",
        event_id=event.event_id,
        reason=reason,
        message=message,
        pending_event=pending_view,
        outbound_events=[
            ("VISION_OVERLAY", overlay_payload),
            (
                "RECONCILIATION_REQUIRED",
                {
                    "event": pending_view.model_dump(),
                    "auto_accept_threshold": auto_accept,
                    "review_threshold": review,
                },
            ),
        ],
    )

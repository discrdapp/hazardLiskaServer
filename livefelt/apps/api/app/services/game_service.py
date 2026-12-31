"""Transactional service bridging SQLAlchemy ORM rows and the pure BlackjackEngine."""

from __future__ import annotations

from typing import Any

from sqlalchemy import func, select, update
from sqlalchemy.orm import Session

from app.core.dealer import can_deal
from app.db.models import (
    AuditLog,
    BlackjackTable,
    Hand,
    HandCard,
    Round,
    Shoe,
    TableSeat,
    TableZone,
    User,
    Wallet,
    utcnow,
)
from app.services.camera_hub import clone_default_zones
from app.services.deal_layout import deal_lanes
from app.engine import (
    DEALER_ZONE,
    HIDDEN_CARD,
    BlackjackEngine,
    FSMState,
    HandState,
    HandStatus,
    PlayerAction,
    RoundState,
    TableRules,
)
from app.engine.shoe import ShoeTracker
from app.schemas.api import (
    CardView,
    DealerView,
    HandView,
    RoundView,
    ScoreView,
    SeatView,
    ShoeView,
    SideBetView,
    TableDetailResponse,
    TableRulesSchema,
    TableSeatInfoView,
)
from app.services.ledger import apply_wallet_delta


def get_latest_shoe(db: Session, table_id: str) -> Shoe:
    shoe = db.execute(
        select(Shoe)
        .where(Shoe.table_id == table_id)
        .order_by(Shoe.created_at.desc(), Shoe.id.desc())
        .limit(1)
    ).scalar_one_or_none()
    if shoe is None:
        raise ValueError(f"No shoe found for table {table_id!r}.")
    return shoe


def get_latest_round(db: Session, table_id: str) -> Round | None:
    return db.execute(
        select(Round)
        .where(Round.table_id == table_id)
        .order_by(Round.round_number.desc())
        .limit(1)
    ).scalar_one_or_none()


def load_engine(table: BlackjackTable, shoe: Shoe, current_round: Round | None) -> BlackjackEngine:
    rules = TableRules.from_dict(table.rules_json)
    tracker = ShoeTracker(
        deck_count=shoe.deck_count,
        penetration_threshold=rules.penetration_threshold,
        remaining_counts=dict(shoe.remaining_counts_json),
    )
    round_state = (
        RoundState.from_dict(current_round.state_json)
        if current_round is not None and current_round.state_json is not None
        else None
    )
    if round_state is not None and not round_state.side_bets:
        sb_blob = current_round.side_bets_json if current_round is not None else None
        if isinstance(sb_blob, dict) and isinstance(sb_blob.get("items"), list):
            from app.engine.models import SideBetRecord
            round_state.side_bets = [SideBetRecord.from_dict(x) for x in sb_blob["items"]]
    return BlackjackEngine(rules=rules, shoe=tracker, round_state=round_state)


def write_audit_log(
    db: Session,
    *,
    table_id: str,
    actor_user_id: str | None,
    action: str,
    before_json: dict[str, Any] | None,
    after_json: dict[str, Any] | None,
) -> AuditLog:
    entry = AuditLog(
        table_id=table_id,
        actor_user_id=actor_user_id,
        action=action,
        before_json=before_json,
        after_json=after_json,
    )
    db.add(entry)
    db.flush()
    return entry


def sync_shoe(db: Session, shoe: Shoe, tracker: ShoeTracker) -> None:
    shoe.deck_count = tracker.deck_count
    shoe.remaining_counts_json = dict(tracker.remaining_counts)
    shoe.cards_dealt = tracker.cards_dealt
    shoe.needs_reshuffle = tracker.needs_reshuffle
    db.flush()


def _upsert_hand_row(
    db: Session,
    *,
    round_id: str,
    seat_id: str,
    split_index: int,
    owner_user_id: str | None,
    bet_amount: int,
    insurance_amount: int,
    status: str,
    outcome: str | None,
    payout_amount: int,
    best_total: int,
    is_soft: bool,
    is_blackjack: bool,
) -> Hand:
    hand = db.execute(
        select(Hand).where(
            Hand.round_id == round_id,
            Hand.seat_id == seat_id,
            Hand.split_index == split_index,
        )
    ).scalar_one_or_none()

    if hand is None:
        hand = Hand(
            round_id=round_id,
            seat_id=seat_id,
            split_index=split_index,
            owner_user_id=owner_user_id,
            bet_amount=bet_amount,
            insurance_amount=insurance_amount,
            status=status,
            outcome=outcome,
            payout_amount=payout_amount,
            best_total=best_total,
            is_soft=is_soft,
            is_blackjack=is_blackjack,
        )
        db.add(hand)
        db.flush()
    else:
        hand.owner_user_id = owner_user_id
        hand.bet_amount = bet_amount
        hand.insurance_amount = insurance_amount
        hand.status = status
        hand.outcome = outcome
        hand.payout_amount = payout_amount
        hand.best_total = best_total
        hand.is_soft = is_soft
        hand.is_blackjack = is_blackjack
        db.flush()
    return hand


def sync_round_and_hands(
    db: Session,
    *,
    round_row: Round,
    engine: BlackjackEngine,
) -> dict[tuple[str, int], Hand]:
    """Persist Round state_json and upsert relational Hand rows matching engine state."""
    state = engine.state
    round_row.fsm_state = state.fsm_state.value
    round_row.dealer_hole_revealed = state.dealer.hole_revealed
    from app.services.round_clock import timed_state
    round_row.state_json = timed_state(engine, round_row.state_json or {})
    round_row.side_bets_json = {"items": [sb.to_dict() for sb in state.side_bets]}
    db.flush()

    hand_rows: dict[tuple[str, int], Hand] = {}

    dealer_hand_row = _upsert_hand_row(
        db,
        round_id=round_row.id,
        seat_id=DEALER_ZONE,
        split_index=0,
        owner_user_id=None,
        bet_amount=0,
        insurance_amount=0,
        status=HandStatus.SETTLED.value if state.fsm_state == FSMState.SETTLEMENT else HandStatus.ACTIVE.value,
        outcome=None,
        payout_amount=0,
        best_total=state.dealer.score.best_total,
        is_soft=state.dealer.score.is_soft,
        is_blackjack=state.dealer.score.is_blackjack,
    )
    hand_rows[(DEALER_ZONE, 0)] = dealer_hand_row

    for seat in state.seats:
        for h in seat.hands:
            row = _upsert_hand_row(
                db,
                round_id=round_row.id,
                seat_id=h.seat_id,
                split_index=h.split_index,
                owner_user_id=h.owner_user_id,
                bet_amount=h.bet_amount,
                insurance_amount=h.insurance_amount,
                status=h.status.value,
                outcome=h.outcome.value if h.outcome is not None else None,
                payout_amount=h.payout_amount,
                best_total=h.score.best_total,
                is_soft=h.score.is_soft,
                is_blackjack=h.score.is_blackjack,
            )
            hand_rows[(h.seat_id, h.split_index)] = row

    return hand_rows


def reconcile_split_hand_cards(
    db: Session,
    *,
    hand_rows: dict[tuple[str, int], Hand],
    seat_id: str,
    seat_hands: list[HandState],
) -> None:
    """After a split, keep hand_cards rows aligned with each split hand's single card."""
    now = utcnow()
    for h in seat_hands:
        row = hand_rows[(seat_id, h.split_index)]
        existing_active = db.execute(
            select(HandCard)
            .where(HandCard.hand_id == row.id, HandCard.removed_at.is_(None))
            .order_by(HandCard.position_index.asc())
        ).scalars().all()
        for existing in existing_active:
            existing.removed_at = now
        for card in h.cards:
            db.add(
                HandCard(
                    hand_id=row.id,
                    position_index=card.position_index,
                    card_code=card.card_code,
                    is_hidden=card.is_hidden,
                    source=card.source,
                )
            )
    db.flush()


def append_hand_card(
    db: Session,
    *,
    hand_row: Hand,
    position_index: int,
    card_code: str,
    is_hidden: bool,
    source: str,
    vision_event_id: str | None = None,
) -> HandCard:
    hc = HandCard(
        hand_id=hand_row.id,
        position_index=position_index,
        card_code=card_code,
        is_hidden=is_hidden,
        source=source,
        vision_event_id=vision_event_id,
    )
    db.add(hc)
    db.flush()
    return hc


def record_hole_card_reveal(
    db: Session,
    *,
    dealer_hand_row: Hand,
    revealed_card_code: str,
    source: str,
) -> None:
    """Mark any prior HIDDEN/face-down row as soft-removed or revealed and store active revealed card."""
    existing = db.execute(
        select(HandCard)
        .where(
            HandCard.hand_id == dealer_hand_row.id,
            HandCard.position_index == 1,
            HandCard.removed_at.is_(None),
        )
        .order_by(HandCard.added_at.desc())
        .limit(1)
    ).scalar_one_or_none()
    if existing is not None:
        if existing.card_code == HIDDEN_CARD:
            existing.removed_at = utcnow()
            db.add(
                HandCard(
                    hand_id=dealer_hand_row.id,
                    position_index=1,
                    card_code=revealed_card_code,
                    is_hidden=False,
                    source=source,
                )
            )
        else:
            existing.is_hidden = False
    else:
        db.add(
            HandCard(
                hand_id=dealer_hand_row.id,
                position_index=1,
                card_code=revealed_card_code,
                is_hidden=False,
                source=source,
            )
        )
    db.flush()


def soft_remove_last_card_row(
    db: Session,
    *,
    round_row: Round,
    undo_info: dict[str, Any],
) -> str | None:
    """Set removed_at on the exact undone HandCard row and return its id."""
    seat_id = DEALER_ZONE if undo_info["zone_id"] == DEALER_ZONE else undo_info["seat_id"]
    split_index = 0 if seat_id == DEALER_ZONE else int(undo_info["split_index"])
    hand_row = db.execute(
        select(Hand).where(
            Hand.round_id == round_row.id,
            Hand.seat_id == seat_id,
            Hand.split_index == split_index,
        )
    ).scalar_one_or_none()
    if hand_row is None:
        return None

    pos = int(undo_info["position_index"])
    card_row = db.execute(
        select(HandCard)
        .where(
            HandCard.hand_id == hand_row.id,
            HandCard.position_index == pos,
            HandCard.removed_at.is_(None),
        )
        .order_by(HandCard.added_at.desc())
        .limit(1)
    ).scalar_one_or_none()

    removed_id: str | None = None
    now = utcnow()
    if undo_info["kind"] == "HOLE_REVEALED":
        if undo_info["previous_hidden_code"] == HIDDEN_CARD:
            if card_row is not None:
                card_row.removed_at = now
                removed_id = card_row.id
            db.add(
                HandCard(
                    hand_id=hand_row.id,
                    position_index=pos,
                    card_code=HIDDEN_CARD,
                    is_hidden=True,
                    source="UNDO_RESTORE",
                )
            )
        else:
            if card_row is not None:
                card_row.is_hidden = True
                removed_id = card_row.id
    else:
        if card_row is not None:
            card_row.removed_at = now
            removed_id = card_row.id

    db.flush()
    return removed_id


def settle_round_atomic(
    db: Session,
    *,
    round_row: Round,
    engine: BlackjackEngine,
) -> list[dict[str, Any]]:
    """Atomically settle payouts once per round (never double-settles)."""
    if engine.state.fsm_state != FSMState.SETTLEMENT:
        return []

    now = utcnow()
    guard = db.execute(
        update(Round)
        .where(Round.id == round_row.id, Round.settled_at.is_(None))
        .values(settled_at=now)
    )
    if guard.rowcount != 1:
        return []

    round_row.settled_at = now
    settlements: list[dict[str, Any]] = []

    for seat in engine.state.seats:
        for hand in seat.hands:
            owner_id = hand.owner_user_id
            if owner_id is not None:
                # Surrender refund was already credited immediately upon SURRENDER action.
                if hand.outcome is not None and hand.outcome.value != "SURRENDER" and hand.total_return > 0:
                    reason = "REFUND" if hand.outcome.value == "PUSH" else "PAYOUT"
                    apply_wallet_delta(
                        db,
                        user_id=owner_id,
                        delta_amount=hand.total_return,
                        reason=reason,
                        round_id=round_row.id,
                    )
                if hand.insurance_return > 0:
                    apply_wallet_delta(
                        db,
                        user_id=owner_id,
                        delta_amount=hand.insurance_return,
                        reason="PAYOUT",
                        round_id=round_row.id,
                    )
            settlements.append(
                {
                    "seat_id": hand.seat_id,
                    "split_index": hand.split_index,
                    "outcome": hand.outcome.value if hand.outcome else None,
                    "payout_amount": hand.payout_amount,
                    "total_return": hand.total_return,
                    "insurance_payout_amount": hand.insurance_payout_amount,
                    "insurance_return": hand.insurance_return,
                }
            )
    for sb in engine.state.side_bets:
        if sb.owner_user_id is not None and sb.total_return > 0:
            reason = "REFUND" if sb.status == "PUSH" else "PAYOUT"
            apply_wallet_delta(
                db,
                user_id=sb.owner_user_id,
                delta_amount=sb.total_return,
                reason=reason,
                round_id=round_row.id,
            )
        settlements.append(
            {
                "seat_id": sb.seat_id,
                "side_bet_type": sb.bet_type,
                "status": sb.status,
                "outcome_label": sb.outcome_label,
                "payout_amount": sb.payout_amount,
                "total_return": sb.total_return,
            }
        )
    db.flush()
    return settlements


def next_round_number(db: Session, table_id: str) -> int:
    current = db.execute(
        select(func.max(Round.round_number)).where(Round.table_id == table_id)
    ).scalar_one_or_none()
    return 1 if current is None else int(current) + 1


def resolve_wallet_user_for_hand(
    db: Session,
    table: BlackjackTable,
    seat_id: str | None,
    hand_owner_id: str | None,
    fallback_user_id: str,
) -> str:
    """Return the wallet user_id funded for a seat/hand (local guests use the table owner's wallet)."""
    if hand_owner_id:
        return hand_owner_id
    if seat_id:
        seat = db.execute(
            select(TableSeat).where(TableSeat.table_id == table.id, TableSeat.seat_id == seat_id)
        ).scalar_one_or_none()
        if seat is not None:
            if seat.is_local_guest or not seat.occupant_user_id:
                return table.owner_id
            return seat.occupant_user_id
    return fallback_user_id


def check_action_authorization(
    db: Session,
    *,
    table: BlackjackTable,
    engine: BlackjackEngine,
    action: PlayerAction,
    actor: User,
) -> tuple[bool, str | None]:
    """Enforce multi-seat turn authorization.

    Returns (allowed, error_reason).
    """
    if actor.role == "ADMIN":
        return True, None

    is_host = can_deal(table, actor)
    # Round-level host/dealer actions
    if action in {PlayerAction.NEXT_ROUND, PlayerAction.REVEAL_HOLE_CARD}:
        if is_host:
            return True, None
        return False, "Only the table host can perform dealer/round controls."

    fsm = engine.state.fsm_state
    if fsm not in {FSMState.PLAYER_TURN, FSMState.INSURANCE_OFFER}:
        return True, None  # Let the engine raise the proper FSM state error

    current = engine.current_hand()
    if current is None:
        return True, None

    seat_row = db.execute(
        select(TableSeat).where(
            TableSeat.table_id == table.id,
            TableSeat.seat_id == current.seat_id,
        )
    ).scalar_one_or_none()

    # Exact seat owner matches (either via hand.owner_user_id or table_seats occupant)
    if current.owner_user_id == actor.id:
        return True, None
    if seat_row is not None and seat_row.occupant_user_id == actor.id:
        return True, None

    # Host can act for local Couch guests, unowned legacy hands, or when host_override is enabled
    if is_host:
        if (
            engine.rules.host_override
            or current.owner_user_id is None
            or current.owner_user_id == table.owner_id
            or (seat_row is not None and seat_row.is_local_guest)
        ):
            return True, None

    return (
        False,
        f"It is {current.seat_id}'s turn — you are not authorized to act on this seat.",
    )


def build_table_detail(
    db: Session,
    table: BlackjackTable,
    *,
    viewer_user: User | None = None,
) -> TableDetailResponse:
    shoe = get_latest_shoe(db, table.id)
    current_round = get_latest_round(db, table.id)
    engine = load_engine(table, shoe, current_round)

    owner_balance = db.execute(
        select(Wallet.chip_balance).where(Wallet.user_id == table.owner_id)
    ).scalar_one_or_none() or 0

    viewer_balance: int | None = None
    viewer_is_host = False
    if viewer_user is not None:
        viewer_is_host = can_deal(table, viewer_user)
        if viewer_user.id == table.owner_id:
            viewer_balance = int(owner_balance)
        else:
            vb = db.execute(
                select(Wallet.chip_balance).where(Wallet.user_id == viewer_user.id)
            ).scalar_one_or_none()
            viewer_balance = int(vb) if vb is not None else 0

    seat_rows = db.execute(
        select(TableSeat)
        .where(TableSeat.table_id == table.id)
        .order_by(TableSeat.seat_id.asc())
    ).scalars().all()
    occupant_ids = [sr.occupant_user_id for sr in seat_rows if sr.occupant_user_id]
    balance_map: dict[str, int] = {}
    if occupant_ids:
        for uid, bal in db.execute(
            select(Wallet.user_id, Wallet.chip_balance).where(Wallet.user_id.in_(occupant_ids))
        ).all():
            balance_map[str(uid)] = int(bal)

    table_seat_views = [
        TableSeatInfoView(
            seat_id=sr.seat_id,
            occupant_user_id=sr.occupant_user_id,
            display_name=sr.display_name,
            is_local_guest=sr.is_local_guest,
            joined_at=sr.joined_at,
            auto_sit_out=sr.auto_sit_out,
            chip_balance=(
                int(owner_balance)
                if sr.is_local_guest
                else balance_map.get(sr.occupant_user_id or "")
            ),
            is_host=(sr.occupant_user_id == table.owner_id),
        )
        for sr in seat_rows
    ]

    shoe_view = ShoeView(
        id=shoe.id,
        deck_count=engine.shoe.deck_count,
        total_cards=engine.shoe.total_cards,
        cards_remaining=engine.shoe.cards_remaining,
        cards_dealt=engine.shoe.cards_dealt,
        penetration=round(engine.shoe.penetration, 6),
        penetration_threshold=engine.shoe.penetration_threshold,
        needs_reshuffle=engine.shoe.needs_reshuffle,
        remaining_counts=dict(engine.shoe.remaining_counts),
    )

    round_view: RoundView | None = None
    if current_round is not None:
        st = engine.state
        dealer_cards = [
            CardView(
                card_code=HIDDEN_CARD if (c.is_hidden and not st.dealer.hole_revealed) else c.card_code,
                position_index=c.position_index,
                is_hidden=(c.is_hidden and not st.dealer.hole_revealed),
                source=c.source,
            )
            for c in st.dealer.cards
        ]
        seat_views: list[SeatView] = []
        for seat in st.seats:
            hand_views: list[HandView] = [
                HandView(
                    seat_id=h.seat_id,
                    split_index=h.split_index,
                    owner_user_id=h.owner_user_id,
                    bet_amount=h.bet_amount,
                    insurance_amount=h.insurance_amount,
                    is_split_hand=h.is_split_hand,
                    is_split_aces=h.is_split_aces,
                    is_doubled=h.is_doubled,
                    status=h.status,
                    outcome=h.outcome,
                    payout_amount=h.payout_amount,
                    total_return=h.total_return,
                    insurance_payout_amount=h.insurance_payout_amount,
                    insurance_return=h.insurance_return,
                    score=ScoreView(**h.score.to_dict()),
                    cards=[
                        CardView(
                            card_code=c.card_code,
                            position_index=c.position_index,
                            is_hidden=c.is_hidden,
                            source=c.source,
                        )
                        for c in h.cards
                    ],
                )
                for h in seat.hands
            ]
            seat_views.append(SeatView(seat_id=seat.seat_id, active=seat.active, hands=hand_views))

        lanes = []
        if st.fsm_state == FSMState.PLAYER_TURN:
            zones = [
                {"zone_id": z.zone_id, "polygon_norm": z.polygon_norm_json, "homography": z.homography_json}
                for z in db.scalars(select(TableZone).filter_by(table_id=table.id))
            ]
            lanes = deal_lanes(zones or clone_default_zones(), st.to_snapshot())
        round_view = RoundView(
            deal_lanes=lanes,
            id=current_round.id,
            round_number=current_round.round_number,
            fsm_state=st.fsm_state,
            dealer_hole_revealed=st.dealer.hole_revealed,
            active_seat_index=st.active_seat_index,
            active_hand_index=st.active_hand_index,
            active_seat_id=st.active_seat_id,
            active_split_index=st.active_split_index,
            bets_closed=st.bets_closed,
            awaiting_hit=st.awaiting_hit,
            betting_closes_at=current_round.state_json.get("betting_closes_at"),
            decision_closes_at=current_round.state_json.get("decision_closes_at"),
            expected_initial_zone=engine.expected_initial_zone(),
            side_bets=[
                SideBetView(
                    id=sb.id,
                    seat_id=sb.seat_id,
                    owner_user_id=sb.owner_user_id,
                    owner_display_name=sb.owner_display_name,
                    bet_type=sb.bet_type,  # type: ignore[arg-type]
                    amount=sb.amount,
                    status=sb.status,  # type: ignore[arg-type]
                    outcome_label=sb.outcome_label,
                    multiplier=sb.multiplier,
                    payout_amount=sb.payout_amount,
                    total_return=sb.total_return,
                )
                for sb in st.side_bets
            ],
            legal_actions=engine.get_legal_actions(),
            dealer=DealerView(
                hole_revealed=st.dealer.hole_revealed,
                needs_card=engine.dealer_needs_card(),
                score=ScoreView(**st.dealer.score.to_dict()),
                cards=dealer_cards,
            ),
            seats=seat_views,
            started_at=current_round.started_at,
            settled_at=current_round.settled_at,
        )

    parsed_rules = TableRulesSchema.model_validate(table.rules_json)
    detail = TableDetailResponse(
        id=table.id,
        name=table.name,
        owner_id=table.owner_id,
        status=table.status,
        invite_code=table.invite_code,
        max_seats=parsed_rules.max_seats,
        rules=parsed_rules,
        thresholds=dict(table.thresholds_json or {}),
        shoe=shoe_view,
        current_round=round_view,
        table_seats=table_seat_views,
        owner_chip_balance=int(owner_balance),
        viewer_user_id=viewer_user.id if viewer_user else None,
        viewer_display_name=viewer_user.display_name if viewer_user else None,
        viewer_chip_balance=viewer_balance if viewer_user else int(owner_balance),
        viewer_is_host=viewer_is_host,
        created_at=table.created_at,
    )

    if viewer_user and not viewer_is_host:
        return TableDetailResponse.model_validate(player_view(detail.model_dump(), viewer_user.id))
    return detail


def player_view(data, user_id):
    """Project a shared snapshot without mutating the dealer's copy."""
    seats = [
        {**seat, "chip_balance": seat["chip_balance"] if seat["occupant_user_id"] == user_id else None}
        for seat in data["table_seats"]
    ]
    own = next((s["chip_balance"] for s in seats if s["occupant_user_id"] == user_id), None)
    if data["viewer_user_id"] == user_id:
        own = data["viewer_chip_balance"]
    return {
        **data, "viewer_is_host": False, "viewer_user_id": user_id,
        "viewer_display_name": data["viewer_display_name"] if data["viewer_user_id"] == user_id else None,
        "viewer_chip_balance": own, "owner_chip_balance": 0, "table_seats": seats,
        "invite_code": None, "shoe": {**data["shoe"], "remaining_counts": {}},
        "thresholds": {k:v for k,v in data["thresholds"].items()
                       if k in ("homographyCorners", "cameraOrientation", "frameWidth")},
    }

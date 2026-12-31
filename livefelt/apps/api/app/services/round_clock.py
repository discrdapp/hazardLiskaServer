"""Persist absolute deadlines with the hand. Browsers only display them."""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.db.models import BlackjackTable, Round
from app.db.session import get_session_factory
from app.engine.models import FSMState, PlayerAction

log = logging.getLogger(__name__)


def timed_state(engine, previous, now=None):
    now = now or datetime.now(timezone.utc)
    state = engine.state.to_dict()
    phase = engine.state.fsm_state
    if phase == FSMState.WAITING_FOR_BETS and any(
        h.bet_amount > 0 for s in engine.state.seats for h in s.hands
    ):
        if previous.get("timed_betting"):
            state["timed_betting"] = True
        seconds = engine.rules.betting_timer_seconds or 10
        state["betting_closes_at"] = (
            previous.get("betting_closes_at")
            or (now + timedelta(seconds=seconds)).isoformat()
        )
    elif (
        phase in (FSMState.PLAYER_TURN, FSMState.INSURANCE_OFFER)
        and engine.get_legal_actions()
    ):
        hand = engine.current_hand()
        key = [phase.value, hand.seat_id, hand.split_index, len(hand.cards)]
        state["decision_key"] = key
        old = (
            previous.get("decision_closes_at")
            if previous.get("decision_key") == key
            else None
        )
        state["decision_closes_at"] = (
            old
            or (
                now + timedelta(seconds=engine.rules.decision_timer_seconds)
            ).isoformat()
        )
    return state


def expired(row, now=None):
    state = row.state_json
    value = state.get("betting_closes_at") or state.get("decision_closes_at")
    return bool(
        value and datetime.fromisoformat(value) <= (now or datetime.now(timezone.utc))
    )


def expire_table(table_id, now=None):
    from app.api.routes.tables import _broadcast_state_updated
    from app.services.game_service import (
        get_latest_round,
        get_latest_shoe,
        load_engine,
        sync_round_and_hands,
        write_audit_log,
        settle_round_atomic,
    )

    with get_session_factory()() as db:
        table = db.scalar(
            select(BlackjackTable).filter_by(id=table_id).with_for_update()
        )
        row = get_latest_round(db, table_id)
        if not table or not row or not expired(row, now):
            return
        engine = load_engine(table, get_latest_shoe(db, table_id), row)
        before = {"fsm_state": row.fsm_state, "seat": engine.state.active_seat_id}
        if row.fsm_state == "WAITING_FOR_BETS":
            if any(s.hands for s in engine.state.seats):
                engine.close_bets()
                trigger = "BETS_CLOSED"
            else:
                # Side bets alone cannot be dealt. Return every stake atomically.
                from app.services.ledger import apply_wallet_delta
                for bet in engine.state.side_bets:
                    if bet.owner_user_id and bet.status == "ACTIVE":
                        apply_wallet_delta(db, user_id=bet.owner_user_id, delta_amount=bet.amount,
                                           reason="REFUND", round_id=row.id)
                engine.state.side_bets.clear()
                trigger = "SIDE_BETS_REFUNDED"
        else:
            action = (
                PlayerAction.INSURANCE_DECLINE
                if row.fsm_state == "INSURANCE_OFFER"
                else PlayerAction.STAND
            )
            engine.apply_action(action)
            trigger = action.value
        sync_round_and_hands(db, round_row=row, engine=engine)
        if engine.state.fsm_state == FSMState.SETTLEMENT:
            settle_round_atomic(db, round_row=row, engine=engine)
        write_audit_log(
            db,
            table_id=table_id,
            actor_user_id=None,
            action="TIMEOUT_" + trigger,
            before_json=before,
            after_json={"fsm_state": row.fsm_state},
        )
        db.commit()
        _broadcast_state_updated(db, table, trigger="TIMEOUT_" + trigger)


def tick():
    now = datetime.now(timezone.utc).isoformat()
    with get_session_factory()() as db:
        due = db.scalars(
            select(Round.table_id)
            .where(
                Round.fsm_state.in_(
                    ("WAITING_FOR_BETS", "PLAYER_TURN", "INSURANCE_OFFER")
                ),
                (Round.state_json["betting_closes_at"].as_string() <= now)
                | (Round.state_json["decision_closes_at"].as_string() <= now),
            )
            .distinct()
        ).all()
    for tid in due:
        try:
            expire_table(tid)
        except Exception:
            log.exception("Failed to advance table %s", tid)


async def run_clock():
    while True:
        await asyncio.sleep(0.5)
        try:
            await asyncio.to_thread(tick)
        except Exception:
            log.exception("Round clock unavailable")

"""Comprehensive tests for Phase 3.5 multi-seat engine, side bets, invites, and turn authorization."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient

from app.core.config import Settings, get_settings
from app.db.models import Round
from app.db.session import configure_database, get_session_factory
from app.engine import (
    DEALER_ZONE,
    HIDDEN_CARD,
    BlackjackEngine,
    FSMState,
    HandOutcome,
    PlayerAction,
    TableRules,
    evaluate_21_plus_3,
    evaluate_bet_behind,
    evaluate_player_pair,
)
from app.main import create_app
from app.services.game_service import settle_round_atomic


@pytest.fixture()
def multi_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[tuple[Settings, object], None, None]:
    db_file = tmp_path / "test_multiseat.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    monkeypatch.setenv("DATABASE_URL", db_url)

    api_root = Path(__file__).resolve().parents[1]
    alembic_cfg = Config(str(api_root / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(api_root / "alembic"))
    alembic_cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(alembic_cfg, "head")

    configure_database(db_url)
    settings = Settings(
        database_url=db_url,
        session_secret="test-secret-key-for-multiseat-1234567890",
        cors_origins="http://localhost:3000",
        cookie_secure=False,
        model_path=str(tmp_path / "missing-model.onnx"),
        enable_simulator=True,
        default_faucet_chips=10_000,
    )
    app = create_app(settings)
    app.dependency_overrides[get_settings] = lambda: settings
    yield settings, app


# ---------------------------------------------------------------------------
# Side bets unit tests
# ---------------------------------------------------------------------------
def test_player_pair_payouts_and_losses() -> None:
    perfect = evaluate_player_pair("KS", "KS", 10)
    assert perfect.won is True
    assert perfect.outcome_label == "Perfect Pair"
    assert perfect.multiplier == 25
    assert perfect.profit == 250
    assert perfect.total_return == 260

    colored = evaluate_player_pair("QH", "QD", 10)
    assert colored.won is True
    assert colored.outcome_label == "Colored Pair"
    assert colored.multiplier == 12
    assert colored.profit == 120

    mixed = evaluate_player_pair("7C", "7H", 10)
    assert mixed.won is True
    assert mixed.outcome_label == "Mixed Pair"
    assert mixed.multiplier == 6
    assert mixed.profit == 60

    # Different face ranks (K & Q) are NOT a pair in Perfect Pairs
    loss_face = evaluate_player_pair("KS", "QS", 10)
    assert loss_face.won is False
    assert loss_face.status == "LOST"
    assert loss_face.profit == -10
    assert loss_face.total_return == 0


def test_21_plus_3_payouts_and_losses() -> None:
    suited_trips = evaluate_21_plus_3("AS", "AS", "AS", 10)
    assert (suited_trips.won, suited_trips.outcome_label, suited_trips.multiplier, suited_trips.profit) == (
        True, "Suited Trips", 100, 1000
    )

    sf = evaluate_21_plus_3("5H", "6H", "7H", 10)
    assert (sf.won, sf.outcome_label, sf.multiplier, sf.profit) == (
        True, "Straight Flush", 40, 400
    )

    sf_ace_low = evaluate_21_plus_3("AD", "2D", "3D", 10)
    assert (sf_ace_low.won, sf_ace_low.outcome_label, sf_ace_low.multiplier) == (True, "Straight Flush", 40)

    sf_ace_high = evaluate_21_plus_3("QC", "KC", "AC", 10)
    assert (sf_ace_high.won, sf_ace_high.outcome_label, sf_ace_high.multiplier) == (True, "Straight Flush", 40)

    trips = evaluate_21_plus_3("9C", "9D", "9H", 10)
    assert (trips.won, trips.outcome_label, trips.multiplier, trips.profit) == (
        True, "Three of a Kind", 30, 300
    )

    straight = evaluate_21_plus_3("8C", "9D", "10S", 10)
    assert (straight.won, straight.outcome_label, straight.multiplier, straight.profit) == (
        True, "Straight", 10, 100
    )

    flush = evaluate_21_plus_3("2D", "7D", "JD", 10)
    assert (flush.won, flush.outcome_label, flush.multiplier, flush.profit) == (
        True, "Flush", 5, 50
    )

    loss = evaluate_21_plus_3("2C", "8D", "KH", 10)
    assert (loss.won, loss.status, loss.profit, loss.total_return) == (False, "LOST", -10, 0)


def test_bet_behind_mirrors_target_outcome() -> None:
    bj = evaluate_bet_behind(HandOutcome.BLACKJACK, 20, blackjack_payout="3:2")
    assert (bj.profit, bj.total_return) == (30, 50)
    win = evaluate_bet_behind(HandOutcome.WIN, 20)
    assert (win.profit, win.total_return) == (20, 40)
    push = evaluate_bet_behind(HandOutcome.PUSH, 20)
    assert (push.profit, push.total_return) == (0, 20)
    loss = evaluate_bet_behind(HandOutcome.LOSS, 20)
    assert (loss.profit, loss.total_return) == (-20, 0)


# ---------------------------------------------------------------------------
# Pure engine multi-seat round lifecycle
# ---------------------------------------------------------------------------
def test_engine_three_occupied_seats_skip_empty_and_settle() -> None:
    rules = TableRules(
        active_seats=("PLAYER_2", "PLAYER_4", "PLAYER_6"),
        max_seats=7,
        allow_side_bets=True,
        allow_bet_behind=True,
        blackjack_payout="3:2",
    )
    engine = BlackjackEngine(rules=rules)
    engine.start_round()

    engine.place_bet("PLAYER_2", 100, owner_user_id="u2")
    engine.place_side_bet("PLAYER_2", "PLAYER_PAIR", 10, owner_user_id="u2")
    engine.place_bet("PLAYER_4", 100, owner_user_id="u4")
    engine.place_side_bet("PLAYER_6", "BET_BEHIND", 20, owner_user_id="spectator")
    engine.place_bet("PLAYER_6", 100, owner_user_id="u6")
    assert engine.state.fsm_state == FSMState.INITIAL_DEAL

    # Expected deal order skips empty PLAYER_1, PLAYER_3, PLAYER_5, PLAYER_7
    assert engine.expected_initial_zone() == "PLAYER_2"
    engine.deal_card("PLAYER_2", "AS")
    assert engine.expected_initial_zone() == "PLAYER_4"
    engine.deal_card("PLAYER_4", "10C")
    assert engine.expected_initial_zone() == "PLAYER_6"
    engine.deal_card("PLAYER_6", "9H")
    assert engine.expected_initial_zone() == DEALER_ZONE
    engine.deal_card(DEALER_ZONE, "8S")

    engine.deal_card("PLAYER_2", "KS")  # Natural Blackjack!
    engine.deal_card("PLAYER_4", "6D")  # 16
    engine.deal_card("PLAYER_6", "9D")  # 18
    engine.deal_card(DEALER_ZONE, HIDDEN_CARD)

    # Seat 2 has natural BJ -> skipped straight to Seat 4!
    assert engine.state.fsm_state == FSMState.PLAYER_TURN
    assert engine.state.active_seat_id == "PLAYER_4"

    # Seat 4 hits 10S -> busts (26), advances to Seat 6
    engine.apply_action(PlayerAction.HIT, card_code="10H")
    assert engine.state.active_seat_id == "PLAYER_6"

    # Seat 6 stands on 18 -> enters DEALER_TURN
    engine.apply_action(PlayerAction.STAND)
    assert engine.state.fsm_state == FSMState.DEALER_TURN

    # Dealer reveals 10D => total 18 (stands on S17)
    engine.apply_action(PlayerAction.REVEAL_HOLE_CARD, card_code="10D")
    assert engine.state.fsm_state == FSMState.SETTLEMENT

    h2 = engine.state.get_seat("PLAYER_2").hands[0]
    h4 = engine.state.get_seat("PLAYER_4").hands[0]
    h6 = engine.state.get_seat("PLAYER_6").hands[0]
    assert h2.outcome == HandOutcome.BLACKJACK and h2.payout_amount == 150 and h2.total_return == 250
    assert h4.outcome == HandOutcome.LOSS and h4.payout_amount == -100 and h4.total_return == 0
    assert h6.outcome == HandOutcome.PUSH and h6.payout_amount == 0 and h6.total_return == 100

    # Side bets settled atomically
    pair_sb = next(sb for sb in engine.state.side_bets if sb.bet_type == "PLAYER_PAIR")
    assert pair_sb.status == "LOST" and pair_sb.total_return == 0
    behind_sb = next(sb for sb in engine.state.side_bets if sb.bet_type == "BET_BEHIND")
    assert behind_sb.status == "PUSH" and behind_sb.total_return == 20


# ---------------------------------------------------------------------------
# Full REST API: invites, seat auth, out-of-turn 403, Couch guest, atomic settlement
# ---------------------------------------------------------------------------
def test_api_multi_seat_invite_auth_and_atomic_settlement(multi_env: tuple[Settings, object]) -> None:
    _, app = multi_env
    host = TestClient(app)  # type: ignore[arg-type]
    friend = TestClient(app)  # type: ignore[arg-type]
    spectator = TestClient(app)  # type: ignore[arg-type]

    h_user = host.post("/api/v1/auth/guest", json={"display_name": "Host"}).json()
    f_user = friend.post("/api/v1/auth/guest", json={"display_name": "Maria"}).json()
    s_user = spectator.post("/api/v1/auth/guest", json={"display_name": "Alex"}).json()

    created = host.post(
        "/api/v1/tables",
        json={
            "name": "Friends Arcade",
            "rules": {
                "max_seats": 7,
                "active_seats": ["PLAYER_2"],
                "allow_side_bets": True,
                "allow_bet_behind": True,
                "blackjack_payout": "3:2",
                "host_override": False,
            },
        },
    )
    assert created.status_code == 201
    table_id = created.json()["id"]
    invite_code = created.json()["invite_code"]
    assert invite_code and len(invite_code) == 6

    # Outsider without invite gets 403
    assert friend.get(f"/api/v1/tables/{table_id}").status_code == 403

    # Friend joins with invite code
    joined = friend.post(f"/api/v1/tables/{table_id}/join", json={"invite_code": invite_code})
    assert joined.status_code == 200
    assert friend.get(f"/api/v1/tables/{table_id}").status_code == 200

    # Spectator joins via invite query param
    assert spectator.post(f"/api/v1/tables/{table_id}/join", json={"invite_code": invite_code}).status_code == 200

    # Host sits in Seat 2, Friend (Maria) sits in Seat 6, Host adds Couch Guest "Sam" in Seat 4
    r2 = host.post(f"/api/v1/tables/{table_id}/seats/PLAYER_2/sit", json={})
    assert r2.status_code == 200
    r4 = host.post(
        f"/api/v1/tables/{table_id}/seats/PLAYER_4/sit",
        json={"display_name": "Sam", "is_local_guest": True},
    )
    assert r4.status_code == 200
    r6 = friend.post(f"/api/v1/tables/{table_id}/seats/PLAYER_6/sit", json={})
    assert r6.status_code == 200

    # Start round
    started = host.post(f"/api/v1/tables/{table_id}/rounds/start")
    assert started.status_code == 200
    assert started.json()["current_round"]["fsm_state"] == "WAITING_FOR_BETS"

    # Seat 2 bets 100 + Perfect Pair 10 (Host wallet: 10000 - 110 = 9890)
    assert host.post(f"/api/v1/tables/{table_id}/bet", json={"seat_id": "PLAYER_2", "amount": 100}).status_code == 200
    assert host.post(
        f"/api/v1/tables/{table_id}/side-bet",
        json={"seat_id": "PLAYER_2", "bet_type": "PLAYER_PAIR", "amount": 10},
    ).status_code == 200

    # Friend cannot bet on Host's seat (403)
    assert friend.post(f"/api/v1/tables/{table_id}/bet", json={"seat_id": "PLAYER_2", "amount": 50}).status_code == 403

    # Host bets 50 for local Couch Guest Sam (Host wallet: 9890 - 50 = 9840)
    assert host.post(f"/api/v1/tables/{table_id}/bet", json={"seat_id": "PLAYER_4", "amount": 50}).status_code == 200

    # Spectator places Bet Behind 20 on Seat 2 (Spectator wallet: 10000 - 20 = 9980)
    assert spectator.post(
        f"/api/v1/tables/{table_id}/side-bet",
        json={"seat_id": "PLAYER_2", "bet_type": "BET_BEHIND", "amount": 20},
    ).status_code == 200

    # Maria bets 100 on Seat 6 (Maria wallet: 10000 - 100 = 9900) -> auto-advances to INITIAL_DEAL
    b6 = friend.post(f"/api/v1/tables/{table_id}/bet", json={"seat_id": "PLAYER_6", "amount": 100})
    assert b6.status_code == 200
    assert b6.json()["current_round"]["fsm_state"] == "INITIAL_DEAL"

    # Deal cards: Seat 2 gets Pair of 9H/9H (Perfect Pair 25:1 = 18 total),
    # Seat 4 gets 10C/6D (16), Seat 6 gets 10S/8D (18), Dealer gets 7S/HIDDEN
    host.post(f"/api/v1/tables/{table_id}/cards/manual", json={"zone_id": "PLAYER_2", "card_code": "9H"})
    host.post(f"/api/v1/tables/{table_id}/cards/manual", json={"zone_id": "PLAYER_4", "card_code": "10C"})
    host.post(f"/api/v1/tables/{table_id}/cards/manual", json={"zone_id": "PLAYER_6", "card_code": "10S"})
    host.post(f"/api/v1/tables/{table_id}/cards/manual", json={"zone_id": "DEALER", "card_code": "7S"})
    host.post(f"/api/v1/tables/{table_id}/cards/manual", json={"zone_id": "PLAYER_2", "card_code": "9H"})
    host.post(f"/api/v1/tables/{table_id}/cards/manual", json={"zone_id": "PLAYER_4", "card_code": "6D"})
    host.post(f"/api/v1/tables/{table_id}/cards/manual", json={"zone_id": "PLAYER_6", "card_code": "8D"})
    dealt = host.post(f"/api/v1/tables/{table_id}/cards/manual", json={"zone_id": "DEALER", "card_code": "HIDDEN"})
    assert dealt.json()["current_round"]["active_seat_id"] == "PLAYER_2"

    # Turn authorization: Maria (Seat 6) CANNOT act during Seat 2's turn -> 403
    assert friend.post(f"/api/v1/tables/{table_id}/action", json={"action": "STAND"}).status_code == 403

    # Mid-hand leave flags auto_sit_out rather than deleting Seat 6
    leave_mid = friend.post(f"/api/v1/tables/{table_id}/seats/PLAYER_6/leave", json={"sit_out_next_round": True})
    assert leave_mid.status_code == 200
    s6_row = next(s for s in leave_mid.json()["table_seats"] if s["seat_id"] == "PLAYER_6")
    assert s6_row["auto_sit_out"] is True

    # Host stands on Seat 2 -> advances to Seat 4 (Couch guest Sam)
    assert host.post(f"/api/v1/tables/{table_id}/action", json={"action": "STAND"}).json()["current_round"]["active_seat_id"] == "PLAYER_4"

    # Host CAN act for local Couch guest Sam! Stand on 16 -> advances to Seat 6 (Maria)
    assert host.post(f"/api/v1/tables/{table_id}/action", json={"action": "STAND"}).json()["current_round"]["active_seat_id"] == "PLAYER_6"

    # Host CANNOT act for Maria (non-guest, host_override=False) -> 403
    assert host.post(f"/api/v1/tables/{table_id}/action", json={"action": "STAND"}).status_code == 403

    # Maria stands on 18 -> DEALER_TURN
    assert friend.post(f"/api/v1/tables/{table_id}/action", json={"action": "STAND"}).json()["current_round"]["fsm_state"] == "DEALER_TURN"

    # Dealer reveals 10D (17 -> stands):
    # Seat 2 (Host, 18 vs 17): WIN +100 (return 200) + Perfect Pair 10 @ 25:1 = +250 (return 260)
    # Seat 4 (Sam/Host, 16 vs 17): LOSS -50 (return 0)
    # Seat 6 (Maria, 18 vs 17): WIN +100 (return 200)
    # Spectator Bet Behind on Seat 2 (20): WIN +20 (return 40)
    settled = host.post(
        f"/api/v1/tables/{table_id}/action",
        json={"action": "REVEAL_HOLE_CARD", "card_code": "10D"},
    )
    assert settled.status_code == 200
    assert settled.json()["current_round"]["fsm_state"] == "SETTLEMENT"

    assert host.get("/api/v1/me").json()["chip_balance"] == 9840 + 200 + 260
    assert friend.get("/api/v1/me").json()["chip_balance"] == 9900 + 200
    assert spectator.get("/api/v1/me").json()["chip_balance"] == 9980 + 40

    # Zero double-settlement check
    with get_session_factory()() as db:
        rr = db.query(Round).order_by(Round.round_number.desc()).first()
        assert rr is not None
        assert settle_round_atomic(db, round_row=rr, engine=BlackjackEngine()) == []

    # Starting next round removes auto_sit_out Seat 6 automatically
    next_r = host.post(f"/api/v1/tables/{table_id}/rounds/start")
    assert next_r.status_code == 200
    remaining_ids = [s["seat_id"] for s in next_r.json()["table_seats"]]
    assert "PLAYER_6" not in remaining_ids
    assert set(remaining_ids) == {"PLAYER_2", "PLAYER_4"}


def test_capacity_cannot_hide_occupied_seat(multi_env):
    _, app = multi_env
    host = TestClient(app)
    host.post("/api/v1/auth/guest", json={"display_name": "Host"})
    created = host.post("/api/v1/tables", json={"name":"Small", "rules":{"max_seats": 2}})
    base = "/api/v1/tables/" + created.json()["id"]
    assert host.post(base + "/seats/PLAYER_2/sit", json={}).status_code == 200
    assert host.patch(base + "/rules", json={"max_seats": 1}).status_code == 409
    assert host.post(base + "/seats/PLAYER_2/leave", json={}).status_code == 200
    assert host.patch(base + "/rules", json={"max_seats": 1}).status_code == 200
    assert host.post(base + "/seats/PLAYER_2/sit", json={}).status_code == 422


def test_seat_limit_and_disconnect(multi_env):
    from app.api.routes.ws import _release_seats
    from app.db.models import TableSeat
    _, app = multi_env
    host = TestClient(app)
    host.post("/api/v1/auth/guest", json={"display_name": "Host"})
    table_id = host.post("/api/v1/tables", json={"name":"Test","rules":{"allow_multiple_seats":False}}).json()["id"]
    base = "/api/v1/tables/" + table_id
    assert host.post(base + "/seats/PLAYER_1/sit", json={}).status_code == 200
    assert host.post(base + "/seats/PLAYER_2/sit", json={}).status_code == 409
    assert host.patch(base + "/rules", json={"allow_multiple_seats":True}).status_code == 200
    assert host.post(base + "/seats/PLAYER_2/sit", json={}).status_code == 200
    assert host.patch(base + "/rules", json={"allow_multiple_seats":False}).status_code == 409
    with get_session_factory()() as db:
        user_id = db.query(TableSeat).filter_by(table_id=table_id).first().occupant_user_id
    _release_seats((table_id,user_id))
    assert not host.get(base).json()["table_seats"]

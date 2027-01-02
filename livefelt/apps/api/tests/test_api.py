"""Integration tests for FastAPI REST API, SQLAlchemy atomic ledger, and DB constraints."""

from __future__ import annotations

from collections.abc import Generator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from app.core.config import Settings, get_settings
from app.core.security import hash_token_sha256
from app.db.models import (
    AuditLog,
    BankrollLedger,
    CameraPairing,
    Hand,
    HandCard,
    Round,
    VisionEvent,
    Wallet,
    utcnow,
)
from app.db.session import configure_database, get_session_factory
from app.engine import BlackjackEngine, FSMState
from app.main import create_app
from app.services.game_service import settle_round_atomic


@pytest.fixture()
def test_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[tuple[TestClient, Settings], None, None]:
    db_file = tmp_path / "test_livefelt.db"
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
        session_secret="test-secret-key-for-pytest-only-1234567890",
        cors_origins="http://localhost:3000",
        model_path=str(tmp_path / "missing-model.onnx"),
        enable_simulator=True,
        default_faucet_chips=10_000,
    )
    app = create_app(settings)
    app.dependency_overrides[get_settings] = lambda: settings

    with TestClient(app) as client:
        yield client, settings


def test_system_endpoints_and_model_info(test_env: tuple[TestClient, Settings]) -> None:
    client, _ = test_env
    h = client.get("/api/v1/health")
    assert h.status_code == 200
    assert h.json()["status"] == "ok"

    r = client.get("/api/v1/ready")
    assert r.status_code == 200
    assert r.json()["database"] == "ok"
    assert r.json()["model_mode"] == "SIMULATOR_ONLY"

    m = client.get("/api/v1/vision/model-info")
    assert m.status_code == 200
    assert m.json()["mode"] == "SIMULATOR_ONLY"
    assert m.json()["weights_present"] is False


def test_auth_lifecycle_and_table_isolation(test_env: tuple[TestClient, Settings]) -> None:
    client, _ = test_env
    assert client.get("/api/v1/me").status_code == 401

    reg = client.post(
        "/api/v1/auth/register",
        json={"display_name": "Alice", "email": "alice@example.com", "password": "strongpassword"},
    )
    assert reg.status_code == 201
    assert reg.json()["chip_balance"] == 10_000
    assert "livefelt_session" in reg.cookies

    dup = client.post(
        "/api/v1/auth/register",
        json={"display_name": "Alice2", "email": "alice@example.com", "password": "strongpassword"},
    )
    assert dup.status_code == 409

    table = client.post("/api/v1/tables", json={"name": "Alice Table"})
    assert table.status_code == 201
    table_id = table.json()["id"]

    assert client.post("/api/v1/auth/logout").status_code == 200
    assert client.get("/api/v1/me").status_code == 401

    bad_login = client.post(
        "/api/v1/auth/login",
        json={"email": "alice@example.com", "password": "wrongpassword"},
    )
    assert bad_login.status_code == 401

    good_login = client.post(
        "/api/v1/auth/login",
        json={"email": "alice@example.com", "password": "strongpassword"},
    )
    assert good_login.status_code == 200
    assert client.get(f"/api/v1/tables/{table_id}").status_code == 200

    # Different guest session cannot read Alice's table.
    client.post("/api/v1/auth/guest", json={"display_name": "Bob"})
    assert client.get(f"/api/v1/tables/{table_id}").status_code == 403


def test_full_round_flow_ledger_integrity_and_undo_audit(test_env: tuple[TestClient, Settings]) -> None:
    client, _ = test_env

    # Guest auth -> 10,000 chips + HttpOnly cookie
    guest = client.post("/api/v1/auth/guest", json={"display_name": "VIP Guest"})
    assert guest.status_code == 201
    user_id = guest.json()["id"]
    assert guest.json()["chip_balance"] == 10_000
    set_cookie_hdr = guest.headers.get("set-cookie", "").lower()
    assert "httponly" in set_cookie_hdr
    assert "samesite=lax" in set_cookie_hdr

    # Create table
    t_resp = client.post(
        "/api/v1/tables",
        json={
            "name": "Lounge Table 1",
            "rules": {
                "deck_count": 6,
                "dealer_hits_soft_17": False,
                "blackjack_payout": "3:2",
                "min_bet": 10,
                "max_bet": 20_000,
            },
        },
    )
    assert t_resp.status_code == 201
    table_id = t_resp.json()["id"]

    # Start round
    s_resp = client.post(f"/api/v1/tables/{table_id}/rounds/start")
    assert s_resp.status_code == 200
    assert s_resp.json()["current_round"]["fsm_state"] == "WAITING_FOR_BETS"

    # Negative-balance protection
    over_bet = client.post(
        f"/api/v1/tables/{table_id}/bet",
        json={"seat_id": "PLAYER_1", "amount": 15_000},
    )
    assert over_bet.status_code == 409

    # Valid bet
    b_resp = client.post(
        f"/api/v1/tables/{table_id}/bet",
        json={"seat_id": "PLAYER_1", "amount": 200},
    )
    assert b_resp.status_code == 200
    assert b_resp.json()["owner_chip_balance"] == 9_800
    assert b_resp.json()["current_round"]["fsm_state"] == "INITIAL_DEAL"

    # Double-bet rejected
    dup_bet = client.post(
        f"/api/v1/tables/{table_id}/bet",
        json={"seat_id": "PLAYER_1", "amount": 50},
    )
    assert dup_bet.status_code == 409

    # Reject unknown card code at Pydantic boundary
    bad_card = client.post(
        f"/api/v1/tables/{table_id}/cards/manual",
        json={"zone_id": "PLAYER_1", "card_code": "INVALID"},
    )
    assert bad_card.status_code == 422

    # Manual deal: P1 gets 6C + 5D (11), Dealer gets 10S + HIDDEN
    client.post(f"/api/v1/tables/{table_id}/cards/manual", json={"zone_id": "PLAYER_1", "card_code": "6C"})
    client.post(f"/api/v1/tables/{table_id}/cards/manual", json={"zone_id": "DEALER", "card_code": "10S"})
    client.post(f"/api/v1/tables/{table_id}/cards/manual", json={"zone_id": "PLAYER_1", "card_code": "5D"})
    dealt = client.post(
        f"/api/v1/tables/{table_id}/cards/manual",
        json={"zone_id": "DEALER", "card_code": "HIDDEN"},
    )
    assert dealt.status_code == 200
    assert dealt.json()["current_round"]["fsm_state"] == "PLAYER_TURN"

    # Hit 9H -> 20
    hit = client.post(
        f"/api/v1/tables/{table_id}/action",
        json={"action": "HIT", "card_code": "9H"},
    )
    assert hit.status_code == 200
    assert hit.json()["current_round"]["seats"][0]["hands"][0]["score"]["best_total"] == 20

    # Stand -> DEALER_TURN
    stand = client.post(f"/api/v1/tables/{table_id}/action", json={"action": "STAND"})
    assert stand.status_code == 200
    assert stand.json()["current_round"]["fsm_state"] == "DEALER_TURN"

    # Reveal hole card 5C -> 15 (dealer still needs a card)
    reveal = client.post(
        f"/api/v1/tables/{table_id}/action",
        json={"action": "REVEAL_HOLE_CARD", "card_code": "5C"},
    )
    assert reveal.status_code == 200
    assert reveal.json()["current_round"]["dealer"]["score"]["best_total"] == 15
    assert reveal.json()["current_round"]["dealer"]["needs_card"] is True

    # Dealer draws 4D -> 19 -> SETTLEMENT (player wins 20 vs 19: +200 net => 10,200!)
    win_resp = client.post(
        f"/api/v1/tables/{table_id}/cards/manual",
        json={"zone_id": "DEALER", "card_code": "4D"},
    )
    assert win_resp.status_code == 200
    assert win_resp.json()["current_round"]["fsm_state"] == "SETTLEMENT"
    assert win_resp.json()["owner_chip_balance"] == 10_200

    # Undo settling dealer card (4D): must soft-remove card, reverse payout atomically, write audit_logs!
    undo_resp = client.post(f"/api/v1/tables/{table_id}/undo")
    assert undo_resp.status_code == 200
    assert undo_resp.json()["undone"]["card_code"] == "4D"
    assert undo_resp.json()["table"]["current_round"]["fsm_state"] == "DEALER_TURN"
    assert undo_resp.json()["table"]["current_round"]["dealer"]["score"]["best_total"] == 15
    assert undo_resp.json()["table"]["owner_chip_balance"] == 9_800

    # Re-deal dealer bust 9C -> 24 -> SETTLEMENT (10,200 again!)
    settle_again = client.post(
        f"/api/v1/tables/{table_id}/cards/manual",
        json={"zone_id": "DEALER", "card_code": "9C"},
    )
    assert settle_again.status_code == 200
    assert settle_again.json()["current_round"]["fsm_state"] == "SETTLEMENT"
    assert settle_again.json()["owner_chip_balance"] == 10_200

    # Verify atomic ledger sum == wallet balance, soft-removed card has removed_at, audit log written.
    with get_session_factory()() as db:
        wallet = db.execute(select(Wallet).where(Wallet.user_id == user_id)).scalar_one()
        ledger_entries = db.execute(
            select(BankrollLedger).where(BankrollLedger.user_id == user_id)
        ).scalars().all()
        assert sum(e.delta_amount for e in ledger_entries) == wallet.chip_balance == 10_200

        removed_cards = db.execute(
            select(HandCard).where(HandCard.card_code == "4D", HandCard.removed_at.is_not(None))
        ).scalars().all()
        assert len(removed_cards) == 1

        undo_audits = db.execute(
            select(AuditLog).where(AuditLog.table_id == table_id, AuditLog.action == "UNDO_LAST_CARD")
        ).scalars().all()
        assert len(undo_audits) == 1
        assert undo_audits[0].before_json["fsm_state"] == "SETTLEMENT"
        assert undo_audits[0].after_json["fsm_state"] == "DEALER_TURN"

        # Double-settlement protection: calling settle_round_atomic again must be a no-op!
        round_row = db.execute(select(Round).where(Round.table_id == table_id)).scalar_one()
        dummy_eng = BlackjackEngine()
        dummy_eng.state.fsm_state = FSMState.SETTLEMENT
        assert settle_round_atomic(db, round_row=round_row, engine=dummy_eng) == []
        db.refresh(wallet)
        assert wallet.chip_balance == 10_200

    # History & telemetry placeholder (2 soft-removed rows: HIDDEN replaced on reveal + undone 4D)
    hist = client.get(f"/api/v1/tables/{table_id}/history?page=1&page_size=10")
    assert hist.status_code == 200
    assert hist.json()["total"] == 1
    assert hist.json()["items"][0]["removed_cards_count"] == 2
    assert hist.json()["telemetry"]["mode"] == "SIMULATOR_ONLY"

    # Faucet reset
    reset = client.post(f"/api/v1/tables/{table_id}/faucet/reset")
    assert reset.status_code == 200
    assert reset.json()["previous_balance"] == 10_200
    assert reset.json()["chip_balance"] == 10_000


def test_rules_calibration_reshuffle_hidden_redaction_and_vision_review(
    test_env: tuple[TestClient, Settings],
) -> None:
    client, _ = test_env
    client.post("/api/v1/auth/guest")
    table_id = client.post("/api/v1/tables", json={"name": "Vision Table"}).json()["id"]

    # Calibration PUT/GET
    cal_put = client.put(
        f"/api/v1/tables/{table_id}/calibration",
        json={
            "zones": [
                {
                    "zone_id": "DEALER",
                    "polygon_norm": [[0.1, 0.1], [0.9, 0.1], [0.9, 0.4], [0.1, 0.4]],
                    "rotation_deg": 0,
                    "mirror_x": False,
                    "mirror_y": False,
                }
            ],
            "thresholds": {"auto_accept_confidence": 0.92, "review_confidence": 0.70},
        },
    )
    assert cal_put.status_code == 200
    assert len(cal_put.json()["zones"]) == 1

    # Rules PATCH
    rules_patch = client.patch(
        f"/api/v1/tables/{table_id}/rules",
        json={"deck_count": 2, "blackjack_payout": "6:5"},
    )
    assert rules_patch.status_code == 200
    assert rules_patch.json()["shoe"]["total_cards"] == 104

    # Reshuffle endpoint
    reshuf = client.post(f"/api/v1/tables/{table_id}/shoe/reshuffle")
    assert reshuf.status_code == 200
    assert reshuf.json()["shoe"]["cards_dealt"] == 0

    # Start round + bet + deal hidden hole card (pre-dealt real card must be redacted!)
    client.post(f"/api/v1/tables/{table_id}/rounds/start")
    client.post(f"/api/v1/tables/{table_id}/bet", json={"seat_id": "PLAYER_1", "amount": 100})
    client.post(f"/api/v1/tables/{table_id}/cards/manual", json={"zone_id": "PLAYER_1", "card_code": "10C"})
    client.post(f"/api/v1/tables/{table_id}/cards/manual", json={"zone_id": "DEALER", "card_code": "9S"})
    client.post(f"/api/v1/tables/{table_id}/cards/manual", json={"zone_id": "PLAYER_1", "card_code": "7H"})
    hidden_deal = client.post(
        f"/api/v1/tables/{table_id}/cards/manual",
        json={"zone_id": "DEALER", "card_code": "8D", "is_hidden": True},
    )
    assert hidden_deal.status_code == 200
    dealer_cards = hidden_deal.json()["current_round"]["dealer"]["cards"]
    assert dealer_cards[1]["card_code"] == "HIDDEN"
    assert dealer_cards[1]["is_hidden"] is True

    # Mid-round rules change blocked
    assert (
        client.patch(f"/api/v1/tables/{table_id}/rules", json={"dealer_hits_soft_17": True}).status_code
        == 409
    )

    # Seed two PENDING_REVIEW vision events directly and test REJECT + OVERRIDE
    with get_session_factory()() as db:
        ev_reject = VisionEvent(
            table_id=table_id,
            camera_session_id="cam-sess-1",
            frame_seq=10,
            track_id="t1",
            zone_id="PLAYER_1",
            card_code="4C",
            confidence=0.61,
            bbox_norm_json=[0.1, 0.2, 0.3, 0.4],
            source="YOLO",
            status="PENDING_REVIEW",
        )
        ev_override = VisionEvent(
            table_id=table_id,
            camera_session_id="cam-sess-1",
            frame_seq=11,
            track_id="t2",
            zone_id="PLAYER_1",
            card_code="5C",
            confidence=0.68,
            bbox_norm_json=[0.15, 0.22, 0.32, 0.45],
            source="YOLO",
            status="PENDING_REVIEW",
        )
        db.add_all([ev_reject, ev_override])
        db.commit()
        reject_id = ev_reject.id
        override_id = ev_override.id

    rej = client.patch(
        f"/api/v1/tables/{table_id}/vision-events/{reject_id}",
        json={"decision": "REJECT"},
    )
    assert rej.status_code == 200
    assert rej.json()["status"] == "REJECTED"
    assert rej.json()["applied_to_round"] is False

    # Double review blocked
    assert (
        client.patch(
            f"/api/v1/tables/{table_id}/vision-events/{reject_id}",
            json={"decision": "APPROVE"},
        ).status_code
        == 409
    )

    # Override replaces 5C with 4H -> Player hits 10C+7H+4H = 21!
    ovr = client.patch(
        f"/api/v1/tables/{table_id}/vision-events/{override_id}",
        json={"decision": "OVERRIDE", "replacement_card_code": "4H"},
    )
    assert ovr.status_code == 200
    assert ovr.json()["status"] == "OVERRIDDEN"
    assert ovr.json()["card_code"] == "4H"
    assert ovr.json()["applied_to_round"] is True

    tbl = client.get(f"/api/v1/tables/{table_id}").json()
    assert tbl["current_round"]["seats"][0]["hands"][0]["score"]["best_total"] == 21

    # Also test APPROVE path on a fresh round
    client.post(f"/api/v1/tables/{table_id}/action", json={"action": "REVEAL_HOLE_CARD"})
    client.post(f"/api/v1/tables/{table_id}/rounds/start")
    client.post(f"/api/v1/tables/{table_id}/bet", json={"seat_id": "PLAYER_1", "amount": 100})
    with get_session_factory()() as db:
        ev_approve = VisionEvent(
            table_id=table_id,
            camera_session_id="cam-sess-1",
            frame_seq=12,
            track_id="t3",
            zone_id="PLAYER_1",
            card_code="9C",
            confidence=0.88,
            bbox_norm_json=[0.2, 0.2, 0.3, 0.3],
            source="YOLO",
            status="PENDING_REVIEW",
        )
        db.add(ev_approve)
        db.commit()
        approve_id = ev_approve.id

    appr = client.patch(
        f"/api/v1/tables/{table_id}/vision-events/{approve_id}",
        json={"decision": "APPROVE"},
    )
    assert appr.status_code == 200
    assert appr.json()["status"] == "APPROVED"
    assert appr.json()["applied_to_round"] is True


def test_database_constraints_reject_invalid_cards_negative_wallet_and_plaintext_tokens(
    test_env: tuple[TestClient, Settings],
) -> None:
    client, _ = test_env
    guest = client.post("/api/v1/auth/guest").json()
    user_id = guest["id"]
    table_id = client.post("/api/v1/tables", json={"name": "Constraint Table"}).json()["id"]

    with get_session_factory()() as db:
        # Negative wallet balance blocked by CHECK constraint
        wallet = db.execute(select(Wallet).where(Wallet.user_id == user_id)).scalar_one()
        wallet.chip_balance = -1
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()

    with get_session_factory()() as db:
        # Plaintext camera pairing token blocked by SHA-256 length CHECK constraint
        bad_pair = CameraPairing(
            table_id=table_id,
            pairing_code="ABC123",
            token_hash="plaintext-token",
            status="PENDING",
            expires_at=utcnow(),
        )
        db.add(bad_pair)
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()

    with get_session_factory()() as db:
        # Valid SHA-256 hash succeeds
        ok_pair = CameraPairing(
            table_id=table_id,
            pairing_code="ABC123",
            token_hash=hash_token_sha256("ephemeral-raw-token"),
            status="PENDING",
            expires_at=utcnow(),
        )
        db.add(ok_pair)
        db.flush()
        db.rollback()

    with get_session_factory()() as db:
        # Unknown card code blocked by DB CHECK constraint on hand_cards and vision_events
        bad_ev = VisionEvent(
            table_id=table_id,
            camera_session_id="cam-1",
            frame_seq=1,
            track_id="t1",
            zone_id="DEALER",
            card_code="JOKER",
            confidence=0.99,
            bbox_norm_json=[0.1, 0.1, 0.2, 0.2],
            source="YOLO",
            status="PENDING_REVIEW",
        )
        db.add(bad_ev)
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()

    # HandCard unknown card code check
    client.post(f"/api/v1/tables/{table_id}/rounds/start")
    with get_session_factory()() as db:
        round_row = db.execute(select(Round).where(Round.table_id == table_id)).scalar_one()
        dealer_hand = db.execute(select(Hand).where(Hand.round_id == round_row.id)).scalar_one()
        db.add(HandCard(hand_id=dealer_hand.id, position_index=0, card_code="BAD"))
        with pytest.raises(IntegrityError):
            db.flush()
        db.rollback()


def test_hazard_identity_and_binding(test_env, monkeypatch):
    import time
    import httpx

    client, settings = test_env
    settings.hazard_identity_url = "https://node.invalid/blackjack/identity"
    url = "/api/v1/auth/hazard"
    assert client.post(url).status_code == 401
    client.cookies.set("token", "first")
    def identity(url, **kwargs):
        assert url == settings.hazard_identity_url
        assert kwargs["headers"]["Authorization"].startswith("Bearer ")
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "id": "a" * 24, "name": "First", "expires": int(time.time()) + 600,
            "balance": 5000000, "role": "ADMIN",
        })
    monkeypatch.setattr(httpx, "post", identity)
    first = client.post(url).json()
    assert first["display_name"] == "First"
    assert first["role"] == "PLAYER"
    assert first["chip_balance"] == 10000
    client.cookies.set("token", "second")
    assert client.get("/api/v1/auth/session").json()["authenticated"] is False
    assert client.get("/api/v1/me").status_code == 401
    assert client.post(url).json()["id"] == first["id"]
    with get_session_factory()() as db:
        rows = db.scalars(select(BankrollLedger).where(BankrollLedger.user_id == first["id"])).all()
        assert len(rows) == 1
    monkeypatch.setattr(httpx, "post", lambda *a, **k: httpx.Response(401))
    assert client.post(url).status_code == 401


def test_admin_lobby_and_claim(test_env, monkeypatch):
    import time
    import httpx

    client, settings = test_env
    settings.hazard_identity_url = "https://node.invalid/blackjack/identity"
    def identity(url, **kwargs):
        account = kwargs["headers"]["Authorization"].split()[-1]
        return httpx.Response(200, request=httpx.Request("POST", url), json={
            "id": account * 24, "name": "Account" + account, "expires": int(time.time()) + 600,
            "balance": 5000000, "dealer": account == "a",
        })
    monkeypatch.setattr(httpx, "post", identity)

    def login(account):
        client.cookies.set("token", account)
        return client.post("/api/v1/auth/hazard").json()
    root = "/api/v1/tables"
    assert login("a")["role"] == "ADMIN"
    spec = {"name": "Test table", "rules": {"max_seats": 7}}
    table = root + "/" + client.post(root, json=spec).json()["id"]
    player = login("b")
    assert client.post(root, json=spec).status_code == 403
    assert client.get(table + "/history").status_code == 403
    assert client.delete(table).status_code == 403
    assert client.patch(table + "/listing?visible=false").status_code == 403
    assert client.patch(table + "/rules", json={"max_seats": 2}).status_code == 403
    assert client.get(table + "/preview").status_code == 204
    assert client.get(table + "/camera-pairings/active").status_code == 403
    from types import SimpleNamespace
    import cv2
    import numpy as np
    from app.services.camera_hub import get_camera_hub
    hub = get_camera_hub()
    image = cv2.imencode(".jpg", np.full((800, 1200, 3), 110, np.uint8))[1].tobytes()
    conn = SimpleNamespace(paused=False, last_frame_at=time.monotonic())
    with monkeypatch.context() as patch:
        patch.setattr(hub, "get_connection", lambda _: conn)
        patch.setattr(hub, "get_latest_frame", lambda _: SimpleNamespace(jpeg_bytes=image))
        assert client.get(root).json()[0]["camera_live"]
        preview = client.get(table + "/preview")
        assert "no-store" in preview.headers["cache-control"]
        assert cv2.imdecode(np.frombuffer(preview.content, np.uint8), 1).shape == (320, 480, 3)
        conn.paused = True
        assert client.get(table + "/preview").status_code == 204
        conn.paused = False
        conn.last_frame_at -= 12
        assert client.get(table + "/preview").status_code == 204
    assert client.get(root).json()[0]["max_seats"] == 7
    claimed = client.post(table + "/seats/PLAYER_2/sit", json={})
    assert claimed.status_code == 200, claimed.text
    assert not claimed.json()["viewer_is_host"]
    assert client.get(root).json()[0]["my_seats"] == ["PLAYER_2"]
    assert client.get("/api/v1/me").json()["chip_balance"] == player["chip_balance"]
    login("a")
    assert client.patch(table + "/rules", json={"max_seats": 2}).is_success
    assert client.get(table + "/history").is_success
    login("c")
    row = client.get(root).json()[0]
    assert row["occupied"] == ["PLAYER_2"] and row["max_seats"] == 2 and not row["invite_code"]
    assert not client.post(table + "/seats/PLAYER_2/sit", json={}).is_success
    login("a")
    assert client.patch(table + "/listing?visible=false").is_success
    login("c")
    assert client.get(root).json() == []
    login("a")
    protected = root + "/" + client.post(root, json=spec).json()["id"]
    assert client.post(protected + "/rounds/start").is_success
    assert client.post(protected + "/bet", json={"seat_id": "PLAYER_1", "amount": 10}).is_success
    assert client.delete(protected).status_code == 409
    assert client.patch(protected + "/listing?visible=false").is_success
    assert client.delete(table).is_success
    assert all(not table.endswith(t["id"]) for t in client.get(root).json())
    assert client.get(table + "/history").is_success
    assert client.post(table + "/rounds/start").status_code == 404
    login("b")
    assert not client.post(table + "/seats/PLAYER_1/sit", json={}).is_success
    login("a")
    monkeypatch.setattr(httpx, "post", lambda url, **kw: httpx.Response(
        200, request=httpx.Request("POST", url), json={"id": "a"*24, "dealer": False}))
    assert client.get(table + "/history").status_code == 403

def test_private_deck_is_pinned_persistent_and_dealer_only(test_env, monkeypatch):
    from app.api.routes import private_deck as deck, ws
    from app.api.deps import get_current_user, get_owned_table
    from types import SimpleNamespace
    import hashlib

    client, settings = test_env
    url = "/api/v1/vision/deck/"
    assert client.get(url+"t/0").status_code == 401
    assert client.get(url+"t/0", headers={"X-Camera-Session-Token":"test"}).status_code == 403
    settings.hazard_identity_url = "http://localhost/identity"
    data = b"abc123xyz"
    monkeypatch.setattr(deck,"SIZE",len(data))
    monkeypatch.setattr(deck,"CHUNK",3)
    monkeypatch.setattr(deck,"DIGEST",hashlib.sha256(data).hexdigest())
    monkeypatch.setattr(deck,"UPLOAD_HASH",hashlib.sha256(b"local-test").hexdigest())
    monkeypatch.setattr(deck,"EXPIRES",1e12)
    monkeypatch.setattr(deck,"ONNXServerDetector",lambda path:SimpleNamespace())
    monkeypatch.setattr(deck.frame_processor,"detector",None)
    headers = {"X-Deck-Install":"local-test"}
    assert client.put(url+"install",content=data).status_code==403
    assert client.put(url+"install",headers=headers,content=b"123456789").status_code==422
    assert client.put(url+"install",headers=headers,content=data).status_code==200
    assert client.put(url+"install",headers=headers,content=data).status_code==409
    settings.model_path=str(settings.resolved_model_path.with_name("default.onnx"))
    deck.restore(settings)
    assert settings.resolved_model_path.read_bytes()==data
    assert deck.frame_processor.detector.seat_min_edge==384
    user=SimpleNamespace(id="u",role="PLAYER",hazard_id="external")
    client.app.dependency_overrides[get_current_user]=lambda:user
    client.app.dependency_overrides[get_owned_table]=lambda:SimpleNamespace(id="t")
    monkeypatch.setattr(deck,"get_camera_hub",lambda:SimpleNamespace(get_connection=lambda _: True))
    assert client.get(url+"t/0").status_code==403
    user.role="ADMIN"
    assert client.get(url+"t/0").status_code==403
    monkeypatch.setattr(ws,"dealer_connected",lambda table,uid: (table,uid)==("t","u"))
    replies=[client.get(url+f"t/{i}") for i in range(3)]
    assert b"".join(r.content for r in replies)==data
    assert all("no-store" in r.headers["cache-control"] for r in replies)
    assert client.get(url+"t/3").status_code==404

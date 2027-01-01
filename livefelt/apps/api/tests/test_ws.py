"""WebSocket integration tests: simulated round, idempotency, reconciliation, and recovery."""

from __future__ import annotations

import uuid
from collections.abc import Generator
from pathlib import Path

import pytest
from alembic import command
from alembic.config import Config
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.core.config import Settings, get_settings
from app.db.session import configure_database
from app.main import create_app
from app.services.event_bus import reset_event_bus


def _make_app(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, enable_simulator: bool = True):
    db_file = tmp_path / f"ws_{uuid.uuid4().hex[:8]}.db"
    db_url = f"sqlite:///{db_file.as_posix()}"
    monkeypatch.setenv("DATABASE_URL", db_url)

    api_root = Path(__file__).resolve().parents[1]
    alembic_cfg = Config(str(api_root / "alembic.ini"))
    alembic_cfg.set_main_option("script_location", str(api_root / "alembic"))
    alembic_cfg.set_main_option("sqlalchemy.url", db_url)
    command.upgrade(alembic_cfg, "head")

    configure_database(db_url)
    reset_event_bus(redis_url=None)
    settings = Settings(
        database_url=db_url,
        session_secret="ws-test-secret-key-for-pytest-only-1234567890",
        cors_origins="http://localhost:3000",
        public_base_url="http://localhost:3000",
        model_path=str(tmp_path / "missing-model.onnx"),
        enable_simulator=enable_simulator,
        default_faucet_chips=10_000,
    )
    app = create_app(settings)
    app.dependency_overrides[get_settings] = lambda: settings
    return app, settings


@pytest.fixture()
def ws_client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Generator[tuple[TestClient, Settings], None, None]:
    app, settings = _make_app(tmp_path, monkeypatch, enable_simulator=True)
    with TestClient(app) as client:
        yield client, settings


def _bootstrap_table(client: TestClient, *, deck_count: int = 6) -> str:
    auth = client.post("/api/v1/auth/guest", json={"display_name": "WS Tester"})
    assert auth.status_code == 201
    tbl = client.post(
        "/api/v1/tables",
        json={
            "name": "WS Table",
            "rules": {
                "deck_count": deck_count,
                "dealer_hits_soft_17": False,
                "blackjack_payout": "3:2",
                "allow_das": True,
                "max_splits": 3,
                "allow_late_surrender": True,
                "allow_insurance": True,
                "penetration_threshold": 0.75,
                "min_bet": 10,
                "max_bet": 1000,
                "active_seats": ["PLAYER_1"],
            },
        },
    )
    assert tbl.status_code == 201
    return tbl.json()["id"]


def _recv_until(ws, expected_type: str, max_msgs: int = 12) -> dict:
    for _ in range(max_msgs):
        msg = ws.receive_json()
        if msg["type"] == expected_type:
            return msg
    raise AssertionError(f"Did not receive {expected_type} within {max_msgs} messages.")


def test_ws_auth_and_origin_guards(ws_client: tuple[TestClient, Settings]) -> None:
    client, _ = ws_client

    # Unauthenticated connection rejected
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/ws/tables/nonexistent"):
            pass
    assert exc.value.code == 4401

    table_id = _bootstrap_table(client)

    # Disallowed origin rejected
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(
            f"/ws/tables/{table_id}",
            headers={"origin": "https://evil.example.com"},
        ):
            pass
    assert exc.value.code == 1008

    # Different guest session cannot connect to another player's table
    client.post("/api/v1/auth/guest", json={"display_name": "Intruder"})
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(f"/ws/tables/{table_id}"):
            pass
    assert exc.value.code == 4403


def test_ws_full_simulated_round_and_idempotency(ws_client: tuple[TestClient, Settings]) -> None:
    client, _ = ws_client
    table_id = _bootstrap_table(client)

    assert client.post(f"/api/v1/tables/{table_id}/rounds/start").status_code == 200
    assert client.post(f"/api/v1/tables/{table_id}/bet", json={"seat_id": "PLAYER_1", "amount": 100}).status_code == 200

    with client.websocket_connect(f"/ws/tables/{table_id}") as ws:
        snap = ws.receive_json()
        assert snap["type"] == "TABLE_SNAPSHOT"
        assert snap["payload"]["gpu_corners"] is True
        assert snap["payload"]["table"]["viewer_is_host"] is True
        assert snap["payload"]["table"]["current_round"]["fsm_state"] == "INITIAL_DEAL"
        last_seq = snap["seq"]

        # Heartbeat PING -> PONG
        ws.send_json({"type": "PING", "payload": {"clientTs": 123456}})
        pong = _recv_until(ws, "PONG")
        assert pong["payload"]["client_ts"] == 123456

        # Below reviewThreshold (< 0.55) -> transient VISION_OVERLAY only
        low_id = str(uuid.uuid4())
        ws.send_json(
            {
                "type": "SIMULATE_DETECTION",
                "payload": {
                    "eventId": low_id,
                    "zoneId": "PLAYER_1",
                    "cardCode": "2C",
                    "confidence": 0.40,
                },
            }
        )
        ov = _recv_until(ws, "VISION_OVERLAY")
        assert ov["payload"]["disposition"] == "BELOW_THRESHOLD"
        assert ov["seq"] > last_seq

        # DISCARD zone -> transient overlay without error
        ws.send_json(
            {
                "type": "SIMULATE_DETECTION",
                "payload": {
                    "eventId": str(uuid.uuid4()),
                    "zoneId": "DISCARD",
                    "cardCode": "3D",
                    "confidence": 0.96,
                },
            }
        )
        ov_discard = _recv_until(ws, "VISION_OVERLAY")
        assert ov_discard["payload"]["disposition"] == "DISCARD_ZONE"

        # Auto-accept initial deal: Player 10C, Dealer 9S, Player 9H, Dealer HIDDEN
        first_event_id = str(uuid.uuid4())
        ws.send_json(
            {
                "type": "SIMULATE_DETECTION",
                "payload": {
                    "eventId": first_event_id,
                    "zoneId": "PLAYER_1",
                    "cardCode": "10C",
                    "confidence": 0.95,
                },
            }
        )
        st = _recv_until(ws, "STATE_UPDATED")
        assert st["payload"]["table"]["viewer_is_host"] is True
        assert st["payload"]["table"]["shoe"]["cards_dealt"] == 1

        # Re-send SAME eventId -> idempotent DUPLICATE_IGNORED (shoe count unchanged!)
        ws.send_json(
            {
                "type": "SIMULATE_DETECTION",
                "payload": {
                    "eventId": first_event_id,
                    "zoneId": "PLAYER_1",
                    "cardCode": "10C",
                    "confidence": 0.95,
                },
            }
        )
        dup_ov = _recv_until(ws, "VISION_OVERLAY")
        assert dup_ov["payload"]["disposition"] == "DUPLICATE_IGNORED"

        for zone, code, hidden in [
            ("DEALER", "9S", False),
            ("PLAYER_1", "9H", False),
            ("DEALER", "HIDDEN", True),
        ]:
            ws.send_json(
                {
                    "type": "SIMULATE_DETECTION",
                    "payload": {
                        "eventId": str(uuid.uuid4()),
                        "zoneId": zone,
                        "cardCode": code,
                        "confidence": 0.95,
                        "isHidden": hidden,
                    },
                }
            )
            st = _recv_until(ws, "STATE_UPDATED")

        assert st["payload"]["table"]["current_round"]["fsm_state"] == "PLAYER_TURN"
        assert st["payload"]["table"]["shoe"]["cards_dealt"] == 3  # HIDDEN does not consume shoe

        # PLAYER_ACTION: STAND -> DEALER_TURN
        ws.send_json({"type": "PLAYER_ACTION", "payload": {"action": "STAND"}})
        st = _recv_until(ws, "STATE_UPDATED")
        assert st["payload"]["table"]["current_round"]["fsm_state"] == "DEALER_TURN"

        # Reveal dealer hole card 8D (dealer 9 + 8 = 17, stands, player 19 wins!)
        ws.send_json(
            {
                "type": "SIMULATE_DETECTION",
                "payload": {
                    "eventId": str(uuid.uuid4()),
                    "zoneId": "DEALER",
                    "cardCode": "8D",
                    "confidence": 0.95,
                },
            }
        )
        st = _recv_until(ws, "STATE_UPDATED")
        assert st["payload"]["table"]["current_round"]["fsm_state"] == "SETTLEMENT"
        assert st["payload"]["table"]["owner_chip_balance"] == 10_100
        recovery_seq = st["seq"]

        # Snapshot recovery using lastSeq
        ws.send_json({"type": "REQUEST_SNAPSHOT", "payload": {"lastSeq": recovery_seq - 2}})
        recovered = _recv_until(ws, "TABLE_SNAPSHOT")
        assert recovered["payload"]["recovered_from_seq"] == recovery_seq - 2
        assert recovered["payload"]["latest_seq"] == recovery_seq
        assert recovered["payload"]["missed_events_count"] >= 1

    # Verify history telemetry reflects detections
    hist = client.get(f"/api/v1/tables/{table_id}/history")
    assert hist.status_code == 200
    tel = hist.json()["telemetry"]
    assert tel["total_detections"] == 5
    assert tel["auto_accepted_count"] == 5
    assert tel["auto_accept_rate"] == 1.0
    assert hist.json()["items"][0]["ending_balance"] == 10_100


def test_ws_reconciliation_approve_override_reject_and_duplicate_shoe(
    ws_client: tuple[TestClient, Settings],
) -> None:
    client, _ = ws_client
    table_id = _bootstrap_table(client, deck_count=1)

    assert client.post(f"/api/v1/tables/{table_id}/rounds/start").status_code == 200
    assert client.post(f"/api/v1/tables/{table_id}/bet", json={"seat_id": "PLAYER_1", "amount": 50}).status_code == 200

    with client.websocket_connect(f"/ws/tables/{table_id}") as ws:
        ws.receive_json()  # initial snapshot

        # Confidence 0.65 -> RECONCILIATION_REQUIRED (LOW_CONFIDENCE)
        ev_approve_id = str(uuid.uuid4())
        ws.send_json(
            {
                "type": "SIMULATE_DETECTION",
                "payload": {
                    "eventId": ev_approve_id,
                    "zoneId": "PLAYER_1",
                    "cardCode": "AS",
                    "confidence": 0.65,
                },
            }
        )
        rec1 = _recv_until(ws, "RECONCILIATION_REQUIRED")
        assert rec1["payload"]["event"]["reason"] == "LOW_CONFIDENCE"

        # Approve via REST
        res1 = client.patch(
            f"/api/v1/tables/{table_id}/vision-events/{ev_approve_id}",
            json={"decision": "APPROVE", "apply_to_round": True},
        )
        assert res1.status_code == 200
        assert res1.json()["applied_to_round"] is True

        # Second AS in 1-deck shoe -> DUPLICATE_CARD reconciliation prompt!
        ev_dup_id = str(uuid.uuid4())
        ws.send_json(
            {
                "type": "SIMULATE_DETECTION",
                "payload": {
                    "eventId": ev_dup_id,
                    "zoneId": "DEALER",
                    "cardCode": "AS",
                    "confidence": 0.95,
                },
            }
        )
        rec2 = _recv_until(ws, "RECONCILIATION_REQUIRED")
        assert rec2["payload"]["event"]["reason"] == "DUPLICATE_CARD"

        # Override duplicate AS -> 10S
        res2 = client.patch(
            f"/api/v1/tables/{table_id}/vision-events/{ev_dup_id}",
            json={"decision": "OVERRIDE", "replacement_card_code": "10S", "apply_to_round": True},
        )
        assert res2.status_code == 200
        assert res2.json()["status"] == "OVERRIDDEN"

        # Queue another low-confidence event and Reject (Ignore)
        ev_rej_id = str(uuid.uuid4())
        ws.send_json(
            {
                "type": "SIMULATE_DETECTION",
                "payload": {
                    "eventId": ev_rej_id,
                    "zoneId": "PLAYER_1",
                    "cardCode": "KD",
                    "confidence": 0.62,
                },
            }
        )
        _recv_until(ws, "RECONCILIATION_REQUIRED")
        res3 = client.patch(
            f"/api/v1/tables/{table_id}/vision-events/{ev_rej_id}",
            json={"decision": "REJECT", "apply_to_round": False},
        )
        assert res3.status_code == 200
        assert res3.json()["status"] == "REJECTED"

    pending = client.get(f"/api/v1/tables/{table_id}/pending-events")
    assert pending.status_code == 200
    assert pending.json() == []


def test_ws_simulator_disabled_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    app, _ = _make_app(tmp_path, monkeypatch, enable_simulator=False)
    with TestClient(app) as client:
        table_id = _bootstrap_table(client)
        with client.websocket_connect(f"/ws/tables/{table_id}") as ws:
            ws.receive_json()  # snapshot
            ws.send_json(
                {
                    "type": "SIMULATE_DETECTION",
                    "payload": {
                        "eventId": str(uuid.uuid4()),
                        "zoneId": "PLAYER_1",
                        "cardCode": "AS",
                        "confidence": 0.95,
                    },
                }
            )
            err = _recv_until(ws, "ERROR")
            assert err["payload"]["code"] == "SIMULATOR_DISABLED"

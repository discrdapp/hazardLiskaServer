from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.db.models import Round
from app.db.session import get_session_factory
from app.services.round_clock import tick
from test_multi_seat import multi_env  # noqa: F401


def test_shared_deadlines_and_dealer_handoff(multi_env):
    _, app = multi_env
    host, guest = TestClient(app), TestClient(app)
    for client, name in [(host, "Dealer"), (guest, "Maria")]:
        client.post("/api/v1/auth/guest", json={"display_name": name})
    table = host.post(
        "/api/v1/tables",
        json={
            "name": "Clock test",
            "rules": {"betting_timer_seconds": 12, "decision_timer_seconds": 17},
        },
    ).json()
    root = "/api/v1/tables/" + table["id"]
    guest.post(root + "/join", json={"invite_code": table["invite_code"]})
    assert guest.post(root + "/seats/PLAYER_2/sit", json={}).is_success
    assert host.post(root + "/seats/PLAYER_3/sit", json={}).is_success
    assert guest.get(root + "/pending-events").status_code == 403
    assert guest.post(root + "/rounds/start").status_code == 403
    assert host.post(root + "/rounds/start").is_success

    def state():
        return guest.get(root).json()["current_round"]

    def timeout(field):
        with get_session_factory()() as db:
            row = db.get(Round, state()["id"])
            row.state_json = {
                **row.state_json,
                field: (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat(),
            }
            db.commit()
        tick()
        tick()

    def deal(zone, code):
        res = host.post(
            root + "/cards/manual", json={"zone_id": zone, "card_code": code}
        )
        assert res.is_success, res.text

    assert not state()["betting_closes_at"]
    guest.post(root + "/bet", json={"seat_id": "PLAYER_2", "amount": 100})
    deadline = state()["betting_closes_at"]
    assert deadline and state()["betting_closes_at"] == deadline
    timeout("betting_closes_at")
    assert state()["expected_initial_zone"] == "PLAYER_2"
    deal("PLAYER_2", "3C")
    deal("DEALER", "AH")
    deal("PLAYER_2", "4S")
    deal("DEALER", "HIDDEN")
    assert state()["fsm_state"] == "INSURANCE_OFFER"
    timeout("decision_closes_at")
    assert state()["fsm_state"] == "PLAYER_TURN"
    assert state()["decision_closes_at"]
    assert (
        guest.post(
            root + "/action", json={"action": "HIT", "card_code": "AC"}
        ).status_code
        == 403
    )
    with guest.websocket_connect("/ws/tables/" + table["id"]) as ws:
        assert not ws.receive_json()["payload"]["table"]["viewer_is_host"]
        ws.send_json({"type": "PLAYER_ACTION", "payload": {"action": "HIT"}})
        assert ws.receive_json()["payload"]["table"]["current_round"]["awaiting_hit"]
    assert not state()["decision_closes_at"] and not state()["legal_actions"]
    deal("PLAYER_2", "2D")
    assert not state()["awaiting_hit"] and state()["decision_closes_at"]
    timeout("decision_closes_at")
    assert state()["fsm_state"] == "DEALER_TURN"


def test_guest_controls_return_authoritative_state(multi_env):
    _, app = multi_env
    host, guest = TestClient(app), TestClient(app)
    for client, name in [(host, "Dealer"), (guest, "Guest")]:
        client.post("/api/v1/auth/guest", json={"display_name": name})
    table = host.post("/api/v1/tables", json={"name": "Guest controls"}).json()
    root = "/api/v1/tables/" + table["id"]
    guest.post(root + "/join", json={"invite_code": table["invite_code"]})
    assert guest.post(root + "/seats/PLAYER_2/sit", json={}).is_success
    assert host.post(root + "/rounds/start").is_success
    balance = guest.get(root).json()["viewer_chip_balance"]
    bet = guest.post(root + "/bet", json={"seat_id": "PLAYER_2", "amount": 35}).json()
    assert bet["owner_chip_balance"] == 0
    assert bet["viewer_chip_balance"] == balance - 35
    assert bet["current_round"]["fsm_state"] == "INITIAL_DEAL"

    def deal(zone, code):
        response = host.post(root + "/cards/manual", json={"zone_id": zone, "card_code": code})
        assert response.is_success, response.text

    deal("PLAYER_2", "3C")
    deal("DEALER", "6H")
    deal("PLAYER_2", "4S")
    deal("DEALER", "HIDDEN")
    with host.websocket_connect("/ws/tables/" + table["id"]) as ws:
        assert ws.receive_json()["type"] == "TABLE_SNAPSHOT"
        hit = guest.post(root + "/action", json={"action": "HIT"}).json()["current_round"]
        assert hit["awaiting_hit"] and not hit["legal_actions"]
        assert ws.receive_json()["payload"]["table"]["current_round"]["awaiting_hit"]
        assert not guest.post(root + "/action", json={"action": "HIT"}).is_success
        deal("PLAYER_2", "5D")
        assert "STAND" in ws.receive_json()["payload"]["table"]["current_round"]["legal_actions"]
        stand = guest.post(root + "/action", json={"action": "STAND"}).json()
        assert stand["current_round"]["fsm_state"] == "DEALER_TURN"
        assert ws.receive_json()["payload"]["table"]["current_round"]["fsm_state"] == "DEALER_TURN"


def test_running_clock_and_solo_start(multi_env):
    import time

    _, app = multi_env
    with TestClient(app) as host:
        host.post("/api/v1/auth/guest", json={"display_name": "Dealer"})
        for solo in [True, False]:
            table = host.post(
                "/api/v1/tables",
                json={"name": "Dealer test", "rules": {"betting_timer_seconds": 5}},
            ).json()
            root = "/api/v1/tables/" + table["id"]
            assert host.post(root + "/seats/PLAYER_1/sit", json={}).is_success
            if not solo:
                assert host.post(
                    root + "/seats/PLAYER_2/sit",
                    json={"display_name": "Sam", "is_local_guest": True},
                ).is_success
            host.post(root + "/rounds/start")
            bet = host.post(root + "/bet", json={"seat_id": "PLAYER_1", "amount": 50})
            state = bet.json()["current_round"]
            if solo:
                assert state["fsm_state"] == "INITIAL_DEAL"
                assert state["betting_closes_at"] is None
                continue
            assert state["fsm_state"] == "WAITING_FOR_BETS"
            started = time.monotonic()
            while time.monotonic() - started < 8:
                time.sleep(0.2)
                state = host.get(root).json()["current_round"]
                if state["fsm_state"] == "INITIAL_DEAL":
                    break
            assert time.monotonic() - started >= 4.8
            assert state["expected_initial_zone"] == "PLAYER_1"
            assert [s["seat_id"] for s in state["seats"] if s["active"]] == ["PLAYER_1"]


def test_split_targets_follow_the_live_hand(multi_env):
    _, app = multi_env
    host = TestClient(app)
    host.post("/api/v1/auth/guest", json={"display_name": "Dealer"})
    table = host.post("/api/v1/tables", json={"name": "Split targets"}).json()
    root = "/api/v1/tables/" + table["id"]
    assert host.post(root + "/seats/PLAYER_1/sit", json={}).is_success
    assert host.post(root + "/rounds/start").is_success
    assert host.post(root + "/bet", json={"seat_id": "PLAYER_1", "amount": 50}).is_success

    def deal(zone, code):
        response = host.post(root + "/cards/manual", json={"zone_id": zone, "card_code": code})
        assert response.is_success, response.text
        return response.json()["current_round"]

    deal("PLAYER_1", "8S")
    deal("DEALER", "6H")
    deal("PLAYER_1", "8D")
    deal("DEALER", "HIDDEN")
    split = host.post(root + "/action", json={"action": "SPLIT"}).json()["current_round"]
    assert len(split["deal_lanes"]) == 2 and split["active_hand_index"] == 0
    deal("PLAYER_1", "5H")
    second = host.post(root + "/action", json={"action": "STAND"}).json()["current_round"]
    assert second["active_hand_index"] == 1 and second["deal_lanes"] == split["deal_lanes"]
    deal("PLAYER_1", "7D")
    dealer = host.post(root + "/action", json={"action": "STAND"}).json()["current_round"]
    assert dealer["fsm_state"] == "DEALER_TURN" and not dealer["deal_lanes"]

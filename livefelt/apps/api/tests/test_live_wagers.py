from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.services.round_clock import expire_table
from test_multi_seat import multi_env  # noqa: F401


def test_live_wager_window_and_refunds(multi_env):
    _, app = multi_env
    host, guest = TestClient(app), TestClient(app)
    for client, name in [(host, "Dealer"), (guest, "Player")]:
        client.post("/api/v1/auth/guest", json={"display_name": name})
    table = host.post("/api/v1/tables", json={
        "name": "Wagers", "rules": {"allow_bet_behind": True, "allow_side_bets": True, "max_bet": 105},
    }).json()
    root = "/api/v1/tables/" + table["id"]
    guest.post(root + "/join", json={"invite_code": table["invite_code"]})
    assert guest.post(root + "/seats/PLAYER_1/sit", json={}).is_success
    assert host.post(root + "/rounds/start").is_success
    balance = guest.get(root).json()["viewer_chip_balance"]
    main = {"seat_id": "PLAYER_1", "amount": 100, "timed": True}
    side = {**main, "amount": 15, "bet_type": "BET_BEHIND"}
    reduce = {"seat_id": "PLAYER_1", "bet_type": "BET_BEHIND", "amount": 10}

    def post(path, payload):
        response = guest.post(root + path, json=payload)
        assert response.is_success, response.text
        return response.json()

    before = datetime.now(timezone.utc)
    first = post("/bet", main)["current_round"]
    assert first["fsm_state"] == "WAITING_FOR_BETS"
    deadline = datetime.fromisoformat(first["betting_closes_at"])
    assert before + timedelta(seconds=10) <= deadline <= datetime.now(timezone.utc) + timedelta(seconds=10)
    post("/side-bet", side)
    assert host.post(root + "/bets/reduce", json=reduce).status_code == 409
    partial = post("/bets/reduce", reduce)
    assert partial["viewer_chip_balance"] == balance - 105
    assert partial["current_round"]["side_bets"][0]["amount"] == 5
    assert partial["current_round"]["betting_closes_at"] == first["betting_closes_at"]
    assert post("/bets/reduce", reduce)["viewer_chip_balance"] == balance - 100
    assert guest.post(root + "/bets/reduce", json=reduce).status_code == 409
    assert post("/bets/reduce", {**reduce, "bet_type": "MAIN"})["viewer_chip_balance"] == balance - 90
    cleared = post("/bets/reduce", {**reduce, "bet_type": "MAIN", "amount": 100})
    assert cleared["viewer_chip_balance"] == balance
    assert not cleared["current_round"]["betting_closes_at"]
    only = post("/side-bet", side)["current_round"]
    assert not only["betting_closes_at"]
    expire_table(table["id"], datetime.now(timezone.utc) + timedelta(minutes=1))
    assert guest.get(root).json()["viewer_chip_balance"] == balance - 15
    add = {**main, "amount": 10, "increment": True, "round_id": only["id"]}
    assert guest.post(root + "/bet", json={**add, "round_id": "old"}).status_code == 409
    initial = post("/bet", add)["current_round"]
    assert initial["betting_closes_at"]
    for total in (20, 30):
        updated = post("/bet", add)
        assert updated["current_round"]["betting_closes_at"] == initial["betting_closes_at"]
        assert updated["viewer_chip_balance"] == balance - total - 15
    assert post("/bet", {**add, "amount": 100})["viewer_chip_balance"] == balance - 120
    assert guest.post(root + "/bet", json=add).status_code == 422
    assert post("/side-bet", {**side, "amount": 100})["viewer_chip_balance"] == balance - 210
    assert guest.post(root + "/side-bet", json=side).status_code == 422
    removed = post("/bets/reduce", {**reduce, "bet_type": "MAIN", "amount": 105})
    assert not removed["current_round"]["betting_closes_at"]
    assert removed["current_round"]["side_bets"][0]["amount"] == 105
    assert post("/bets/reduce", {**reduce, "amount": 105})["viewer_chip_balance"] == balance
    post("/side-bet", side)
    assert host.post(root + "/side-bet", json=side).is_success
    assert guest.post(root + "/seats/PLAYER_1/leave", json={}).is_success
    assert guest.get(root).json()["viewer_chip_balance"] == balance
    assert host.get(root).json()["viewer_chip_balance"] == balance
    assert not guest.get(root).json()["current_round"]["side_bets"]
    assert guest.post(root + "/seats/PLAYER_1/sit", json={}).is_success
    again = post("/bet", main)["current_round"]
    expire_table(table["id"], datetime.fromisoformat(again["betting_closes_at"]))
    assert guest.get(root).json()["current_round"]["fsm_state"] == "INITIAL_DEAL"
    assert guest.post(root + "/bets/reduce", json={**reduce, "bet_type": "MAIN"}).status_code == 409

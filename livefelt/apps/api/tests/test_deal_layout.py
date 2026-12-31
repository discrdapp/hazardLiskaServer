from copy import deepcopy

import numpy as np
import pytest

from app.services.deal_layout import deal_lanes, recognition_zones
from services.vision.tracker import projected


def zone(name, x, y, w=0.15, h=0.25):
    return {
        "zone_id": name,
        "polygon_norm": [[x, y], [x + w, y], [x + w, y + h], [x, y + h]],
    }


def seat(number, count=1):
    return {
        "seat_id": f"PLAYER_{number}",
        "hands": [{"cards": [{}]} for _ in range(count)],
    }


def setup(count=2):
    zones = [zone("DEALER", 0.25, 0.05, 0.45), zone("DISCARD", 0.8, 0.05)]
    zones += [zone(f"PLAYER_{i + 1}", 0.10 + 0.16 * i, 0.4) for i in range(5)]
    return zones, dict(
        fsm_state="PLAYER_TURN",
        active_seat_id="PLAYER_1",
        active_hand_index=0,
        seats=[seat(1, count)],
    )


def test_split_borrows_empty_seat_and_switches_only_the_active_hand():
    zones, state = setup()
    original = deepcopy(zones)
    lanes = deal_lanes(zones, state)
    assert len(lanes) == 2 and lanes[1][1][0] > 0.4
    for i in (0, 1):
        state["active_hand_index"] = i
        current = recognition_zones(zones, state)
        for j, lane in enumerate(lanes):
            x, y = np.mean(lane, axis=0)
            assert projected([x - 0.02, y - 0.02, x + 0.02, y + 0.02], current)[0] == (
                "PLAYER_1" if i == j else "OUT_OF_ZONE"
            )
        assert projected([0.4, 0.15, 0.45, 0.2], current)[0] == "DEALER"
        assert projected([0.81, 0.15, 0.85, 0.2], current)[0] == "DISCARD"
    state["fsm_state"] = "DEALER_TURN"
    assert recognition_zones(zones, state) == zones == original


@pytest.mark.parametrize("count", [1, 2, 3, 4])
def test_crowded_table_protects_neighbour_and_keeps_each_target_visible(count):
    zones, state = setup(count)
    state["seats"].append(seat(2))
    lanes = deal_lanes(zones, state)
    assert len(lanes) == count
    for lane in lanes:
        assert all(0 <= x < 0.26 and 0.4 <= y <= 1 for x, y in lane)
    if count == 2:
        assert lanes[1][0][1] > lanes[0][0][1]
    assert (
        projected([0.3, 0.5, 0.34, 0.54], recognition_zones(zones, state))[0]
        == "PLAYER_2"
    )


def test_perspective_and_mirror_preserve_target():
    zones, state = setup()
    for z in zones:
        z.update(mirror_x=True, homography=[[1, 0, 0], [0, 1.1, 0], [0.1, 0, 1]])
    state["active_hand_index"] = 1
    lane = deal_lanes(zones, state)[1]
    x, y = np.mean(lane, axis=0)
    assert (
        projected(
            [1 - x - 0.02, y - 0.02, 1 - x + 0.02, y + 0.02],
            recognition_zones(zones, state),
        )[0]
        == "PLAYER_1"
    )

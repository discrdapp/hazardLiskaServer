import numpy as np
import pytest

from app.services.live_vision import next_target
from services.vision.detector import detect_focus
from services.vision.tracker import projected


@pytest.mark.parametrize("rotation", [0,90,180,270])
@pytest.mark.parametrize("mirror", [True,False])
def test_focus_coordinates(rotation, mirror):
    zone = {"zone_id":"PLAYER_2","polygon_norm":[[.05,.55],[.35,.55],[.35,.85],[.05,.85]],
            "rotation_deg":rotation,"mirror_x":mirror}

    class Detector:
        def detect(self, frame, focus_size):
            assert focus_size == 320
            assert max(frame.shape[:2]) < 510
            return [{"bbox_norm":[.4,.4,.6,.6]}]

    result = detect_focus(Detector(), np.zeros((960,1280,3), np.uint8), zone)
    assert projected(result[0]["bbox_norm"], [zone])[0] == "PLAYER_2"


def test_follow_dealer_passes():
    state = {"seats":[{"seat_id":s,"active":True,"hands":[{"cards":[]}]}
                      for s in ("PLAYER_1","PLAYER_3")],"dealer":{"cards":[]}}
    for _ in range(2):
        for seat in state["seats"]:
            assert next_target("INITIAL_DEAL",state,set()) == seat["seat_id"]
            seat["hands"][0]["cards"].append({})
        assert next_target("INITIAL_DEAL",state,set()) == "DEALER"
        state["dealer"]["cards"].append({})
    assert next_target("PLAYER_TURN",state,{"PLAYER_3"}) == "PLAYER_3"
    assert next_target("SETTLEMENT",state,set()) is None

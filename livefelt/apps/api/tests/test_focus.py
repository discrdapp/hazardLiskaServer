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


def test_felt_crop_retry_preserves_raw_coordinates():
    zone = {"zone_id":"PLAYER_1","polygon_norm":[[.05,.05],[.6,.05],[.6,.6],[.05,.6]]}
    frame = np.zeros((800,1000,3), np.uint8)
    frame[200:360,200:300] = 220
    sizes = []

    class Detector:
        def detect(self, frame, focus_size):
            sizes.append(focus_size)
            y,x = np.where(frame[:,:,0] > 150)
            return [{"bbox_norm":[x.min()/frame.shape[1],y.min()/frame.shape[0],
                                  (x.max()+1)/frame.shape[1],(y.max()+1)/frame.shape[0]]}]

    for retry in (False,True):
        result = detect_focus(Detector(),frame,zone,retry=retry)
        assert np.allclose(result[0]["bbox_norm"],[.2,.25,.3,.45])
    assert sizes[0] == 224 and sizes[1] >= 384


def test_slow_hit_checks_old_faces_and_repeated_observations():
    from services.vision.tracker import Tracker
    zone = {"zone_id":"PLAYER_1","polygon_norm":[[0,0],[1,0],[1,1],[0,1]]}
    old = {"card_code":"5D","confidence":.95,"bbox_norm":[.1,.2,.13,.24]}
    new = {"card_code":"9D","confidence":.93,"bbox_norm":[.5,.2,.53,.24]}
    for visible in (False,True):
        tracker = Tracker()
        settings = {"_worker_seconds":.7, "_dealt_faces":["5D"]}
        for i in range(3):
            tracks = tracker.step([new,old] if visible else [new], [zone], "PLAYER_TURN",
                                  .7*i, {"PLAYER_1"}, settings)
            assert next(t for t in tracks if t["card_code"]=="9D")["emit"] == (visible and i == 2)

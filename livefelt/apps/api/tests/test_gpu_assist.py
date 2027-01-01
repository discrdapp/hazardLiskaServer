import time
from types import SimpleNamespace
import pytest
import numpy as np
from app.services.gpu_assist import accept_points, confirmation_points
from services.vision.detector import detect_focus

ZONE = {"zone_id":"PLAYER_1","polygon_norm":[[.05,.05],[.6,.05],[.6,.6],[.05,.6]]}
PRIOR = [{"card_code":"KD","confidence":.95,"bbox_norm":[.19,.19,.21,.21]}]


@pytest.mark.parametrize("msg",[
    {"points":[[.2,.2]],"card_code":"AC"},
    {"points":[[.2,.2]],"confidence":1},
    {"points":[[True,.2]]},{"points":[[float("nan"),.2]]},
    {"points":[[.2,.2]]*41},{"points":[[.2,1.3]]},{"points":"AC"}
])
def test_bad_proposals(msg):
    conn=SimpleNamespace(gpu_sample=None)
    accept_points(conn,{"type":"GPU_CORNERS",**msg},True)
    assert conn.gpu_sample is None


def test_only_dealer_and_server_positions():
    conn=SimpleNamespace(gpu_sample=None)
    msg={"type":"GPU_CORNERS","points":[[.21,.19]]}
    accept_points(conn,msg,False)
    assert conn.gpu_sample is None
    accept_points(conn,msg,True)
    def match(sample, prior=PRIOR):
        return confirmation_points(sample,prior,[ZONE],"PLAYER_1")
    assert match(conn.gpu_sample)==[(.2,.2)]
    assert not match(None)
    assert not match(conn.gpu_sample,[])
    assert not match((time.monotonic()-1,msg["points"]))
    assert not match((time.monotonic(),[[.4,.4]]))
    assert not match((time.monotonic(),[[.2,.2],[.4,.4]]))
    assert not match((time.monotonic(),[[.2,.2]]),PRIOR*2)


def test_current_phone_image_is_required_even_after_match():
    class Empty:
        def detect(self,image,focus_size):
            assert focus_size == 128
            assert np.max(image)==0
            return []
    assert detect_focus(Empty(),np.zeros((800,1000,3),np.uint8),ZONE,confirm=[(.2,.2)])==[]


def test_newest_frame_after_context_lookup():
    from app.services.camera_hub import LatestFrameSlot
    slot = LatestFrameSlot()
    first, second = object(), object()
    assert slot.freshest(first) is first
    slot.put(second)
    assert slot.freshest(first) is second
    assert slot.dropped_count == 1
    assert slot.freshest(first) is first


def test_context_changes_on_game_events_only():
    from app.services.event_bus import TableEventBus
    bus = TableEventBus()
    for i, kind in enumerate(("PHONE_FRAME","VISION_OVERLAY","PHONE_STATUS","STATE_UPDATED")):
        bus._deliver_local("t", {"seq": i+1, "type":kind, "payload":{}})
        assert bus.camera_revision("t") == int(i==3)


def test_tiled_verification_requires_every_current_corner():
    from services.vision.detector import verify_indices
    frame = np.zeros((600,800,3), np.uint8)
    frame[:,400:] = 220
    class Model:
        def detect(self, image, focus_size):
            assert image.shape == (96,192,3)
            assert image[48,48,0] == 0 and image[48,144,0] == 220
            return self.rows
    model = Model()
    points = [(.25,.5),(.75,.5)]
    model.rows = [dict(PRIOR[0],bbox_norm=[.2,.4,.3,.6])]
    assert verify_indices(model, frame, points) is None
    model.rows.append(dict(PRIOR[0],bbox_norm=[.7,.4,.8,.6]))
    result = verify_indices(model, frame, points)
    assert len(result)==2
    for row, (x, y) in zip(result, points):
        assert np.allclose(np.array(row["bbox_norm"]).reshape(2,2).mean(axis=0),[x,y])
    model.rows[1]["bbox_norm"] = [.49,.4,.99,.6]
    assert verify_indices(model, frame, points) is None


def test_wrong_label_retries_full_phone_scan():
    class Model:
        def detect(self,image,focus_size):
            if focus_size == 96:
                return [dict(PRIOR[0],bbox_norm=[.4,.4,.6,.6])]
            return []
    assert detect_focus(Model(),np.zeros((800,1000,3),np.uint8),ZONE,
                        confirm=[(.2,.2)],expected=["AC"]) == []

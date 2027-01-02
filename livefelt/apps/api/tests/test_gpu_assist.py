import time
import cv2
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


def test_rechecks_are_bounded_and_each_needs_new_evidence(monkeypatch):
    from app.services import live_vision
    from app.services.frame_processor import FrameProcessResult
    calls = []
    def scan(jpeg, cal):
        calls.append((jpeg, bool(cal.get("_confirm"))))
        return FrameProcessResult(800, 600, 0, True, 0,
                                  detections=[] if jpeg==b"gone" else PRIOR)
    monkeypatch.setattr(live_vision,"process_frame",scan)
    session = live_vision.VisionSession()
    state = {"seats":[{"active":True,"seat_id":"PLAYER_1","hands":[{"cards":[]}]}]}
    def run(i, jpeg):
        cal = {"_phone":True,"_gpu":(time.monotonic(),[[.2,.2]]),
               "state":state,"zones":[ZONE],"thresholds":{"debounceFrames":9,"debounceMs":3000}}
        return session.analyze(jpeg,cal,i*.1,"INITIAL_DEAL",{"PLAYER_1"},"r")[1]
    for i in range(5):
        assert not run(i,bytes([i]))[0]["emit"]
    assert [flag for _,flag in calls] == [False,True,True,True,False]
    assert not run(5,b"gone")
    assert not run(6,b"new")[0]["emit"]
    assert calls[-1]==(b"new",False)


@pytest.mark.parametrize("problem", [
    None, "motion", "one hint", "old frame", "short interval", "replay",
    "low", "single", "single verified", "wrong tile", "wrong label", "not dealer", "glare", "off target", "bad flags"
])
def test_one_scan_requires_real_phone_evidence(monkeypatch, problem):
    from app.services import live_vision
    from app.services.frame_processor import FrameProcessResult
    from app.services.camera_hub import LatestFrameSlot

    now = time.monotonic()
    img = np.full((600,800,3), 220, np.uint8)
    for x,y in [(160,120),(240,210)]:
        cv2.putText(img, "K", (x-10,y+10), cv2.FONT_HERSHEY_SIMPLEX, .9, (5,5,5), 3)
    def frame(seq, at):
        return SimpleNamespace(frame_seq=seq, orientation_deg=0, received_at=at,
                               jpeg_bytes=cv2.imencode(".jpg", img)[1].tobytes())
    original = frame(1,now-(.1 if problem=="short interval" else .7))
    image = cv2.imdecode(np.frombuffer(original.jpeg_bytes,np.uint8),1)
    if problem!="replay":
        img[:20,:20] = 100
    if problem=="motion":
        img[180:240,210:270] = 220
    conn = SimpleNamespace(gpu_sample=None,slot=LatestFrameSlot())
    conn.slot.put(frame(2,now-(.5 if problem=="old frame" else .01)))
    flags = [True,problem!="one hint"] if problem!="bad flags" else [1,1]
    accept_points(conn,{"type":"GPU_CORNERS","points":[[.2,.2],[.3,.35]],"stable":flags},
                  problem!="not dealer")
    rows = [
        dict(card_code="KD",confidence=.94,bbox_norm=[.18,.17,.22,.23]),
        dict(card_code="8S" if problem=="wrong label" else "KD",
             confidence=.51 if problem=="low" else .83,bbox_norm=[.28,.32,.32,.38])]
    if problem in ("single","single verified","wrong tile"):
        from app.services import frame_processor
        from services.vision.detector import ONNXServerDetector
        class Tile(ONNXServerDetector):
            def __init__(self):
                self.w = self.h = 640
                self.stride = 32
                self.dynamic = True
            def detect(self, frame, focus_size):
                assert frame.shape[:2] == (96,96)
                return [dict(card_code="KD" if problem!="wrong tile" else "4S",
                             confidence=.91,bbox_norm=[.3,.3,.7,.7])] if problem!="single" else []
        monkeypatch.setattr(frame_processor,"detector",Tile())
        rows = rows[:1]
    def scan(jpeg,cal):
        result = FrameProcessResult(800,600,len(jpeg),True,0)
        result.image = image
        result.detections = rows[:1] if problem=="single" else rows
        if problem=="glare":
            result.glare_zones = [{"zone":"PLAYER_1"}]
        return result
    monkeypatch.setattr(live_vision,"process_frame",scan)
    session = live_vision.VisionSession()
    state = {"seats":[{"active":True,"seat_id":"PLAYER_1","hands":[{"cards":[]}]}]}
    cal = {"_phone":True,"state":state,"zones":[ZONE],"thresholds":{}}
    def run():
        allowed = {"DEALER"} if problem=="off target" else {"PLAYER_1"}
        return session.analyze(original.jpeg_bytes,cal,original.received_at,
                               "INITIAL_DEAL",allowed,"r",phone=(conn,original))[1]
    assert [r["card_code"] for r in run() if r["emit"]] == (["KD"] if problem in (None,"single verified") else [])
    if not problem:
        assert not any(r["emit"] for r in run())

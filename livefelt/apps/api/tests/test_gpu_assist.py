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

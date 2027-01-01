import json
from concurrent.futures import ThreadPoolExecutor

import cv2
import numpy as np
import pytest
from fastapi import FastAPI, WebSocket
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

from app.services.vision_worker import VisionWorker, validate
from oracle.worker import process


def test_private_worker_and_fallback(monkeypatch):
    app = FastAPI()
    worker = VisionWorker()

    @app.websocket("/ws/vision-worker")
    async def serve(ws: WebSocket):
        await worker.serve(ws)

    frame = cv2.imencode(".jpg",np.zeros((200,200,3),np.uint8))[1].tobytes()
    data = {"_focus":None,"state":{"seats":["private"]}}
    assert worker.detect(frame,data) is None
    key = "a"*64
    monkeypatch.setenv("VISION_WORKER_KEY",key)
    headers = {"Authorization":"Bearer "+key}
    path = "/ws/vision-worker"

    class Model:
        def detect(self, image):
            assert image.shape == (200,200,3)
            return [{"card_code":"AC","confidence":.91,"bbox_norm":[.1,.2,.3,.4]}]

    with TestClient(app) as client, ThreadPoolExecutor() as pool:
        for bad in ({}, {**headers,"origin":"https://example.org"}):
            with pytest.raises(WebSocketDisconnect), client.websocket_connect(path,headers=bad):
                pass
        with client.websocket_connect(path,headers=headers) as ws:
            task = pool.submit(worker.detect,frame,data)
            packet = ws.receive_bytes()
            assert b"private" not in packet
            assert worker.detect(frame,data) is None
            ws.send_text(process(packet,Model()))
            assert task.result()[0]["card_code"]=="AC"
            task = pool.submit(worker.detect,frame,data)
            ws.receive_bytes()
            ws.send_text(json.dumps({"id":"wrong","detections":[]}))
            assert task.result() is None
        assert worker.detect(frame,data) is None


@pytest.mark.parametrize("code,score,box",[
    ("1A",.9,[0,0,1,1]),("AS",float("nan"),[0,0,1,1]),("2S",.9,[1,0,0,1])
])
def test_bad_result(code,score,box):
    with pytest.raises(ValueError):
        validate([{"card_code":code,"confidence":score,"bbox_norm":box}])

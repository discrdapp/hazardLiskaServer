"""Outbound-only Oracle ARM worker. No wallet access or frame storage."""
import json
import logging
import os
import time

import cv2
import numpy as np
from websockets.sync.client import connect

from services.vision.detector import ONNXServerDetector, detect_focus

URL = "wss://hazardliskaserver.onrender.com/ws/vision-worker"


def process(packet, detector):
    size = int.from_bytes(packet[:4],"big")
    if not 0 < size < 65536:
        raise ValueError("Invalid metadata")
    meta = json.loads(packet[4:4+size])
    frame = cv2.imdecode(np.frombuffer(packet, np.uint8, offset=4+size),
                         cv2.IMREAD_COLOR | cv2.IMREAD_IGNORE_ORIENTATION)
    if frame is None:
        raise ValueError("Invalid frame")
    rows = None
    if meta["focus"]:
        rows = detect_focus(detector, frame, meta["focus"], retry=meta["retry"])
    if rows is None:
        rows = detector.detect(frame)
    return json.dumps({"id":meta["id"],"detections":rows},allow_nan=False)


def main():
    logging.basicConfig(level=logging.INFO)
    key = os.environ["VISION_WORKER_KEY"]
    if len(key)<40:
        raise ValueError("Worker key too short")
    cv2.setNumThreads(1)
    detector = ONNXServerDetector("model.onnx")
    detector.detect(np.zeros((480,640,3),np.uint8))
    delay = 1
    while True:
        try:
            with connect(URL, additional_headers={"Authorization":"Bearer "+key},
                         compression=None, max_size=11000000, close_timeout=2,
                         open_timeout=10, proxy=None) as ws:
                logging.info("Connected to Render")
                delay = 1
                count = 0
                total = 0
                for packet in ws:
                    start = time.monotonic()
                    ws.send(process(packet,detector))
                    total += time.monotonic()-start
                    count += 1
                    if count == 30:
                        logging.info("30 frames, mean inference %.1f ms",1000*total/count)
                        count = total = 0
        except Exception as exc:
            logging.warning("Reconnecting after %s",type(exc).__name__)
        time.sleep(delay)
        delay = min(30,2*delay)


if __name__ == "__main__":
    main()

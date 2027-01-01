"""One optional outbound inference worker. No camera backlog, no game-state access."""
import asyncio
import concurrent.futures
import hmac
import json
import logging
import os
import secrets
import threading

from fastapi import WebSocket, WebSocketDisconnect
from services.vision.class_map import CARDS

log = logging.getLogger(__name__)


def validate(rows):
    if not isinstance(rows, list) or len(rows) > 256:
        raise ValueError("Invalid detection count")
    for d in rows:
        if not isinstance(d, dict) or set(d) != {"card_code","confidence","bbox_norm"}:
            raise ValueError("Invalid detection fields")
        box = d["bbox_norm"]
        score = d["confidence"]
        if (d["card_code"] not in CARDS or type(score) not in (int,float)
                or not 0 < score <= 1 or not isinstance(box,list) or len(box)!=4
                or not all(type(v) in (int,float) and 0 <= v <= 1 for v in box)
                or box[0]>=box[2] or box[1]>=box[3]):
            raise ValueError("Invalid detection")
    return rows


class VisionWorker:
    def __init__(self):
        self.connection = None
        self.pending = None
        self.busy = threading.Lock()

    async def serve(self, ws: WebSocket):
        key = os.getenv("VISION_WORKER_KEY","")
        if (len(key)<40 or ws.headers.get("origin") or self.connection
                or not hmac.compare_digest(ws.headers.get("authorization","").encode(),
                                           ("Bearer "+key).encode())):
            await ws.close(code=1008)
            return
        await ws.accept()
        if self.connection:
            await ws.close(code=1013)
            return
        self.connection = (asyncio.get_running_loop(),ws)
        log.warning("Remote vision worker online")
        try:
            while True:
                data = await ws.receive_text()
                if len(data)>65536 or not self.pending:
                    break
                msg = json.loads(data)
                job, future = self.pending
                if msg["id"] != job or future.done():
                    break
                future.set_result(validate(msg["detections"]))
        except (WebSocketDisconnect, RuntimeError, KeyError, TypeError, ValueError):
            pass
        finally:
            self.connection = None
            if self.pending and not self.pending[1].done():
                self.pending[1].set_result(None)
            self.pending = None
            log.warning("Remote vision disconnected, using local detector")
            try:
                await ws.close()
            except (RuntimeError, WebSocketDisconnect):
                pass

    async def exchange(self, conn, packet, job):
        if self.connection is not conn:
            return None
        future = asyncio.get_running_loop().create_future()
        self.pending = (job,future)
        try:
            async with asyncio.timeout(1.5):
                await conn[1].send_bytes(packet)
                return await future
        except (TimeoutError, RuntimeError, WebSocketDisconnect, OSError):
            if self.connection is conn:
                await conn[1].close()
            return None
        finally:
            if self.pending and self.pending[0] == job:
                self.pending = None

    def detect(self, jpeg, cal):
        # Called exclusively from the camera processing thread.
        conn = self.connection
        if not conn or not self.busy.acquire(False):
            return None
        try:
            job = secrets.token_hex(12)
            meta = {"id":job, "focus":cal.get("_focus"), "retry":cal.get("_retry",False)}
            header = json.dumps(meta,allow_nan=False).encode()
            packet = len(header).to_bytes(4,"big")+header+jpeg
            task = asyncio.run_coroutine_threadsafe(self.exchange(conn,packet,job), conn[0])
            try:
                return task.result(timeout=2)
            except concurrent.futures.TimeoutError:
                task.cancel()
        except (RuntimeError, ValueError, OSError, WebSocketDisconnect, concurrent.futures.CancelledError):
            pass
        finally:
            self.busy.release()
        return None


worker = VisionWorker()

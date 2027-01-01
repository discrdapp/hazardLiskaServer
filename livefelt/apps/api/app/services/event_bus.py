"""Real-time table event bus with Redis pub/sub adapter and in-memory fallback."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections import defaultdict, deque
from typing import Any

from app.core.config import Settings

logger = logging.getLogger(__name__)

_HISTORY_LIMIT = 200
_SUBSCRIBER_QUEUE_LIMIT = 256


def epoch_ms() -> int:
    return int(time.time() * 1000)


class TableEventBus:
    """Per-table monotonic sequence publisher supporting in-memory and optional Redis pub/sub."""

    def __init__(self, *, redis_url: str | None = None) -> None:
        self.redis_url = redis_url or None
        self.backend: str = "memory"
        self._loop: asyncio.AbstractEventLoop | None = None
        self._lock = asyncio.Lock()
        self._camera_revision: dict[str, int] = defaultdict(int)
        self._seq_by_table: dict[str, int] = defaultdict(int)
        self._history_by_table: dict[str, deque[dict[str, Any]]] = defaultdict(
            lambda: deque(maxlen=_HISTORY_LIMIT)
        )
        self._subscribers: dict[str, set[asyncio.Queue[dict[str, Any]]]] = defaultdict(set)
        self._redis_client: Any = None
        self._redis_pubsub_tasks: dict[str, asyncio.Task[None]] = {}
        self._redis_failed = False

    def bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        self._loop = loop

    async def start(self) -> None:
        self._loop = asyncio.get_running_loop()
        if self.redis_url and not self._redis_failed:
            await self._init_redis()

    async def _init_redis(self) -> None:
        try:
            import redis.asyncio as aioredis  # type: ignore[import-not-found]
        except ImportError:
            logger.warning("REDIS_URL is set but 'redis' package is not installed; using in-memory event bus.")
            self._redis_failed = True
            self.backend = "memory"
            return

        try:
            client = aioredis.from_url(self.redis_url, decode_responses=True)
            await client.ping()
            self._redis_client = client
            self.backend = "redis"
            logger.info("Connected to Redis event bus.")
        except Exception as exc:
            logger.warning("Failed to connect to Redis (%s); falling back to in-memory event bus.", exc)
            self._redis_client = None
            self._redis_failed = True
            self.backend = "memory"

    async def close(self) -> None:
        for task in list(self._redis_pubsub_tasks.values()):
            task.cancel()
        self._redis_pubsub_tasks.clear()
        if self._redis_client is not None:
            try:
                await self._redis_client.aclose()
            except Exception:
                pass
            self._redis_client = None

    def camera_revision(self, table_id: str) -> int:
        return self._camera_revision.get(table_id, 0)

    def latest_seq(self, table_id: str) -> int:
        return self._seq_by_table.get(table_id, 0)

    def events_since(self, table_id: str, last_seq: int | None) -> tuple[list[dict[str, Any]], bool]:
        """Return (missed_events, gap_detected) for a client recovering from last_seq."""
        if last_seq is None:
            return ([], False)
        history = self._history_by_table.get(table_id)
        if not history:
            gap = last_seq < self._seq_by_table.get(table_id, 0)
            return ([], gap)
        oldest_seq = history[0]["seq"]
        if last_seq < oldest_seq - 1:
            return ([], True)
        missed = [ev for ev in history if ev["seq"] > last_seq]
        return (missed, False)

    def _deliver_local(self, table_id: str, envelope: dict[str, Any]) -> None:
        if envelope["type"] not in ("PHONE_FRAME", "PHONE_STATUS", "VISION_OVERLAY"):
            self._camera_revision[table_id] += 1
        history = self._history_by_table[table_id]
        if envelope["type"] not in ("PHONE_FRAME","VISION_OVERLAY") and (not history or envelope["seq"] > history[-1]["seq"]):
            history.append(envelope)
        if envelope["seq"] > self._seq_by_table[table_id]:
            self._seq_by_table[table_id] = envelope["seq"]

        dead: list[asyncio.Queue[dict[str, Any]]] = []
        for queue in self._subscribers.get(table_id, ()):
            try:
                if envelope["type"] in ("PHONE_FRAME","VISION_OVERLAY"):
                    # Supersede stale video without losing game events.
                    for _ in range(queue.qsize()):
                        queued = queue.get_nowait()
                        if queued["type"] != envelope["type"] or (envelope["type"]=="VISION_OVERLAY" and "tracks" not in queued["payload"]):
                            queue.put_nowait(queued)
                if queue.full():
                    try:
                        queue.get_nowait()
                    except asyncio.QueueEmpty:
                        pass
                queue.put_nowait(envelope)
            except Exception:
                dead.append(queue)
        for q in dead:
            self._subscribers[table_id].discard(q)

    async def _ensure_redis_listener(self, table_id: str) -> None:
        if self._redis_client is None or table_id in self._redis_pubsub_tasks:
            return

        channel = f"livefelt:table:{table_id}"

        async def _reader() -> None:
            pubsub = self._redis_client.pubsub()
            try:
                await pubsub.subscribe(channel)
                async for message in pubsub.listen():
                    if message.get("type") != "message":
                        continue
                    raw = message.get("data")
                    if not isinstance(raw, str):
                        continue
                    try:
                        envelope = json.loads(raw)
                        self._deliver_local(table_id, envelope)
                    except Exception:
                        logger.exception("Failed to parse Redis pub/sub envelope on %s", channel)
            except asyncio.CancelledError:
                pass
            except Exception as exc:
                logger.warning("Redis pub/sub listener stopped for %s: %s", table_id, exc)
            finally:
                try:
                    await pubsub.unsubscribe(channel)
                    await pubsub.aclose()
                except Exception:
                    pass

        self._redis_pubsub_tasks[table_id] = asyncio.create_task(_reader())

    async def subscribe(self, table_id: str) -> asyncio.Queue[dict[str, Any]]:
        queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=_SUBSCRIBER_QUEUE_LIMIT)
        self._subscribers[table_id].add(queue)
        if self._redis_client is not None:
            await self._ensure_redis_listener(table_id)
        return queue

    async def unsubscribe(self, table_id: str, queue: asyncio.Queue[dict[str, Any]]) -> None:
        subs = self._subscribers.get(table_id)
        if subs is not None:
            subs.discard(queue)
            if not subs:
                self._subscribers.pop(table_id, None)
                task = self._redis_pubsub_tasks.pop(table_id, None)
                if task is not None:
                    task.cancel()

    async def publish(
        self,
        table_id: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> dict[str, Any]:
        async with self._lock:
            seq = self._seq_by_table[table_id] + 1
            self._seq_by_table[table_id] = seq

        envelope: dict[str, Any] = {
            "type": event_type,
            "seq": seq,
            "ts": epoch_ms(),
            "payload": payload,
        }

        if self._redis_client is not None and event_type not in ("PHONE_FRAME","VISION_OVERLAY"):
            channel = f"livefelt:table:{table_id}"
            try:
                await self._redis_client.publish(channel, json.dumps(envelope))
                # Always record seq/history locally as well for fast snapshot recovery.
                history = self._history_by_table[table_id]
                if not history or envelope["seq"] > history[-1]["seq"]:
                    history.append(envelope)
                return envelope
            except Exception as exc:
                logger.warning("Redis publish failed (%s); delivering locally.", exc)

        self._deliver_local(table_id, envelope)
        return envelope

    def publish_sync(
        self,
        table_id: str,
        event_type: str,
        payload: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Best-effort publish from synchronous FastAPI route threads."""
        loop = self._loop
        if loop is not None and loop.is_running():
            try:
                future = asyncio.run_coroutine_threadsafe(
                    self.publish(table_id, event_type, payload),
                    loop,
                )
                return future.result(timeout=2.0)
            except Exception as exc:
                logger.debug("publish_sync failed via thread-safe loop call: %s", exc)
                return None

        # Fallback when invoked outside a running event loop (e.g. direct sync tests).
        seq = self._seq_by_table[table_id] + 1
        self._seq_by_table[table_id] = seq
        envelope = {
            "type": event_type,
            "seq": seq,
            "ts": epoch_ms(),
            "payload": payload,
        }
        self._deliver_local(table_id, envelope)
        return envelope


_EVENT_BUS: TableEventBus | None = None


def get_event_bus(settings: Settings | None = None) -> TableEventBus:
    global _EVENT_BUS
    if _EVENT_BUS is None:
        redis_url = settings.redis_url if settings is not None else None
        _EVENT_BUS = TableEventBus(redis_url=redis_url)
    return _EVENT_BUS


def reset_event_bus(redis_url: str | None = None) -> TableEventBus:
    global _EVENT_BUS
    _EVENT_BUS = TableEventBus(redis_url=redis_url)
    return _EVENT_BUS

import asyncio
import json
from collections.abc import AsyncIterator

from app.core.config import get_settings


class LocalEventBus:
    """In-memory Pub/Sub event bus for zero-Redis local mode."""

    def __init__(self, maxsize: int = 100) -> None:
        if maxsize < 1:
            raise ValueError("Event queue maxsize must be greater than zero")
        self.maxsize = maxsize
        self._subscribers: set[asyncio.Queue[str]] = set()
        self.dropped_events = 0

    @property
    def subscriber_count(self) -> int:
        return len(self._subscribers)

    async def publish(self, payload: dict) -> None:
        data = json.dumps(payload)
        for q in list(self._subscribers):
            try:
                q.put_nowait(data)
            except asyncio.QueueFull:
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    continue
                self.dropped_events += 1
                q.put_nowait(data)

    async def subscribe(self) -> AsyncIterator[str]:
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=self.maxsize)
        self._subscribers.add(q)
        try:
            while True:
                yield await q.get()
        finally:
            self._subscribers.discard(q)


_bus: LocalEventBus | None = None


def get_event_bus() -> LocalEventBus:
    global _bus
    if _bus is None:
        _bus = LocalEventBus(get_settings().local_event_queue_maxsize)
    return _bus

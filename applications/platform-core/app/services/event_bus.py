import asyncio
import json
from collections.abc import AsyncIterator


class LocalEventBus:
    """In-memory Pub/Sub event bus for zero-Redis local mode."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[str]] = set()

    async def publish(self, payload: dict) -> None:
        data = json.dumps(payload)
        for q in list(self._subscribers):
            try:
                q.put_nowait(data)
            except asyncio.QueueFull:
                pass

    async def subscribe(self) -> AsyncIterator[str]:
        q: asyncio.Queue[str] = asyncio.Queue(maxsize=100)
        self._subscribers.add(q)
        try:
            while True:
                yield await q.get()
        finally:
            self._subscribers.discard(q)


_bus = LocalEventBus()


def get_event_bus() -> LocalEventBus:
    return _bus

import asyncio
import json
from collections.abc import AsyncGenerator

import redis.asyncio as aioredis
from fastapi import APIRouter
from fastapi.responses import StreamingResponse

from app.core.config import get_settings
from app.services.event_bus import get_event_bus

router = APIRouter(prefix="/events", tags=["events"])
EVENT_CHANNEL = "aiteam:events"


async def _event_stream() -> AsyncGenerator[str, None]:
    settings = get_settings()
    redis_client: aioredis.Redis | None = None
    pubsub = None
    use_redis = False

    try:
        redis_client = aioredis.from_url(settings.redis_url, decode_responses=True)
        await redis_client.ping()
        pubsub = redis_client.pubsub()
        await pubsub.subscribe(EVENT_CHANNEL)
        use_redis = True
    except Exception:
        if redis_client is not None:
            try:
                await redis_client.aclose()
            except Exception:
                pass
            redis_client = None

    try:
        yield f"data: {json.dumps({'type': 'CONNECTED', 'mode': 'redis' if use_redis else 'local'})}\n\n"

        if use_redis and pubsub is not None:
            while True:
                msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if msg and msg.get("type") == "message":
                    yield f"data: {msg['data']}\n\n"
                else:
                    yield ": keepalive\n\n"
                    await asyncio.sleep(1.0)
        else:
            sub = get_event_bus().subscribe()
            while True:
                try:
                    data = await asyncio.wait_for(sub.__anext__(), timeout=15.0)
                    yield f"data: {data}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
    except asyncio.CancelledError:
        return
    finally:
        if pubsub is not None:
            try:
                await pubsub.unsubscribe(EVENT_CHANNEL)
                await pubsub.aclose()
            except Exception:
                pass
        if redis_client is not None:
            try:
                await redis_client.aclose()
            except Exception:
                pass


@router.get("/stream")
async def stream_events() -> StreamingResponse:
    return StreamingResponse(
        _event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )

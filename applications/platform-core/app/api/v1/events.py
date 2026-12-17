import asyncio
import json
from collections.abc import AsyncGenerator
from typing import Any

import structlog
from fastapi import APIRouter
from fastapi.responses import StreamingResponse

from app.core.config import get_settings
from app.services.event_bus import get_event_bus

router = APIRouter(prefix="/events", tags=["events"])
EVENT_CHANNEL = "aiteam:events"
logger = structlog.get_logger(__name__)


async def _event_stream() -> AsyncGenerator[str, None]:
    settings = get_settings()
    redis_client: Any | None = None
    pubsub = None
    local_subscription: AsyncGenerator[str, None] | None = None
    use_redis = False

    if settings.redis_url:
        try:
            import redis.asyncio as aioredis

            redis_client = aioredis.from_url(settings.redis_url, decode_responses=True)
            await redis_client.ping()
            pubsub = redis_client.pubsub()
            await pubsub.subscribe(EVENT_CHANNEL)
            use_redis = True
        except ImportError as exc:
            logger.warning("redis_dependency_missing_using_local_event_bus", error=str(exc))
        except Exception as exc:
            logger.info("redis_unavailable_using_local_event_bus", error=str(exc))
        if not use_redis and redis_client is not None:
            try:
                await redis_client.aclose()
            except Exception as exc:
                logger.debug("redis_client_close_failed", error=str(exc))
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
            local_subscription = get_event_bus().subscribe()
            while True:
                try:
                    data = await asyncio.wait_for(local_subscription.__anext__(), timeout=15.0)
                    yield f"data: {data}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
    except asyncio.CancelledError:
        return
    finally:
        if local_subscription is not None:
            await local_subscription.aclose()
        if pubsub is not None:
            try:
                await pubsub.unsubscribe(EVENT_CHANNEL)
                await pubsub.aclose()
            except Exception as exc:
                logger.debug("redis_pubsub_close_failed", error=str(exc))
        if redis_client is not None:
            try:
                await redis_client.aclose()
            except Exception as exc:
                logger.debug("redis_client_close_failed", error=str(exc))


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

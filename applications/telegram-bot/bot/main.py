import asyncio
import logging

import structlog
from aiogram import Bot, Dispatcher

from bot.config import get_settings
from bot.handlers import (
    admin,
    approvals,
    capabilities,
    common,
    nlp_and_files,
    projects,
    tasks,
)
from bot.middlewares.allowlist import AllowlistMiddleware
from bot.services.event_listener import listen_platform_events
from bot.services.platform_client import PlatformClient
from bot.services.session_state import UserContextStore

logger = structlog.get_logger(__name__)


async def main() -> None:
    settings = get_settings()
    logging.basicConfig(level=getattr(logging, settings.log_level.upper(), logging.INFO))

    if not settings.telegram_bot_token:
        raise RuntimeError("TELEGRAM_BOT_TOKEN is required")

    bot = Bot(token=settings.telegram_bot_token)
    dp = Dispatcher()

    allowlist = AllowlistMiddleware(settings.allowed_user_id_set)
    dp.message.middleware(allowlist)
    dp.callback_query.middleware(allowlist)

    dp["settings"] = settings
    dp["platform"] = PlatformClient(settings.platform_core_url, settings.internal_api_token)
    dp["user_ctx"] = UserContextStore()

    dp.include_router(common.router)
    dp.include_router(projects.router)
    dp.include_router(tasks.router)
    dp.include_router(admin.router)
    dp.include_router(approvals.router)
    dp.include_router(capabilities.router)
    dp.include_router(nlp_and_files.router)

    logger.info("telegram_bot_starting", allowed_users=len(settings.allowed_user_id_set))
    listener_task = asyncio.create_task(listen_platform_events(bot, settings))
    try:
        await dp.start_polling(bot)
    finally:
        listener_task.cancel()


if __name__ == "__main__":
    asyncio.run(main())

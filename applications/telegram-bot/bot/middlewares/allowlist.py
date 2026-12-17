from typing import Any, Awaitable, Callable
import structlog
from aiogram import BaseMiddleware
from aiogram.types import CallbackQuery, Message, TelegramObject

logger = structlog.get_logger(__name__)


class AllowlistMiddleware(BaseMiddleware):
    """Block all Telegram updates from users not in TELEGRAM_ALLOWED_USER_IDS."""

    def __init__(self, allowed_user_ids: set[int]) -> None:
        self.allowed_user_ids = allowed_user_ids

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        user = getattr(event, "from_user", None)
        user_id = getattr(user, "id", None)

        if user_id is None or user_id not in self.allowed_user_ids:
            logger.warning("unauthorized_telegram_access", user_id=user_id)
            if isinstance(event, Message):
                await event.answer("Access denied. Your Telegram ID is not authorized.")
            elif isinstance(event, CallbackQuery):
                await event.answer("Access denied.", show_alert=True)
            return None

        return await handler(event, data)

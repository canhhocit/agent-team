import asyncio
import json
from html import escape
from pathlib import Path

import redis.asyncio as aioredis
import structlog
from aiogram import Bot
from aiogram.types import FSInputFile

from bot.config import Settings
from bot.handlers.approvals import build_approval_keyboard

logger = structlog.get_logger(__name__)
EVENT_CHANNEL = "aiteam:events"


async def listen_platform_events(bot: Bot, settings: Settings) -> None:
    """Subscribe to Redis Pub/Sub events from platform-core and notify Telegram users."""
    while True:
        try:
            redis_client = aioredis.from_url(settings.redis_url, decode_responses=True)
            pubsub = redis_client.pubsub()
            await pubsub.subscribe(EVENT_CHANNEL)
            logger.info("telegram_event_listener_connected")

            async for msg in pubsub.listen():
                if msg.get("type") != "message":
                    continue
                try:
                    data = json.loads(msg["data"])
                    await _dispatch_event(bot, data)
                except Exception as exc:
                    logger.warning("event_dispatch_error", error=str(exc))
        except asyncio.CancelledError:
            break
        except Exception as exc:
            logger.warning("redis_listener_reconnecting", error=str(exc))
            await asyncio.sleep(3)


async def _dispatch_event(bot: Bot, data: dict) -> None:
    user_id = data.get("user_id")
    if not user_id:
        return
    ev_type = data.get("type")

    if ev_type == "APPROVAL_REQUIRED":
        approval_id = data["approval_id"]
        raw_action_type = str(data.get("action_type") or "APPROVAL")
        action_type = raw_action_type.replace("_", " ")
        payload = data.get("payload") or {}
        if raw_action_type == "BA_CLARIFICATION_REQUIRED":
            questions = payload.get("clarification_questions") or []
            questions_text = "\n".join(
                f"{index}. {escape(str(question)[:400])}"
                for index, question in enumerate(questions[:5], start=1)
            )
            task_id = str(data.get("task_id", ""))
            await bot.send_message(
                chat_id=user_id,
                text=(
                    "<b>BA cần làm rõ yêu cầu</b>\n"
                    f"Project: <code>{escape(str(data.get('project_code', '')))}</code>\n"
                    f"Task: <code>{escape(task_id[:8])}</code>\n\n"
                    f"{questions_text}\n\n"
                    "Trả lời bằng lệnh:\n"
                    f"<code>/clarify {escape(task_id)} nội dung trả lời</code>"
                ),
                parse_mode="HTML",
            )
            return
        preview = (
            payload.get("srs_summary")
            or payload.get("dev_summary")
            or payload.get("test_report")
            or json.dumps(payload, ensure_ascii=False)
        )
        preview = escape(str(preview)[:600])
        await bot.send_message(
            chat_id=user_id,
            text=(
                f"<b>Yêu cầu phê duyệt: {escape(action_type)}</b>\n"
                f"Project: <code>{data.get('project_code')}</code>\n"
                f"Task: <code>{data.get('task_id', '')[:8]}</code>\n\n"
                f"<pre>{preview}</pre>\n\n"
                "Bấm <b>Approve</b> để tiếp tục workflow:"
            ),
            parse_mode="HTML",
            reply_markup=build_approval_keyboard(approval_id),
        )
        srs_path = payload.get("srs_path")
        if srs_path and Path(srs_path).exists():
            await bot.send_document(chat_id=user_id, document=FSInputFile(srs_path))

    elif ev_type == "TASK_COMPLETED":
        project_code = data.get("project_code", "")
        await bot.send_message(
            chat_id=user_id,
            text=(
                f"<b>Hoàn thành Task!</b>\n"
                f"Project: <code>{project_code}</code> | Branch: <code>{data.get('git_branch')}</code>\n\n"
                f"{data.get('final_report', '')}"
            ),
            parse_mode="HTML",
        )
        index_html = Path(f"/app/workspace/{project_code}/source/index.html")
        if index_html.exists():
            await bot.send_document(
                chat_id=user_id,
                document=FSInputFile(str(index_html)),
                caption="File giao diện do DEV Team tạo (index.html)",
            )

    elif ev_type == "TASK_FAILED":
        await bot.send_message(
            chat_id=user_id,
            text=f"<b>Task gặp lỗi:</b>\n<code>{data.get('error', 'Unknown error')}</code>",
            parse_mode="HTML",
        )

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message

from bot.services.platform_client import PlatformClient
from bot.services.session_state import UserContextStore

router = Router(name="common")


@router.message(Command("start"))
async def cmd_start(message: Message, user_ctx: UserContextStore) -> None:
    active = user_ctx.get_active_project(message.from_user.id) or "chưa chọn"
    await message.answer(
        "<b>AI-Team Platform Bot</b>\n"
        f"Project hiện tại: <code>{active}</code>\n\n"
        "Gõ /help để xem danh sách lệnh, hoặc gửi yêu cầu tự nhiên để giao việc cho đội ngũ AI.",
        parse_mode="HTML",
    )


@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    await message.answer(
        "<b>Danh sách lệnh hỗ trợ:</b>\n"
        "• <code>/project create &lt;code&gt; &lt;tên&gt;</code>\n"
        "• <code>/project list</code>\n"
        "• <code>/project detail &lt;code&gt;</code>\n"
        "• <code>/project switch &lt;code&gt;</code>\n"
        "• <code>/project archive &lt;code&gt;</code>\n"
        "• <code>/mode &lt;A|B|C&gt;</code>\n"
        "• <code>/install &lt;url&gt;</code> — Preview rồi xác nhận cài Skill/MCP\n"
        "• <code>/skills</code> — Xem và bật/tắt capability\n"
        "• <code>/task create &lt;tiêu đề&gt; | &lt;mô tả&gt;</code>\n"
        "• <code>/task list</code>\n"
        "• <code>/task pause &lt;id&gt;</code> | <code>/task resume &lt;id&gt;</code> | <code>/task cancel &lt;id&gt;</code>\n"
        "• <code>/clarify &lt;task_id&gt; &lt;câu trả lời&gt;</code> — Trả lời câu hỏi BA\n"
        "• <code>/status</code> — Kiểm tra kết nối Platform Core",
        parse_mode="HTML",
    )


@router.message(Command("status"))
async def cmd_status(
    message: Message,
    platform: PlatformClient,
    user_ctx: UserContextStore,
) -> None:
    active = user_ctx.get_active_project(message.from_user.id) or "chưa chọn"
    try:
        health = await platform.health()
        core_state = health.get("status", "unknown")
    except Exception as exc:
        core_state = f"unreachable ({exc})"
    await message.answer(
        f"Platform Core: <code>{core_state}</code>\n"
        f"Active Project: <code>{active}</code>",
        parse_mode="HTML",
    )

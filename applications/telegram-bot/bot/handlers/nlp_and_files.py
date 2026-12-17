from aiogram import F, Router
from aiogram.types import Message

from bot.config import Settings
from bot.services.file_guard import FileValidationError, validate_upload_metadata
from bot.services.platform_client import PlatformAPIError, PlatformClient
from bot.services.session_state import UserContextStore

router = Router(name="nlp_and_files")


@router.message(F.document)
async def on_document(message: Message, settings: Settings) -> None:
    doc = message.document
    if not doc or not doc.file_name:
        return
    try:
        ext = validate_upload_metadata(doc.file_name, doc.file_size or 0, settings.max_upload_bytes)
        await message.answer(
            f"Đã tiếp nhận tệp <code>{doc.file_name}</code> ({ext}, an toàn). "
            "Tích hợp trích xuất tài liệu vào BA Workflow sẽ được nối ở Phase 7.",
            parse_mode="HTML",
        )
    except FileValidationError as exc:
        await message.answer(f"Tệp bị từ chối: {exc}")


@router.message(F.text)
async def on_natural_language(
    message: Message,
    platform: PlatformClient,
    user_ctx: UserContextStore,
) -> None:
    text = (message.text or "").strip()
    if not text or text.startswith("/"):
        return

    project_code = user_ctx.get_active_project(message.from_user.id)
    if not project_code:
        await message.answer(
            "Bạn chưa chọn project active. Hãy tạo hoặc chọn project trước:\n"
            "<code>/project create lib-mgmt Library Management</code>",
            parse_mode="HTML",
        )
        return

    try:
        title = text[:80]
        task = await platform.create_task(
            project_code=project_code,
            title=title,
            description=text,
            actor_id=message.from_user.id,
        )
        await message.answer(
            f"Đã ghi nhận yêu cầu vào project <code>{project_code}</code>.\n"
            f"Task ID: <code>{task['id']}</code> [<code>{task['status']}</code>]",
            parse_mode="HTML",
        )
    except PlatformAPIError as exc:
        await message.answer(f"Không thể tạo task: {exc.detail}")

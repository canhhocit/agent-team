from html import escape

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message

from bot.services.platform_client import PlatformAPIError, PlatformClient
from bot.services.session_state import UserContextStore

router = Router(name="tasks")


@router.message(Command("rollback"))
async def cmd_rollback(message: Message, platform: PlatformClient) -> None:
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2:
        await message.answer("Cú pháp: <code>/rollback &lt;task_id&gt;</code>", parse_mode="HTML")
        return
    try:
        result = await platform.request(
            "POST",
            f"/api/v1/tasks/{parts[1].strip()}/rollback",
            json={"confirm": True, "actor_id": str(message.from_user.id)},
        )
    except PlatformAPIError as exc:
        await message.answer(f"Rollback thất bại: {escape(exc.detail)}", parse_mode="HTML")
        return
    await message.answer(
        f"Task <code>{escape(result['task_id'][:8])}</code> → "
        f"<code>{escape(result['status'])}</code>. Chỉ thao tác local, không push.",
        parse_mode="HTML",
    )


@router.message(Command("task"))
async def cmd_task(
    message: Message,
    platform: PlatformClient,
    user_ctx: UserContextStore,
) -> None:
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) < 2:
        await message.answer("Cú pháp: /task <create|list|pause|resume|cancel> ...")
        return

    sub = parts[1].lower()
    user_id = message.from_user.id
    project_code = user_ctx.get_active_project(user_id)

    try:
        if sub == "create":
            if not project_code:
                await message.answer("Chưa chọn project. Dùng <code>/project switch &lt;code&gt;</code> trước.", parse_mode="HTML")
                return
            if len(parts) < 3:
                await message.answer("Cú pháp: <code>/task create &lt;tiêu đề&gt; | &lt;mô tả&gt;</code>", parse_mode="HTML")
                return
            raw = parts[2]
            if "|" in raw:
                title, desc = [s.strip() for s in raw.split("|", 1)]
            else:
                title, desc = raw[:80].strip(), raw.strip()
            task = await platform.create_task(
                project_code=project_code,
                title=title,
                description=desc,
                actor_id=user_id,
            )
            await message.answer(
                f"Đã tạo task <b>{task['title']}</b>\nID: <code>{task['id']}</code>\nStatus: <code>{task['status']}</code>",
                parse_mode="HTML",
            )

        elif sub == "list":
            tasks = await platform.list_tasks(project_code=project_code)
            if not tasks:
                await message.answer("Chưa có task nào.")
                return
            lines = [f"<b>Danh sách Task ({project_code or 'tất cả'}):</b>"]
            for t in tasks[:15]:
                lines.append(f"• <code>{t['id'][:8]}</code> [{t['status']}] — {t['title']}")
            await message.answer("\n".join(lines), parse_mode="HTML")

        elif sub in {"pause", "resume", "cancel"}:
            if len(parts) < 3:
                await message.answer(f"Cú pháp: <code>/task {sub} &lt;task_id&gt;</code>", parse_mode="HTML")
                return
            task_id = parts[2].strip()
            fn = getattr(platform, f"{sub}_task")
            task = await fn(task_id, actor_id=user_id)
            await message.answer(
                f"Task <code>{task['id']}</code> → <code>{task['status']}</code>",
                parse_mode="HTML",
            )
        elif sub == "rollback":
            if len(parts) < 3:
                await message.answer(
                    "Cú pháp: <code>/task rollback &lt;task_id&gt;</code>",
                    parse_mode="HTML",
                )
                return
            result = await platform.request(
                "POST",
                f"/api/v1/tasks/{parts[2].strip()}/rollback",
                json={"confirm": True, "actor_id": str(user_id)},
            )
            await message.answer(
                f"Task <code>{escape(result['task_id'][:8])}</code> → "
                f"<code>{escape(result['status'])}</code>. Chỉ thao tác local, không push.",
                parse_mode="HTML",
            )

        else:
            await message.answer("Lệnh con không hợp lệ. Dùng: create, list, pause, resume, cancel.")

    except PlatformAPIError as exc:
        await message.answer(f"Lỗi: {exc.detail}")


@router.message(Command("clarify"))
async def cmd_clarify(message: Message, platform: PlatformClient) -> None:
    parts = (message.text or "").split(maxsplit=2)
    if len(parts) != 3:
        await message.answer(
            "Cú pháp: <code>/clarify &lt;task_id&gt; &lt;câu trả lời&gt;</code>",
            parse_mode="HTML",
        )
        return
    try:
        result = await platform._request(
            "POST",
            f"/api/v1/tasks/{parts[1]}/clarify",
            json={"answers": parts[2], "actor_id": message.from_user.id},
        )
    except PlatformAPIError as exc:
        await message.answer(f"Không gửi được câu trả lời: {escape(exc.detail)}", parse_mode="HTML")
        return
    await message.answer(
        f"Đã gửi câu trả lời cho task <code>{escape(result['task_id'][:8])}</code>.",
        parse_mode="HTML",
    )

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message

from bot.services.platform_client import PlatformAPIError, PlatformClient
from bot.services.session_state import UserContextStore

router = Router(name="projects")


@router.message(Command("project"))
async def cmd_project(
    message: Message,
    platform: PlatformClient,
    user_ctx: UserContextStore,
) -> None:
    parts = (message.text or "").split(maxsplit=3)
    if len(parts) < 2:
        await message.answer("Cú pháp: /project <create|list|detail|switch|archive> ...")
        return

    sub = parts[1].lower()
    user_id = message.from_user.id

    try:
        if sub == "create":
            if len(parts) < 4:
                await message.answer("Cú pháp: <code>/project create &lt;code&gt; &lt;tên&gt;</code>", parse_mode="HTML")
                return
            code, name = parts[2].lower(), parts[3]
            proj = await platform.create_project(code=code, name=name, created_by=user_id)
            user_ctx.set_active_project(user_id, proj["code"])
            await message.answer(
                f"Đã tạo project <b>{proj['name']}</b> (<code>{proj['code']}</code>) — Mode <code>{proj['autonomy_mode']}</code>.",
                parse_mode="HTML",
            )

        elif sub == "list":
            items = await platform.list_projects()
            if not items:
                await message.answer("Chưa có project nào. Tạo mới bằng <code>/project create</code>.", parse_mode="HTML")
                return
            active = user_ctx.get_active_project(user_id)
            lines = ["<b>Danh sách Project:</b>"]
            for p in items:
                mark = " (active)" if p["code"] == active else ""
                lines.append(f"• <code>{p['code']}</code> — {p['name']} [Mode {p['autonomy_mode']}]{mark}")
            await message.answer("\n".join(lines), parse_mode="HTML")

        elif sub == "detail":
            code = parts[2].lower() if len(parts) >= 3 else user_ctx.get_active_project(user_id)
            if not code:
                await message.answer("Vui lòng nhập code hoặc chọn project trước.")
                return
            p = await platform.get_project(code)
            await message.answer(
                f"<b>{p['name']}</b> (<code>{p['code']}</code>)\n"
                f"• Status: <code>{p['status']}</code>\n"
                f"• Autonomy Mode: <code>{p['autonomy_mode']}</code>\n"
                f"• Budget Cap: <code>{'ON' if p['budget_enforcement_enabled'] else 'OFF'}</code> (${p['budget_limit_usd']})",
                parse_mode="HTML",
            )

        elif sub == "switch":
            if len(parts) < 3:
                await message.answer("Cú pháp: <code>/project switch &lt;code&gt;</code>", parse_mode="HTML")
                return
            code = parts[2].lower()
            p = await platform.get_project(code)
            user_ctx.set_active_project(user_id, p["code"])
            await message.answer(f"Đã chuyển sang project <code>{p['code']}</code>.", parse_mode="HTML")

        elif sub == "archive":
            if len(parts) < 3:
                await message.answer("Cú pháp: <code>/project archive &lt;code&gt;</code>", parse_mode="HTML")
                return
            p = await platform.archive_project(parts[2].lower(), actor_id=user_id)
            await message.answer(f"Đã lưu trữ project <code>{p['code']}</code>.", parse_mode="HTML")

        else:
            await message.answer("Lệnh con không hợp lệ. Dùng: create, list, detail, switch, archive.")

    except PlatformAPIError as exc:
        await message.answer(f"Lỗi: {exc.detail}")


@router.message(Command("mode"))
async def cmd_mode(
    message: Message,
    platform: PlatformClient,
    user_ctx: UserContextStore,
) -> None:
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) < 2 or parts[1].strip().upper() not in {"A", "B", "C"}:
        await message.answer("Cú pháp: <code>/mode A</code>, <code>/mode B</code> hoặc <code>/mode C</code>", parse_mode="HTML")
        return

    mode = parts[1].strip().upper()
    code = user_ctx.get_active_project(message.from_user.id)
    if not code:
        await message.answer("Chưa chọn project active. Dùng <code>/project switch &lt;code&gt;</code> trước.", parse_mode="HTML")
        return

    try:
        proj = await platform.set_project_mode(code, mode, actor_id=message.from_user.id)
        await message.answer(
            f"Đã chuyển project <code>{proj['code']}</code> sang <b>Mode {proj['autonomy_mode']}</b>.",
            parse_mode="HTML",
        )
    except PlatformAPIError as exc:
        await message.answer(f"Lỗi: {exc.detail}")

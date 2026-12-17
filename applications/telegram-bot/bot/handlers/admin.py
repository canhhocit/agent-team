from aiogram import Router
from aiogram.filters import Command
from aiogram.types import Message

from bot.services.platform_client import PlatformAPIError, PlatformClient
from bot.services.session_state import UserContextStore

router = Router(name="admin")


@router.message(Command("model"))
async def cmd_model(message: Message, platform: PlatformClient) -> None:
    try:
        items = await platform._request("GET", "/api/v1/models")
        lines = ["<b>Model Registry:</b>"]
        for m in items:
            lines.append(f"• <code>{m['alias']}</code> — {m['role']} ({m['provider']})")
        await message.answer("\n".join(lines), parse_mode="HTML")
    except PlatformAPIError as exc:
        await message.answer(f"Lỗi: {exc.detail}")


@router.message(Command("logs"))
async def cmd_logs(
    message: Message,
    platform: PlatformClient,
    user_ctx: UserContextStore,
) -> None:
    project_code = user_ctx.get_active_project(message.from_user.id)
    params = {"project_code": project_code, "limit": 10} if project_code else {"limit": 10}
    try:
        rows = await platform._request("GET", "/api/v1/logs", params=params)
        if not rows:
            await message.answer("Chưa có audit log nào.")
            return
        lines = [f"<b>Audit Logs gần đây ({project_code or 'all'}):</b>"]
        for r in rows:
            lines.append(f"• <code>{r['action']}</code> — {r['target_resource']} (by {r['actor_id']})")
        await message.answer("\n".join(lines), parse_mode="HTML")
    except PlatformAPIError as exc:
        await message.answer(f"Lỗi: {exc.detail}")


@router.message(Command("cost"))
async def cmd_cost(
    message: Message,
    platform: PlatformClient,
    user_ctx: UserContextStore,
) -> None:
    project_code = user_ctx.get_active_project(message.from_user.id)
    params = {"project_code": project_code} if project_code else {}
    try:
        usage = await platform._request("GET", "/api/v1/models/usage", params=params)
        await message.answer(
            f"<b>Thống kê chi phí ({usage['project_code']}):</b>\n"
            f"• Requests: <code>{usage['requests']}</code>\n"
            f"• Tokens: <code>{usage['prompt_tokens']}</code> in / <code>{usage['completion_tokens']}</code> out\n"
            f"• Total Cost: <code>${usage['total_cost_usd']:.4f}</code>",
            parse_mode="HTML",
        )
    except PlatformAPIError as exc:
        await message.answer(f"Lỗi: {exc.detail}")


@router.message(Command("agent"))
async def cmd_agent(message: Message, platform: PlatformClient) -> None:
    parts = (message.text or "").split(maxsplit=3)
    try:
        if len(parts) >= 4 and parts[1].lower() == "model":
            code, alias = parts[2], parts[3]
            res = await platform._request(
                "PATCH",
                f"/api/v1/agents/{code}/model",
                json={"default_model_alias": alias, "actor_id": str(message.from_user.id)},
            )
            await message.answer(
                f"Đã đổi model cho <code>{res['code']}</code> → <code>{res['default_model_alias']}</code>",
                parse_mode="HTML",
            )
            return

        agents = await platform._request("GET", "/api/v1/agents")
        lines = [f"<b>Agent Team ({len(agents)} roles):</b>"]
        for a in agents[:20]:
            lines.append(f"• [{a['team']}] <code>{a['code']}</code> → <code>{a['default_model_alias']}</code>")
        await message.answer("\n".join(lines), parse_mode="HTML")
    except PlatformAPIError as exc:
        await message.answer(f"Lỗi: {exc.detail}")


@router.message(Command("logs"))
async def cmd_logs(
    message: Message,
    platform: PlatformClient,
    user_ctx: UserContextStore,
) -> None:
    project_code = user_ctx.get_active_project(message.from_user.id)
    params = {"project_code": project_code, "limit": 10} if project_code else {"limit": 10}
    try:
        rows = await platform._request("GET", "/api/v1/logs", params=params)
        if not rows:
            await message.answer("Chưa có audit log nào.")
            return
        lines = [f"<b>Audit Logs gần đây ({project_code or 'all'}):</b>"]
        for r in rows:
            lines.append(f"• <code>{r['action']}</code> — {r['target_resource']} (by {r['actor_id']})")
        await message.answer("\n".join(lines), parse_mode="HTML")
    except PlatformAPIError as exc:
        await message.answer(f"Lỗi: {exc.detail}")

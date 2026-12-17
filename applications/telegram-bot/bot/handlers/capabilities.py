import time
from collections import OrderedDict
from html import escape

from aiogram import F, Router
from aiogram.filters import Command
from aiogram.filters.callback_data import CallbackData
from aiogram.types import (
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    Message,
)

from bot.services.platform_client import PlatformAPIError, PlatformClient
from bot.services.session_state import UserContextStore

router = Router(name="capabilities")
_PREVIEWS: OrderedDict[str, tuple[float, list[str]]] = OrderedDict()
_PREVIEW_TTL_SECONDS = 600
_MAX_PREVIEWS = 64


class InstallCallback(CallbackData, prefix="capinst"):
    action: str
    token: str


class ToggleCallback(CallbackData, prefix="captoggle"):
    scope: str
    capability_id: str


def _remember_preview(token: str, roles: list[str]) -> None:
    now = time.monotonic()
    for existing, (expires_at, _) in list(_PREVIEWS.items()):
        if expires_at <= now:
            _PREVIEWS.pop(existing, None)
    while len(_PREVIEWS) >= _MAX_PREVIEWS:
        _PREVIEWS.popitem(last=False)
    _PREVIEWS[token] = (now + _PREVIEW_TTL_SECONDS, roles)


def _preview_roles(token: str) -> list[str] | None:
    entry = _PREVIEWS.get(token)
    if entry is None:
        return None
    expires_at, roles = entry
    if expires_at <= time.monotonic():
        _PREVIEWS.pop(token, None)
        return None
    return roles


def _install_keyboard(token: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Xác nhận cài",
                    callback_data=InstallCallback(action="confirm", token=token).pack(),
                ),
                InlineKeyboardButton(
                    text="Hủy",
                    callback_data=InstallCallback(action="cancel", token=token).pack(),
                ),
            ]
        ]
    )


@router.message(Command("install"))
async def cmd_install(message: Message, platform: PlatformClient) -> None:
    parts = (message.text or "").split(maxsplit=1)
    if len(parts) != 2:
        await message.answer("Cú pháp: <code>/install &lt;url&gt;</code>", parse_mode="HTML")
        return
    try:
        preview = await platform.request(
            "POST",
            "/api/v1/capabilities/preview-install",
            json={"source_url": parts[1].strip()},
        )
    except PlatformAPIError as exc:
        await message.answer(f"Không thể tạo Preview: {escape(exc.detail)}", parse_mode="HTML")
        return

    _remember_preview(preview["preview_token"], preview["roles"])
    await message.answer(
        "<b>Capability Preview</b>\n"
        f"Tên: <b>{escape(preview['name'])}</b>\n"
        f"Loại: <code>{escape(preview['kind'])}</code>\n"
        f"Mô tả: {escape(preview.get('description') or 'Không có mô tả')}\n"
        f"Roles: <code>{escape(', '.join(preview['roles']))}</code>\n"
        f"Trust: <code>{escape(preview['trust_level'])}</code>\n\n"
        "MCP chỉ được lưu cấu hình; lệnh server không chạy trong bước Preview.",
        reply_markup=_install_keyboard(preview["preview_token"]),
        parse_mode="HTML",
    )


@router.callback_query(InstallCallback.filter(F.action.in_({"confirm", "cancel"})))
async def on_install_decision(
    callback: CallbackQuery,
    callback_data: InstallCallback,
    platform: PlatformClient,
    user_ctx: UserContextStore,
) -> None:
    if callback_data.action == "cancel":
        _PREVIEWS.pop(callback_data.token, None)
        await callback.answer("Đã hủy Preview.")
        if callback.message:
            await callback.message.edit_reply_markup(reply_markup=None)
        return

    roles = _preview_roles(callback_data.token)
    if roles is None:
        await callback.answer("Preview đã hết hạn. Gửi /install lại.", show_alert=True)
        return
    body = {
        "preview_token": callback_data.token,
        "roles": roles,
        "global_enabled": False,
    }
    active_project = user_ctx.get_active_project(callback.from_user.id)
    if active_project:
        try:
            project = await platform.get_project(active_project)
            body["project_id"] = project["id"]
        except PlatformAPIError as exc:
            await callback.answer(f"Không lấy được project: {exc.detail}", show_alert=True)
            return
    try:
        result = await platform.request(
            "POST",
            "/api/v1/capabilities/confirm-install",
            json=body,
        )
    except PlatformAPIError as exc:
        await callback.answer(f"Cài đặt thất bại: {exc.detail}", show_alert=True)
        return

    _PREVIEWS.pop(callback_data.token, None)
    await callback.answer("Đã cài capability.")
    if callback.message:
        await callback.message.edit_reply_markup(reply_markup=None)
        await callback.message.answer(
            f"Đã cài <b>{escape(result['name'])}</b> ({escape(result['kind'])}). "
            "Mặc định chỉ bật trong project hiện tại (nếu có).",
            parse_mode="HTML",
        )


def _skills_keyboard(capabilities: list[dict], project_id: str | None) -> InlineKeyboardMarkup | None:
    rows = []
    for capability in capabilities:
        if project_id:
            enabled = bool(capability["enabled"])
            action = "project"
        else:
            enabled = bool(capability["global_enabled"])
            action = "global"
        rows.append(
            [
                InlineKeyboardButton(
                    text=f"{'Tắt' if enabled else 'Bật'} {capability['name'][:32]}",
                    callback_data=ToggleCallback(
                        scope=action,
                        capability_id=capability["id"],
                    ).pack(),
                )
            ]
        )
    return InlineKeyboardMarkup(inline_keyboard=rows) if rows else None


@router.message(Command("skills"))
async def cmd_skills(
    message: Message,
    platform: PlatformClient,
    user_ctx: UserContextStore,
) -> None:
    project_code = user_ctx.get_active_project(message.from_user.id)
    project_id = None
    try:
        if project_code:
            project = await platform.get_project(project_code)
            project_id = project["id"]
        capabilities = await platform.request(
            "GET",
            "/api/v1/capabilities",
            params={"project_id": project_id} if project_id else None,
        )
    except PlatformAPIError as exc:
        await message.answer(f"Không tải được Skills & MCP: {escape(exc.detail)}")
        return

    if not capabilities:
        await message.answer("Chưa cài capability nào. Dùng <code>/install &lt;url&gt;</code>.", parse_mode="HTML")
        return
    lines = ["<b>Skills &amp; MCP</b>"]
    if project_code:
        lines.append(f"Project: <code>{escape(project_code)}</code>")
    for capability in capabilities[:30]:
        enabled = capability["enabled"] if project_id else capability["global_enabled"]
        status = "BẬT" if enabled else "TẮT"
        lines.append(
            f"• <b>{escape(capability['name'])}</b> "
            f"<code>{escape(capability['kind'])} / {status}</code>"
        )
    await message.answer(
        "\n".join(lines),
        reply_markup=_skills_keyboard(capabilities[:30], project_id),
        parse_mode="HTML",
    )


@router.callback_query(ToggleCallback.filter(F.scope.in_({"project", "global"})))
async def on_capability_toggle(
    callback: CallbackQuery,
    callback_data: ToggleCallback,
    platform: PlatformClient,
    user_ctx: UserContextStore,
) -> None:
    try:
        if callback_data.scope == "global":
            capabilities = await platform.request("GET", "/api/v1/capabilities")
            capability = next(
                item for item in capabilities if item["id"] == callback_data.capability_id
            )
            await platform.request(
                "PATCH",
                f"/api/v1/capabilities/{callback_data.capability_id}",
                json={"global_enabled": not capability["global_enabled"]},
            )
        else:
            project_code = user_ctx.get_active_project(callback.from_user.id)
            if not project_code:
                await callback.answer("Chưa chọn project.", show_alert=True)
                return
            project = await platform.get_project(project_code)
            capabilities = await platform.request(
                "GET",
                "/api/v1/capabilities",
                params={"project_id": project["id"]},
            )
            capability = next(
                item for item in capabilities if item["id"] == callback_data.capability_id
            )
            await platform.request(
                "PUT",
                f"/api/v1/projects/{project['id']}/capabilities/{callback_data.capability_id}",
                json={
                    "enabled": not capability["enabled"],
                    "roles": capability.get("roles_override"),
                },
            )
    except (PlatformAPIError, StopIteration) as exc:
        detail = exc.detail if isinstance(exc, PlatformAPIError) else "Capability không tồn tại."
        await callback.answer(f"Không thể đổi trạng thái: {detail}", show_alert=True)
        return

    await callback.answer("Đã cập nhật.")
    if callback.message:
        await callback.message.answer("Đã cập nhật. Dùng /skills để xem trạng thái mới.")

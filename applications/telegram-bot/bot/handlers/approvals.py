from aiogram import F, Router
from aiogram.filters.callback_data import CallbackData
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from bot.services.platform_client import PlatformAPIError, PlatformClient

router = Router(name="approvals")


class ApprovalCallback(CallbackData, prefix="apr"):
    action: str
    approval_id: str


def build_approval_keyboard(approval_id: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [
                InlineKeyboardButton(
                    text="Approve",
                    callback_data=ApprovalCallback(action="approve", approval_id=approval_id).pack(),
                ),
                InlineKeyboardButton(
                    text="Reject",
                    callback_data=ApprovalCallback(action="reject", approval_id=approval_id).pack(),
                ),
            ]
        ]
    )


@router.callback_query(ApprovalCallback.filter(F.action.in_({"approve", "reject"})))
async def on_approval_decision(
    callback: CallbackQuery,
    callback_data: ApprovalCallback,
    platform: PlatformClient,
) -> None:
    decision = "APPROVED" if callback_data.action == "approve" else "REJECTED"
    try:
        await platform._request(
            "POST",
            f"/api/v1/approvals/{callback_data.approval_id}/decide",
            json={"decision": decision, "decided_by_user": callback.from_user.id},
        )
    except PlatformAPIError as exc:
        await callback.answer(f"Lỗi: {exc.detail}", show_alert=True)
        return

    await callback.answer(f"Đã ghi nhận: {decision}")
    if callback.message:
        await callback.message.edit_reply_markup(reply_markup=None)
        status_msg = "DEV &amp; TEST Team đang triển khai..." if decision == "APPROVED" else "Đã từ chối, BA Team sẽ phân tích lại."
        await callback.message.answer(
            f"Yêu cầu <code>{callback_data.approval_id[:8]}</code>: <b>{decision}</b>.\n{status_msg}",
            parse_mode="HTML",
        )

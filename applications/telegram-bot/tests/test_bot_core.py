import io
import zipfile
from types import SimpleNamespace

import httpx
import pytest
from bot.handlers.approvals import ApprovalCallback, build_approval_keyboard
from bot.middlewares.allowlist import AllowlistMiddleware
from bot.services.event_listener import _dispatch_event
from bot.services.file_guard import (
    FileValidationError,
    validate_upload_metadata,
    validate_zip_bytes,
)
from bot.services.platform_client import PlatformClient


async def test_allowlist_middleware_blocks_and_allows():
    mw = AllowlistMiddleware({7370342275})
    called = False

    async def handler(event, data):
        nonlocal called
        called = True
        return "ok"

    class FakeEvent:
        def __init__(self, uid: int):
            self.from_user = SimpleNamespace(id=uid)

        async def answer(self, *args, **kwargs):
            return None

    # Blocked user
    res_blocked = await mw(handler, FakeEvent(999999), {})
    assert res_blocked is None
    assert called is False

    # Allowed user
    res_ok = await mw(handler, FakeEvent(7370342275), {})
    assert res_ok == "ok"
    assert called is True


def test_file_guard_zip_slip_and_size():
    assert validate_upload_metadata("srs.pdf", 1024, 20 * 1024 * 1024) == ".pdf"

    with pytest.raises(FileValidationError):
        validate_upload_metadata("malware.exe", 100, 20 * 1024 * 1024)

    with pytest.raises(FileValidationError):
        validate_upload_metadata("huge.zip", 25 * 1024 * 1024, 20 * 1024 * 1024)

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../../etc/passwd", "root:x:0:0:")
    with pytest.raises(FileValidationError):
        validate_zip_bytes(buf.getvalue(), 100 * 1024 * 1024)


def test_approval_keyboard_callback_pack():
    kb = build_approval_keyboard("apr-123")
    buttons = kb.inline_keyboard[0]
    assert len(buttons) == 2
    cb = ApprovalCallback.unpack(buttons[0].callback_data)
    assert cb.action == "approve"
    assert cb.approval_id == "apr-123"


async def test_platform_client_sends_internal_token():
    captured_headers = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured_headers.update(dict(request.headers))
        return httpx.Response(200, json={"status": "ok"})

    client = PlatformClient(
        "http://platform-core:8000",
        "secret-token-xyz",
        transport=httpx.MockTransport(handler),
    )
    res = await client.health()
    assert res["status"] == "ok"
    assert captured_headers.get("x-internal-token") == "secret-token-xyz"


async def test_epic_risk_event_sends_safe_telegram_notification():
    class FakeBot:
        def __init__(self):
            self.messages = []

        async def send_message(self, **kwargs):
            self.messages.append(kwargs)

    bot = FakeBot()
    await _dispatch_event(
        bot,
        {
            "type": "EPIC_SUBTASK_APPROVAL",
            "user_id": 42,
            "project_code": "orders",
            "epic_id": "epic-id",
            "epic_title": "<script>unsafe</script>",
            "seq_order": 2,
            "title": "Rotate token",
            "risk_level": "high",
            "risk_reasons": ["Touches a secret."],
        },
    )

    assert len(bot.messages) == 1
    assert "HIGH" in bot.messages[0]["text"]
    assert "<script>" not in bot.messages[0]["text"]
    assert bot.messages[0]["parse_mode"] == "HTML"


async def test_task_failed_event_escapes_error_html():
    class FakeBot:
        def __init__(self):
            self.messages = []

        async def send_message(self, **kwargs):
            self.messages.append(kwargs)

    bot = FakeBot()
    await _dispatch_event(
        bot,
        {
            "type": "TASK_FAILED",
            "user_id": 42,
            "error": "<b>QA failed</b>",
        },
    )

    assert len(bot.messages) == 1
    assert "&lt;b&gt;QA failed&lt;/b&gt;" in bot.messages[0]["text"]
    assert "<b>QA failed</b>" not in bot.messages[0]["text"]

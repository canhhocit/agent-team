# Báo cáo công việc: Phase 3 — Telegram Bot (AI-Team Platform)

## 1. Thông tin chung
- **Ngày thực hiện:** 2026-12-11
- **Hạng mục:** Phase 3 — Giao diện điều khiển Telegram (`applications/telegram-bot` dùng `aiogram 3.x`)
- **Trạng thái:** Hoàn thành, build Docker image và pass 4/4 unit tests

## 2. Mục tiêu & Yêu cầu
- Xây dựng dịch vụ `telegram-bot` kết nối với `platform-core` qua mạng nội bộ `frontend-net` và xác thực `X-Internal-Token`.
- Áp dụng bảo mật Allowlist cứng theo `TELEGRAM_ALLOWED_USER_IDS`.
- Hỗ trợ các lệnh `/start`, `/help`, `/status`, `/project`, `/mode`, `/task`, Inline Keyboard phê duyệt và kiểm tra file upload an toàn.

## 3. Chi tiết thay đổi
- **Telegram Bot (`applications/telegram-bot`):**
  - Middleware `AllowlistMiddleware`: Chặn toàn bộ tin nhắn và callback từ user không nằm trong danh sách cho phép.
  - `PlatformClient`: Giao tiếp bất đồng bộ với `platform-core` bằng `httpx.AsyncClient` kèm header `X-Internal-Token`.
  - `file_guard.py`: Kiểm tra phần mở rộng hợp lệ, giới hạn 20MB và kiểm tra Zip Slip / Zip Bomb trước khi xử lý tệp.
  - Handlers: `common.py`, `projects.py`, `tasks.py`, `approvals.py` (`ApprovalCallback` + Inline Keyboard `[Approve] [Reject]`), `nlp_and_files.py` (tự động tạo task từ prompt tự nhiên vào project đang active).
- **Hạ tầng:**
  - Cập nhật `infrastructure/docker-compose.yml` bổ sung service `ai-team-telegram` (`mem_limit: 256m`, `cpus: 0.5`, phụ thuộc `platform-core` healthy).

## 4. Danh mục tệp đã tạo/chỉnh sửa
- [pyproject.toml](file:///c:/projects/vocvach/agent-team/applications/telegram-bot/pyproject.toml)
- [Dockerfile](file:///c:/projects/vocvach/agent-team/applications/telegram-bot/Dockerfile)
- [config.py](file:///c:/projects/vocvach/agent-team/applications/telegram-bot/bot/config.py)
- [allowlist.py](file:///c:/projects/vocvach/agent-team/applications/telegram-bot/bot/middlewares/allowlist.py)
- [platform_client.py](file:///c:/projects/vocvach/agent-team/applications/telegram-bot/bot/services/platform_client.py)
- [file_guard.py](file:///c:/projects/vocvach/agent-team/applications/telegram-bot/bot/services/file_guard.py)
- [session_state.py](file:///c:/projects/vocvach/agent-team/applications/telegram-bot/bot/services/session_state.py)
- [common.py](file:///c:/projects/vocvach/agent-team/applications/telegram-bot/bot/handlers/common.py)
- [projects.py](file:///c:/projects/vocvach/agent-team/applications/telegram-bot/bot/handlers/projects.py)
- [tasks.py](file:///c:/projects/vocvach/agent-team/applications/telegram-bot/bot/handlers/tasks.py)
- [approvals.py](file:///c:/projects/vocvach/agent-team/applications/telegram-bot/bot/handlers/approvals.py)
- [nlp_and_files.py](file:///c:/projects/vocvach/agent-team/applications/telegram-bot/bot/handlers/nlp_and_files.py)
- [main.py](file:///c:/projects/vocvach/agent-team/applications/telegram-bot/bot/main.py)
- [test_bot_core.py](file:///c:/projects/vocvach/agent-team/applications/telegram-bot/tests/test_bot_core.py)
- [docker-compose.yml](file:///c:/projects/vocvach/agent-team/infrastructure/docker-compose.yml)

## 5. Kết quả kiểm thử & xác minh
- `docker compose --env-file .env -f infrastructure/docker-compose.yml config --quiet`: Exit code `0`.
- `docker build -t ai-team-telegram:test applications/telegram-bot`: Build thành công (exit code `0`).
- `python -m pytest -v tests/` trong container `ai-team-telegram:test`: **4/4 passed** (`test_allowlist_middleware_blocks_and_allows`, `test_file_guard_zip_slip_and_size`, `test_approval_keyboard_callback_pack`, `test_platform_client_sends_internal_token`).

## 6. Tồn đọng & Đề xuất tiếp theo
- Sẵn sàng chuyển sang **Phase 4: Model Management** (kết nối `platform-core` với `LiteLLM Proxy`, Model Registry, Dynamic Routing, Fallback & Cost Tracker `/cost`).

# Báo Cáo Công Việc — 2026-12-16: Chế Độ Siêu Nhẹ (Mức 2) & Cấu Hình .env Trên Web

## 1. Thông tin chung
- **Ngày thực hiện:** 2026-12-16
- **Nghiệp vụ / Tính năng:** Tối ưu hệ thống chạy chế độ Siêu Nhẹ (Local Lite Mode — không cần Docker/Postgres/Redis/LiteLLM container) và bổ sung giao diện cấu hình `.env` trực tiếp trên Web UI.
- **Người thực hiện:** Antigravity Agent

## 2. Mục tiêu & Yêu cầu
- Giảm tối đa dung lượng RAM và SSD khi dùng cá nhân trên máy Windows (không cần bật Docker Desktop với 7 container).
- Cho phép khởi chạy ngay cả khi chưa có file `.env` và cấu hình toàn bộ biến môi trường (API keys LLM, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_USER_IDS`, `INTERNAL_API_TOKEN`, autonomy defaults) trực tiếp từ trình duyệt.

## 3. Chi tiết thay đổi
- **Hỗ trợ SQLite & Auto-Init (`app/db/session.py`, `app/main.py`):** Tương thích `sqlite+aiosqlite` (bỏ `pool_size`/`max_overflow` không hợp lệ với SQLite) và tự động tạo bảng qua `Base.metadata.create_all` khi khởi động ở Lite Mode.
- **In-memory EventBus (`app/services/event_bus.py`, `app/services/workflow_runner.py`, `app/api/v1/events.py`):** Tự động fallback sang `LocalEventBus` (AsyncIO Queue) khi không có Redis, giúp SSE realtime trên Web vẫn chạy bình thường.
- **Direct LLM Fallback (`app/services/llm_gateway.py`, `app/core/config.py`):** Khi `LITELLM_URL` trống hoặc không kết nối được, tự động gọi thẳng OpenAI-compatible endpoint của Groq / Gemini / OpenAI / NineRouter bằng API key trong `.env` (đọc động từ `get_settings()`).
- **Web `.env` Configurator (`app/api/v1/env_config.py`):**
  - `GET /api/v1/setup/status`: kiểm tra trạng thái `.env` (tự động kết nối Web UI khi dùng token mặc định lúc chưa có `.env`).
  - `GET /api/v1/env` & `PUT /api/v1/env`: đọc/mask secrets và ghi trực tiếp vào `.env`, cập nhật `os.environ` + `get_settings.cache_clear()` để áp dụng ngay không cần restart.
- **Web UI (`applications/web-ui/`):** Bỏ Google Fonts ngoài để load offline 0ms; thêm tab **Cấu Hình .env** để nhập API keys, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_ALLOWED_USER_IDS`, `INTERNAL_API_TOKEN`.
- **Launcher (`run-local.ps1`):** Script PowerShell 1-click tạo `.venv-lite`, cài `platform-core` + `aiosqlite`, chạy Uvicorn trên `127.0.0.1:8000` và mở trình duyệt.

## 4. Danh mục tệp đã chỉnh sửa / tạo mới
- [run-local.ps1](file:///c:/projects/vocvach/agent-team/run-local.ps1)
- [.gitignore](file:///c:/projects/vocvach/agent-team/.gitignore)
- [event_bus.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/services/event_bus.py)
- [session.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/db/session.py)
- [config.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/core/config.py)
- [llm_gateway.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/services/llm_gateway.py)
- [workflow_runner.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/services/workflow_runner.py)
- [events.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/api/v1/events.py)
- [env_config.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/api/v1/env_config.py)
- [main.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/main.py)
- [test_web_console_api.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/tests/test_web_console_api.py)
- [index.html](file:///c:/projects/vocvach/agent-team/applications/web-ui/index.html)
- [styles.css](file:///c:/projects/vocvach/agent-team/applications/web-ui/styles.css)
- [app.js](file:///c:/projects/vocvach/agent-team/applications/web-ui/app.js)

## 5. Kết quả kiểm thử & xác minh
- `python -m py_compile` trên toàn bộ 9 file Python liên quan: **Pass (exit code 0)**.
- `node --check applications/web-ui/app.js`: **Pass (exit code 0)**.
- `pytest`: Chưa chạy trực tiếp do chưa tạo `.venv-lite` trên host; có thể chạy `.\run-local.ps1` để tự khởi tạo `.venv-lite` và kiểm thử thực tế.

## 6. Tồn đọng & Đề xuất tiếp theo
- Chạy `.\run-local.ps1` ở thư mục gốc để kiểm tra khởi động thực tế và cấu hình API key qua tab **Cấu Hình .env**.

# Báo cáo công việc: Phase 2 — Platform Core (AI-Team Platform)

## 1. Thông tin chung
- **Ngày thực hiện:** 2026-12-11
- **Hạng mục:** Phase 2 — Lõi nền tảng (`applications/platform-core`: FastAPI, SQLAlchemy 2.0, Alembic 9 bảng, Project/Task CRUD, Audit Log, Fernet Security)
- **Trạng thái:** Hoàn thành, build Docker image và pass 3/3 unit tests

## 2. Mục tiêu & Yêu cầu
- Xây dựng dịch vụ `platform-core` theo kiến trúc Modular Monolith (Python 3.12 + FastAPI + AsyncIO).
- Triển khai đầy đủ 9 bảng dữ liệu cốt lõi và migration Alembic (`0001_initial_schema`).
- Cung cấp API nội bộ có bảo vệ `X-Internal-Token` cho quản lý Project, Autonomy Mode, Task lifecycle và ghi Audit Log bất biến.

## 3. Chi tiết thay đổi
- **Backend (`applications/platform-core`):**
  - Cấu hình & Bảo mật: `Settings` (`pydantic-settings`), `structlog` JSON logging, `verify_internal_token`, mã hóa/giải mã `Fernet` cho credentials.
  - Cơ sở dữ liệu & Migration: Async SQLAlchemy session (`asyncpg`), 9 model (`telegram_users`, `projects`, `tasks`, `agent_definitions`, `workflow_runs`, `agent_executions`, `approval_requests`, `llm_usage_logs`, `audit_logs`) và migration `0001_initial_schema.py`.
  - Nghiệp vụ & API v1: `ensure_project_workspace` (tạo thư mục cô lập, chống path traversal), `record_audit_log`, các endpoint `/health`, `/api/v1/projects`, `/api/v1/tasks`.
- **Hạ tầng:**
  - Cập nhật `infrastructure/docker-compose.yml` bổ sung service `ai-team-core` (`mem_limit: 1536m`, `cpus: 1.5`, tự động chạy `alembic upgrade head` khi khởi động).

## 4. Danh mục tệp đã tạo/chỉnh sửa
- [pyproject.toml](file:///c:/projects/vocvach/agent-team/applications/platform-core/pyproject.toml)
- [Dockerfile](file:///c:/projects/vocvach/agent-team/applications/platform-core/Dockerfile)
- [config.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/core/config.py)
- [logging.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/core/logging.py)
- [security.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/core/security.py)
- [base.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/db/base.py)
- [session.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/db/session.py)
- [enums.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/models/enums.py)
- [tables.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/models/tables.py)
- [0001_initial_schema.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/alembic/versions/0001_initial_schema.py)
- [platform.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/schemas/platform.py)
- [audit.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/services/audit.py)
- [workspace.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/services/workspace.py)
- [health.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/api/v1/health.py)
- [projects.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/api/v1/projects.py)
- [tasks.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/api/v1/tasks.py)
- [main.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/main.py)
- [test_api_core.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/tests/test_api_core.py)
- [docker-compose.yml](file:///c:/projects/vocvach/agent-team/infrastructure/docker-compose.yml)

## 5. Kết quả kiểm thử & xác minh
- `docker compose --env-file .env -f infrastructure/docker-compose.yml config --quiet`: Exit code `0`.
- `docker build -t ai-team-core:test applications/platform-core`: Build thành công (exit code `0`).
- `python -m pytest -v tests/` trong container `ai-team-core:test` (dùng SQLite `aiosqlite` cho test API): **3/3 passed** (`test_health_and_auth_guard`, `test_project_and_task_lifecycle`, `test_fernet_encryption_roundtrip`).

## 6. Tồn đọng & Đề xuất tiếp theo
- Migration `0001_initial_schema.py` chưa chạy thực tế trên PostgreSQL container (sẽ được kiểm chứng khi chạy `docker compose up -d`).
- Sẵn sàng chuyển sang **Phase 3: Telegram Bot** (`applications/telegram-bot` dùng `aiogram 3.x`, Allowlist `7370342275`, Slash commands, NLP router và Inline Keyboard).

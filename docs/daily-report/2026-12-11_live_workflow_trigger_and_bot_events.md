# Báo cáo công việc: Kết nối Live Workflow Trigger, Redis Pub/Sub & Xuất File Frontend

## 1. Thông tin chung
- **Ngày thực hiện:** 2026-12-11
- **Hạng mục:** Nối luồng chạy ngầm `LangGraph` từ API `/tasks`, đẩy nút duyệt qua Redis Pub/Sub lên Telegram và xuất file `index.html`
- **Trạng thái:** Hoàn thành code & cấu hình (`COMPOSE_EXIT=0`), chờ Docker Desktop khởi động để build & chạy

## 2. Mục tiêu & Yêu cầu
- Khi user gọi `/task create` (hoặc nhắn yêu cầu tự nhiên) trên Telegram: tự động kích hoạt `SDLCWorkflowGraph` chạy ngầm bằng `ba-qwen` (BA) → tạm dừng gửi `SRS.md` + nút `Approve/Reject` lên Telegram → user bấm `Approve` → `dev-gpt-120b` (DEV) sinh code `index.html` vào `workspace/<project>/source/index.html` và commit Git → `test-gpt-20b` (TEST) kiểm tra → gửi báo cáo & file `index.html` về Telegram.

## 3. Chi tiết thay đổi
- **Platform Core:**
  - `workflow_runner.py`: Singleton `WorkflowRunner` dùng `AsyncPostgresSaver` (fallback `MemorySaver`), quản lý `schedule_start` / `schedule_resume` và đẩy sự kiện (`APPROVAL_REQUIRED`, `TASK_COMPLETED`, `TASK_FAILED`) lên kênh Redis `aiteam:events`.
  - `teams.py`: Cập nhật `dev_frontend` sinh HTML hoàn chỉnh vào `source/index.html` và tự động commit lên branch `feat/task-<id>`.
  - `tasks.py`, `approvals.py`, `main.py`: Kích hoạt `WorkflowRunner` trong `lifespan` và các API `/tasks`, `/approvals/{id}/decide`.
- **Telegram Bot & Compose:**
  - `event_listener.py`: Lắng nghe Redis `aiteam:events`, gửi thông báo kèm Inline Keyboard và đính kèm file `SRS.md` / `index.html`.
  - `approvals.py`: Gọi API `/api/v1/approvals/{id}/decide` khi người dùng bấm `Approve` hoặc `Reject`.
  - `docker-compose.yml`: Mount `../workspace:/app/workspace:ro` và nối `backend-net` cho `telegram-bot`.

## 4. Danh mục tệp đã tạo/chỉnh sửa
- [workflow_runner.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/services/workflow_runner.py)
- [teams.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/workflow/teams.py)
- [tasks.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/api/v1/tasks.py)
- [approvals.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/api/v1/approvals.py)
- [main.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/main.py)
- [event_listener.py](file:///c:/projects/vocvach/agent-team/applications/telegram-bot/bot/services/event_listener.py)
- [approvals.py](file:///c:/projects/vocvach/agent-team/applications/telegram-bot/bot/handlers/approvals.py)
- [main.py](file:///c:/projects/vocvach/agent-team/applications/telegram-bot/bot/main.py)
- [docker-compose.yml](file:///c:/projects/vocvach/agent-team/infrastructure/docker-compose.yml)

## 5. Kết quả kiểm thử & xác minh
- `docker compose --env-file .env -f infrastructure/docker-compose.yml config --quiet`: `COMPOSE_EXIT=0`.
- Docker daemon hiện đang tắt trên máy host sau restart, chưa thể chạy `docker compose up -d --build`.

## 6. Tồn đọng & Đề xuất tiếp theo
- Mở **Docker Desktop** trên Windows, sau đó chạy `docker compose --env-file .env -f infrastructure/docker-compose.yml up -d --build` và test demo trên Telegram.

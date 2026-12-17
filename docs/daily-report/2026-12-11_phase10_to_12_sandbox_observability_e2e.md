# Báo cáo công việc: Phase 10 → Phase 12 — Execution Sandbox, Observability & E2E Testing

## 1. Thông tin chung
- **Ngày thực hiện:** 2026-12-11
- **Hạng mục:** Phase 10 (Execution Sandbox & MinIO Storage), Phase 11 (Observability), Phase 12 (Integration & E2E Testing)
- **Trạng thái:** Hoàn thành toàn bộ 12 Phase của MVP; Docker Compose hợp lệ; 13/13 unit & E2E tests passed

## 2. Mục tiêu & Yêu cầu
- Xây dựng `ExecutionBroker` gọi qua `docker-socket-proxy` (không mount `docker.sock` vào Agent), giới hạn 2 Sandbox Workers đồng thời, chỉ cho phép các preset an toàn (`maven_test`, `npm_test`, `pytest`, `lint_py`) với `--cap-drop=ALL`, `ReadonlyRootfs`, `NetworkDisabled=True` và giới hạn 2GB RAM.
- Tích hợp `MinIOArtifactStorage` (`aioboto3`) để đẩy artifacts/logs lên MinIO S3.
- Bổ sung API `/api/v1/logs`, `/api/v1/metrics` và lệnh `/logs` trên Telegram Bot.
- Kiểm thử toàn luồng E2E cho bài toán mẫu Library Management System (Spring Boot + React JWT).

## 3. Chi tiết thay đổi
- **Phase 10 — Execution Sandbox & S3:**
  - `execution_broker.py`: `ExecutionBroker` tạo container ngắn hạn qua `docker-proxy:2375`, tự dọn container sau khi thu thập exit code và logs.
  - `storage_s3.py`: `MinIOArtifactStorage` upload bytes lên MinIO S3 bucket.
- **Phase 11 — Observability:**
  - `observability.py`: API `/api/v1/logs` và `/api/v1/metrics`.
  - `admin.py` (Telegram Bot): Bổ sung lệnh `/logs`.
- **Phase 12 — E2E & Integration Tests:**
  - `test_e2e_sandbox_and_observability.py`: Kiểm thử cấu hình bảo mật Sandbox container, từ chối preset lạ, và chạy toàn bộ luồng E2E tạo project → tạo task → LangGraph BA → HITL Approve → DEV + Git Branch → TEST → `/logs` & `/metrics`.

## 4. Danh mục tệp đã tạo/chỉnh sửa
- [config.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/core/config.py)
- [execution_broker.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/services/execution_broker.py)
- [storage_s3.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/services/storage_s3.py)
- [observability.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/api/v1/observability.py)
- [main.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/main.py)
- [test_e2e_sandbox_and_observability.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/tests/test_e2e_sandbox_and_observability.py)
- [admin.py](file:///c:/projects/vocvach/agent-team/applications/telegram-bot/bot/handlers/admin.py)
- [docker-compose.yml](file:///c:/projects/vocvach/agent-team/infrastructure/docker-compose.yml)

## 5. Kết quả kiểm thử & xác minh
- `docker compose --env-file .env -f infrastructure/docker-compose.yml config --quiet`: Exit code `0`.
- `platform-core` (`python -m pytest -v tests/` trong `ai-team-core:test`): **9/9 passed**.
- `telegram-bot` (`python -m pytest -v tests/` trong `ai-team-telegram:test`): **4/4 passed**.

## 6. Tồn đọng & Đề xuất tiếp theo
- Để vận hành thực tế toàn stack: điền ít nhất 1 AI API key (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY` hoặc `GEMINI_API_KEY`) vào `.env`, restart Docker Desktop để áp dụng `.wslconfig`, sau đó chạy `docker compose --env-file .env -f infrastructure/docker-compose.yml up -d --build`.

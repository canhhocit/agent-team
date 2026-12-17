# Báo Cáo Công Việc — 2026-12-14: Web Command Center (Giai Đoạn 1 & 2)

## 1. Thông tin chung
- **Ngày thực hiện:** 2026-12-14
- **Nghiệp vụ / Tính năng:** Xây dựng giao diện điều khiển Web (AI-Team Command Center) đạt chuẩn UI/UX Pro Max, tích hợp đầy đủ tính năng Giai đoạn 1 (MVP) và Giai đoạn 2 (Live Workflow Graph & Agent Config Editor) cho nhu cầu sử dụng cá nhân.
- **Người thực hiện:** Antigravity Agent

## 2. Mục tiêu & Yêu cầu
- Thay thế sự bất tiện khi điều khiển hoàn toàn qua Telegram bot bằng giao diện Web trực quan, nhẹ nhất, hiệu năng cao nhất (zero-build ES Modules + CSS Glassmorphism, phục vụ trực tiếp từ `platform-core`, không tốn thêm RAM container hay `node_modules`).
- Áp dụng bộ quy chuẩn thiết kế **UI/UX Pro Max** (Dark Mode Command Center, Glassmorphism, `Be Vietnam Pro` + `JetBrains Mono`, Live Pulse, Signal Beam Animation).

## 3. Chi tiết thay đổi

### Backend (`applications/platform-core`)
- **Xác thực SSE (`app/core/security.py`):** Bổ sung hỗ trợ query param `?token=` làm fallback cho `X-Internal-Token` để `EventSource` trên trình duyệt kết nối được SSE.
- **Chi tiết Task & Execution (`app/api/v1/tasks.py`):** Thêm `GET /api/v1/tasks/{task_id}/details` trả về thông tin task, `workflow_run` (`current_node`, `loop_count`), danh sách `AgentExecution`, và thống kê token/cost.
- **Phê duyệt (`app/api/v1/approvals.py`):** Mở rộng `GET /api/v1/approvals` trả kèm `project_code`, `task_title`, `payload` để hiển thị trực tiếp bản tóm tắt SRS/hành động trên Web.
- **Cấu hình Agent (`app/api/v1/agents.py`):** Mở rộng `GET /api/v1/agents` trả thêm `system_prompt`, `allowed_tools`; thêm `PATCH /api/v1/agents/{code}` cho phép chỉnh model, system prompt và trạng thái active.
- **Workspace Browser (`app/api/v1/workspace.py`):** Thêm `GET /api/v1/workspace/{project_code}/files` và `GET /api/v1/workspace/{project_code}/file` (có kiểm tra path-traversal, hỗ trợ `raw=true` để preview HTML trong iframe).
- **Realtime SSE (`app/api/v1/events.py`):** Thêm `GET /api/v1/events/stream` đọc từ Redis Pub/Sub `aiteam:events` đẩy sự kiện realtime ra trình duyệt.
- **Phục vụ Web UI & CORS (`app/main.py`):** Gắn `CORSMiddleware`, mount `/ui` và phục vụ `index.html` tại `/`.

### Frontend (`applications/web-ui`)
- Tạo mới `index.html`, `styles.css`, `app.js` với 5 phân hệ:
  1. **Điều Khiển (Command Center 3 cột):** Giao việc & danh sách Task → **Live Workflow Graph** (BA → Approval Gate → DEV → TEST với signal beam animation) → Nhật ký thực thi từng Agent.
  2. **Phê Duyệt:** Hàng đợi duyệt kèm nội dung SRS/payload và nút Approve/Reject tức thì.
  3. **Workspace:** Cây thư mục dự án, xem mã nguồn và bật/tắt Preview HTML trực tiếp.
  4. **Agents & Models (Giai đoạn 2):** Chỉnh sửa `default_model_alias`, `system_prompt`, `is_active` cho từng agent.
  5. **Giám Sát & Logs:** KPIs tổng quan, chi phí LLM và bảng Audit Logs.

### Hạ tầng (`infrastructure/docker-compose.yml`)
- Mở cổng `127.0.0.1:8000:8000` cho `platform-core` (chỉ lắng nghe local cho cá nhân) và mount `../applications/web-ui:/app/web-ui:ro`.

## 4. Danh mục tệp đã chỉnh sửa / tạo mới
- [security.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/core/security.py)
- [tasks.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/api/v1/tasks.py)
- [approvals.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/api/v1/approvals.py)
- [agents.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/api/v1/agents.py)
- [workspace.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/api/v1/workspace.py)
- [events.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/api/v1/events.py)
- [main.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/main.py)
- [test_web_console_api.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/tests/test_web_console_api.py)
- [index.html](file:///c:/projects/vocvach/agent-team/applications/web-ui/index.html)
- [styles.css](file:///c:/projects/vocvach/agent-team/applications/web-ui/styles.css)
- [app.js](file:///c:/projects/vocvach/agent-team/applications/web-ui/app.js)
- [docker-compose.yml](file:///c:/projects/vocvach/agent-team/infrastructure/docker-compose.yml)

## 5. Kết quả kiểm thử & xác minh
- `python -m py_compile` trên toàn bộ 8 file Python mới/sửa: **Pass (exit code 0)**.
- `node --check applications/web-ui/app.js`: **Pass (exit code 0)**.
- `pytest`: Chưa chạy được trực tiếp trên Windows host do môi trường local không cài `sqlalchemy`/`langgraph` (các dependency nằm trong Docker image của `platform-core`) và Docker daemon hiện chưa bật.

## 6. Tồn đọng & Đề xuất tiếp theo
- Khi khởi động Docker (`docker compose up -d --build platform-core`), truy cập `http://127.0.0.1:8000` và nhập `INTERNAL_API_TOKEN` từ `.env` để bắt đầu sử dụng.
- Chạy `docker compose exec platform-core pytest -q` để xác minh toàn bộ bộ test (bao gồm `test_web_console_api.py`) trong container.

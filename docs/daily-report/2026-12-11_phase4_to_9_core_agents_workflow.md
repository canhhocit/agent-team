# Báo cáo công việc: Phase 4 → Phase 9 — Model Management, Agent Runtime, Workflow & BA/DEV/TEST Teams

## 1. Thông tin chung
- **Ngày thực hiện:** 2026-12-11
- **Hạng mục:** Phase 4 (Model Management), Phase 5 (Agent Runtime), Phase 6 (Workflow Engine), Phase 7 (BA Team), Phase 8 (DEV Team), Phase 9 (TEST Team)
- **Trạng thái:** Hoàn thành triển khai, build Docker image và pass 11/11 unit & workflow tests

## 2. Mục tiêu & Yêu cầu
- Kết nối `platform-core` với `LiteLLM Proxy`, giới hạn concurrency (`asyncio.Semaphore(5)`), hỗ trợ fallback và kiểm soát ngân sách tùy chọn (`budget_enforcement_enabled`).
- Khởi tạo **Agent Registry** với 20 vai trò chuẩn thuộc 3 nhóm BA (6), DEV (7), TEST (7) cùng kiểm tra phân quyền 7 cấp (`PermissionTier`).
- Xây dựng đồ thị **LangGraph SDLC** bền vững hỗ trợ `interrupt()` Human-in-the-loop Approval, cô lập Git branch theo task (`GitWorkspaceManager`) và vòng lặp sửa lỗi DEV ↔ TEST giới hạn tối đa 3 vòng.
- Bổ sung các lệnh `/model`, `/cost`, `/agent` trên `telegram-bot`.

## 3. Chi tiết thay đổi
- **Phase 4 — Model Management:**
  - `llm_gateway.py`: `LLMGatewayClient` gọi `/v1/chat/completions` của LiteLLM, tự động fallback, kiểm tra `budget_enforcement_enabled` và ghi `LlmUsageLog`.
  - `models.py`: API `/api/v1/models` và `/api/v1/models/usage`.
- **Phase 5 — Dynamic Agent Runtime:**
  - `agent_registry.py`: Khởi tạo 20 định nghĩa Agent (BA, DEV, TEST).
  - `agent_runtime.py`: `AgentRuntime` + `check_permission` kiểm tra 7 cấp quyền và ghi `AgentExecution`.
  - `agents.py`: API `/api/v1/agents` và `/api/v1/agents/{code}/model`.
- **Phase 6 — Workflow Engine & HITL:**
  - `state.py` & `graph.py`: `SDLCState` và `build_sdlc_graph` với `interrupt()` tại cổng duyệt BA, rẽ nhánh `APPROVED`/`REJECTED`, vòng lặp DEV ↔ TEST tối đa `max_loops=3` và node `escalate_human`.
  - `approvals.py`: API `/api/v1/approvals` và `/api/v1/approvals/{id}/decide`.
- **Phase 7–9 — BA, DEV, TEST Teams & Git Isolation:**
  - `teams.py`: `run_ba_team` (xuất `SRS_<task>.md`), `run_dev_team` (tạo branch `feat/task-<id>`, code & review), `run_test_team` (đánh giá quality gate `PASS`/`FAIL`).
  - `git_manager.py`: `GitWorkspaceManager` cấm phát triển trực tiếp trên `main`/`master` và cấm `git push` ở Mode A khi chưa duyệt.
- **Telegram Bot & Compose:**
  - Bổ sung `admin.py` (`/model`, `/cost`, `/agent`), đăng ký vào `bot/main.py` và bổ sung `LITELLM_URL` vào `docker-compose.yml`.

## 4. Danh mục tệp đã tạo/chỉnh sửa
- [pyproject.toml](file:///c:/projects/vocvach/agent-team/applications/platform-core/pyproject.toml)
- [config.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/core/config.py)
- [llm_gateway.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/services/llm_gateway.py)
- [models.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/api/v1/models.py)
- [agent_registry.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/services/agent_registry.py)
- [agent_runtime.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/services/agent_runtime.py)
- [agents.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/api/v1/agents.py)
- [git_manager.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/services/git_manager.py)
- [state.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/workflow/state.py)
- [teams.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/workflow/teams.py)
- [graph.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/workflow/graph.py)
- [approvals.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/api/v1/approvals.py)
- [main.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/main.py)
- [test_workflow_and_agents.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/tests/test_workflow_and_agents.py)
- [admin.py](file:///c:/projects/vocvach/agent-team/applications/telegram-bot/bot/handlers/admin.py)
- [main.py](file:///c:/projects/vocvach/agent-team/applications/telegram-bot/bot/main.py)
- [docker-compose.yml](file:///c:/projects/vocvach/agent-team/infrastructure/docker-compose.yml)

## 5. Kết quả kiểm thử & xác minh
- `docker compose --env-file .env -f infrastructure/docker-compose.yml config --quiet`: Exit code `0`.
- `platform-core` (`python -m pytest -v tests/` trong container `ai-team-core:test`): **7/7 passed** (gồm `test_agent_registry_and_permissions`, `test_llm_gateway_fallback_and_optional_budget`, `test_git_policy_guards`, `test_sdlc_workflow_hitl_and_dev_test_loop`).
- `telegram-bot` (`python -m pytest -v tests/` trong container `ai-team-telegram:test`): **4/4 passed**.

## 6. Tồn đọng & Đề xuất tiếp theo
- Hiện tại `SDLCWorkflowGraph` đã chạy đầy đủ luồng BA → HITL → DEV → TEST (mock LLM HTTP trong test); chưa nối với **Execution Sandbox** thực tế (chạy `mvn test`/`npm test`/`pytest` trong container cô lập) — đó là phạm vi của **Phase 10: Execution Sandbox**, tiếp theo là **Phase 11 (Observability)** và **Phase 12 (Integration & E2E)**.

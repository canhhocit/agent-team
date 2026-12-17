# Báo cáo công việc: Phân tầng độ phức tạp Task & Rút gọn Workflow

## 1. Thông tin chung
- **Ngày thực hiện:** 2026-12-14
- **Hạng mục:** Tự động phân loại độ phức tạp Task (`SMALL` / `MEDIUM` / `LARGE`) để tiết kiệm token và quota request
- **Trạng thái:** Hoàn thành, rebuild `ai-team-core` và pass 10/10 tests

## 2. Chi tiết thay đổi
- `classify_task_complexity` (0 token LLM) tự động phân loại task thành 3 mức:
  - **`SMALL` (3 Agent):** `ba_lead` → `dev_frontend` → `qa_lead` (giảm ~73% số request cho landing page / UI đơn giản).
  - **`MEDIUM` (6 Agent):** `ba_requirement`, `ba_lead` → `dev_architect`, `dev_backend`, `dev_frontend` → `qa_lead`.
  - **`LARGE` (11 Agent):** Toàn bộ BA Team → DEV Team + Code Reviewer → TEST Team đầy đủ.
- Sửa lỗi sót dòng code trong `_transition_task` tại `app/api/v1/tasks.py`.

## 4. Danh mục tệp đã chỉnh sửa
- [state.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/workflow/state.py)
- [teams.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/workflow/teams.py)
- [workflow_runner.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/services/workflow_runner.py)
- [tasks.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/app/api/v1/tasks.py)
- [test_workflow_and_agents.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/tests/test_workflow_and_agents.py)
- [test_e2e_sandbox_and_observability.py](file:///c:/projects/vocvach/agent-team/applications/platform-core/tests/test_e2e_sandbox_and_observability.py)

## 5. Kết quả kiểm thử & xác minh
- `python -m pytest -v tests/` trong `ai-team-platform-core:latest`: **10/10 passed**.

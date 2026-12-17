# AI-TEAM PLATFORM — PHASE 0: ARCHITECTURE DISCOVERY & SYSTEM DESIGN

> **Trạng thái:** Phase 0 (Architecture Discovery) — **Chờ phê duyệt của Project Owner** (`APPROVE ARCHITECTURE – START IMPLEMENTATION`).  
> **Nguyên tắc:** Tài liệu này chỉ phục vụ nghiên cứu, phân tích và phê duyệt kiến trúc. Chưa triển khai mã nguồn, Dockerfile hay cài đặt package.

---

## 1. Executive Summary

**AI-Team Platform** là nền tảng điều phối đa tác nhân AI (Multi-Agent Software Engineering Platform) mô phỏng quy trình vận hành của một đội ngũ phát triển phần mềm thực thụ gồm **BA Team**, **DEV Team** và **TEST Team**, với khả năng mở rộng động các vai trò, nhóm nghiệp vụ và workflow mới qua cấu hình.

Trong giai đoạn MVP, hệ thống được tối ưu để vận hành ổn định trên một máy chủ cá nhân (**Windows 10/11 + WSL2 Docker Desktop, 16GB RAM, 6 CPU cores**) sử dụng hoàn toàn **External AI APIs** thông qua **LiteLLM Proxy** (không chạy Local LLM), giao tiếp chính qua **Telegram Bot** (không xây dựng Web Dashboard trong MVP). Kiến trúc được thiết kế theo mô hình **Modular Monolith + Isolated Execution Workers + MinIO Object Storage**, đảm bảo chi phí tài nguyên tối thiểu (~7.45 GB RAM đỉnh cho toàn bộ Docker stack), trạng thái workflow bền vững qua **LangGraph + PostgreSQL Checkpointer**, và sẵn sàng tách thành các node phân tán trên nhiều server ở giai đoạn mở rộng mà không phải viết lại lõi điều phối.

---

## 2. System Context

### 2.1 Bối cảnh vận hành
- **Người dùng (Project Owner / Tech Lead):** Tương tác từ xa qua Telegram (lệnh có cấu trúc hoặc ngôn ngữ tự nhiên, gửi/nhận tài liệu PDF/DOCX/XLSX/ZIP, duyệt các cổng kiểm soát qua Inline Keyboard).
- **AI Providers bên ngoài:** OpenAI, Anthropic, Google Gemini và các endpoint chuẩn OpenAI-compatible.
- **Môi trường thực thi cục bộ (WSL2):** Quản lý workspace cô lập theo từng project, tích hợp Git cục bộ/remote và chạy build/test (Maven, Gradle, Node.js, Pytest) trong các **Docker Sandbox Worker** tạm thời.

### 2.2 Ràng buộc cốt lõi
1. **Phần cứng:** 16GB RAM tổng trên Windows → Giới hạn Docker WSL2 tối đa **9–10 GB RAM** (chừa 6 GB cho Windows Host).
2. **Không đồng nhất Agent với Process/Container:** Agent là các thực thể logic nhẹ (AsyncIO task) trong Runtime, không tạo 1 container cho 1 Agent.
3. **Bảo mật thực thi:** Coding Agent tuyệt đối không được mount trực tiếp `/var/run/docker.sock` hay truy cập toàn bộ ổ đĩa Windows.

---

## 3. Functional Requirements (Yêu cầu chức năng)

| Mã | Nhóm chức năng | Mô tả chi tiết |
| :--- | :--- | :--- |
| **FR-01** | **Quản lý Project & Workspace** | Tạo, liệt kê, chuyển đổi, lưu trữ project; cấp phát thư mục workspace cô lập, khởi tạo Git repo & branch theo quy ước. |
| **FR-02** | **Điều phối tập trung (Orchestrator)** | Nhận yêu cầu từ Telegram, phân tích task, chọn/nạp workflow template, phân công Agent, quản lý dependency, retry, pause/resume/cancel. |
| **FR-03** | **Dynamic Agent Runtime** | Tách biệt Agent Definition (cấu hình), Agent Instance (thực thể theo phiên) và Agent Execution (lần chạy). Hỗ trợ gọi song song nhiều instance. |
| **FR-04** | **Multi-Model & Gateway** | Quản lý nhiều Provider/Model, gán Primary/Fallback/Reviewer model cho từng Agent, định tuyến động theo độ phức tạp & ngân sách, thống kê token/chi phí. |
| **FR-05** | **Workflow Engine bền vững** | Hỗ trợ tuần tự, song song, rẽ nhánh điều kiện, vòng lặp sửa lỗi (DEV ↔ TEST) có giới hạn retry, Human-in-the-loop approval và phục hồi sau restart. |
| **FR-06** | **Autonomy Modes (A / B / C)** | Mode A (xin duyệt commit/push/deploy), Mode B (tự commit/push/PR theo policy), Mode C (tự động toàn phần trong giới hạn ngân sách & bảo mật). Override theo project/task. |
| **FR-07** | **Telegram Bot Control** | Slash commands (`/project`, `/task`, `/agent`, `/model`, `/workflow`, `/mode`, `/approve`, `/logs`, `/cost`), NLP routing, upload/download file, Inline Keyboard approval. |
| **FR-08** | **Sandboxed Code Execution** | Chạy build, unit test, API test, lint trong container cô lập có giới hạn CPU/RAM/Timeout và chỉ mount workspace của đúng project. |

---

## 4. Non-Functional Requirements (Yêu cầu phi chức năng)

| Nhóm | Chỉ tiêu / Ràng buộc |
| :--- | :--- |
| **Hiệu năng & Tài nguyên** | Toàn bộ nền tảng chạy ổn định trong giới hạn ≤ 9.5 GB RAM trên WSL2; thời gian phản hồi lệnh Telegram < 1.5 giây (trừ tác vụ LLM/Build bất đồng bộ). |
| **Độ bền vững (Durability)** | Không mất trạng thái workflow khi container `platform-core` hoặc `telegram-bot` khởi động lại; khôi phục checkpoint từ PostgreSQL. |
| **Bảo mật (Security)** | Whitelist Telegram User ID; mã hóa API Keys (Fernet/AES-256); phân quyền 7 cấp cho Agent; cô lập Docker Worker (`--cap-drop=ALL`, không socket). |
| **Khả năng mở rộng** | Tách biệt giao diện Worker/Queue qua Redis & Gateway HTTP để có thể đưa Sandbox Worker hoặc Agent Runtime sang máy khác trong tương lai. |
| **Khả năng quan sát** | Structured JSON logs, Audit Log mọi thay đổi mode/quyền/approval, bảng thống kê Token & Cost theo Project / Task / Agent. |
| **An toàn chi phí & Vòng lặp** | Hard cap số vòng lặp (max 3 vòng DEV↔TEST), max retry per node (3), và hard budget cap theo USD/Project. |

---

## 5. Architecture Overview

Hệ thống được tổ chức theo **kiến trúc 4 tầng** (Modular Monolith cho lõi điều phối + Proxy tách rời + Ephemeral Execution Workers):

1. **Tầng Giao Tiếp (Interaction Layer):** `Telegram Bot Service` (`aiogram 3.x`) đảm nhiệm xác thực User ID, nhận lệnh/ngôn ngữ tự nhiên, xử lý file an toàn và hiển thị Inline Keyboard phê duyệt.
2. **Tầng Điều Phối & Lõi Nền Tảng (Platform Core & Orchestration Layer):** `Platform Core` (`FastAPI` + `LangGraph`) chứa Central Orchestrator, Workflow Engine, Dynamic Agent Runtime, Autonomy Policy Engine, Workspace Manager và Execution Broker.
3. **Tầng Cổng AI & Thực Thi Cô Lập (AI Gateway & Sandbox Layer):**
   - `LiteLLM Proxy`: Cổng hợp nhất gọi OpenAI, Anthropic, Gemini, OpenAI-compatible; xử lý fallback, rate limit và đo lường cost.
   - `Docker Socket Proxy` + `Ephemeral Sandbox Workers`: Thực thi build/test trong container ngắn hạn, tách biệt hoàn toàn khỏi Agent.
4. **Tầng Dữ Liệu & Bền Vững (Data & Persistence Layer):** `PostgreSQL 16` (dữ liệu nghiệp vụ, hot checkpoint LangGraph, audit & cost ledger), `Redis 7` (lock phân tán, semaphore giới hạn concurrency, pub/sub tiến độ), `MinIO` (S3-compatible Object Storage lưu file upload, SRS, artifacts, test reports, logs dài và cold checkpoint archive) và `Workspace Volumes` trên ổ đĩa host cho Git working tree.

---

## 6. Eight Architecture Diagrams

Toàn bộ **8 sơ đồ kiến trúc bắt buộc** (cùng sơ đồ Use Case SVG, Sequence Diagrams, State Machines và ERD) đã được xuất bản trực quan trong tài liệu HTML standalone:
- Xem chi tiết tại: [ai-team-system-overview.html](file:///c:/projects/vocvach/agent-team/docs/ai-team-system-overview.html)

Danh mục 8 sơ đồ trong tài liệu HTML:
1. **Diagram 1 – System Overview:** Toàn bộ nền tảng 4 tầng và luồng tương tác chính.
2. **Diagram 2 – Agent Organization:** Central Orchestrator, BA Lead, DEV Lead, TEST Lead và các Specialist Agents.
3. **Diagram 3 – Multi-Agent / Multi-Model:** 1 chức năng gọi song song nhiều Agent, 1 Agent định tuyến nhiều Model qua LiteLLM Gateway tới nhiều Provider.
4. **Diagram 4 – Workflow Execution:** Luồng BA → Approval → DEV → Code Review → TEST → Bug Fix Loop → Final Report & Checkpointing.
5. **Diagram 5 – Telegram Interaction:** Telegram User ↔ Bot ↔ Platform API ↔ Orchestrator ↔ Inline Keyboard Approval.
6. **Diagram 6 – Docker Deployment:** Các container, Docker Networks (`frontend-net`, `backend-net`, `sandbox-net`), Volumes, Ports và Resource Limits.
7. **Diagram 7 – Workspace & Execution Isolation:** Phân tách thư mục `AI-Team/workspace/project-xxx`, Git Worktree/Branch, Docker Socket Proxy và Sandbox Worker.
8. **Diagram 8 – Future Scaling Architecture:** Lộ trình tách Platform Core, Distributed Workers (Celery/Temporal/NATS) và Multi-Node Execution sang nhiều server.

---

## 7. Agent Organization Design

### 7.1 Phân biệt 3 khái niệm cốt lõi
- **Agent Definition (`agent_definitions`):** Bản thiết kế tĩnh (YAML/DB) quy định vai trò, system prompt, danh sách tool được phép, bậc quyền hạn (`PermissionTier`), model mặc định và fallback.
- **Agent Instance:** Thực thể logic được Runtime khởi tạo cho một nhiệm vụ cụ thể (ví dụ: `backend-dev#1` làm module Auth, `backend-dev#2` làm module Book), có context riêng và nhánh Git riêng.
- **Agent Execution (`agent_executions`):** Một lượt chạy (run) cụ thể của Agent Instance, gắn với `task_id`, `workflow_run_id`, token tiêu thụ, thời gian chạy và trạng thái kết quả.

### 7.2 Cơ chế phối hợp & Kiểm soát
- **Hub-and-Spoke qua Orchestrator:** Không cho phép Agent A gọi trực tiếp Agent B ngoài đồ thị workflow. Mọi handoff đi qua Orchestrator/LangGraph State để đảm bảo truy vết và kiểm soát vòng lặp.
- **Shared Context vs. Context Isolation:** State chung của LangGraph chỉ lưu metadata, đường dẫn artifact và tóm tắt (summary) của từng giai đoạn. Raw logs hoặc source code dài được lưu ở Workspace/DB và chỉ nạp vào context của Agent khi cần (Context Pruning) để tiết kiệm token.
- **Conflict Resolution:** Khi nhiều DEV Agent làm song song, mỗi Agent làm trên 1 Git branch riêng (`feat/task-1-auth`, `feat/task-2-books`). DEV Lead / Merge Resolver kiểm tra xung đột trước khi merge vào `develop`.

---

## 8. Multi-Model Management Design

### 8.1 Vai trò của LiteLLM Proxy
- Đóng vai trò **Model Gateway** độc lập tại cổng nội bộ `:4000`.
- Chuẩn hóa toàn bộ request từ `Platform Core` theo giao thức OpenAI SDK, giúp thêm/sửa/tắt Provider (OpenAI, Anthropic, Gemini, DeepSeek, Groq...) mà **không cần sửa code Agent**.

### 8.2 Chiến lược định tuyến (Dynamic Model Routing)
Mỗi Agent được cấu hình một **Model Profile** gồm 3 tầng:
1. **Primary Model:** Phù hợp với bản chất công việc (ví dụ: Coding Model cho DEV, Reasoning Model cho Architect/Reviewer).
2. **Fallback Chain:** Tự động chuyển hướng trong LiteLLM khi gặp lỗi `429 Rate Limit`, `5xx` hoặc timeout.
3. **Task-Complexity & Budget Routing:**
   - Tác vụ đơn giản (tóm tắt log, format JSON, phân loại intent Telegram): dùng **Fast/Mini Model**.
   - Tác vụ phức tạp (thiết kế kiến trúc, review bảo mật, debug lỗi lặp lại lần 2): nâng cấp lên **Reasoning Model**.
   - Tác vụ xác định bằng code (chạy `mvn test`, `eslint`, `pytest`, `git diff`, đếm pass/fail): **KHÔNG gọi LLM** — thực thi trực tiếp bằng script trong Sandbox.

---

## 9. Telegram Bot Architecture

- **Thư viện:** `aiogram 3.x` (AsyncIO thuần, hỗ trợ tốt Middleware xác thực, Router tách module và CallbackQuery cho Inline Keyboard).
- **Chế độ nhận tin:** Long Polling trong MVP (không cần mở port public hay cấu hình SSL/Webhook trên máy Windows cá nhân). Có thể bật Webhook khi đưa lên server có domain.
- **Xử lý ngôn ngữ tự nhiên (NLP):** Tin nhắn không bắt đầu bằng `/` được gửi tới `IntentClassifier` (dùng Fast Model với JSON Schema Output) để ánh xạ thành hành động có cấu trúc (`create_project`, `pause_task`, `change_mode`, `assign_model`), hiển thị xác nhận ngắn nếu là hành động thay đổi cấu hình quan trọng.
- **Xử lý File an toàn:**
  - Giới hạn kích thước upload tối đa **20 MB** (phù hợp Telegram Bot API).
  - Kiểm tra magic bytes (MIME thực tế), giải nén ZIP qua thư viện có kiểm tra **Zip Slip** (`../` path traversal) và **Zip Bomb** (giới hạn tỷ lệ giải nén & tổng dung lượng ≤ 100 MB).
  - Nội dung trích xuất từ PDF/DOCX/XLSX được bọc thẻ dữ liệu `<untrusted_document>` trước khi đưa vào prompt để chống **Prompt Injection**.

---

## 10. Workflow Architecture

- **Engine:** **LangGraph** kết hợp **AsyncPostgresSaver** (`langgraph-checkpoint-postgres`).
- **Tính bền vững:** Mỗi node hoàn thành sẽ tự động lưu state snapshot vào PostgreSQL theo `thread_id`. Nếu Docker container restart giữa chừng, khi khởi động lại hệ thống quét các `workflow_runs` đang ở trạng thái `RUNNING` hoặc `WAITING_APPROVAL` để tiếp tục hoặc chờ tín hiệu.
- **Human-in-the-loop (HITL):** Sử dụng `interrupt()` của LangGraph tại các cổng duyệt (ví dụ: sau BA Lead tổng hợp đặc tả, hoặc trước khi `git push` ở Mode A). Hệ thống tạo bản ghi `approval_requests` (kèm thời hạn `expires_at`), gửi Inline Keyboard `[Approve] [Reject]` lên Telegram. Khi user bấm nút, API gọi `Command(resume=...)` để đánh thức workflow.
- **Chống lặp vô hạn:** Biến đếm `loop_count` trong state giới hạn tối đa **3 vòng** sửa lỗi DEV ↔ TEST. Nếu vượt ngưỡng, workflow chuyển sang trạng thái `ESCALATED_TO_HUMAN` và báo cáo nguyên nhân lên Telegram.

---

## 11. Docker Deployment Design

### Topology mạng & Container (MVP)
- **`frontend-net` (Bridge):** Kết nối `telegram-bot` ↔ `platform-core` (chỉ giao tiếp nội bộ, không mở port ra internet).
- **`backend-net` (Internal Bridge):** Kết nối `platform-core` ↔ `postgres`, `redis`, `litellm`, `docker-proxy`.
- **`sandbox-net` (Isolated):** Mạng riêng cho các Sandbox Worker (mặc định `--network=none` khi chạy unit test; chỉ mở egress có kiểm soát qua HTTP proxy hoặc bridge khi cần tải Maven/npm dependencies).

### Danh sách Container MVP (7 services cố định + tối đa 2 workers động)
1. `ai-team-telegram` (`aiogram 3.x`)
2. `ai-team-core` (`FastAPI` + `LangGraph` + `Orchestrator`)
3. `ai-team-litellm` (`LiteLLM Proxy`)
4. `ai-team-postgres` (`PostgreSQL 16 Alpine`)
5. `ai-team-redis` (`Redis 7 Alpine`)
6. `ai-team-minio` (`MinIO S3 Object Storage` — lưu artifacts, documents, test-reports, cold checkpoints)
7. `ai-team-docker-proxy` (`tecnativa/docker-socket-proxy` — chỉ cấp quyền `CONTAINERS=1, EXEC=1`, chặn `VOLUMES/SYSTEM/SWARM`)
8. *Động:* `ai-team-sandbox-<task_id>` (khởi tạo theo nhu cầu, tự hủy `--rm` sau khi xong).

---

## 12. Workspace Architecture

Cấu trúc chuẩn hóa trên host Windows/WSL2 (bind-mount vào `platform-core` tại `/app/workspace`):
```text
AI-Team/
├── infrastructure/       # docker-compose, .wslconfig, proxy configs
├── applications/         # platform-core, telegram-bot
├── agents/               # YAML agent definitions & workflow templates
├── workspace/            # Cô lập theo từng project
│   └── project-001/
│       ├── source/       # Git working tree (chỉ mount thư mục này vào Sandbox Worker)
│       ├── documents/    # SRS, Architecture docs, Upload files
│       ├── artifacts/    # Build outputs (.jar, dist/, zip)
│       ├── test-reports/ # JUnit XML, Allure/HTML reports, coverage
│       ├── logs/         # Execution & build logs
│       └── metadata/     # Project config & snapshot
├── backups/              # pg_dump & workspace archives
└── docs/                 # Tài liệu kiến trúc & báo cáo
```

---

## 13. Database Design Proposal

9 bảng cốt lõi trong PostgreSQL (chi tiết cột, khóa `PK`/`FK`/`UK` và quan hệ được vẽ đầy đủ trong `Hình 7.1` của tài liệu HTML):
1. `telegram_users` — Danh sách user được phép truy cập, role (`OWNER`, `MAINTAINER`, `VIEWER`), project đang active.
2. `projects` — Thông tin project, `autonomy_mode`, `workspace_path`, `budget_limit_usd`.
3. `tasks` — Cây công việc (`parent_task_id`), trạng thái, `autonomy_mode_override`, `retry_count`.
4. `agent_definitions` — Danh mục vai trò Agent, `permission_tier`, `allowed_tools`, model mặc định/fallback.
5. `workflow_runs` — Phiên thực thi workflow, ánh xạ `thread_id` của LangGraph, `current_node`, `loop_count`.
6. `agent_executions` — Lịch sử từng lần gọi Agent, model thực tế đã dùng, input/output summary.
7. `approval_requests` — Yêu cầu phê duyệt Inline Keyboard, trạng thái (`PENDING`, `APPROVED`, `REJECTED`, `EXPIRED`).
8. `llm_usage_logs` — Thống kê token (prompt/completion), chi phí USD, độ trễ `latency_ms` theo project/task/agent.
9. `audit_logs` — Nhật ký bất biến mọi thay đổi cấu hình, mode, quyền hạn, hành động Git/Deploy.
*(Cộng thêm các bảng nội bộ `checkpoints`, `checkpoint_writes` do `langgraph-checkpoint-postgres` tự quản lý).*

---

## 14. API Design Proposal (Internal Platform Core API)

`Platform Core` cung cấp REST + SSE/PubSub nội bộ cho `telegram-bot` (xác thực bằng `X-Internal-Token`):
- `POST /api/v1/projects` · `GET /api/v1/projects` · `PATCH /api/v1/projects/{id}/mode`
- `POST /api/v1/tasks` · `GET /api/v1/tasks/{id}` · `POST /api/v1/tasks/{id}/pause` · `POST /api/v1/tasks/{id}/resume` · `POST /api/v1/tasks/{id}/cancel`
- `POST /api/v1/approvals/{id}/decide` (nhận `APPROVED`/`REJECTED` từ Telegram Inline Keyboard)
- `GET /api/v1/agents` · `PATCH /api/v1/agents/{code}/model`
- `GET /api/v1/models` · `GET /api/v1/usage/cost`
- `POST /api/v1/nlp/dispatch` (phân giải ý định ngôn ngữ tự nhiên từ Telegram)
- `POST /api/v1/files/ingest` (tiếp nhận & làm sạch tài liệu upload)

---

## 15. Security Architecture

### 15.1 Ma trận 7 cấp quyền Agent (Permission Tiers)
Mỗi Agent chỉ được gán tối đa các quyền cần thiết cho vai trò của mình:
1. `READ_WORKSPACE` (BA, Reviewer, Tester)
2. `WRITE_WORKSPACE` (BA ghi docs, DEV ghi code, Tester ghi test script)
3. `RUN_SANDBOX_CMD` (DEV chạy build, Tester chạy test — qua Execution Broker)
4. `GIT_LOCAL_OP` (DEV tạo branch, status, diff)
5. `GIT_COMMIT` (DEV commit — tự động ở Mode B/C, hoặc cần approval ở Mode A)
6. `GIT_PUSH` (Luôn cần approval ở Mode A; theo branch policy ở Mode B/C — cấm force-push `main`)
7. `DEPLOY_OP` (Chỉ Agent/Pipeline được cấp quyền đặc biệt và luôn bị chặn nếu không có policy/approval hợp lệ).

### 15.2 Các lớp phòng vệ khác
- **Secrets Management:** API Keys của LLM Provider và Git PAT được mã hóa bằng `Fernet` (key lưu qua Docker Secrets / `.env` ngoài Git) trước khi lưu DB; tuyệt đối không inject secrets vào container Sandbox Worker nơi code do AI viết đang chạy.
- **Prompt Injection Defense:** Dữ liệu từ file upload và output log của code test được tách biệt khỏi System Prompt.

---

## 16. Resource Allocation (16GB RAM / 6 Cores)

### Bảng phân bổ tài nguyên dự kiến (WSL2 Cap: 9.5 GB RAM, 5 CPU Cores)

| Thành phần | RAM Khởi tạo | RAM Giới hạn (`mem_limit`) | CPU Limit | Ghi chú vận hành |
| :--- | :---: | :---: | :---: | :--- |
| `ai-team-postgres` | ~180 MB | **512 MB** | 1.0 | `shared_buffers=128MB`, `max_connections=50` |
| `ai-team-redis` | ~40 MB | **192 MB** | 0.5 | `maxmemory 128mb`, `allkeys-lru` |
| `ai-team-minio` | ~150 MB | **384 MB** | 0.5 | S3 Object Storage cho artifacts, logs, cold checkpoints |
| `ai-team-litellm` | ~250 MB | **512 MB** | 1.0 | Stateless proxy, không lưu cache lớn |
| `ai-team-core` | ~350 MB | **1536 MB** | 1.5 | FastAPI + LangGraph + Agent Runtime |
| `ai-team-telegram` | ~120 MB | **256 MB** | 0.5 | aiogram 3.x polling |
| `ai-team-docker-proxy` | ~20 MB | **64 MB** | 0.25 | HAProxy lọc Docker socket API |
| `Sandbox Workers` (tối đa 2) | 0 MB (tạm thời) | **2048 MB × 2 = 4096 MB** | 2.0 × 2 | Chỉ cấp phát khi build/test, xong hủy ngay |
| **Tổng cộng (Đỉnh)** | **~1.11 GB** | **~7.49 GB** | **~5.5** | An toàn dưới ngưỡng 9.5 GB WSL2 |

### Trả lời 6 câu hỏi về Tài nguyên & Concurrency
1. **Số Agent logic tối đa:** Không giới hạn về mặt định nghĩa (chỉ là bản ghi DB/YAML).
2. **Số LLM requests song song (Cấu hình khởi đầu):** **5 requests** (kiểm soát bằng `asyncio.Semaphore(5)`), tránh tràn RAM buffer streaming và tránh lỗi Rate Limit 429 từ Provider.
3. **Số Docker Worker đồng thời (Cấu hình khởi đầu):** **2 workers** (kiểm soát bằng Redis Semaphore). Request thứ 3 tự động vào hàng đợi.
4. **RAM tiêu tốn cho 1 task phức tạp:** Khoảng **150–300 MB** trong `platform-core` (cho state & context) + **1.2–2.0 GB** tạm thời nếu kích hoạt Sandbox Worker chạy `mvn test` / `npm build`.
5. **Khi thiếu RAM:** Redis Semaphore từ chối cấp worker mới và đẩy vào queue chờ; nếu container vượt `mem_limit`, OOM Killer chỉ kết thúc worker đó, `ExecutionManager` bắt exit code `137`, giải phóng lock và báo lỗi/retry có kiểm soát lên Orchestrator mà không làm sập `platform-core` hay Windows.
6. **Scale sang máy khác:** Thay đổi cấu hình `ExecutionManager` từ Local Docker Socket Proxy sang Remote Worker Agent (qua Redis Queue + SSH/TLS Docker API hoặc gRPC Worker) trên máy thứ 2, giữ nguyên `platform-core` và `postgres`.

*(Lưu ý: Các ngưỡng `5 LLM requests` và `2 Workers` là cấu hình khởi đầu an toàn; sẽ thực hiện benchmark thực tế ở Phase 12 bằng bài test tải Spring Boot + React đồng thời).*

---

## 17. Technology Comparison

| Hạng mục | Lựa chọn đề xuất | Lựa chọn thay thế | Lý do chọn cho MVP |
| :--- | :--- | :--- | :--- |
| **Workflow Engine** | **LangGraph + PostgresSaver** | Temporal, Prefect | Hỗ trợ sẵn cyclic graph (DEV↔TEST), HITL `interrupt()`, checkpoint nhẹ trong Postgres, không tốn thêm 1.5GB RAM cho server Temporal. |
| **Model Gateway** | **LiteLLM Proxy** | Tự viết SDK wrapper | Hỗ trợ 100+ providers, fallback, virtual keys, tính cost chuẩn hóa sẵn mà không tốn công bảo trì từng SDK. |
| **Telegram Bot** | **aiogram 3.x** | python-telegram-bot | Kiến trúc AsyncIO hiện đại, Router/Middleware sạch, hỗ trợ tốt Inline Keyboard & FSM. |
| **Backend Runtime** | **Python 3.12 + FastAPI** | Node.js/NestJS | Hệ sinh thái AI/LangGraph/File parsing (PyMuPDF, python-docx, openpyxl) mạnh và đồng bộ nhất. |
| **Execution Isolation** | **Docker Socket Proxy + Ephemeral Containers** | DinD (Docker-in-Docker), VM | Nhẹ hơn VM/DinD rất nhiều, tận dụng layer cache image của host nhưng vẫn chặn quyền truy cập Docker nguy hiểm. |

---

## 18. Architecture Decision Records (ADRs)

| ID | Vấn đề | Lựa chọn cân nhắc | Quyết định đề xuất | Lý do & Đánh đổi |
| :--- | :--- | :--- | :--- | :--- |
| **ADR-01** | Kiến trúc lõi: Microservices vs Modular Monolith | A: Tách riêng BA/DEV/TEST service<br>B: Modular Monolith (`platform-core`) | **Chọn B** | Tiết kiệm ~2 GB RAM trên máy 16GB, giảm network overhead, dễ debug. Vẫn tách module sạch để tách service sau này. |
| **ADR-02** | Workflow Persistence: LangGraph vs Temporal | A: LangGraph + Postgres<br>B: Temporal Cluster | **Chọn A** | Temporal quá nặng cho máy 16GB MVP. LangGraph đáp ứng đủ stateful graph, retry và HITL approval. |
| **ADR-03** | Quyền chạy Docker cho Coding Agent | A: Mount `docker.sock` trực tiếp<br>B: `docker-socket-proxy` + `ExecutionManager` | **Chọn B** | Chống leo thang đặc quyền (privilege escalation) nếu code AI sinh ra chứa lệnh phá hoại host. |
| **ADR-04** | Giao tiếp Telegram: Polling vs Webhook | A: Long Polling<br>B: Webhook + Reverse Proxy | **Chọn A (MVP)** | Không cần domain/SSL/mở port trên mạng gia đình/Windows cá nhân. Dễ chuyển sang B khi lên VPS. |
| **ADR-05** | Đồng bộ Workspace khi nhiều DEV chạy song song | A: Chung 1 thư mục<br>B: Git Worktree / Branch riêng | **Chọn B** | Tránh ghi đè file lẫn nhau giữa các DEV Agent; dễ review diff và merge. |

---

## 19. Risk Register (Quản trị rủi ro)

| Rủi ro | Mức độ | Biện pháp giảm thiểu |
| :--- | :---: | :--- |
| **Token cost tăng đột biến** | Cao | Thiết lập `budget_limit_usd` theo Project/Task tại LiteLLM & Orchestrator; không gọi LLM cho tác vụ deterministic; nén context giữa các bước. |
| **Agent Loop vô hạn (DEV ↔ TEST)** | Cao | Cứng hóa `max_loops = 3` trong LangGraph state; phát hiện lỗi lặp lại giống hệt nhau để ngắt sớm và gọi con người (`ESCALATED`). |
| **Xung đột file khi chạy song song** | Trung bình | Cô lập mỗi DEV Agent vào 1 Git branch/worktree riêng; chỉ cho phép DEV Lead merge tuần tự. |
| **Mất context hoặc mất tiến độ** | Cao | Checkpoint mọi bước vào PostgreSQL; lưu artifact ra đĩa thay vì chỉ giữ trong RAM. |
| **Provider AI lỗi / Rate Limit** | Trung bình | Cấu hình Fallback Chain trong LiteLLM (ví dụ: Claude → GPT-4o → Gemini Pro) + Exponential Backoff. |
| **Docker Worker tràn RAM làm treo máy** | Cao | Đặt `mem_limit` cứng cho mọi container, giới hạn tối đa 2 workers qua Redis Semaphore, cấu hình `.wslconfig`. |
| **Code độc hại / Phá hoại từ AI** | Cao | Worker chạy với `--cap-drop=ALL`, `--read-only` rootfs, không mount secrets, không có `docker.sock`. |
| **File upload chứa Prompt Injection / Zip Bomb** | Trung bình | Giới hạn 20MB, kiểm tra Zip Slip/Zip Bomb, bọc nội dung file trong thẻ dữ liệu không tin cậy. |
| **Truy cập trái phép Telegram Bot** | Cao | Allowlist cứng `telegram_id` ở tầng Middleware ngay bước đầu tiên; ghi Audit Log mọi lệnh. |

---

## 20. MVP Scope (Phạm vi Giai đoạn 1–12)

- **Bao gồm:** Telegram Bot (`aiogram`), Modular Monolith `platform-core`, `LiteLLM Proxy`, `PostgreSQL + Redis`, `Docker Socket Proxy` + Sandbox Worker (Java/Maven, Node/React, Python), Workflow chuẩn BA → Approval → DEV → Code Review → TEST → Bug Fix Loop, 3 Autonomy Modes (A/B/C), Cost & Audit Logging.
- **Loại trừ khỏi MVP:** Web UI Dashboard, Kubernetes, Local LLM, Temporal, Kafka, Prometheus/Grafana UI (có thể bật ở Phase 11 như optional profile).

---

## 21. Future Scaling Roadmap

1. **Giai đoạn 1 (Single Node MVP):** 1 máy Windows/Linux 16GB RAM với Docker Compose.
2. **Giai đoạn 2 (Hybrid Offload):** Giữ Control Plane trên máy chính, đẩy `Sandbox Workers` sang 1 server Linux phụ (32GB+ RAM) qua Redis Queue.
3. **Giai đoạn 3 (Distributed Platform):** Tách `Agent Runtime` thành nhiều stateless worker node, bổ sung Web Dashboard (Next.js) đọc từ cùng REST/SSE API, nâng cấp Observability (OpenTelemetry + Grafana).

---

## 22. Clarification Decisions (Đã thống nhất với Project Owner)

1. **Phạm vi Git Remote trong MVP (Đã chốt):**
   - Hỗ trợ cả **Git cục bộ** và **tùy chọn kết nối GitHub** (qua PAT/SSH theo từng project).
   - Khi thực hiện `git push`, hệ thống cho phép người dùng lựa chọn đẩy lên GitHub (có cổng xác nhận/Inline Keyboard tùy theo Mode A/B/C) hoặc chỉ lưu trữ cục bộ/trên MinIO.
2. **Cơ chế đếm & giới hạn ngân sách AI Agent (Đã chốt):**
   - Hệ thống luôn ghi nhận `llm_usage_logs` (token, chi phí) để tra cứu qua `/cost`.
   - Việc **bật/tắt cơ chế giới hạn & ngắt theo ngân sách (`budget_enforcement_enabled`)** là tùy chọn cấu hình theo hệ thống hoặc từng project (nếu tắt, chỉ thống kê mà không chặn workflow).
3. **Cấu hình `.wslconfig` trên Windows (Đã chốt):**
   - Sẽ kiểm tra trực tiếp `%USERPROFILE%\.wslconfig` ngay trong **Phase 1 (Infrastructure)** và thiết lập giới hạn an toàn (`memory=10GB`, `processors=5`) cho WSL2 trên máy 16GB RAM.

---

## 23. Final Architecture Recommendation & Implementation Roadmap

Kiến trúc **Modular Monolith (`FastAPI + LangGraph`) + `LiteLLM Proxy` + `PostgreSQL/Redis` + `Ephemeral Sandbox Workers`** là phương án tối ưu nhất cho ràng buộc **16GB RAM** nhưng vẫn giữ được tính mô-đun để mở rộng lên đa máy chủ.

### Lộ trình 12 Phase (Chỉ bắt đầu khi nhận được lệnh phê duyệt)
- **Phase 1:** Infrastructure (`.wslconfig`, `docker-compose`, Postgres, Redis, Docker Socket Proxy, Workspace layout).
- **Phase 2:** Platform Core (FastAPI skeleton, DB Migrations, Audit Log, Project/Task CRUD).
- **Phase 3:** Telegram Bot (`aiogram`, Allowlist security, NLP intent router, File ingestion).
- **Phase 4:** Model Management (`LiteLLM Proxy`, Provider/Model Registry, Dynamic Routing, Cost Tracker).
- **Phase 5:** Agent Runtime (Agent Definition/Instance/Execution, Permission Tiers, Context Isolation).
- **Phase 6:** Workflow Engine (`LangGraph`, Postgres Checkpointer, HITL Approval, Loop Prevention).
- **Phase 7:** BA Team (BA Lead, Requirement/System/Security Analysts, Documentation Agent).
- **Phase 8:** DEV Team (DEV Lead, Architect, Backend/Frontend/DB Agents, Code Reviewer, Git Branching).
- **Phase 9:** TEST Team (QA Lead, Test Designer, API/Unit/Security Testers, Bug Analyst).
- **Phase 10:** Execution Sandbox (Execution Broker, Ephemeral Maven/Node/Pytest containers, Artifact collector).
- **Phase 11:** Observability (Structured logging, `/logs`, `/usage`, `/cost`, optional Prometheus/Grafana profile).
- **Phase 12:** Integration & E2E Testing (Benchmark 16GB RAM với bài toán mẫu Library Management System).

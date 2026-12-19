# AI-Team

<div align="center">

### Đội agent phát triển phần mềm — local-first, có kiểm chứng, hướng nghiên cứu

Điều phối phân tích yêu cầu, triển khai và QA trong một workflow có thể theo dõi.<br>
Ưu tiên **bằng chứng và độ tin cậy**, không phải số lượng agent.

![Python 3.11+](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/API-FastAPI-009688?logo=fastapi&logoColor=white)
![Workflow](https://img.shields.io/badge/Workflow-LangGraph-6B4FBB)
![Status](https://img.shields.io/badge/Status-Research%20Preview-orange)

</div>

> **Tình trạng:** dự án đang phát triển; chưa phải đội full-stack tự vận hành production. Lite mode dùng SQLite và không cần Docker. QA sandbox là tùy chọn, chỉ báo thành công khi có kết quả kiểm thử thực tế.

## Mục lục

- [Tổng quan](#tổng-quan)
- [Kiến trúc](#kiến-trúc)
- [Workflow và chế độ phê duyệt](#workflow-và-chế-độ-phê-duyệt)
- [Cấu trúc repository](#cấu-trúc-repository)
- [Bắt đầu nhanh](#bắt-đầu-nhanh)
- [Các chế độ chạy](#các-chế-độ-chạy)
- [Cấu hình](#cấu-hình)
- [Kiểm thử](#kiểm-thử)
- [Phạm vi và roadmap](#phạm-vi-và-roadmap)
- [An toàn](#an-toàn)

## Tổng quan

AI-Team là workspace nghiên cứu về cách tổ chức nhiều agent để xử lý quy trình phát triển phần mềm. Platform Core cung cấp API và điều phối workflow; Web Command Center và Telegram là các giao diện điều khiển. Các thay đổi được tạo trong workspace dự án và lưu trên Git branch cục bộ.

| Năng lực | Hiện trạng |
|---|---|
| Điều phối BA → DEV → QA | Có; LangGraph với phân loại độ phức tạp để điều chỉnh luồng |
| Chế độ tự chủ | A/B/C với các điểm phê duyệt khác nhau |
| Lite runtime | Một Uvicorn worker; SQLite WAL/NORMAL, không giữ pool kết nối; checkpoint task kết thúc được giải phóng |
| Real-time | SSE đẩy trạng thái task và log thực thi agent tới Web UI |
| Dọn ổ đĩa | Dọn `logs/` và `artifacts/` theo retention; mặc định 7 ngày / tổng 100 MB |
| RAM tham chiếu | 110.2 MiB working set khi idle trong smoke test Windows; chưa phải peak hoặc giới hạn cứng |
| Gọi mô hình | LiteLLM hoặc provider trực tiếp được cấu hình |
| Ghi source nhiều file | Có giới hạn kích thước và kiểm tra đường dẫn |
| QA dựa trên bằng chứng | Lite mặc định chạy static check + pytest trong subprocess cục bộ; Docker runner là tùy chọn |
| Push, merge, deploy tự động | Không; workflow chỉ làm việc với Git cục bộ |

## Kiến trúc

### Thành phần và luồng dữ liệu

```mermaid
flowchart LR
    Human["Người dùng"] --> Web["Web Command Center"]
    Human --> Bot["Telegram bot<br/>(tùy chọn)"]
    Web --> Core["Platform Core<br/>FastAPI"]
    Bot --> Core

    Core --> Flow["Workflow<br/>LangGraph"]
    Flow --> BA["BA"]
    BA --> DEV["DEV"]
    DEV --> QA["QA"]

    Core --> Store["SQLite mặc định<br/>PostgreSQL tùy chọn"]
    Core --> Events["Event bus nội bộ<br/>Redis tùy chọn"]
    Flow --> LLM["Provider trực tiếp<br/>hoặc LiteLLM"]
    DEV --> Workspace["Project workspace<br/>Git branch cục bộ"]
    QA --> LocalQA["Local subprocess<br/>(Lite mặc định)"]
    QA -. "tùy chọn" .-> DockerQA["Docker test runner"]
```

### Các lớp chính

| Lớp | Công nghệ / vị trí | Trách nhiệm |
|---|---|---|
| Giao diện | `applications/web-ui` | Quản lý project/task, theo dõi tiến trình, approvals và workspace |
| API / điều phối | `applications/platform-core/app/api`, `app/workflow` | REST API, workflow BA/DEV/QA và quyền agent |
| Dịch vụ lõi | `applications/platform-core/app/services` | Model gateway, event bus, workspace, Git và execution broker |
| Bot | `applications/telegram-bot` | Giao diện chat tùy chọn, kiểm soát người dùng bằng allowlist |
| Hạ tầng | `infrastructure` | Docker Compose cho PostgreSQL, Redis, MinIO, LiteLLM và proxy sandbox |

## Workflow và chế độ phê duyệt

### Luồng tác vụ

```mermaid
flowchart TD
    Request["Mục tiêu người dùng"] --> Classify["Phân loại độ phức tạp"]
    Classify --> BA["BA: tạo SRS"]
    BA --> GateB{"Mode B/C cần duyệt?"}
    GateB -- "Có" --> ApproveBA["Chờ phê duyệt"]
    GateB -- "Không" --> DEV["DEV: tạo thay đổi"]
    ApproveBA --> DEV
    DEV --> GateC{"Mode C cần duyệt?"}
    GateC -- "Có" --> ApproveDEV["Chờ phê duyệt"]
    GateC -- "Không" --> QA["QA: chạy test nếu đủ điều kiện"]
    ApproveDEV --> QA
    QA --> Result{"Kết quả thực tế"}
    Result -- "FAIL" --> Retry{"Còn lượt sửa?"}
    Retry -- "Có" --> DEV
    Retry -- "Không" --> Report["Báo lỗi"]
    Result -- "PASS" --> ApproveQA{"Mode C?"}
    ApproveQA -- "Có" --> ApproveResult["Chờ duyệt QA"]
    ApproveQA -- "Không" --> Done["Hoàn tất có bằng chứng"]
    Result -- "UNVERIFIED / ERROR" --> Report
    ApproveResult --> Done
```

`PASS` chỉ đến từ test process thực sự. Thiếu Docker, image, test suite, dependency được hỗ trợ hoặc workspace mount hợp lệ sẽ không được coi là pass. Chỉ lỗi test thực tế mới đi vào vòng lặp sửa có giới hạn; `UNVERIFIED` và `ERROR` được báo riêng.

### Autonomy modes

| Mode | Hành vi |
|---|---|
| **A** | Chạy BA → DEV → QA không dừng ở các phê duyệt thông thường |
| **B** | Tạm dừng để người dùng duyệt SRS trước khi triển khai |
| **C** | Tạm dừng tại các ranh giới BA, DEV và QA |

Các mode này không biến push, merge, deploy hoặc thao tác phá hủy thành tự động. AI-Team hiện không tự publish thay đổi lên remote.

## Cấu trúc repository

```text
agent-team/
├── applications/
│   ├── platform-core/
│   │   ├── app/
│   │   │   ├── api/v1/       # REST endpoints
│   │   │   ├── core/         # Settings, security, logging
│   │   │   ├── db/           # SQLAlchemy engine/session
│   │   │   ├── models/       # Database models and enums
│   │   │   ├── services/     # LLM, events, Git, workspace, QA
│   │   │   └── workflow/     # BA → DEV → QA graph and teams
│   │   ├── tests/
│   │   ├── Dockerfile
│   │   └── Dockerfile.test-runner
│   ├── web-ui/               # HTML, CSS, vanilla JavaScript
│   └── telegram-bot/         # aiogram bot and handlers
├── docs/                     # Architecture, daily reports, QA guide
├── infrastructure/
│   ├── docker-compose.yml
│   ├── litellm/
│   └── postgres/
├── workspace/                # Project workspaces (runtime data)
├── artifacts/                # Generated artifacts (runtime data)
├── backups/                  # Placeholder; Lite rollback uses local Git commits
├── .env.example              # Safe configuration template
└── run-local.ps1             # Lightweight Windows launcher
```

Các thư mục runtime được giữ ngoài mã nguồn; `.env`, `data/`, virtual environments và cache bị Git ignore.

## Bắt đầu nhanh

### Yêu cầu

- Windows PowerShell
- Python **3.11 trở lên**
- API key của một provider được hỗ trợ nếu muốn chạy tác vụ có gọi LLM

### Khởi chạy Lite

```powershell
git clone https://github.com/canhhocit/agent-team.git
Set-Location agent-team
Copy-Item .env.example .env
notepad .env
```

Trong `.env`, cấu hình **một** provider: `GROQ_API_KEY`, `GEMINI_API_KEY`, `OPENAI_API_KEY`, hoặc cả `NINEROUTER_API_BASE` và `NINEROUTER_API_KEY`. Thay các token/secret mẫu trước khi sử dụng. Có thể tạo giá trị cho hai khóa bảo mật cục bộ bằng Python:

```powershell
python -c "import base64,secrets; print('INTERNAL_API_TOKEN='+secrets.token_urlsafe(32)); print('FERNET_SECRET_KEY='+base64.urlsafe_b64encode(secrets.token_bytes(32)).decode())"
```

Chép các giá trị được in ra vào `.env`, sau đó chạy:

```powershell
.\run-local.ps1
```

Lần đầu chạy, script ưu tiên `uv` nếu có; nếu không sẽ dùng `pip`. Nó tạo `.venv-lite`, cài core dependencies không lưu cache và chạy **một Uvicorn worker**. Lite dùng SQLite WAL tại `data/aiteam.db`, lưu project dưới `workspace/`, dọn log/artifact cũ theo cấu hình và không khởi động Docker hay các service phụ.

| Điểm truy cập | Địa chỉ |
|---|---|
| Web Command Center | `http://127.0.0.1:8000` |
| OpenAPI / Swagger | `http://127.0.0.1:8000/docs` |
| Health check | `http://127.0.0.1:8000/health` |

Lite trên localhost không hỏi token cho trình duyệt cùng origin. Compose hoặc truy cập không thuộc loopback vẫn cần `INTERNAL_API_TOKEN` trong `.env`.

## Các chế độ chạy

| Chế độ | Dùng khi nào | Thành phần |
|---|---|---|
| **Lite (mặc định)** | Phát triển và dùng cục bộ, tiết kiệm tài nguyên | Platform Core, SQLite, event bus trong tiến trình |
| **Compose** | Cần các dịch vụ hạ tầng riêng | PostgreSQL, Redis, MinIO, LiteLLM, Platform Core và Telegram bot |
| **Sandbox profile** | Muốn cách ly QA trong container | Compose stack cùng Docker socket proxy và image test runner |

Compose stack cần nhiều tài nguyên và không cần thiết cho lần chạy Lite đầu tiên. Lệnh khởi chạy stack đầy đủ:

```powershell
docker compose --env-file .env -f infrastructure/docker-compose.yml up -d --build
```

Lite mặc định dùng `SANDBOX_MODE=local`: static check và `pytest -q --tb=short` chạy trong shared virtualenv với timeout tối đa 60 giây và whitelist biến môi trường. Đây **không phải sandbox**: test code chạy trên host và có thể truy cập tài nguyên máy; chỉ dùng với workspace đáng tin cậy. Muốn cách ly tốt hơn, chọn `SANDBOX_MODE=docker`, bật `SANDBOX_ENABLED=true`, build image Python 3.11 và cấu hình đúng đường dẫn workspace mà Docker daemon nhìn thấy. Xem [hướng dẫn Local QA Runner](docs/local-qa-runner.md).

### Skills, BA clarification và Browser QA

Tab **Skills & MCP** hỗ trợ cài capability theo quy trình Preview → Confirm, bật/tắt Global hoặc theo project và giới hạn role BA/DEV/QA. Starter Catalog cung cấp preset cài nhanh; MCP có thể được kiểm tra kết nối trước khi dùng. Skill chỉ được nạp khi role và ngữ cảnh phù hợp; MCP stdio chỉ chạy on-demand, truyền đúng `env_keys` đã cấu hình và được đóng sau mỗi lượt gọi. BA nhận nội dung Google Docs/Sheets chỉ khi MCP tương ứng được bật cho role BA; nếu tài liệu không thể đọc, trạng thái đó được nêu rõ. Khi BA phát hiện câu hỏi quan trọng, trả lời trong Web UI hoặc dùng Telegram `/clarify <task_id> <câu trả lời>` để tiếp tục workflow.

Tab **Settings** cho phép đổi model theo role, chỉnh giới hạn vận hành và cấu hình env MCP cục bộ; endpoint Settings chỉ nhận kết nối loopback. Secret luôn được che khi hiển thị và giá trị masked/để trống không ghi đè credential hiện tại. Test LLM gửi ping ngắn và không trả nội dung credential. Mỗi task có thể bật **Plan Only** để dừng sau BA với SRS và danh sách file dự kiến; rollback task chỉ tác động commit cục bộ của task khi nhánh sạch. Token/chi phí ước tính xem trong chi tiết task; `MAX_TOKENS_PER_TASK=0` tắt giới hạn, giá trị ví dụ `120000` được đặt trong `.env.example`.

Web UI cũng có prompt templates, PR summary có thể copy và badge usage. Telegram hỗ trợ `/catalog`, kiểm tra MCP và `/rollback <task_id>`. `run-local.ps1` tự mở trình duyệt sau khi health check thành công; dùng `-NoBrowser` để tắt.

Browser QA là tùy chọn: chỉ chạy khi có capability Playwright/Chrome DevTools được bật cho QA và task có thay đổi frontend hoặc tiêu chí UI. Có thể cấu hình `BROWSER_QA_BASE_URL` tới URL loopback đang chạy sẵn; nếu để trống, runner thử khởi động FastAPI cơ bản trên cổng loopback tạm hoặc dùng `BROWSER_QA_START_CMD` (không dùng shell, hỗ trợ `{host}`/`{port}`). Server tạm dùng SQLite trong thư mục tạm và được dừng sau QA. Cần cài sẵn Chrome hoặc Edge theo `BROWSER_QA_BROWSER_CHANNEL`; AI-Team không tải browser. Thiếu browser/MCP hoặc server phù hợp trả `UNVERIFIED`, không báo pass giả.

Lite Python QA chạy `ruff`/`py_compile` và pytest; nếu thấy `package.json`, runner chỉ dùng `node_modules/.bin` và các script lint/test đã có, không tự cài package. Các profile Backend, Frontend/Node, DB Migration và Browser QA được hiển thị tách biệt. Migration check chạy trên SQLite tạm. Khi task chạm cả backend và frontend, hai agent nhận cùng API contract JSON được tạo từ SRS và repo context.

Workflow chạy qua worker pool có giới hạn; task của cùng project được tuần tự hóa để tránh xung đột Git, còn các project khác nhau có thể chạy song song. DEV backend/frontend có thể sinh thay đổi đồng thời trên các DB session riêng, sau đó kiểm tra file trùng và áp dụng patch theo thứ tự.

## Cấu hình

Các giá trị mẫu nằm trong `.env.example`. Không commit `.env` thật.

| Biến | Mục đích | Mặc định / ghi chú |
|---|---|---|
| `DATABASE_URL` | Database của Platform Core | SQLite trong Lite; Compose thiết lập PostgreSQL |
| `REDIS_URL` | Event bus / Redis tùy chọn | Rỗng trong Lite |
| `LITELLM_URL` | LiteLLM proxy nếu sử dụng | Rỗng; có thể gọi provider trực tiếp |
| `GROQ_API_KEY`, `GEMINI_API_KEY`, `OPENAI_API_KEY` | Direct provider | Cấu hình một provider |
| `NINEROUTER_API_BASE`, `NINEROUTER_API_KEY` | Provider tương thích OpenAI | Cần cấu hình cả hai |
| `INTERNAL_API_TOKEN` | Bảo vệ API nội bộ và UI | Thay giá trị mẫu |
| `FERNET_SECRET_KEY` | Mã hóa giá trị cấu hình nhạy cảm | Tạo khóa hợp lệ riêng |
| `TELEGRAM_BOT_TOKEN` | Bật Telegram bot | Không cần cho Lite Web UI |
| `MAX_CONCURRENT_LLM_REQUESTS` | Giới hạn đồng thời để giảm RAM đỉnh | `1` trong `.env.example` |
| `MAX_CONCURRENT_TASKS` | Số workflow worker tối đa; cùng project vẫn tuần tự | `2` |
| `MAX_TOKENS_PER_TASK` | Trần token cho mỗi task; `0` nghĩa là không giới hạn | `120000` trong `.env.example`; có thể đổi tại Settings |
| `LOCAL_EVENT_QUEUE_MAXSIZE` | Số event tối đa giữ cho mỗi SSE client | `100`; event cũ nhất bị bỏ khi đầy |
| `CLEANUP_ENABLED` | Bật dọn `logs/` và `artifacts/` | `true` |
| `CLEANUP_MAX_AGE_DAYS` | Tuổi tối đa của file | `7`; file cũ bị xóa trước |
| `CLEANUP_MAX_SIZE_MB` | Ngân sách tổng cho hai thư mục | `100` MB |
| `CLEANUP_INTERVAL_HOURS` | Chu kỳ dọn tự động | `24` |
| `CLEANUP_ROOT` | Thư mục gốc chứa logs/artifacts | Tự nhận diện; launcher Lite đặt về repository root |
| `SANDBOX_MODE` | Backend QA | `local` trong Lite; đặt `docker` để chọn Docker runner |
| `LOCAL_QA_TIMEOUT_SEC` | Timeout chung cho static check và pytest local | `45`, tối đa `60` giây |
| `SANDBOX_ENABLED` | Cho phép QA gọi Docker runner | `false`; chỉ áp dụng khi `SANDBOX_MODE=docker` |
| `SANDBOX_HOST_WORKSPACE_ROOT` | Workspace path phía Docker daemon | Bắt buộc nếu bật Docker runner |
| `SANDBOX_TIMEOUT_SEC`, `SANDBOX_MEMORY_MB`, `SANDBOX_CPU_COUNT` | Giới hạn runner | Mặc định 300 giây, 768 MiB, 1 CPU |
| `BROWSER_QA_BASE_URL` | URL loopback cho Browser QA khi đã bật MCP QA | Rỗng; nếu cần kiểm tra phải cấu hình URL đang chạy |
| `BROWSER_QA_BROWSER_CHANNEL` | Trình duyệt có sẵn ưu tiên dùng | `chrome` hoặc `msedge` |
| `BROWSER_QA_TIMEOUT_SEC` | Giới hạn thời gian một phiên Browser QA | `45`, tối đa `120` giây |

## Kiểm thử

Cài core ở chế độ development và chạy platform-core tests:

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".\applications\platform-core[dev]"
Push-Location .\applications\platform-core
..\..\.venv\Scripts\python.exe -m pytest -q
Pop-Location
```

`run-local.ps1` cài extra nhẹ `[qa]` vào shared virtualenv. Telegram bot có dependency/test riêng trong `applications/telegram-bot`. Docker QA dùng image đã build sẵn; khi chạy test, runner không tải/cài dependency từ mạng.

## Phạm vi và roadmap

AI-Team đang ở giai đoạn **research preview**. Hiện đã có Lite mode, workflow BA/DEV/QA, ghi source nhiều file có giới hạn và backend QA có kết quả cấu trúc. Những phần sau vẫn cần hoàn thiện:

1. **Kiểm chứng runner trên máy thật:** build image, xác minh bind mount Docker Desktop/Windows và đo RAM, thời gian khởi động, dung lượng.
2. **Vòng lặp trên repository hiện hữu:** agent cần list/read/search/diff có giới hạn trước khi sửa code hiện có.
3. **Độ bền tác vụ:** hủy, phục hồi, lưu attempt/artifact/diff và trạng thái cuối nhất quán.
4. **Vertical slice:** chứng minh một tác vụ FastAPI/SQLite end-to-end trên repo thật, gồm sửa theo test lỗi và báo cáo có bằng chứng.
5. **Đánh giá nghiên cứu:** benchmark single-agent, BA/DEV/QA cố định và routing theo độ phức tạp; đo chất lượng, chi phí, latency, RAM và can thiệp của con người.

Chưa mở rộng nhiều framework, tự động push/merge/deploy hay tăng agent count trước khi có kết quả benchmark chứng minh lợi ích.

## An toàn

- Không commit `.env`, API keys, token hoặc khóa mã hóa. `.env.example` chỉ là template.
- Lite server bind trên `127.0.0.1`; không expose trực tiếp ra Internet.
- Local QA thực thi test code trên host và không phải sandbox; chỉ dùng với workspace đáng tin cậy. Subprocess chỉ nhận biến môi trường allowlist, không truyền API key, và có timeout cứng.
- Docker QA là tùy chọn cách ly riêng: runner không có network, workspace/root filesystem chỉ đọc, có giới hạn tài nguyên và log. Đây là biện pháp giảm rủi ro, không thay thế đánh giá bảo mật cho môi trường production.
- Thay secret mẫu và đọc kỹ cấu hình trước khi chạy Compose hoặc bật Docker socket proxy.

## Tài liệu

- [Local QA Runner](docs/local-qa-runner.md)
- [Thiết kế kiến trúc Phase 0](docs/PHASE0-ARCHITECTURE-DESIGN.md)
- [Tổng quan hệ thống dạng HTML](docs/ai-team-system-overview.html)

## Giấy phép

Repository hiện chưa khai báo giấy phép phân phối. Vui lòng liên hệ chủ dự án trước khi tái phân phối hoặc sử dụng thương mại.

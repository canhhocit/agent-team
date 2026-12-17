# AI-Team

**Nền tảng điều phối agent cho quy trình phát triển phần mềm — local-first, có kiểm chứng và đang được phát triển theo hướng nghiên cứu.**

AI-Team kết nối các bước phân tích yêu cầu, triển khai và kiểm thử trong một workflow có thể theo dõi. Mục tiêu hiện tại không phải tạo thêm agent cho đủ vai trò, mà xây dựng một vòng lặp phát triển nhỏ, an toàn và có bằng chứng đầu ra.

> **Trạng thái:** alpha / research. AI-Team chưa phải đội full-stack tự vận hành production. Runner Docker là tùy chọn và chưa được xác minh trên mọi cấu hình host; các giới hạn hiện tại được nêu ở [Phạm vi hiện tại](#phạm-vi-hiện-tại).

## Năng lực hiện có

- **Workflow BA → DEV → QA** trên FastAPI và LangGraph, có phân loại độ phức tạp để điều chỉnh số bước/agent.
- **Ba chế độ phê duyệt:** A chạy luồng thông thường không dừng chờ duyệt; B dừng ở SRS; C dừng tại các ranh giới BA, DEV và QA.
- **Web Command Center** được phục vụ cùng Platform Core; Telegram bot là giao diện điều khiển tùy chọn.
- **Local-first:** SQLite và event bus trong tiến trình là mặc định. Lite mode không cần PostgreSQL, Redis, MinIO, LiteLLM proxy hay Docker để khởi động.
- **Model gateway** hỗ trợ LiteLLM hoặc gọi trực tiếp nhà cung cấp đã cấu hình; có ghi nhận usage/latency và hỗ trợ giới hạn ngân sách theo cấu hình.
- **Ghi nhiều file có giới hạn**, chặn đường dẫn không hợp lệ và lưu thay đổi trên Git branch cục bộ.
- **QA có bằng chứng:** backend Docker tùy chọn chạy preset pytest Python 3.11. Chỉ kết quả tiến trình kiểm thử mới quyết định `PASS` hoặc `FAIL`; không có runner/test phù hợp thì báo `UNVERIFIED`.

## Kiến trúc

```text
Web Command Center ─┐
                    ├──> FastAPI Platform Core + LangGraph
Telegram bot ───────┘       ├── SQLite + local event bus (Lite)
                            ├── LLM provider hoặc LiteLLM
                            ├── Project workspace + Git branch cục bộ
                            └── Docker QA runner (opt-in)
```

| Thành phần | Vị trí | Vai trò |
|---|---|---|
| Platform Core | `applications/platform-core` | API, workflow, lưu trữ, model gateway và điều phối tác vụ |
| Web UI | `applications/web-ui` | Giao diện quản lý project, task, approval và workspace |
| Telegram bot | `applications/telegram-bot` | Giao diện điều khiển qua Telegram |
| Hạ tầng tùy chọn | `infrastructure` | Compose cho PostgreSQL, Redis, MinIO, LiteLLM và Docker socket proxy |
| Tài liệu | `docs` | Kiến trúc và hướng dẫn vận hành |

## Khởi chạy Lite trên Windows

### Yêu cầu

- Windows PowerShell
- Python **3.11 trở lên**
- API key từ một nhà cung cấp model được hỗ trợ nếu muốn chạy tác vụ có gọi LLM

### Cài đặt và chạy

```powershell
git clone https://github.com/canhhocit/agent-team.git
Set-Location agent-team
Copy-Item .env.example .env
notepad .env
```

Trong `.env`, điền **một** trong các cấu hình provider như `GROQ_API_KEY`, `GEMINI_API_KEY`, `OPENAI_API_KEY`, hoặc `NINEROUTER_API_BASE` cùng `NINEROUTER_API_KEY`. Hãy thay `INTERNAL_API_TOKEN` bằng giá trị riêng, không dùng token mẫu. Không chia sẻ hoặc commit file `.env`.

Sau đó chạy:

```powershell
.\run-local.ps1
```

Lần đầu chạy, script tạo `.venv-lite` và cài Platform Core ở chế độ tối giản. Dữ liệu SQLite được lưu trong `data/aiteam.db`; mặc định không khởi chạy các dịch vụ Docker. Script mở Web Command Center tại `http://127.0.0.1:8000`.

- Web UI: `http://127.0.0.1:8000`
- API docs: `http://127.0.0.1:8000/docs`
- Health check: `http://127.0.0.1:8000/health`

Khi Web UI yêu cầu token, nhập giá trị `INTERNAL_API_TOKEN` trong `.env`.

## Chạy kiểm thử

```powershell
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".\applications\platform-core[dev]"
Push-Location .\applications\platform-core
..\..\.venv\Scripts\python.exe -m pytest -q
Pop-Location
```

Telegram bot có bộ dependency và test riêng trong `applications/telegram-bot`.

## QA trong Docker (tùy chọn)

QA sandbox **tắt mặc định**. Khi không có test hoặc runner phù hợp, hệ thống không giả định thành công mà trả về `UNVERIFIED`. Runner hiện hỗ trợ phạm vi hẹp: dự án Python 3.11 có FastAPI, manifest và pytest tests được nhận diện; không cài dependency từ mạng khi chạy test.

Xem [hướng dẫn Local QA Runner](docs/local-qa-runner.md) để build image, cấu hình `SANDBOX_ENABLED` và `SANDBOX_HOST_WORKSPACE_ROOT`, cũng như khởi chạy Compose profile. Trên Docker Desktop/Windows, cần xác minh đường dẫn workspace mà Docker daemon nhìn thấy trước khi bật runner.

## Phạm vi hiện tại

AI-Team đang phát triển theo từng lát cắt nhỏ. Các giới hạn quan trọng:

- Workflow DEV chưa có vòng lặp công cụ tổng quát để đọc và hiểu đầy đủ repository hiện hữu trước khi sửa; tác vụ vừa/lớn phụ thuộc vào output nhiều file theo định dạng quy ước.
- QA Docker đã có backend và kiểm thử mô phỏng, nhưng smoke test thực tế cùng xác minh bind mount trên Docker Desktop/Windows vẫn cần thực hiện.
- Hủy/khôi phục tác vụ bền vững, báo cáo diff/artifact xuyên suốt và đo RAM/độ trễ thực tế chưa hoàn chỉnh.
- Chưa có benchmark phiên bản hóa để kết luận cấu hình agent/model nào tối ưu.
- Workflow tạo Git branch và commit **cục bộ**; không tự push, merge hay deploy.

Các ưu tiên nghiên cứu tiếp theo là hoàn thiện thao tác đọc/list/search/diff có giới hạn, chứng minh một vertical slice end-to-end trên repo thật, cải thiện phục hồi workflow và đo chất lượng cùng chi phí trên benchmark lặp lại.

## Cấu hình và an toàn

- `.env` chứa thông tin nhạy cảm và được Git ignore. Chỉ đưa secret vào máy tin cậy; không commit secret hoặc token mẫu.
- Lite server bind trên loopback (`127.0.0.1`); không mở trực tiếp ra Internet.
- Không chạy code do model tạo trực tiếp trên host. Docker QA là opt-in; thiếu Docker hoặc preflight không đạt phải được xem là chưa xác minh.
- Không bật sandbox trước khi đọc cấu hình và xác nhận workspace mount đúng theo [hướng dẫn runner](docs/local-qa-runner.md).

## Giấy phép

Chưa khai báo giấy phép phân phối trong repository. Hãy liên hệ chủ dự án trước khi tái phân phối hoặc sử dụng thương mại.

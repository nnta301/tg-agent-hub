# tg-agent-hub

Trung tâm điều phối đa AI Agent qua Telegram, liên kết iPhone với các CLI Agent chạy trên máy tính (`agy`, `claude`, `codex`...) để quản lý lịch đi học, đi làm, **lịch thi mới**, điều chỉnh thời gian biểu linh hoạt, lập kế hoạch ôn tập, phản biện đa agent (`/debate`) và brainstorm ý tưởng repo mới.

> **Trạng thái:** Đã hoàn thiện **Giai đoạn 1, 2, 3 và 4** (stdin stream-json không giới hạn 32 KB Windows, chọn model/effort linh hoạt, `/debate` 2–3 vòng read-only, `/restart` an toàn có `--check`, nhận hình ảnh/Voice Note/tài liệu `.pdf`/`.docx`/code, lịch tự động có gửi bù, log tự che token, và công cụ Google Calendar dùng chung `scripts/gcal.cmd`).

---

## 1. Kiến trúc hệ thống (3 tầng tách biệt)

```mermaid
flowchart TD
    Phone["iPhone (Telegram App / Topics)"] <-->|Long Polling + Retry| Bot["Tầng 1: Telegram Bot & Router\n(Auth, Debounce, Queue, Models, Debate, Scheduler)"]

    Bot -->|On-demand streaming stdin| Agy["adapters/agy.py (Antigravity CLI)"]
    Bot -->|On-demand streaming stdin| Claude["adapters/claude.py (Claude Code)"]
    Bot -->|On-demand stdin| Codex["adapters/codex.py (Codex CLI)"]

    Agy <--> Workspace["Tầng 3: Shared Workspace\n(projects.md, schedule/, study/, ideas/, .contexts/, .history/, .files/)"]
    Claude <--> Workspace
    Codex <--> Workspace

    Agy <--> GCal["Google Calendar\n(Plugin gcalendar & scripts/gcal.cmd)"]
    Claude <--> GCal
    Codex <--> GCal
```

---

## 2. Cấu trúc thư mục

```text
tg-agent-hub/
├── bot/
│   ├── __init__.py
│   ├── attachments.py       # Chuẩn hóa ảnh, voice, tài liệu (.pdf/.docx/.txt/code) & trích .docx
│   ├── config.py            # Đọc cấu hình từ .env
│   ├── context_store.py     # Ngữ cảnh ngắn hạn (cắt đầu+đuôi), history 30 ngày & state.json nguyên tử
│   ├── debate.py            # Điều phối /debate 2–3 vòng song song read-only & xuất toàn văn .txt
│   ├── delivery.py          # Retry backoff 5 lần, cắt Markdown/code fence an toàn, gộp lỗi mạng
│   ├── hub.py               # TelegramAgentHub: lệnh, hàng đợi media/text, nút xác nhận & /restart
│   ├── jobs.py              # Bản tin sáng/tối & báo cáo rà soát tuần
│   ├── logging_setup.py     # RedactingFormatter tự che token trên mọi handler & traceback
│   ├── main.py              # Entrypoint (`python -m bot.main`, `--check`, self-restart tách nền)
│   ├── models.py            # Alias model/effort (`@agy:neon`, `@claude:opus-high`, `/model`)
│   ├── queue.py             # Debounce & hàng đợi tuần tự (hủy được cả tác vụ chờ lock)
│   ├── router.py            # Phân luồng tiền tố `@agent[:model]` & agent mặc định
│   ├── scheduler.py         # Vòng kiểm tra đồng hồ thực 30s + gửi bù sau khi máy ngủ
│   └── utils.py             # Lọc ANSI, cắt Markdown theo UTF-16, chuyển HTML, tiêm múi giờ
├── adapters/
│   ├── __init__.py          # Registry khởi tạo các adapter
│   ├── base.py              # Lớp cơ sở gọi subprocess + vòng đọc stream + idle_timeout + kill tree
│   ├── agy.py               # Adapter Antigravity CLI (`--input-format stream-json`, `--mode=plan`)
│   ├── claude.py            # Adapter Claude Code (`--output-format stream-json --verbose`, `--effort`)
│   └── codex.py             # Adapter Codex CLI (`exec -`, `-m`, `--sandbox read-only`)
├── scripts/
│   ├── gcal.py / gcal.cmd   # Wrapper Google Calendar dùng chung an toàn (không delete/attendee, +07:00)
│   ├── start_bot.ps1        # Khởi chạy bot chạy ngầm
│   ├── restart_bot.ps1      # Script cứu hộ khởi động lại tại máy (có `-WaitPid`)
│   ├── install_startup.ps1  # Tự khởi động cùng Windows
│   └── uninstall_startup.ps1
├── workspace/
│   ├── AGENTS.md            # Quy tắc làm việc chung cho mọi AI agent
│   ├── projects.md          # Bản đồ đường dẫn các dự án & web ôn thi trên máy
│   ├── schedule/            # routine.md, rules.md, tasks.md, exams.md
│   ├── study/               # plan.md
│   ├── ideas/               # Nơi lưu bản ý tưởng repo mới
│   ├── .contexts/           # Ngữ cảnh ngắn hạn, state.json & debates/ (gitignored)
│   ├── .history/            # Nhật ký hội thoại & lỗi 30 ngày (gitignored)
│   ├── .files/              # Tệp tài liệu giữ 24h (gitignored)
│   ├── .images/             # Ảnh tạm tự xóa ngay (gitignored)
│   └── .voice/              # Voice tạm tự xóa ngay (gitignored)
├── tests/
│   └── test_core.py         # Unit test toàn diện
├── .env.example
├── .gitignore
├── requirements.txt
└── README.md
```

---

## 3. Các lệnh điều khiển trên Telegram

- `/start`, `/help` — Xem hướng dẫn sử dụng.
- `/today` — Xem lịch hôm nay (Google Calendar + `workspace/`).
- `/week` — Tổng hợp lịch 7 ngày tới, lịch thi sắp tới & việc ưu tiên cao.
- `/debate [x3] [--a agy:neon] [--b claude:opus-high] <chủ đề>` — Phản biện 2–3 vòng song song (read-only) giữa 2 agent, trả bản chốt (kèm mục điểm còn bất đồng) + đính kèm file `.txt` toàn văn.
- `/model` (`/model <agent> <alias>`, `/model reset`) — Xem hoặc đổi model/effort mặc định theo từng agent trong chat/topic.
- `/review` — Chạy ngay báo cáo rà soát & đề xuất nâng cấp tuần.
- `/schedule` (`/schedule on`, `/schedule off`) — Xem và bật/tắt lịch tự động (có gửi bù khi máy bật muộn, giữ trạng thái qua restart).
- `/use <agent>` — Đổi agent mặc định (`agy`, `claude`, `codex`).
- `/status` (hoặc `/agents`) — Xem phiên bản commit, thời gian chạy, trạng thái agent/model và lần chạy job gần nhất.
- `/restart` (`/restart now`) — Tự kiểm tra code (`--check`), chốt offset Telegram rồi khởi động lại bot an toàn và báo khi lên lại.
- `/new` — Xóa ngữ cảnh ngắn hạn của chat/topic hiện tại.
- `/cancel` — Hủy tác vụ đang chờ, đang chạy hoặc phiên `/debate` song song.
- `@agy:neon-high ...`, `@claude:opus-high ...`, `@codex ...` — Gọi đích danh agent & model/effort cho riêng 1 tin nhắn.
- **Đính kèm hỗ trợ:** Voice Note (chạy qua hàng đợi, không khóa `/cancel`), hình ảnh (photo/file gốc/album), và tài liệu (`.pdf`, `.docx` tự trích `.txt`, `.txt`, `.md`, `.json`, `.csv`, `.py`, `.js`, `.ts`, `.tex`, `.log`, `.yaml`, `.yml` — giữ 24h để hỏi tiếp).

---

## 4. Hướng dẫn cài đặt, chạy & Google Calendar dùng chung

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
Copy-Item .env.example .env
# Điền TELEGRAM_BOT_TOKEN và ALLOWED_USER_IDS trong .env

# Kiểm tra cấu hình & cú pháp không khởi chạy polling
.venv\Scripts\python -m bot.main --check

# Chạy trực tiếp hoặc chạy ngầm cùng Windows
.venv\Scripts\python -m bot.main
.\scripts\start_bot.ps1
.\scripts\install_startup.ps1
```

### Dùng chung Google Calendar cho `@claude` và `@codex` (Giai đoạn 3)
1. Chạy 1 lần trên máy: `gcalendar auth login` (đăng nhập tài khoản Google Calendar `<email-của-bạn>`).
2. Kiểm tra khói trước khi bật quyền ghi:
   ```powershell
   .\scripts\gcal.cmd events --date 2027-01-06
   ```
3. Thêm `PowerShell(*gcal.cmd*),PowerShell(*gcal.py*),Bash(*gcal.py*)` vào `CLAUDE_ALLOWED_TOOLS` trong `.env`. Wrapper `scripts/gcal.py` khóa cứng không có `delete` và `--attendee`, bắt buộc định dạng RFC3339 `+07:00`.

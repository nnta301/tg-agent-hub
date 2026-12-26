# tg-agent-hub

Trung tâm điều phối đa AI Agent qua Telegram, liên kết iPhone với các CLI Agent chạy trên máy tính (`agy`, `claude`, `codex`...) để quản lý lịch đi học, đi làm, **lịch thi mới**, điều chỉnh thời gian biểu linh hoạt, lập kế hoạch ôn tập và brainstorm ý tưởng repo mới.

> **Trạng thái:** Đã hoàn thiện **Giai đoạn 1, 2 và 4** (HTML đẹp trên iPhone, Voice Note, nhắc lịch chủ động sáng–tối, chạy ngầm cùng Windows).

---

## 1. Kiến trúc hệ thống (3 tầng tách biệt)

```mermaid
flowchart TD
    Phone["iPhone (Telegram App / Topics)"] <-->|Long Polling| Bot["Tầng 1: Telegram Bot & Router\n(Auth, Debounce, Queue, Commands)"]

    Bot -->|On-demand subprocess| Agy["adapters/agy.py (Antigravity CLI)"]
    Bot -->|On-demand subprocess| Claude["adapters/claude.py (Claude Code)"]
    Bot -->|On-demand subprocess| Codex["adapters/codex.py (Codex CLI)"]

    Agy <--> Workspace["Tầng 3: Shared Workspace\n(schedule/, study/, ideas/, .contexts/)"]
    Claude <--> Workspace
    Codex <--> Workspace

    Agy <--> GCal["Google Calendar\n(Đồng bộ về iPhone - Giai đoạn 2)"]
    Claude -.-> GCal
    Codex -.-> GCal
```

### Vai trò từng tầng

1. **Tầng 1 — Giao tiếp & Điều phối (Telegram Bot + Router)**
   - Dùng cơ chế **Long Polling** của Telegram: máy tính chủ động kéo tin nhắn mới, không cần mở port, không cần tên miền/HTTPS.
   - Khóa cứng `user_id` Telegram được phép sử dụng.
   - Gom các tin nhắn liên tiếp trong 2.5 giây (**debounce**) trước khi gửi đi xử lý.
   - Quản lý hàng đợi tuần tự theo `(chat_id, thread_id)` (`asyncio.Lock`) để tránh chạy song song gây xung đột dữ liệu.
   - Hỗ trợ tách ngữ cảnh riêng theo **Telegram Forum Topics** (ví dụ: `#Lịch-Hằng-Ngày`, `#Ôn-Tập`, `#Ý-Tưởng-Repo`) hoặc dùng trực tiếp trong chat đơn.
   - Tách riêng các lệnh điều khiển nhanh khỏi AI: `/use <agent>`, `@agent <yêu cầu>`, `/new`, `/status` (`/agents`), `/cancel`.

2. **Tầng 2 — Agent Adapters (On-demand CLI)**
   - Mỗi CLI Agent là một file adapter độc lập (`agy`, `claude`, `codex`).
   - Agent chỉ được khởi chạy đúng lúc có yêu cầu rồi tự kết thúc (**on-demand**), giúp các agent không được gọi tốn **0% RAM/CPU và 0% quota**.
   - Hỗ trợ cả hai cách chọn agent:
     - Đặt mặc định: `/use agy`, `/use claude`, `/use codex`.
     - Gọi đích danh cho một tin nhắn lẻ: `@agy ...`, `@claude ...`, `@codex ...`.

3. **Tầng 3 — Bộ nhớ & Công cụ dùng chung (Agent-agnostic)**
   - Lưu toàn bộ lịch cố định, lịch thi, quy tắc ưu tiên, danh sách tác vụ, kế hoạch ôn tập và ý tưởng repo trong các file Markdown trung lập để đổi agent không bị mất dữ liệu hay đứt mạch công việc.
   - Tách rõ thư mục theo mục đích:
     - `workspace/schedule/` — lịch cố định, lịch thi/deadline, quy tắc cá nhân, tác vụ.
     - `workspace/study/` — kế hoạch ôn tập bám theo khung giờ rảnh thực tế.
     - `workspace/ideas/` — các bản brainstorm & thiết kế repo mới.
   - **Quy tắc "Tư vấn trước, ghi lịch sau" (Human-in-the-Loop):**
     - Hỏi ý tưởng, lập kế hoạch ôn tập nháp hoặc xáo trộn nhiều khung giờ sẽ được **đề xuất trước**, chờ bạn xác nhận rồi mới ghi đè vào lịch chính.
     - Khi phát sinh lịch thi mới hoặc chỉnh sửa thời gian biểu, agent kiểm tra xung đột với `routine.md` & `exams.md` trước khi cập nhật.

---

## 2. Cấu trúc thư mục

```text
tg-agent-hub/
├── bot/
│   ├── __init__.py
│   ├── config.py            # Đọc cấu hình từ .env
│   ├── context_store.py     # Lưu ngữ cảnh ngắn hạn theo chat/topic & agent mặc định
│   ├── main.py              # Khởi chạy Telegram Bot & xử lý tín hiệu tắt
│   ├── queue.py             # Debounce & hàng đợi tuần tự theo (chat_id, thread_id)
│   ├── router.py            # Phân luồng tiền tố @agent & agent mặc định
│   └── utils.py             # Lọc mã ANSI, cắt tin nhắn > 4.096 ký tự, tiêm múi giờ
├── adapters/
│   ├── __init__.py          # Registry khởi tạo các adapter
│   ├── base.py              # Lớp cơ sở gọi subprocess an toàn (stdin UTF-8, không shell=True)
│   ├── agy.py               # Adapter gọi Antigravity CLI (agy)
│   ├── claude.py            # Adapter gọi Claude Code
│   └── codex.py             # Adapter gọi Codex CLI
├── workspace/
│   ├── AGENTS.md            # Quy tắc làm việc chung cho mọi AI agent
│   ├── schedule/
│   │   ├── routine.md       # Lịch cố định (đi học, đi làm, thói quen)
│   │   ├── rules.md         # Quy tắc sắp xếp & ưu tiên cá nhân
│   │   ├── tasks.md         # Danh sách tác vụ đang chờ xử lý
│   │   └── exams.md         # Lịch thi & deadline quan trọng
│   ├── study/
│   │   └── plan.md          # Kế hoạch ôn tập gắn với lịch rảnh thực tế
│   └── ideas/
│       └── README.md        # Nơi lưu các bản ý tưởng repo mới
├── tests/
│   └── test_core.py         # Unit test cho các module cốt lõi
├── .env.example             # Mẫu biến môi trường
├── .gitignore
├── requirements.txt
└── README.md
```

---

## 3. Hướng dẫn cài đặt & chạy nhanh

### Bước 1: Tạo môi trường ảo và cài package

```powershell
python -m venv .venv
.venv\Scripts\python -m pip install -r requirements.txt
```

### Bước 2: Tạo file `.env`

Sao chép `.env.example` thành `.env` rồi điền ít nhất 2 biến bắt buộc:

```powershell
Copy-Item .env.example .env
```

- `TELEGRAM_BOT_TOKEN`: lấy từ `@BotFather` trên Telegram.
- `ALLOWED_USER_IDS`: ID số Telegram của bạn (lấy từ `@userinfobot`, có thể nhiều ID cách nhau bởi dấu phẩy).
- `DEFAULT_AGENT`: chọn `agy`, `claude` hoặc `codex`.

> **Lưu ý về CLI agent trên máy:**
> - **Claude Code (`claude`)** đã có sẵn trên máy nếu bạn đã cài npm global.
> - **Antigravity CLI (`agy`)**: nếu muốn dùng `@agy` hoặc `DEFAULT_AGENT=agy`, hãy đảm bảo lệnh `agy` đã có trong `PATH` (hoặc điền đường dẫn đầy đủ vào `AGY_BIN` trong `.env`).

### Bước 3: Chạy bot

```powershell
.venv\Scripts\python -m bot.main
```

### Các lệnh điều khiển trên Telegram

- `/start`, `/help` — Xem hướng dẫn sử dụng.
- `/today` — Xem lịch hôm nay (kết hợp Google Calendar + `workspace/`).
- `/week` — Tổng hợp lịch 7 ngày tới, lịch thi sắp tới & việc ưu tiên cao.
- `/review` — Chạy ngay báo cáo rà soát & đề xuất nâng cấp tuần (bằng `@agy` với model `WEEKLY_REVIEW_MODEL`).
- `/schedule` (`/schedule on`, `/schedule off`) — Xem và bật/tắt lịch tự động (sáng, tối và rà soát Chủ nhật 21:00).
- `/use <agent>` — Đổi agent mặc định cho chat/topic hiện tại (`agy`, `claude`, `codex`).
- `/status` (hoặc `/agents`) — Kiểm tra agent nào đang sẵn sàng trên máy và agent đang chọn.
- `/new` — Xóa ngữ cảnh ngắn hạn của chat/topic hiện tại (không ảnh hưởng file trong `workspace/`).
- `/cancel` — Hủy tác vụ đang chờ hoặc tiến trình agent đang chạy.
- `@agy ...`, `@claude ...`, `@codex ...` — Gọi đích danh 1 agent cho riêng tin nhắn đó.
- **Voice Note:** Gửi trực tiếp tin nhắn thoại (giọng nói) trên Telegram — `@agy` sẽ tự nghe, nhắc lại ngắn gọn điều nghe được và cập nhật lịch/tác vụ.

### Chạy ngầm & tự khởi động cùng Windows

```powershell
# Chạy ngầm ngay bây giờ (không mở cửa sổ terminal, log ghi tại logs/bot.log)
.\scripts\start_bot.ps1

# Cài tự khởi động cùng Windows (tạo shortcut trong Startup, không cần Admin)
.\scripts\install_startup.ps1

# Gỡ tự khởi động & dừng bot chạy ngầm
.\scripts\uninstall_startup.ps1
```

### Đồng bộ Google Calendar lên ứng dụng Lịch mặc định của iPhone

1. Trên iPhone, mở **Cài đặt (Settings)** → **Ứng dụng (Apps)** → **Lịch (Calendar)** → **Tài khoản (Calendar Accounts)** → **Thêm tài khoản (Add Account)** → chọn **Google**.
2. Đăng nhập đúng tài khoản Google đã kết nối với plugin `gcalendar` trong Antigravity.
3. Bật công tắc **Lịch (Calendars)** → mọi sự kiện `@agy` tạo/cập nhật qua Telegram sẽ tự hiện lên ứng dụng Lịch mặc định và widget của iPhone.

---

## 4. Lộ trình triển khai (Roadmap)

- **Giai đoạn 1 — MVP (Hoàn thành):**
  Telegram Bot (Long Polling, whitelist, debounce, queue, tách ngữ cảnh theo Topic) + Router + Adapters (`agy`, `claude`, `codex`) + bộ file lịch/ôn tập/ý tưởng cục bộ trong `workspace/`.
- **Giai đoạn 2 — Đồng bộ iPhone (Hoàn thành):**
  Kết nối plugin `gcalendar` (`AGY_MODE=auto`) để `@agy` đọc/ghi lịch thật trên Google Calendar, thêm nút bấm xác nhận 2 bước (Inline Keyboard khi agent trả về `[NEED_CONFIRM]`) và 2 lệnh nhanh `/today`, `/week`.
- **Giai đoạn 3 — Công cụ Google Calendar dùng chung:**
  Dựng Google Calendar MCP Server hoặc CLI script dùng chung để cả `agy`, `claude`, `codex` đều thao tác đồng nhất trên lịch.
- **Giai đoạn 4 — Tiện ích nâng cao (Hoàn thành):**
  Định dạng HTML đẹp trên Telegram (tự bỏ link `file:///`, fallback plain text khi lỗi), hỗ trợ tin nhắn thoại Voice Note qua `@agy`, nhắc lịch & tổng kết chủ động sáng–tối (`/schedule`), log xoay vòng (`logs/bot.log`) và bộ script chạy ngầm tự khởi động cùng Windows (`scripts/`).

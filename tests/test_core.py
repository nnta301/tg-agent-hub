from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path

import pytest

from adapters.agy import AgyAdapter, parse_agy_stream_event
from bot.context_store import ContextStore
from bot.queue import ChatQueueManager
from bot.router import parse_agent_prefix
from bot.scheduler import DailyScheduler, parse_hhmm, parse_weekday, seconds_until_next
from bot.utils import (
    build_prompt,
    extract_confirm_marker,
    markdown_to_telegram_html,
    split_telegram_message,
    strip_ansi,
)


def test_strip_ansi_removes_codes_and_normalizes_newlines() -> None:
    raw = "\x1b[32mOK\x1b[0m\r\nLine 2\rLine 3  "
    assert strip_ansi(raw) == "OK\nLine 2\nLine 3"


def test_split_telegram_message_short_text() -> None:
    assert split_telegram_message("hello", max_len=100) == ["hello"]


def test_split_telegram_message_respects_max_len() -> None:
    text = "\n\n".join(f"Paragraph {i} " + ("x" * 60) for i in range(10))
    chunks = split_telegram_message(text, max_len=200)
    assert len(chunks) > 1
    assert all(len(c) <= 200 for c in chunks)
    assert "Paragraph 0" in chunks[0]
    assert "Paragraph 9" in chunks[-1]


def test_parse_agent_prefix_known_and_unknown() -> None:
    available = ["agy", "claude", "codex"]

    agent, msg = parse_agent_prefix("@claude sắp xếp lại lịch tuần này", available, "agy")
    assert agent == "claude"
    assert msg == "sắp xếp lại lịch tuần này"

    agent, msg = parse_agent_prefix("@AGY thêm lịch thi thứ 6", available, "claude")
    assert agent == "agy"
    assert msg == "thêm lịch thi thứ 6"

    agent, msg = parse_agent_prefix("@unknown nội dung thường", available, "agy")
    assert agent == "agy"
    assert msg == "@unknown nội dung thường"

    agent, msg = parse_agent_prefix("cập nhật việc cần làm", available, "codex")
    assert agent == "codex"
    assert msg == "cập nhật việc cần làm"


def test_build_prompt_includes_vietnam_timezone_and_context() -> None:
    # 2026-12-22 09:30 UTC == 2026-12-22 16:30 UTC+07:00 (Thứ Ba)
    fixed_utc = datetime(2026, 12, 22, 9, 30, tzinfo=timezone.utc)
    prompt = build_prompt(
        user_message="Thứ 6 có lịch thi Toán",
        recent_context="### [2026-12-22 16:00 | @agy]\n- **User:** Xem lịch tuần",
        tz_name="Asia/Ho_Chi_Minh",
        topic_name="Lịch-Hằng-Ngày",
        now=fixed_utc,
    )
    assert "Thứ Ba, 2026-12-22 16:30" in prompt
    assert "UTC+07:00" in prompt
    assert "Lịch-Hằng-Ngày" in prompt
    assert "Xem lịch tuần" in prompt
    assert "Thứ 6 có lịch thi Toán" in prompt


def test_context_store_turns_limit_clear_and_default_agent(tmp_path: Path) -> None:
    store = ContextStore(tmp_path, max_turns=2)
    key = ContextStore.make_key(12345, thread_id=99)

    assert store.get_default_agent(key, "agy") == "agy"
    store.set_default_agent(key, "claude")
    assert store.get_default_agent(key, "agy") == "claude"

    store.append_turn(key, "agy", "msg 1", "reply 1", timestamp="2026-12-22 10:00")
    store.append_turn(key, "claude", "msg 2", "reply 2", timestamp="2026-12-22 10:05")
    store.append_turn(key, "codex", "msg 3", "reply 3", timestamp="2026-12-22 10:10")

    content = store.read_context(key)
    assert "msg 1" not in content
    assert "msg 2" in content
    assert "msg 3" in content

    store.clear_context(key)
    assert store.read_context(key) == ""


@pytest.mark.asyncio
async def test_queue_debounces_rapid_messages() -> None:
    received: list[tuple[str, list[str]]] = []

    async def handler(key: str, messages: list[str]) -> None:
        received.append((key, messages))

    queue = ChatQueueManager(debounce_seconds=0.05, handler=handler)
    queue.enqueue("chat_1", "Tin 1")
    await asyncio.sleep(0.01)
    queue.enqueue("chat_1", "Tin 2")
    await asyncio.sleep(0.15)

    assert received == [("chat_1", ["Tin 1", "Tin 2"])]
    await queue.shutdown()


@pytest.mark.asyncio
async def test_queue_serializes_batches_for_same_key() -> None:
    events: list[str] = []

    async def handler(key: str, messages: list[str]) -> None:
        label = messages[0]
        events.append(f"start:{label}")
        await asyncio.sleep(0.08)
        events.append(f"end:{label}")

    queue = ChatQueueManager(debounce_seconds=0.02, handler=handler)
    queue.enqueue("chat_1", "A")
    await asyncio.sleep(0.05)  # batch A starts running
    queue.enqueue("chat_1", "B")
    await asyncio.sleep(0.20)  # wait for both to finish

    assert events == ["start:A", "end:A", "start:B", "end:B"]
    await queue.shutdown()


def test_extract_confirm_marker() -> None:
    cleaned, needs_confirm = extract_confirm_marker(
        "Đề xuất dời lịch học sang tối mai.\n\n[NEED_CONFIRM]"
    )
    assert needs_confirm is True
    assert cleaned == "Đề xuất dời lịch học sang tối mai."

    cleaned_ci, needs_ci = extract_confirm_marker("Phương án mới:\n  [need_confirm]  ")
    assert needs_ci is True
    assert cleaned_ci == "Phương án mới:"

    cleaned_no, needs_no = extract_confirm_marker("Đã thêm xong tác vụ mới.")
    assert needs_no is False
    assert cleaned_no == "Đã thêm xong tác vụ mới."


def test_agy_adapter_build_args_mode_and_model() -> None:
    adapter = AgyAdapter(
        binary="agy",
        model="flash",
        mode="auto",
        allow_commands=("gcalendar",),
    )
    assert adapter.pass_prompt_via_stdin is False
    args = adapter.build_args("Xin chào")
    assert args[:6] == [
        "--output-format",
        "stream-json",
        "--mode=auto",
        "--model",
        "flash",
        "--settings",
    ]
    assert '"command(gcalendar)"' in args[6]
    assert args[7] == "-p=Xin chào"

    skip_adapter = AgyAdapter(
        binary="agy",
        mode="auto",
        allow_commands=("gcalendar",),
        skip_permissions=True,
    )
    assert skip_adapter.build_args("Test") == [
        "--output-format",
        "stream-json",
        "--mode=auto",
        "--dangerously-skip-permissions",
        "-p=Test",
    ]


def test_parse_agy_stream_events() -> None:
    import json

    s, d, r = parse_agy_stream_event(json.dumps({"event": "init"}))
    assert s == "🔗 Đã kết nối @agy — đang suy nghĩ..."
    assert d is None and r is None

    read_evt = json.dumps(
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool",
                "state": "ACTIVE",
                "tool_name": "read_file",
                "tool_info": {"parameters": {"Path": "C:/repo/workspace/schedule/exams.md"}},
            },
        }
    )
    s, d, r = parse_agy_stream_event(read_evt)
    assert s == "📖 Đang đọc: exams.md"
    assert d is None and r is None

    gcal_evt = json.dumps(
        {
            "event": "step_update",
            "step_update": {
                "step_type": "tool",
                "state": "ACTIVE",
                "tool_name": "run_command",
                "tool_info": {"parameters": {"CommandLine": "gcalendar readonly today --json"}},
            },
        }
    )
    s, _, _ = parse_agy_stream_event(gcal_evt)
    assert s == "📅 Đang gọi Google Calendar (readonly today)..."

    done_evt = json.dumps(
        {
            "event": "step_update",
            "step_update": {"step_type": "tool", "state": "DONE"},
        }
    )
    s, _, _ = parse_agy_stream_event(done_evt)
    assert s == "🧠 Đang suy nghĩ bước tiếp theo..."

    delta_evt = json.dumps(
        {
            "event": "step_update",
            "step_update": {"step_type": "agent_response", "text_delta": "Xin chào"},
        }
    )
    s, d, r = parse_agy_stream_event(delta_evt)
    assert s == "✍️ Đang soạn câu trả lời..."
    assert d == "Xin chào" and r is None

    res_evt = json.dumps(
        {"event": "result", "result": {"status": "SUCCESS", "response": "Hoàn tất"}}
    )
    s, d, r = parse_agy_stream_event(res_evt)
    assert s is None and d is None and r == "Hoàn tất"

    assert parse_agy_stream_event("not json") == (None, None, None)


def test_markdown_to_telegram_html() -> None:
    sample = (
        "### Lịch hôm nay\n"
        "- **17:30 – 19:00** *(đang diễn ra)*: xem [routine.md](file:///C:/tmp/routine.md)\n"
        "- Dùng lệnh `/today` & tránh thẻ <script>\n"
        "- Mở [Google](https://google.com)\n"
        "```python\nprint(1 < 2)\n```"
    )
    rendered = markdown_to_telegram_html(sample)
    assert "<b>Lịch hôm nay</b>" in rendered
    assert "<b>17:30 – 19:00</b>" in rendered
    assert "<i>(đang diễn ra)</i>" in rendered
    assert "<code>routine.md</code>" in rendered
    assert "file:///" not in rendered
    assert "<code>/today</code>" in rendered
    assert "&lt;script&gt;" in rendered
    assert '<a href="https://google.com">Google</a>' in rendered
    assert "<pre><code>print(1 &lt; 2)</code></pre>" in rendered


def test_parse_hhmm_and_seconds_until_next() -> None:
    assert parse_hhmm("07:00") == (7, 0)
    assert parse_hhmm("21:30") == (21, 30)
    assert parse_hhmm("24:00") is None
    assert parse_hhmm("abc") is None
    assert parse_hhmm("") is None

    # 2026-12-22 00:00 UTC == 2026-12-22 07:00 +07:00
    before = datetime(2026, 12, 22, 0, 0, tzinfo=timezone.utc)
    # 07:30 local is 30 minutes away (1800s)
    assert seconds_until_next(7, 30, "Asia/Ho_Chi_Minh", now=before) == pytest.approx(1800.0)
    # 07:00 local is already reached -> next day (86400s)
    assert seconds_until_next(7, 0, "Asia/Ho_Chi_Minh", now=before) == pytest.approx(86400.0)


@pytest.mark.asyncio
async def test_base_adapter_zero_timeout_means_unlimited(tmp_path: Path) -> None:
    import sys

    from adapters.base import BaseAgentAdapter

    class _EchoAdapter(BaseAgentAdapter):
        name = "echo"

        def build_args(self, prompt: str = "") -> list[str]:
            return ["-c", "import sys, time; time.sleep(0.05); print(sys.stdin.read().strip())"]

    adapter = _EchoAdapter(binary=sys.executable)
    result = await adapter.run("Xin chào Claude", workspace_dir=tmp_path, timeout=0)
    assert result.success is True
    assert result.timed_out is False
    assert result.output == "Xin chào Claude"


def test_claude_adapter_strips_claudecode_env(monkeypatch: pytest.MonkeyPatch) -> None:
    from adapters.claude import ClaudeAdapter

    adapter = ClaudeAdapter(binary="claude")
    monkeypatch.delenv("CLAUDECODE", raising=False)
    assert adapter.build_env() is None

    monkeypatch.setenv("CLAUDECODE", "1")
    env = adapter.build_env()
    assert env is not None
    assert "CLAUDECODE" not in env


def test_claude_adapter_build_args_add_dirs_and_allowed_tools() -> None:
    from adapters.claude import ClaudeAdapter

    adapter = ClaudeAdapter(
        binary="claude",
        model="opus",
        add_dirs=(r"D:\OneDrive\Documents",),
        allowed_tools=("PowerShell(node *)", "Bash(node *)"),
    )
    assert adapter.build_args() == [
        "-p",
        "--output-format",
        "text",
        "--permission-mode",
        "acceptEdits",
        "--model",
        "opus",
        "--add-dir",
        r"D:\OneDrive\Documents",
        "--allowedTools",
        "PowerShell(node *)",
        "Bash(node *)",
    ]


def test_parse_weekday_and_weekly_seconds_until_next() -> None:
    assert parse_weekday("sun") == 6
    assert parse_weekday("Sunday") == 6
    assert parse_weekday("CN") == 6
    assert parse_weekday("Chủ nhật") == 6
    assert parse_weekday("mon") == 0
    assert parse_weekday("t2") == 0
    assert parse_weekday(6) == 6
    assert parse_weekday(7) is None
    assert parse_weekday("nope") is None

    # Saturday 2026-12-26 19:00 +07:00 (12:00 UTC) -> Sunday 2026-12-27 21:00 +07:00 (26h)
    sat_evening = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)
    assert seconds_until_next(21, 0, "Asia/Ho_Chi_Minh", now=sat_evening, weekday=6) == pytest.approx(
        26 * 3600.0
    )

    # Sunday 2026-12-27 20:30 +07:00 (13:30 UTC) -> same Sunday 21:00 (30m)
    sun_before = datetime(2026, 12, 27, 13, 30, tzinfo=timezone.utc)
    assert seconds_until_next(21, 0, "Asia/Ho_Chi_Minh", now=sun_before, weekday=6) == pytest.approx(
        1800.0
    )

    # Sunday 2026-12-27 21:00 +07:00 (14:00 UTC) -> next Sunday (7 days)
    sun_exact = datetime(2026, 12, 27, 14, 0, tzinfo=timezone.utc)
    assert seconds_until_next(21, 0, "Asia/Ho_Chi_Minh", now=sun_exact, weekday=6) == pytest.approx(
        7 * 86400.0
    )

    scheduler = DailyScheduler("Asia/Ho_Chi_Minh")

    async def _noop() -> None:
        return None

    assert scheduler.add_job("Tổng hợp sáng", "07:00", _noop) is True
    assert scheduler.add_weekly_job("Rà soát tuần", "sun", "21:00", _noop) is True
    assert scheduler.add_weekly_job("Bad day", "invalid", "21:00", _noop) is False
    desc = scheduler.describe()
    assert "07:00 hằng ngày" in desc
    assert "Chủ Nhật 21:00 hằng tuần" in desc


def test_agy_adapter_per_call_model_override() -> None:
    adapter = AgyAdapter(binary="agy", model="", mode="auto", skip_permissions=True)
    default_args = adapter.build_args("Normal chat")
    assert "--model" not in default_args

    override_args = adapter.build_args("Weekly review", model="gemini-4-neon-high")
    assert override_args == [
        "--output-format",
        "stream-json",
        "--mode=auto",
        "--model",
        "gemini-4-neon-high",
        "--dangerously-skip-permissions",
        "-p=Weekly review",
    ]
    assert adapter.model == ""

    pinned = AgyAdapter(binary="agy", model="flash", mode="auto", skip_permissions=True)
    assert "--model" in pinned.build_args("Hi", model="gemini-4-neon-high")
    assert "gemini-4-neon-high" in pinned.build_args("Hi", model="gemini-4-neon-high")
    assert "flash" not in pinned.build_args("Hi", model="gemini-4-neon-high")


def test_context_store_daily_history_and_retention(tmp_path: Path) -> None:
    store = ContextStore(tmp_path, max_turns=2, history_retention_days=30)
    day_now = datetime(2026, 12, 26, 12, 0, tzinfo=timezone.utc)  # 19:00 +07:00
    day_old = datetime(2026, 11, 1, 12, 0, tzinfo=timezone.utc)

    old_file = store.append_history(
        context_key="chat_1",
        agent_name="agy",
        user_message="Old prompt",
        assistant_reply="Old reply",
        timestamp=day_old,
    )
    assert old_file.exists()

    today_file = store.append_history(
        context_key="chat_1",
        agent_name="agy",
        user_message="User prompt full text",
        assistant_reply="Full assistant reply",
        status="OK",
        model="gemini-4-neon-high",
        timestamp=day_now,
    )
    store.append_history(
        context_key="chat_1",
        agent_name="claude",
        user_message="Failed prompt",
        status="ERROR",
        error="Permission denied",
        timestamp=day_now,
    )

    assert not old_file.exists()  # auto-pruned when new day file was created
    assert today_file.name == "2026-12-26.md"
    content = today_file.read_text(encoding="utf-8")
    assert "model=gemini-4-neon-high" in content
    assert "User prompt full text" in content
    assert "Full assistant reply" in content
    assert "| @claude | ERROR]" in content
    assert "Permission denied" in content

    recent = store.list_recent_history_files(days=7, now=day_now)
    assert recent == [today_file]


@pytest.mark.asyncio
async def test_queue_run_exclusive_serializes_with_batches() -> None:
    events: list[str] = []

    async def handler(key: str, messages: list[str]) -> None:
        events.append(f"batch_start:{messages[0]}")
        await asyncio.sleep(0.06)
        events.append(f"batch_end:{messages[0]}")

    async def exclusive() -> None:
        events.append("exclusive_start")
        await asyncio.sleep(0.02)
        events.append("exclusive_end")

    queue = ChatQueueManager(debounce_seconds=0.01, handler=handler)
    queue.enqueue("chat_1", "A")
    await asyncio.sleep(0.03)  # batch A is running
    await queue.run_exclusive("chat_1", exclusive)

    assert events == ["batch_start:A", "batch_end:A", "exclusive_start", "exclusive_end"]
    await queue.shutdown()


def test_config_weekly_review_fields(tmp_path: Path) -> None:
    from bot.config import Config

    env_file = tmp_path / ".env"
    env_file.write_text(
        "TELEGRAM_BOT_TOKEN=tok\n"
        "ALLOWED_USER_IDS=123\n"
        "WEEKLY_REVIEW_DAY=sun\n"
        "WEEKLY_REVIEW_TIME=21:00\n"
        "WEEKLY_REVIEW_MODEL=gemini-4-neon-high\n"
        "HISTORY_RETENTION_DAYS=45\n",
        encoding="utf-8",
    )
    cfg = Config.from_env(env_path=env_file)
    assert cfg.weekly_review_day == "sun"
    assert cfg.weekly_review_time == "21:00"
    assert cfg.weekly_review_model == "gemini-4-neon-high"
    assert cfg.history_retention_days == 45

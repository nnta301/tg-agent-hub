from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from pathlib import Path

import pytest

from adapters.agy import AgyAdapter, parse_agy_stream_event
from bot.context_store import ContextStore
from bot.queue import ChatQueueManager
from bot.router import parse_agent_prefix
from bot.scheduler import parse_hhmm, seconds_until_next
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

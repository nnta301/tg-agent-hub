from __future__ import annotations

import asyncio
import json
import logging
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from telegram.error import BadRequest, NetworkError, RetryAfter, TimedOut

from adapters.base import AgentResult
from adapters.claude import parse_claude_stream_event
from bot.attachments import (
    cleanup_stale_files,
    describe_unsupported_message,
    extract_docx_text,
    extract_pending_document,
    sanitize_filename,
)
from bot.config import Config
from bot.context_store import ContextStore
from bot.debate import DebateOrchestrator, detect_extra_dirs_for_topic, parse_debate_args
from bot.delivery import ErrorDedupHandler, send_telegram_reply
from bot.hub import TelegramAgentHub
from bot.logging_setup import RedactingFormatter, redact_log_file, redact_secrets
from bot.models import ModelAliasError, resolve_model_spec
from bot.queue import ChatQueueManager
from bot.router import parse_agent_route
from bot.scheduler import DailyScheduler
from bot.utils import (
    extract_restart_marker,
    markdown_to_telegram_html,
    split_markdown_for_telegram,
    utf16_len,
)
from scripts import gcal


def test_redacting_formatter_covers_msg_args_and_traceback(tmp_path: Path) -> None:
    secret = "123456789:AAFakeSecretTokenValue1234567890abcd"
    formatter = RedactingFormatter(extra_secrets=(secret,))

    rec_args = logging.LogRecord(
        name="httpx",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="POST https://api.telegram.org/bot%s/sendMessage",
        args=(secret,),
        exc_info=None,
    )
    rendered = formatter.format(rec_args)
    assert secret not in rendered
    assert "bot<REDACTED>" in rendered or "<REDACTED_TOKEN>" in rendered

    try:
        raise RuntimeError(f"boom https://api.telegram.org/bot{secret}/getUpdates")
    except RuntimeError:
        import sys

        rec_exc = logging.LogRecord(
            name="test",
            level=logging.ERROR,
            pathname=__file__,
            lineno=1,
            msg="Network failed",
            args=(),
            exc_info=sys.exc_info(),
        )
    rendered_exc = formatter.format(rec_exc)
    assert secret not in rendered_exc

    log_file = tmp_path / "bot.log"
    log_file.write_text(
        f"2026-12-22 | INFO | httpx | POST https://api.telegram.org/bot{secret}/getUpdates\n"
        "2026-12-22 | INFO | bot | clean line\n",
        encoding="utf-8",
    )
    changed = redact_log_file(log_file)
    assert changed == 1
    assert secret not in log_file.read_text(encoding="utf-8")
    assert "clean line" in log_file.read_text(encoding="utf-8")


def test_split_markdown_for_telegram_code_fences_and_emoji() -> None:
    code_lines = "\n".join(f"print('line {i} 🚀 <tag> & value')" for i in range(120))
    md = f"### Tiêu đề\n\n```python\n{code_lines}\n```\n\nKết thúc."
    chunks = split_markdown_for_telegram(md, max_utf16=600)
    assert len(chunks) > 2
    for chunk in chunks:
        assert utf16_len(chunk) <= 600
        # Every chunk with code fences must have balanced ``` pairs
        assert chunk.count("```") % 2 == 0
        html_out = markdown_to_telegram_html(chunk)
        assert "<pre><code>" not in html_out or "</code></pre>" in html_out


def test_extract_restart_marker() -> None:
    cleaned, need = extract_restart_marker("Đã sửa xong.\n\n[NEED_RESTART]")
    assert need is True
    assert cleaned == "Đã sửa xong."
    cleaned2, need2 = extract_restart_marker("Bình thường")
    assert need2 is False
    assert cleaned2 == "Bình thường"


def test_model_aliases_and_router() -> None:
    r1 = resolve_model_spec("agy", "neon")
    assert r1.model == "gemini-4-neon-high" and r1.effort == ""
    r2 = resolve_model_spec("claude", "opus-high")
    assert r2.model == "claude-opus-5-6" and r2.effort == "high"
    r3 = resolve_model_spec("claude", "5.6:max")
    assert r3.model == "claude-opus-5-6" and r3.effort == "max"
    with pytest.raises(ModelAliasError):
        resolve_model_spec("agy", "bad;rm -rf")
    with pytest.raises(ModelAliasError):
        resolve_model_spec("claude", "unknown-model")

    route = parse_agent_route("@claude:opus-high review giúp", ["agy", "claude"], "agy")
    assert route.agent == "claude"
    assert route.model_spec == "opus-high"
    assert route.message == "review giúp"
    assert route.explicit_agent is True


def test_parse_claude_stream_events() -> None:
    s, d, r, e, b = parse_claude_stream_event(
        json.dumps({"type": "system", "subtype": "init"})
    )
    assert s and "@claude" in s and r is None and e is None

    s, d, r, e, b = parse_claude_stream_event(
        json.dumps({
            "type": "assistant",
            "message": {
                "content": [
                    {"type": "tool_use", "name": "Read", "input": {"file_path": "C:/a/b.py"}}
                ]
            },
        })
    )
    assert s and "b.py" in s and b is True

    s, d, r, e, b = parse_claude_stream_event(
        json.dumps({"type": "result", "is_error": False, "result": "Xong!"})
    )
    assert r == "Xong!" and e is None

    s, d, r, e, b = parse_claude_stream_event(
        json.dumps({"type": "result", "is_error": True, "result": "Auth failed"})
    )
    assert e == "Auth failed"


def test_context_store_head_tail_max_chars_and_persistent_state(tmp_path: Path) -> None:
    store = ContextStore(tmp_path, max_turns=10, max_chars=2200)
    long_reply = ("HEAD_START " * 40) + ("MIDDLE " * 300) + ("FINAL_PROPOSAL_END " * 20)
    store.append_turn("chat_1", "agy", "u1", long_reply, timestamp="2026-12-27 10:00")
    ctx = store.read_context("chat_1")
    assert "HEAD_START" in ctx
    assert "FINAL_PROPOSAL_END" in ctx

    # Multiple turns stay bounded by max_chars
    for i in range(6):
        store.append_turn("chat_1", "agy", f"q{i}", "x" * 600, timestamp=f"2026-12-27 10:0{i+1}")
    assert len(store.read_context("chat_1")) <= 2250

    # Persistent proposals & model overrides & restart marker
    store.set_model_override("chat_1", "claude", "claude-opus-5-6", "high")
    assert store.get_model_override("chat_1", "claude") == ("claude-opus-5-6", "high")
    store.save_proposal("p1", {"chat_id": 1, "proposal_text": "Full plan"}, ttl_hours=72)
    popped = store.pop_proposal("p1")
    assert popped is not None and popped["proposal_text"] == "Full plan"
    assert store.pop_proposal("p1") is None

    store.save_restart_marker(chat_id=10, thread_id=None, update_id=999)
    mk = store.pop_restart_marker()
    assert mk is not None and mk["update_id"] == 999
    assert store.pop_restart_marker() is None

    # Corrupt state.json gets backed up instead of crashing
    store.state_file.write_text("{broken json", encoding="utf-8")
    assert store.get_default_agent("chat_1", "agy") == "agy"
    backups = list(store.contexts_dir.glob("state.corrupt.*.json"))
    assert len(backups) == 1


@pytest.mark.asyncio
async def test_scheduler_catchup_no_duplicate_and_rollback(tmp_path: Path) -> None:
    store = ContextStore(tmp_path)
    fired: list[str] = []
    should_fail = False

    async def morning_cb() -> None:
        if should_fail:
            raise RuntimeError("transient failure")
        fired.append("morning")

    async def weekly_cb() -> None:
        fired.append("weekly")

    # 2026-12-27 (Sunday) 08:30 +07:00 = 01:30 UTC
    # First boot with empty state at 08:30 -> must NOT catch-up burst on brand-new state
    t_0830 = datetime(2026, 12, 27, 1, 30, tzinfo=timezone.utc)
    sched = DailyScheduler("Asia/Ho_Chi_Minh", context_store=store)
    sched.add_job("Sáng", "07:00", morning_cb, job_id="morning", catchup_hours=3.0)
    sched.add_weekly_job("Tuần", "sun", "21:00", weekly_cb, job_id="weekly", catchup_hours=12.0, catchup_min_hour=7)
    assert await sched.check_once(now=t_0830) == []

    # Weekly review missed Sun 21:00; at Mon 02:30 (before 07:00) must NOT fire!
    t_mon_0230 = datetime(2026, 12, 27, 19, 30, tzinfo=timezone.utc)  # Mon 02:30 +07
    assert await sched.check_once(now=t_mon_0230) == []

    # At Mon 08:30 (state initialized, within 3h of 07:00 and 12h of Sun 21:00, >= 07:00) -> catches up BOTH!
    t_mon_0830 = datetime(2026, 12, 28, 1, 30, tzinfo=timezone.utc)
    assert await sched.check_once(now=t_mon_0830) == ["morning", "weekly"]
    assert fired == ["morning", "weekly"]

    # Restart at Mon 08:45 -> must NOT fire duplicate morning or weekly!
    sched2 = DailyScheduler("Asia/Ho_Chi_Minh", context_store=store)
    sched2.add_job("Sáng", "07:00", morning_cb, job_id="morning", catchup_hours=3.0)
    sched2.add_weekly_job("Tuần", "sun", "21:00", weekly_cb, job_id="weekly", catchup_hours=12.0, catchup_min_hour=7)
    assert await sched2.check_once(now=datetime(2026, 12, 28, 1, 45, tzinfo=timezone.utc)) == []

    # Callback failure rolls back slot marker so next tick retries
    should_fail = True
    t_day3_0700 = datetime(2026, 12, 29, 0, 0, tzinfo=timezone.utc)
    assert await sched2.check_once(now=t_day3_0700) == []
    should_fail = False
    assert await sched2.check_once(now=datetime(2026, 12, 29, 0, 1, tzinfo=timezone.utc)) == ["morning"]

    # Persisted /schedule off survives restart
    sched2.set_enabled(False)
    sched3 = DailyScheduler("Asia/Ho_Chi_Minh", context_store=store)
    assert sched3.enabled is False


@pytest.mark.asyncio
async def test_send_telegram_reply_retry_and_badrequest_fallback(monkeypatch: pytest.MonkeyPatch) -> None:
    import bot.delivery as delivery

    monkeypatch.setattr(delivery, "_RETRY_DELAYS", (0.01, 0.01, 0.01, 0.01))

    calls: list[tuple[str | None, str]] = []

    class _FlakyBot:
        def __init__(self) -> None:
            self.n = 0

        async def send_message(self, **kwargs):
            self.n += 1
            calls.append((kwargs.get("parse_mode"), kwargs["text"]))
            if self.n == 1:
                raise NetworkError("transient")
            if self.n == 2:
                raise RetryAfter(0.01)
            if self.n == 3:
                raise BadRequest("Can't parse entities")
            return SimpleNamespace()

    bot = _FlakyBot()
    await send_telegram_reply(bot, 1, None, "Hello **world**")
    # Attempts: 1=HTML NetworkError, 2=HTML RetryAfter, 3=HTML BadRequest -> 4=plain text OK
    assert len(calls) == 4
    assert calls[2][0] == "HTML"
    assert calls[3][0] is None


@pytest.mark.asyncio
async def test_error_dedup_handler_collapses_transient_errors(caplog: pytest.LogCaptureFixture) -> None:
    handler = ErrorDedupHandler(dedup_window_seconds=300.0)
    ctx = SimpleNamespace(error=TimedOut())
    with caplog.at_level(logging.WARNING):
        await handler(None, ctx)
        await handler(None, ctx)
        await handler(None, ctx)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1


def test_attachments_docx_sanitize_and_unsupported(tmp_path: Path) -> None:
    assert sanitize_filename("../../CON.pdf", ext=".pdf") == "file.pdf"
    assert ".." not in sanitize_filename("..\\evil\\report 1.docx")

    docx_path = tmp_path / "sample.docx"
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:body><w:p><w:r><w:t>Xin chào Đề cương</w:t></w:r></w:p></w:body></w:document>"
    )
    with zipfile.ZipFile(docx_path, "w") as zf:
        zf.writestr("word/document.xml", xml)
    txt_path = extract_docx_text(docx_path)
    assert txt_path is not None and txt_path.exists()
    assert "Xin chào Đề cương" in txt_path.read_text(encoding="utf-8")

    pdf_msg = SimpleNamespace(
        photo=[],
        document=SimpleNamespace(
            file_id="d1", file_unique_id="u1", mime_type="application/pdf", file_name="notes.pdf", file_size=1024
        ),
        media_group_id=None,
    )
    doc = extract_pending_document(pdf_msg)
    assert doc is not None and doc.kind == "document" and doc.ext == ".pdf"

    assert describe_unsupported_message(SimpleNamespace(video=object())) == "video"
    assert describe_unsupported_message(SimpleNamespace(sticker=object())) == "sticker"

    old_file = tmp_path / "old.txt"
    old_file.write_text("x", encoding="utf-8")
    import os
    old_time = old_file.stat().st_mtime - 3600 * 30
    os.utime(old_file, (old_time, old_time))
    assert cleanup_stale_files(tmp_path, max_age_hours=24) == 1
    assert not old_file.exists()


def test_debate_parser_ios_emdash_and_orchestrator(tmp_path: Path) -> None:
    spec = parse_debate_args("—rounds 3 --a agy:neon --b claude:opus-high tối ưu bot", {"agy", "claude"}, "agy")
    assert spec.rounds == 3
    assert spec.agent_a == "agy" and spec.model_spec_a == "neon"
    assert spec.agent_b == "claude" and spec.model_spec_b == "opus-high"
    assert spec.topic == "tối ưu bot"

    spec2 = parse_debate_args("x3 thiết kế cache", {"agy", "claude"}, "agy")
    assert spec2.rounds == 2 + 1 and spec2.topic == "thiết kế cache"

    # Auto-detect project dir from projects.md
    proj_dir = tmp_path / "demo_repo"
    proj_dir.mkdir()
    proj_md = tmp_path / "projects.md"
    proj_md.write_text(f"- **DemoRepo**: `{proj_dir}`\n", encoding="utf-8")
    detected = detect_extra_dirs_for_topic("review demorepo", proj_md)
    assert str(proj_dir) in detected


@pytest.mark.asyncio
async def test_debate_orchestrator_runs_read_only_and_writes_transcript(tmp_path: Path) -> None:
    store = ContextStore(tmp_path)
    calls: list[tuple[str, bool, str]] = []

    class _MockAdapter:
        def __init__(self, name: str) -> None:
            self.name = name
            self.model = "mock-model"
            self.effort = ""

        def is_available(self) -> bool:
            return True

        async def run(self, prompt: str, **kwargs) -> AgentResult:
            calls.append((self.name, bool(kwargs.get("read_only")), kwargs.get("task_key", "")))
            return AgentResult(
                success=True,
                output=f"Phản hồi từ {self.name}\n\n[NEED_CONFIRM]",
                error="",
                agent_name=self.name,
            )

    orch = DebateOrchestrator(
        adapters={"agy": _MockAdapter("agy"), "claude": _MockAdapter("claude")},  # type: ignore[dict-item]
        context_store=store,
        workspace_dir=tmp_path,
        tz_name="Asia/Ho_Chi_Minh",
    )
    spec = parse_debate_args("x2 kiến trúc mới", {"agy", "claude"}, "agy")
    summary, transcript, _ = await orch.run(spec, context_key="chat_1", default_agent="agy")
    # 2 rounds * 2 sides + 1 synthesis = 5 calls, ALL strictly read_only=True
    assert len(calls) == 5
    assert all(ro is True for _, ro, _ in calls)
    assert all(tk.startswith("chat_1#") for _, _, tk in calls)
    assert transcript.exists()
    assert "Vòng 2" in transcript.read_text(encoding="utf-8")
    assert "Phản hồi từ agy" in summary


@pytest.mark.asyncio
async def test_queue_cancel_cancels_waiting_and_voice_does_not_block(tmp_path: Path) -> None:
    started = asyncio.Event()
    cancelled_events: list[str] = []

    async def slow_handler(key: str, messages: list[str]) -> None:
        started.set()
        try:
            await asyncio.sleep(5.0)
        except asyncio.CancelledError:
            cancelled_events.append(messages[0])
            raise

    q = ChatQueueManager(debounce_seconds=0.01, handler=slow_handler)
    q.enqueue("chat_1", "first")
    await asyncio.wait_for(started.wait(), timeout=1.0)
    assert q.is_busy("chat_1") is True

    # Enqueue second batch while lock is held -> goes into waiting set
    q.enqueue("chat_1", "second")
    await asyncio.sleep(0.05)

    assert q.cancel("chat_1") is True
    await asyncio.sleep(0.05)
    assert cancelled_events == ["first"]
    assert q.is_busy("chat_1") is False
    await q.shutdown()


def test_gcal_wrapper_validation_and_safety(capsys: pytest.CaptureFixture[str]) -> None:
    assert gcal.main(["--dry-run", "events", "--date", "2027-01-06"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["args"] == ["readonly", "events", "--max", "50", "--json", "--date", "2027-01-06"]

    # Must reject non-+07:00 timestamps
    assert gcal.main([
        "--dry-run", "create", "--title", "Test",
        "--start", "2027-01-06T12:00:00Z", "--end", "2027-01-06T13:00:00+07:00",
    ]) == 1

    # Valid +07:00 create succeeds in dry-run
    assert gcal.main([
        "--dry-run", "create", "--title", "Ôn ML",
        "--start", "2027-01-06T12:00:00+07:00", "--end", "2027-01-06T13:00:00+07:00",
    ]) == 0
    out2 = json.loads(capsys.readouterr().out)
    assert out2["args"][:2] == ["mutate", "create"]

    # Must not allow `delete` subcommand or `--attendee`
    with pytest.raises(SystemExit):
        gcal.main(["delete", "--id", "abc"])
    with pytest.raises(SystemExit):
        gcal.main(["create", "--title", "X", "--start", "2027-01-06T12:00:00+07:00", "--end", "2027-01-06T13:00:00+07:00", "--attendee", "a@b.com"])

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Optional

from adapters.base import BaseAgentAdapter

_READ_ONLY_DISALLOWED_TOOLS = (
    "Edit",
    "Write",
    "NotebookEdit",
    "Bash",
    "PowerShell",
)


def _format_claude_tool_status(tool_name: str, tool_input: dict) -> str:
    lower = tool_name.lower()
    if lower in {"read", "view"}:
        path = str(tool_input.get("file_path") or tool_input.get("path") or "").strip()
        if path:
            return f"📖 @claude đang đọc: {Path(path).name}"
        return "📖 @claude đang đọc file..."
    if lower in {"edit", "write", "multiedit", "notebookedit"}:
        path = str(tool_input.get("file_path") or tool_input.get("path") or "").strip()
        if path:
            return f"📝 @claude đang cập nhật: {Path(path).name}"
        return "📝 @claude đang cập nhật file..."
    if lower in {"bash", "powershell"}:
        cmd = str(tool_input.get("command") or "")
        if "gcal" in cmd.lower():
            return "📅 @claude đang gọi Google Calendar..."
        return "⚙️ @claude đang chạy lệnh..."
    if lower in {"glob", "grep", "ls"}:
        return "🔍 @claude đang tìm kiếm mã nguồn..."
    if lower in {"websearch", "webfetch"}:
        return "🌐 @claude đang tìm kiếm web..."
    return f"🔧 @claude đang dùng: {tool_name}"


def parse_claude_stream_event(
    line: str,
) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str], bool]:
    """Parse one NDJSON line from `claude -p --output-format stream-json --verbose`."""
    raw = line.strip()
    if not raw or not raw.startswith("{"):
        return None, None, None, None, False

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None, None, None, None, False

    ev_type = payload.get("type")
    if ev_type == "system" and payload.get("subtype") == "init":
        return "🔗 Đã kết nối @claude — đang suy nghĩ...", None, None, None, False

    if ev_type == "assistant":
        msg = payload.get("message") or {}
        content = msg.get("content")
        if not isinstance(content, list):
            return None, None, None, None, False
        text_parts: list[str] = []
        status: Optional[str] = None
        saw_tool = False
        for block in content:
            if not isinstance(block, dict):
                continue
            btype = block.get("type")
            if btype == "tool_use":
                saw_tool = True
                tool_name = str(block.get("name") or "tool")
                tool_input = block.get("input")
                if not isinstance(tool_input, dict):
                    tool_input = {}
                status = _format_claude_tool_status(tool_name, tool_input)
            elif btype == "text":
                txt = block.get("text")
                if isinstance(txt, str) and txt:
                    text_parts.append(txt)
        joined = "".join(text_parts) if text_parts else None
        if status is None and joined:
            status = "✍️ @claude đang soạn câu trả lời..."
        return status, joined, None, None, saw_tool

    if ev_type == "result":
        is_err = bool(payload.get("is_error"))
        res_text = payload.get("result")
        res_str = res_text if isinstance(res_text, str) else ""
        if is_err:
            err_msg = res_str or str(payload.get("subtype") or "Claude CLI lỗi.")
            return None, None, None, err_msg, False
        return None, None, res_str, None, False

    return None, None, None, None, False


class ClaudeAdapter(BaseAgentAdapter):
    """Adapter for Claude Code CLI (`claude`) with streaming status & effort support."""

    name = "claude"
    pass_prompt_via_stdin = True
    use_streaming = True

    def __init__(
        self,
        binary: str,
        model: str = "",
        effort: str = "",
        add_dirs: tuple[str, ...] = (),
        allowed_tools: tuple[str, ...] = (),
    ) -> None:
        super().__init__(binary=binary, model=model, effort=effort)
        self.add_dirs = tuple(d.strip() for d in add_dirs if d.strip())
        self.allowed_tools = tuple(t.strip() for t in allowed_tools if t.strip())

    def build_args(
        self,
        prompt: str = "",
        model: str | None = None,
        effort: str | None = None,
        read_only: bool = False,
        extra_dirs: tuple[str, ...] = (),
    ) -> list[str]:
        effective_model = (model if model is not None else self.model).strip()
        effective_effort = (effort if effort is not None else self.effort).strip().lower()

        args = [
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--no-session-persistence",
        ]
        if read_only:
            args.extend([
                "--permission-mode",
                "dontAsk",
                "--strict-mcp-config",
                "--disallowedTools",
                ",".join(_READ_ONLY_DISALLOWED_TOOLS),
            ])
        else:
            args.extend(["--permission-mode", "acceptEdits"])

        if effective_model:
            args.extend(["--model", effective_model])
        if effective_effort:
            args.extend(["--effort", effective_effort])

        seen_dirs: set[str] = set()
        for directory in (*self.add_dirs, *extra_dirs):
            cleaned = directory.strip()
            if cleaned and cleaned not in seen_dirs:
                seen_dirs.add(cleaned)
                args.extend(["--add-dir", cleaned])

        if not read_only and self.allowed_tools:
            args.append("--allowedTools")
            args.extend(self.allowed_tools)
        return args

    def parse_stream_line(
        self,
        line: str,
    ) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str], bool]:
        return parse_claude_stream_event(line)

    def build_env(self) -> Optional[dict[str, str]]:
        # Prevent nested-session refusal if bot was launched from inside Claude Code
        if "CLAUDECODE" not in os.environ:
            return None
        env = os.environ.copy()
        env.pop("CLAUDECODE", None)
        return env

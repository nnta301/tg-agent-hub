from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Optional

from adapters.base import BaseAgentAdapter

_GCALENDAR_SUBCMD_RE = re.compile(
    r"gcalendar\s+(readonly|mutate)\s+([a-z-]+)",
    re.IGNORECASE,
)

_IMAGE_EXTENSIONS = frozenset(
    {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".heic", ".heif"}
)


def _format_tool_status(tool_name: str, params: dict) -> str:
    if tool_name in {"read_file", "view_file"}:
        path = str(params.get("Path") or params.get("AbsolutePath") or "").strip()
        if path:
            file_path = Path(path)
            if file_path.suffix.lower() in _IMAGE_EXTENSIONS:
                return f"🖼️ Đang xem ảnh: {file_path.name}"
            return f"📖 Đang đọc: {file_path.name}"
        return "📖 Đang đọc file..."

    if tool_name in {
        "write_file",
        "write_to_file",
        "edit_file",
        "replace_file_content",
        "multi_replace_file_content",
    }:
        path = str(params.get("Path") or params.get("TargetFile") or "").strip()
        if path:
            return f"📝 Đang cập nhật: {Path(path).name}"
        return "📝 Đang cập nhật file..."

    if tool_name == "run_command":
        cmd = str(params.get("CommandLine") or "")
        if "gcalendar" in cmd.lower():
            match = _GCALENDAR_SUBCMD_RE.search(cmd)
            if match:
                return f"📅 Đang gọi Google Calendar ({match.group(1)} {match.group(2)})..."
            return "📅 Đang thao tác Google Calendar..."
        return "⚙️ Đang chạy lệnh..."

    if tool_name == "search_web":
        return "🌐 Đang tìm kiếm web..."

    if tool_name in {"list_dir", "find_by_name", "grep_search"}:
        return "🔍 Đang kiểm tra thư mục workspace..."

    return f"🔧 Đang dùng công cụ: {tool_name}"


def parse_agy_stream_event(line: str) -> tuple[Optional[str], Optional[str], Optional[str]]:
    """Parse one NDJSON line from `agy --output-format stream-json`.

    Returns `(status_text, text_delta, final_response)`.
    """
    status, delta, final, _, _ = _parse_agy_stream_event_ext(line)
    return status, delta, final


def _parse_agy_stream_event_ext(
    line: str,
) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str], bool]:
    raw = line.strip()
    if not raw or not raw.startswith("{"):
        return None, None, None, None, False

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None, None, None, None, False

    event = payload.get("event")
    if event == "init":
        return "🔗 Đã kết nối @agy — đang suy nghĩ...", None, None, None, False

    if event == "step_update":
        update = payload.get("step_update") or {}
        step_type = update.get("step_type")
        state = update.get("state")

        if step_type == "tool":
            if state == "ACTIVE":
                tool_name = str(update.get("tool_name") or "")
                tool_info = update.get("tool_info") or {}
                params = tool_info.get("parameters") or {}
                if not isinstance(params, dict):
                    params = {}
                return _format_tool_status(tool_name, params), None, None, None, True
            if state == "DONE":
                return "🧠 Đang suy nghĩ bước tiếp theo...", None, None, None, True

        if step_type == "agent_response":
            delta = update.get("text_delta")
            if isinstance(delta, str) and delta:
                return "✍️ Đang soạn câu trả lời...", delta, None, None, False

        return None, None, None, None, False

    if event == "result":
        result_obj = payload.get("result") or {}
        status_val = str(result_obj.get("status") or "SUCCESS").upper()
        response = result_obj.get("response")
        err_msg = str(result_obj.get("error") or "").strip() or None
        if status_val != "SUCCESS":
            return None, None, response if isinstance(response, str) else None, err_msg or status_val, False
        if isinstance(response, str):
            return None, None, response, None, False

    return None, None, None, None, False


class AgyAdapter(BaseAgentAdapter):
    """Adapter for Google Antigravity CLI (`agy`) using stream-json stdin/stdout."""

    name = "agy"
    pass_prompt_via_stdin = True
    use_streaming = True

    def __init__(
        self,
        binary: str,
        model: str = "",
        mode: str = "auto",
        allow_commands: tuple[str, ...] = (),
        skip_permissions: bool = False,
    ) -> None:
        super().__init__(binary=binary, model=model)
        self.mode = mode.strip() or "auto"
        self.allow_commands = tuple(c.strip() for c in allow_commands if c.strip())
        self.skip_permissions = skip_permissions

    def build_stdin_payload(self, prompt: str) -> bytes:
        line = json.dumps(
            {"event": "user", "message": {"content": prompt}},
            ensure_ascii=False,
        )
        return (line + "\n").encode("utf-8")

    def build_args(
        self,
        prompt: str = "",
        model: str | None = None,
        effort: str | None = None,
        read_only: bool = False,
        extra_dirs: tuple[str, ...] = (),
    ) -> list[str]:
        effective_model = (model if model is not None else self.model).strip()
        effective_mode = "plan" if read_only else self.mode
        args = [
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            f"--mode={effective_mode}",
        ]
        if effective_model:
            args.extend(["--model", effective_model])
        for directory in extra_dirs:
            cleaned = directory.strip()
            if cleaned:
                args.extend(["--add-dir", cleaned])
        if not read_only:
            if self.skip_permissions:
                args.append("--dangerously-skip-permissions")
            elif self.allow_commands:
                settings = {
                    "permissions": {
                        "allow": [f"command({cmd})" for cmd in self.allow_commands]
                    }
                }
                args.extend(["--settings", json.dumps(settings)])
        args.append("-p=")
        return args

    def parse_stream_line(
        self,
        line: str,
    ) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str], bool]:
        return _parse_agy_stream_event_ext(line)

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path
from typing import Optional

from adapters.base import (
    AgentResult,
    BaseAgentAdapter,
    StatusCallback,
    _terminate_process,
    wrap_windows_script,
)

logger = logging.getLogger(__name__)

_GCALENDAR_SUBCMD_RE = re.compile(
    r"gcalendar\s+(readonly|mutate)\s+([a-z-]+)",
    re.IGNORECASE,
)

_STREAM_BUFFER_LIMIT = 4 * 1024 * 1024  # 4 MiB for long NDJSON lines


def _format_tool_status(tool_name: str, params: dict) -> str:
    if tool_name in {"read_file", "view_file"}:
        path = str(params.get("Path") or params.get("AbsolutePath") or "").strip()
        if path:
            return f"📖 Đang đọc: {Path(path).name}"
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
    raw = line.strip()
    if not raw or not raw.startswith("{"):
        return None, None, None

    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None, None, None

    event = payload.get("event")
    if event == "init":
        return "🔗 Đã kết nối @agy — đang suy nghĩ...", None, None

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
                return _format_tool_status(tool_name, params), None, None
            if state == "DONE":
                return "🧠 Đang suy nghĩ bước tiếp theo...", None, None

        if step_type == "agent_response":
            delta = update.get("text_delta")
            if isinstance(delta, str) and delta:
                return "✍️ Đang soạn câu trả lời...", delta, None

        return None, None, None

    if event == "result":
        result_obj = payload.get("result") or {}
        response = result_obj.get("response")
        if isinstance(response, str):
            return None, None, response

    return None, None, None


class AgyAdapter(BaseAgentAdapter):
    """Adapter for Google Antigravity CLI (`agy`)."""

    name = "agy"
    pass_prompt_via_stdin = False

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

    def build_args(self, prompt: str = "", model: str | None = None) -> list[str]:
        effective_model = (model if model is not None else self.model).strip()
        args = ["--output-format", "stream-json", f"--mode={self.mode}"]
        if effective_model:
            args.extend(["--model", effective_model])
        if self.skip_permissions:
            args.append("--dangerously-skip-permissions")
        elif self.allow_commands:
            settings = {
                "permissions": {
                    "allow": [f"command({cmd})" for cmd in self.allow_commands]
                }
            }
            args.extend(["--settings", json.dumps(settings)])
        args.append(f"-p={prompt}")
        return args

    def build_command(
        self,
        prompt: str = "",
        model: str | None = None,
    ) -> list[str]:
        resolved = self.resolved_binary()
        if not resolved:
            raise FileNotFoundError(
                f"Không tìm thấy CLI '{self.binary}' cho agent '@{self.name}'."
            )
        return wrap_windows_script(resolved, self.build_args(prompt, model=model))

    async def run(
        self,
        prompt: str,
        workspace_dir: Path,
        timeout: int,
        task_key: str = "default",
        idle_timeout: int | None = None,
        on_status: StatusCallback | None = None,
        model: str | None = None,
    ) -> AgentResult:
        effective_model = (model if model is not None else self.model).strip()
        try:
            cmd = self.build_command(prompt=prompt, model=model)
        except FileNotFoundError as exc:
            return AgentResult(
                success=False,
                output="",
                error=str(exc),
                agent_name=self.name,
            )

        effective_idle = idle_timeout if (idle_timeout and idle_timeout > 0) else max(timeout, 180)
        logger.info(
            "Running streaming agent=%s model=%s cwd=%s idle_timeout=%ss max_timeout=%ss",
            self.name,
            effective_model or "default",
            workspace_dir,
            effective_idle,
            timeout,
        )

        proc: Optional[asyncio.subprocess.Process] = None
        stderr_task: Optional[asyncio.Task[bytes]] = None
        deltas: list[str] = []
        final_response: Optional[str] = None
        last_status: Optional[str] = None
        started_at = time.monotonic()

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(workspace_dir),
                limit=_STREAM_BUFFER_LIMIT,
            )
            self._active_processes[task_key] = proc

            assert proc.stdout is not None
            assert proc.stderr is not None
            stderr_task = asyncio.create_task(proc.stderr.read())

            while True:
                wait_limit = float(effective_idle)
                if timeout and timeout > 0:
                    elapsed = time.monotonic() - started_at
                    remaining_total = timeout - elapsed
                    if remaining_total <= 0:
                        await _terminate_process(proc)
                        return AgentResult(
                            success=False,
                            output="",
                            error=f"Agent @{self.name} vượt quá giới hạn trần tổng thời gian ({timeout}s) và đã bị dừng.",
                            agent_name=self.name,
                            timed_out=True,
                        )
                    wait_limit = min(wait_limit, remaining_total)

                try:
                    raw_line = await asyncio.wait_for(
                        proc.stdout.readline(),
                        timeout=wait_limit,
                    )
                except asyncio.TimeoutError:
                    await _terminate_process(proc)
                    elapsed = time.monotonic() - started_at
                    if timeout and timeout > 0 and elapsed >= timeout - 1:
                        err = f"Agent @{self.name} vượt quá giới hạn trần tổng thời gian ({timeout}s) và đã bị dừng."
                    else:
                        err = (
                            f"Agent @{self.name} không có tín hiệu mới trong {effective_idle}s "
                            "(nghi ngờ bị treo) và đã bị dừng."
                        )
                    return AgentResult(
                        success=False,
                        output="",
                        error=err,
                        agent_name=self.name,
                        timed_out=True,
                    )

                if not raw_line:
                    break

                line = raw_line.decode("utf-8", errors="replace")
                status_text, text_delta, result_response = parse_agy_stream_event(line)

                if text_delta:
                    deltas.append(text_delta)
                if result_response is not None:
                    final_response = result_response

                if on_status and status_text and status_text != last_status:
                    last_status = status_text
                    try:
                        await on_status(status_text)
                    except Exception:
                        logger.debug("on_status callback failed", exc_info=True)

            await proc.wait()
            stderr_bytes = await stderr_task if stderr_task is not None else b""
        except asyncio.CancelledError:
            if proc is not None:
                await _terminate_process(proc)
            if stderr_task is not None and not stderr_task.done():
                stderr_task.cancel()
            return AgentResult(
                success=False,
                output="",
                error=f"Đã hủy tác vụ đang chạy của @{self.name}.",
                agent_name=self.name,
                cancelled=True,
            )
        except OSError as exc:
            return AgentResult(
                success=False,
                output="",
                error=f"Lỗi khởi chạy @{self.name}: {exc}",
                agent_name=self.name,
            )
        finally:
            self._active_processes.pop(task_key, None)

        stderr = stderr_bytes.decode("utf-8", errors="replace").strip()
        output = (final_response if final_response is not None else "".join(deltas)).strip()

        if proc.returncode != 0:
            err_msg = stderr or output or f"CLI thoát với mã lỗi {proc.returncode}."
            return AgentResult(
                success=False,
                output=output,
                error=err_msg,
                agent_name=self.name,
            )

        return AgentResult(
            success=True,
            output=output,
            error=stderr,
            agent_name=self.name,
        )

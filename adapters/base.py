from __future__ import annotations

import asyncio
import logging
import os
import shutil
import time
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

StatusCallback = Callable[[str], Awaitable[None]]
_STREAM_BUFFER_LIMIT = 4 * 1024 * 1024  # 4 MiB for long NDJSON lines


@dataclass
class AgentResult:
    success: bool
    output: str
    error: str
    agent_name: str
    timed_out: bool = False
    cancelled: bool = False
    model_used: str = ""


def resolve_executable(binary: str) -> Optional[str]:
    """Resolve binary path across Windows (.exe, .cmd, .ps1) and POSIX."""
    candidate = Path(binary)
    if candidate.is_file():
        return str(candidate)
    return shutil.which(binary)


def wrap_windows_script(resolved_path: str, args: list[str]) -> list[str]:
    """Wrap .ps1 scripts through PowerShell so create_subprocess_exec can run them."""
    lower = resolved_path.lower()
    if lower.endswith(".ps1"):
        return [
            "powershell",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            resolved_path,
            *args,
        ]
    return [resolved_path, *args]


async def _terminate_process(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    try:
        if os.name == "nt" and proc.pid:
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/F",
                "/T",
                "/PID",
                str(proc.pid),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
            )
            try:
                await asyncio.wait_for(killer.wait(), timeout=3.0)
            except asyncio.TimeoutError:
                pass
            if proc.returncode is not None:
                return
        proc.terminate()
        try:
            await asyncio.wait_for(proc.wait(), timeout=3.0)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
    except ProcessLookupError:
        pass
    except Exception as exc:
        logger.debug("Failed to terminate subprocess cleanly: %s", exc)


async def _readline_safe(
    stream: asyncio.StreamReader,
    timeout: float | None,
) -> tuple[bytes, bool]:
    """Read one line from StreamReader, draining oversized lines instead of crashing."""
    try:
        coro = stream.readline()
        raw = await asyncio.wait_for(coro, timeout=timeout) if timeout is not None else await coro
        return raw, False
    except ValueError:
        # Line exceeded StreamReader limit (4 MiB). Drain until newline/EOF.
        logger.warning("Subprocess output line exceeded %d bytes; draining oversized line", _STREAM_BUFFER_LIMIT)
        while True:
            try:
                chunk = await stream.read(_STREAM_BUFFER_LIMIT)
            except Exception:
                return b"", True
            if not chunk or b"\n" in chunk:
                return b"\n", True


class BaseAgentAdapter(ABC):
    name: str
    pass_prompt_via_stdin: bool = True
    use_streaming: bool = False

    def __init__(self, binary: str, model: str = "", effort: str = "") -> None:
        self.binary = binary
        self.model = model.strip()
        self.effort = effort.strip().lower()
        self._active_processes: dict[str, set[asyncio.subprocess.Process]] = {}

    def resolved_binary(self) -> Optional[str]:
        return resolve_executable(self.binary)

    def is_available(self) -> bool:
        return self.resolved_binary() is not None

    @abstractmethod
    def build_args(
        self,
        prompt: str = "",
        model: str | None = None,
        effort: str | None = None,
        read_only: bool = False,
        extra_dirs: tuple[str, ...] = (),
    ) -> list[str]:
        """Return CLI arguments."""

    def build_stdin_payload(self, prompt: str) -> bytes:
        """Return UTF-8 bytes written to subprocess stdin when `pass_prompt_via_stdin` is True."""
        return prompt.encode("utf-8")

    def parse_stream_line(
        self,
        line: str,
    ) -> tuple[Optional[str], Optional[str], Optional[str], Optional[str], bool]:
        """Parse one NDJSON line in streaming mode.

        Returns `(status_text, text_delta, final_response, error_text, step_boundary)`.
        """
        return None, None, None, None, False

    def build_env(self) -> Optional[dict[str, str]]:
        """Optional environment overrides for the subprocess."""
        return None

    def build_command(
        self,
        prompt: str = "",
        model: str | None = None,
        effort: str | None = None,
        read_only: bool = False,
        extra_dirs: tuple[str, ...] = (),
    ) -> list[str]:
        resolved = self.resolved_binary()
        if not resolved:
            raise FileNotFoundError(
                f"Không tìm thấy CLI '{self.binary}' cho agent '@{self.name}'."
            )
        try:
            args = self.build_args(
                prompt,
                model=model,
                effort=effort,
                read_only=read_only,
                extra_dirs=extra_dirs,
            )
        except TypeError:
            args = self.build_args(prompt)
        return wrap_windows_script(resolved, args)

    def _register_process(self, task_key: str, proc: asyncio.subprocess.Process) -> None:
        self._active_processes.setdefault(task_key, set()).add(proc)

    def _unregister_process(self, task_key: str, proc: asyncio.subprocess.Process) -> None:
        bucket = self._active_processes.get(task_key)
        if bucket is not None:
            bucket.discard(proc)
            if not bucket:
                self._active_processes.pop(task_key, None)

    async def cancel_task(self, task_key: str) -> bool:
        """Terminate processes matching `task_key` or sub-keys prefixed with `task_key#`."""
        prefix = f"{task_key}#"
        matching_keys = [
            k for k in list(self._active_processes) if k == task_key or k.startswith(prefix)
        ]
        procs: list[asyncio.subprocess.Process] = []
        for k in matching_keys:
            procs.extend(self._active_processes.pop(k, ()))
        if not procs:
            return False
        await asyncio.gather(*(_terminate_process(p) for p in procs), return_exceptions=True)
        return True

    async def kill_all_processes(self) -> None:
        procs: list[asyncio.subprocess.Process] = []
        for bucket in self._active_processes.values():
            procs.extend(bucket)
        self._active_processes.clear()
        await asyncio.gather(*(_terminate_process(p) for p in procs), return_exceptions=True)

    async def run(
        self,
        prompt: str,
        workspace_dir: Path,
        timeout: int,
        task_key: str = "default",
        idle_timeout: int | None = None,
        on_status: StatusCallback | None = None,
        model: str | None = None,
        effort: str | None = None,
        read_only: bool = False,
        extra_dirs: tuple[str, ...] = (),
    ) -> AgentResult:
        if self.use_streaming:
            return await self._run_streaming(
                prompt=prompt,
                workspace_dir=workspace_dir,
                timeout=timeout,
                task_key=task_key,
                idle_timeout=idle_timeout,
                on_status=on_status,
                model=model,
                effort=effort,
                read_only=read_only,
                extra_dirs=extra_dirs,
            )
        return await self._run_buffered(
            prompt=prompt,
            workspace_dir=workspace_dir,
            timeout=timeout,
            task_key=task_key,
            model=model,
            effort=effort,
            read_only=read_only,
            extra_dirs=extra_dirs,
        )

    async def _run_buffered(
        self,
        prompt: str,
        workspace_dir: Path,
        timeout: int,
        task_key: str,
        model: str | None = None,
        effort: str | None = None,
        read_only: bool = False,
        extra_dirs: tuple[str, ...] = (),
    ) -> AgentResult:
        effective_model = (model if model is not None else self.model).strip()
        try:
            cmd = self.build_command(
                prompt=prompt,
                model=model,
                effort=effort,
                read_only=read_only,
                extra_dirs=extra_dirs,
            )
        except FileNotFoundError as exc:
            return AgentResult(
                success=False,
                output="",
                error=str(exc),
                agent_name=self.name,
                model_used=effective_model,
            )

        effective_timeout: Optional[float] = (
            float(timeout) if (timeout and timeout > 0) else None
        )
        logger.info(
            "Running agent=%s model=%s cwd=%s cmd=%s max_timeout=%ss read_only=%s",
            self.name,
            effective_model or "default",
            workspace_dir,
            cmd[0],
            timeout,
            read_only,
        )
        proc: Optional[asyncio.subprocess.Process] = None
        try:
            stdin_mode = (
                asyncio.subprocess.PIPE
                if self.pass_prompt_via_stdin
                else asyncio.subprocess.DEVNULL
            )
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=stdin_mode,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(workspace_dir),
                env=self.build_env(),
            )
            self._register_process(task_key, proc)

            communicate_coro = (
                proc.communicate(input=self.build_stdin_payload(prompt))
                if self.pass_prompt_via_stdin
                else proc.communicate()
            )
            if effective_timeout is not None:
                stdout_bytes, stderr_bytes = await asyncio.wait_for(
                    communicate_coro,
                    timeout=effective_timeout,
                )
            else:
                stdout_bytes, stderr_bytes = await communicate_coro
        except asyncio.TimeoutError:
            if proc is not None:
                await _terminate_process(proc)
            return AgentResult(
                success=False,
                output="",
                error=f"Agent @{self.name} quá thời gian chờ ({timeout}s) và đã bị dừng.",
                agent_name=self.name,
                timed_out=True,
                model_used=effective_model,
            )
        except asyncio.CancelledError:
            if proc is not None:
                await _terminate_process(proc)
            return AgentResult(
                success=False,
                output="",
                error=f"Đã hủy tác vụ đang chạy của @{self.name}.",
                agent_name=self.name,
                cancelled=True,
                model_used=effective_model,
            )
        except OSError as exc:
            return AgentResult(
                success=False,
                output="",
                error=f"Lỗi khởi chạy @{self.name}: {exc}",
                agent_name=self.name,
                model_used=effective_model,
            )
        finally:
            if proc is not None:
                await _terminate_process(proc)
                self._unregister_process(task_key, proc)

        stdout = stdout_bytes.decode("utf-8", errors="replace").strip()
        stderr = stderr_bytes.decode("utf-8", errors="replace").strip()

        if proc.returncode != 0:
            err_msg = stderr or stdout or f"CLI thoát với mã lỗi {proc.returncode}."
            return AgentResult(
                success=False,
                output=stdout,
                error=err_msg,
                agent_name=self.name,
                model_used=effective_model,
            )

        return AgentResult(
            success=True,
            output=stdout,
            error=stderr,
            agent_name=self.name,
            model_used=effective_model,
        )

    async def _run_streaming(
        self,
        prompt: str,
        workspace_dir: Path,
        timeout: int,
        task_key: str,
        idle_timeout: int | None = None,
        on_status: StatusCallback | None = None,
        model: str | None = None,
        effort: str | None = None,
        read_only: bool = False,
        extra_dirs: tuple[str, ...] = (),
    ) -> AgentResult:
        effective_model = (model if model is not None else self.model).strip()
        try:
            cmd = self.build_command(
                prompt=prompt,
                model=model,
                effort=effort,
                read_only=read_only,
                extra_dirs=extra_dirs,
            )
        except FileNotFoundError as exc:
            return AgentResult(
                success=False,
                output="",
                error=str(exc),
                agent_name=self.name,
                model_used=effective_model,
            )

        effective_idle = (
            idle_timeout if (idle_timeout and idle_timeout > 0) else max(timeout, 180)
        )
        logger.info(
            "Running streaming agent=%s model=%s effort=%s cwd=%s idle_timeout=%ss max_timeout=%ss read_only=%s",
            self.name,
            effective_model or "default",
            (effort if effort is not None else self.effort) or "default",
            workspace_dir,
            effective_idle,
            timeout,
            read_only,
        )

        proc: Optional[asyncio.subprocess.Process] = None
        stderr_task: Optional[asyncio.Task[bytes]] = None
        segments: list[str] = []
        current_parts: list[str] = []
        final_response: Optional[str] = None
        stream_error: Optional[str] = None
        last_status: Optional[str] = None
        started_at = time.monotonic()

        try:
            stdin_mode = (
                asyncio.subprocess.PIPE
                if self.pass_prompt_via_stdin
                else asyncio.subprocess.DEVNULL
            )
            proc = await asyncio.create_subprocess_exec(
                *cmd,
                stdin=stdin_mode,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(workspace_dir),
                env=self.build_env(),
                limit=_STREAM_BUFFER_LIMIT,
            )
            self._register_process(task_key, proc)

            if self.pass_prompt_via_stdin and proc.stdin is not None:
                try:
                    proc.stdin.write(self.build_stdin_payload(prompt))
                    await proc.stdin.drain()
                except (BrokenPipeError, ConnectionResetError):
                    logger.debug("Subprocess closed stdin early for agent=%s", self.name)
                finally:
                    try:
                        proc.stdin.close()
                    except Exception:
                        pass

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
                            model_used=effective_model,
                        )
                    wait_limit = min(wait_limit, remaining_total)

                try:
                    raw_line, oversized = await _readline_safe(proc.stdout, wait_limit)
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
                        model_used=effective_model,
                    )

                if not raw_line:
                    break
                if oversized:
                    continue

                line = raw_line.decode("utf-8", errors="replace")
                status_text, text_delta, result_response, err_text, boundary = (
                    self.parse_stream_line(line)
                )

                if boundary and current_parts:
                    joined = "".join(current_parts).strip()
                    if joined:
                        segments.append(joined)
                    current_parts.clear()

                if text_delta:
                    current_parts.append(text_delta)
                if result_response is not None:
                    final_response = result_response
                if err_text:
                    stream_error = err_text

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
                model_used=effective_model,
            )
        except OSError as exc:
            return AgentResult(
                success=False,
                output="",
                error=f"Lỗi khởi chạy @{self.name}: {exc}",
                agent_name=self.name,
                model_used=effective_model,
            )
        finally:
            if stderr_task is not None and not stderr_task.done():
                stderr_task.cancel()
            if proc is not None:
                await _terminate_process(proc)
                self._unregister_process(task_key, proc)

        if current_parts:
            joined = "".join(current_parts).strip()
            if joined:
                segments.append(joined)

        stderr = stderr_bytes.decode("utf-8", errors="replace").strip()
        fallback_output = "\n\n".join(segments).strip()
        output = (final_response if final_response is not None else fallback_output).strip()

        if proc.returncode != 0 or stream_error:
            err_msg = stream_error or stderr or output or f"CLI thoát với mã lỗi {proc.returncode}."
            return AgentResult(
                success=False,
                output=output,
                error=err_msg,
                agent_name=self.name,
                model_used=effective_model,
            )

        return AgentResult(
            success=True,
            output=output,
            error=stderr,
            agent_name=self.name,
            model_used=effective_model,
        )

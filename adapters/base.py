from __future__ import annotations

import asyncio
import logging
import os
import shutil
from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)

StatusCallback = Callable[[str], Awaitable[None]]


@dataclass
class AgentResult:
    success: bool
    output: str
    error: str
    agent_name: str
    timed_out: bool = False
    cancelled: bool = False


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


class BaseAgentAdapter(ABC):
    name: str
    pass_prompt_via_stdin: bool = True

    def __init__(self, binary: str, model: str = "") -> None:
        self.binary = binary
        self.model = model.strip()
        self._active_processes: dict[str, asyncio.subprocess.Process] = {}

    def resolved_binary(self) -> Optional[str]:
        return resolve_executable(self.binary)

    def is_available(self) -> bool:
        return self.resolved_binary() is not None

    @abstractmethod
    def build_args(self, prompt: str = "") -> list[str]:
        """Return CLI arguments."""

    def build_env(self) -> Optional[dict[str, str]]:
        """Optional environment overrides for the subprocess."""
        return None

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
        return wrap_windows_script(resolved, self.build_args(prompt))

    async def cancel_task(self, task_key: str) -> bool:
        proc = self._active_processes.pop(task_key, None)
        if proc is None:
            return False
        await _terminate_process(proc)
        return True

    async def kill_all_processes(self) -> None:
        procs = list(self._active_processes.values())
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
    ) -> AgentResult:
        try:
            cmd = self.build_command(prompt=prompt, model=model)
        except FileNotFoundError as exc:
            return AgentResult(
                success=False,
                output="",
                error=str(exc),
                agent_name=self.name,
            )

        effective_timeout: Optional[float] = (
            float(timeout) if (timeout and timeout > 0) else None
        )
        logger.info(
            "Running agent=%s cwd=%s cmd=%s max_timeout=%ss",
            self.name,
            workspace_dir,
            cmd[0],
            timeout,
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
            self._active_processes[task_key] = proc

            communicate_coro = (
                proc.communicate(input=prompt.encode("utf-8"))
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

        stdout = stdout_bytes.decode("utf-8", errors="replace").strip()
        stderr = stderr_bytes.decode("utf-8", errors="replace").strip()

        if proc.returncode != 0:
            err_msg = stderr or stdout or f"CLI thoát với mã lỗi {proc.returncode}."
            return AgentResult(
                success=False,
                output=stdout,
                error=err_msg,
                agent_name=self.name,
            )

        return AgentResult(
            success=True,
            output=stdout,
            error=stderr,
            agent_name=self.name,
        )

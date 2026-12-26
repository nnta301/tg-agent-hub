from __future__ import annotations

import os
from typing import Optional

from adapters.base import BaseAgentAdapter


class ClaudeAdapter(BaseAgentAdapter):
    """Adapter for Claude Code CLI (`claude`)."""

    name = "claude"

    def __init__(
        self,
        binary: str,
        model: str = "",
        add_dirs: tuple[str, ...] = (),
        allowed_tools: tuple[str, ...] = (),
    ) -> None:
        super().__init__(binary=binary, model=model)
        self.add_dirs = tuple(d.strip() for d in add_dirs if d.strip())
        self.allowed_tools = tuple(t.strip() for t in allowed_tools if t.strip())

    def build_args(self, prompt: str = "") -> list[str]:
        args = ["-p", "--output-format", "text", "--permission-mode", "acceptEdits"]
        if self.model:
            args.extend(["--model", self.model])
        for directory in self.add_dirs:
            args.extend(["--add-dir", directory])
        if self.allowed_tools:
            args.append("--allowedTools")
            args.extend(self.allowed_tools)
        return args

    def build_env(self) -> Optional[dict[str, str]]:
        # Prevent nested-session refusal if bot was launched from inside Claude Code
        if "CLAUDECODE" not in os.environ:
            return None
        env = os.environ.copy()
        env.pop("CLAUDECODE", None)
        return env

from __future__ import annotations

from adapters.base import BaseAgentAdapter


class ClaudeAdapter(BaseAgentAdapter):
    """Adapter for Claude Code CLI (`claude`)."""

    name = "claude"

    def build_args(self, prompt: str = "") -> list[str]:
        args = ["-p", "--output-format", "text", "--permission-mode", "acceptEdits"]
        if self.model:
            args.extend(["--model", self.model])
        return args

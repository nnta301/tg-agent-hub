from __future__ import annotations

from adapters.base import BaseAgentAdapter


class CodexAdapter(BaseAgentAdapter):
    """Adapter for OpenAI Codex CLI (`codex`)."""

    name = "codex"

    def build_args(self, prompt: str = "") -> list[str]:
        args = ["exec", "-"]
        if self.model:
            args.extend(["-m", self.model])
        return args

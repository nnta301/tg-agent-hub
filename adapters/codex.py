from __future__ import annotations

from adapters.base import BaseAgentAdapter


class CodexAdapter(BaseAgentAdapter):
    """Adapter for OpenAI Codex CLI (`codex`)."""

    name = "codex"

    def build_args(
        self,
        prompt: str = "",
        model: str | None = None,
        effort: str | None = None,
        read_only: bool = False,
        extra_dirs: tuple[str, ...] = (),
    ) -> list[str]:
        effective_model = (model if model is not None else self.model).strip()
        args = ["exec"]
        if read_only:
            args.extend(["--sandbox", "read-only"])
        if effective_model:
            args.extend(["-m", effective_model])
        args.append("-")
        return args

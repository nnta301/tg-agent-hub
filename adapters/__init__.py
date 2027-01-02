from __future__ import annotations

from typing import TYPE_CHECKING

from adapters.agy import AgyAdapter
from adapters.base import BaseAgentAdapter
from adapters.claude import ClaudeAdapter
from adapters.codex import CodexAdapter

if TYPE_CHECKING:
    from bot.config import Config


def create_adapters(config: "Config") -> dict[str, BaseAgentAdapter]:
    return {
        "agy": AgyAdapter(
            binary=config.agy_bin,
            model=config.agy_model,
            mode=config.agy_mode,
            allow_commands=config.agy_allow_commands,
            skip_permissions=config.agy_skip_permissions,
        ),
        "claude": ClaudeAdapter(
            binary=config.claude_bin,
            model=config.claude_model,
            effort=config.claude_effort,
            add_dirs=config.claude_add_dirs,
            allowed_tools=config.claude_allowed_tools,
        ),
        "codex": CodexAdapter(
            binary=config.codex_bin,
            model=config.codex_model,
        ),
    }


__all__ = [
    "AgyAdapter",
    "BaseAgentAdapter",
    "ClaudeAdapter",
    "CodexAdapter",
    "create_adapters",
]

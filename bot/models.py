from __future__ import annotations

import re
from dataclasses import dataclass

_SAFE_MODEL_RE = re.compile(r"^[A-Za-z0-9._-]+$")
_VALID_EFFORTS = frozenset({"low", "medium", "high", "max"})
_EFFORT_MAP = {
    "low": "low",
    "med": "medium",
    "medium": "medium",
    "high": "high",
    "max": "max",
}

AGY_MODEL_ALIASES: dict[str, str] = {
    "neon": "gemini-4-neon-high",
    "neon-high": "gemini-4-neon-high",
    "neon-xhigh": "gemini-4-neon-xhigh",
    "neon-med": "gemini-4-neon-medium",
    "neon-medium": "gemini-4-neon-medium",
    "neon-low": "gemini-4-neon-low",
    "helium": "gemini-helium-medium",
    "helium-med": "gemini-helium-medium",
    "helium-medium": "gemini-helium-medium",
    "helium-high": "gemini-helium-high",
    "helium-xhigh": "gemini-helium-xhigh",
    "helium-low": "gemini-helium-low",
    "carbon": "gemini-4-carbon-high",
    "carbon-high": "gemini-4-carbon-high",
    "carbon-med": "gemini-4-carbon-medium",
    "carbon-medium": "gemini-4-carbon-medium",
    "carbon-low": "gemini-4-carbon-low",
    "hydrogen": "gemini-4-hydrogen-medium",
    "hydrogen-high": "gemini-4-hydrogen-high",
    "hydrogen-xhigh": "gemini-4-hydrogen-xhigh",
    "hydrogen-med": "gemini-4-hydrogen-medium",
    "hydrogen-medium": "gemini-4-hydrogen-medium",
    "hydrogen-low": "gemini-4-hydrogen-low",
    "orch": "gemini-pro-orchestrator-neon",
    "orch-neon": "gemini-pro-orchestrator-neon",
    "orch-carbon": "gemini-pro-orchestrator",
    "opus55": "claude-opus-5-5-high",
    "opus55-med": "claude-opus-5-5-medium",
    "opus55-low": "claude-opus-5-5-low",
    "sonnet55": "claude-sonnet-5-5-high",
    "sonnet55-med": "claude-sonnet-5-5-medium",
    "sonnet55-low": "claude-sonnet-5-5-low",
}

CLAUDE_MODEL_ALIASES: dict[str, str] = {
    "opus": "claude-opus-5-6",
    "5.6": "claude-opus-5-6",
    "opus56": "claude-opus-5-6",
    "opus-5.6": "claude-opus-5-6",
    "opus-5-6": "claude-opus-5-6",
    "opus55": "claude-opus-5-5",
    "opus-5.5": "claude-opus-5-5",
    "opus-5-5": "claude-opus-5-5",
    "sonnet": "sonnet",
    "sonnet55": "claude-sonnet-5-5",
    "sonnet-5.5": "claude-sonnet-5-5",
    "sonnet-5-5": "claude-sonnet-5-5",
    "haiku": "haiku",
}

_KNOWN_AGY_PREFIXES = ("gemini-", "claude-")
_KNOWN_CLAUDE_PREFIXES = ("claude-",)


class ModelAliasError(ValueError):
    """Raised when a user supplies an invalid or unsafe model/effort spec."""


@dataclass(frozen=True)
class ModelResolution:
    model: str
    effort: str = ""

    @property
    def display(self) -> str:
        if self.model and self.effort:
            return f"{self.model} (effort={self.effort})"
        return self.model or "mặc định CLI"


def validate_model_token(value: str) -> str:
    cleaned = value.strip()
    if not cleaned:
        return ""
    if not _SAFE_MODEL_RE.match(cleaned):
        raise ModelAliasError(
            f"Tên model `{cleaned}` chứa ký tự không hợp lệ (chỉ cho phép chữ, số, `.`, `_`, `-`)."
        )
    return cleaned


def resolve_model_spec(agent_name: str, spec: str) -> ModelResolution:
    """Resolve short alias or full model ID (with optional effort for Claude)."""
    agent = agent_name.strip().lower()
    raw = spec.strip()
    if not raw:
        return ModelResolution(model="", effort="")

    if agent == "agy":
        key = raw.lower()
        if key in AGY_MODEL_ALIASES:
            return ModelResolution(model=AGY_MODEL_ALIASES[key])
        cleaned = validate_model_token(raw)
        if cleaned.lower().startswith(_KNOWN_AGY_PREFIXES):
            return ModelResolution(model=cleaned)
        sample = ", ".join(
            f"`{k}`" for k in ("neon", "neon-xhigh", "helium", "helium-high", "carbon", "hydrogen")
        )
        raise ModelAliasError(
            f"Không nhận diện được model `{raw}` cho `@agy`.\n"
            f"Alias gợi ý: {sample}, hoặc dùng ID đầy đủ như `gemini-4-neon-high`."
        )

    if agent == "claude":
        effort = ""
        base = raw
        if ":" in raw:
            left, right = raw.rsplit(":", 1)
            mapped = _EFFORT_MAP.get(right.lower())
            if mapped is None:
                raise ModelAliasError(
                    f"Mức effort `{right}` không hợp lệ cho `@claude` (hỗ trợ: `low`, `med`/`medium`, `high`, `max`)."
                )
            base, effort = left.strip(), mapped
        else:
            for sep_suffix, mapped in _EFFORT_MAP.items():
                token = f"-{sep_suffix}"
                if raw.lower().endswith(token) and len(raw) > len(token):
                    base = raw[: -len(token)].strip()
                    effort = mapped
                    break

        key = base.lower()
        if key in CLAUDE_MODEL_ALIASES:
            return ModelResolution(model=CLAUDE_MODEL_ALIASES[key], effort=effort)
        cleaned = validate_model_token(base)
        if cleaned.lower().startswith(_KNOWN_CLAUDE_PREFIXES):
            return ModelResolution(model=cleaned, effort=effort)
        sample = ", ".join(
            f"`{k}`" for k in ("opus", "opus-high", "5.6-high", "sonnet", "sonnet-high", "haiku")
        )
        raise ModelAliasError(
            f"Không nhận diện được model `{raw}` cho `@claude`.\n"
            f"Alias gợi ý: {sample}, hoặc dùng ID đầy đủ như `claude-opus-5-6:high`."
        )

    if agent == "codex":
        cleaned = validate_model_token(raw)
        return ModelResolution(model=cleaned)

    cleaned = validate_model_token(raw)
    return ModelResolution(model=cleaned)


def parse_agent_model_token(token: str, available_names: set[str]) -> tuple[str, str]:
    """Parse `agent` or `agent:model_spec` (used by `/debate --a ...`)."""
    cleaned = token.strip().lstrip("@")
    if ":" in cleaned:
        agent, spec = cleaned.split(":", 1)
    else:
        agent, spec = cleaned, ""
    agent = agent.lower()
    if agent not in available_names:
        names = ", ".join(sorted(available_names))
        raise ModelAliasError(f"Agent `{agent}` không hợp lệ (hỗ trợ: {names}).")
    return agent, spec.strip()


def describe_model_aliases() -> str:
    return (
        "**Alias model hỗ trợ nhanh:**\n"
        "• `@agy`: `neon` (`neon-high`), `neon-xhigh`, `neon-med`, `helium` (`helium-med`), `helium-high`, `carbon`, `hydrogen`, `opus55`, `sonnet55`\n"
        "• `@claude`: `opus`, `opus-high`, `5.6-high`, `opus:max`, `sonnet`, `sonnet-high`, `haiku`\n"
        "• `@codex`: nhập trực tiếp tên model (vd `o3`, `gpt-5`)\n\n"
        "Ví dụ gọi lẻ 1 tin: `@agy:neon-high ...` hoặc `@claude:opus-high ...`\n"
        "Đổi mặc định cho chat: `/model agy neon` · `/model claude opus-high` · `/model reset`"
    )

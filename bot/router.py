from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Iterable

_ROUTE_RE = re.compile(
    r"^@([a-zA-Z0-9_-]+)(?::([a-zA-Z0-9_.:-]+))?(?:\s+([\s\S]*))?$"
)


@dataclass(frozen=True)
class AgentRoute:
    agent: str
    model_spec: str
    message: str
    explicit_agent: bool


def parse_agent_route(
    text: str,
    available_names: Iterable[str],
    default_agent: str,
) -> AgentRoute:
    """Extract an optional leading `@agent` or `@agent:model_spec` prefix.

    Unknown `@mentions` are left untouched and routed to `default_agent`.
    """
    stripped = text.strip()
    if not stripped:
        return AgentRoute(
            agent=default_agent,
            model_spec="",
            message="",
            explicit_agent=False,
        )

    valid = {name.lower() for name in available_names}
    match = _ROUTE_RE.match(stripped)
    if match:
        candidate = match.group(1).lower()
        model_spec = (match.group(2) or "").strip()
        rest = (match.group(3) or "").strip()
        if candidate in valid:
            return AgentRoute(
                agent=candidate,
                model_spec=model_spec,
                message=rest,
                explicit_agent=True,
            )

    return AgentRoute(
        agent=default_agent,
        model_spec="",
        message=stripped,
        explicit_agent=False,
    )


def parse_agent_prefix(
    text: str,
    available_names: Iterable[str],
    default_agent: str,
) -> tuple[str, str]:
    """Backward-compatible helper returning `(selected_agent, cleaned_message)`."""
    route = parse_agent_route(text, available_names, default_agent)
    return route.agent, route.message

from __future__ import annotations

import re
from typing import Iterable

_PREFIX_RE = re.compile(r"^@([a-zA-Z0-9_-]+)(?:\s+([\s\S]*))?$")


def parse_agent_prefix(
    text: str,
    available_names: Iterable[str],
    default_agent: str,
) -> tuple[str, str]:
    """Extract an optional leading `@agent` prefix.

    Returns `(selected_agent, cleaned_message)`. Unknown `@mentions` are left
    untouched and routed to `default_agent`.
    """
    stripped = text.strip()
    if not stripped:
        return default_agent, ""

    valid = {name.lower() for name in available_names}
    match = _PREFIX_RE.match(stripped)
    if match:
        candidate = match.group(1).lower()
        rest = (match.group(2) or "").strip()
        if candidate in valid:
            return candidate, rest

    return default_agent, stripped

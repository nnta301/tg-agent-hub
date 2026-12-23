from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path

_SAFE_KEY_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_TURN_MARKER = "### ["


class ContextStore:
    """Stores per-chat/topic short-term context and default agent preference."""

    def __init__(self, workspace_dir: Path, max_turns: int = 12) -> None:
        self.contexts_dir = workspace_dir / ".contexts"
        self.contexts_dir.mkdir(parents=True, exist_ok=True)
        self.state_file = self.contexts_dir / "state.json"
        self.max_turns = max_turns

    @staticmethod
    def make_key(chat_id: int, thread_id: int | None = None) -> str:
        if thread_id is None:
            return f"chat_{chat_id}"
        return f"chat_{chat_id}_topic_{thread_id}"

    def _context_path(self, context_key: str) -> Path:
        safe_key = _SAFE_KEY_RE.sub("_", context_key)
        return self.contexts_dir / f"{safe_key}.md"

    def _load_state(self) -> dict[str, dict[str, str]]:
        if not self.state_file.exists():
            return {}
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (json.JSONDecodeError, OSError):
            return {}

    def _save_state(self, state: dict[str, dict[str, str]]) -> None:
        self.state_file.write_text(
            json.dumps(state, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )

    def get_default_agent(self, context_key: str, fallback: str) -> str:
        state = self._load_state()
        entry = state.get(context_key)
        if isinstance(entry, dict) and entry.get("default_agent"):
            return entry["default_agent"]
        return fallback

    def set_default_agent(self, context_key: str, agent_name: str) -> None:
        state = self._load_state()
        entry = state.get(context_key, {})
        if not isinstance(entry, dict):
            entry = {}
        entry["default_agent"] = agent_name
        state[context_key] = entry
        self._save_state(state)

    def read_context(self, context_key: str) -> str:
        path = self._context_path(context_key)
        if not path.exists():
            return ""
        return path.read_text(encoding="utf-8").strip()

    def append_turn(
        self,
        context_key: str,
        agent_name: str,
        user_message: str,
        assistant_reply: str,
        timestamp: str | None = None,
    ) -> None:
        ts = timestamp or datetime.now().strftime("%Y-%m-%d %H:%M")
        reply_excerpt = assistant_reply.strip()
        if len(reply_excerpt) > 1200:
            reply_excerpt = reply_excerpt[:1200].rstrip() + "..."

        user_excerpt = user_message.strip()
        if len(user_excerpt) > 600:
            user_excerpt = user_excerpt[:600].rstrip() + "..."

        new_block = (
            f"{_TURN_MARKER}{ts} | @{agent_name}]\n"
            f"- **User:** {user_excerpt}\n"
            f"- **Agent:** {reply_excerpt}"
        )

        existing = self.read_context(context_key)
        turns = self._split_turns(existing)
        turns.append(new_block)
        if len(turns) > self.max_turns:
            turns = turns[-self.max_turns :]

        path = self._context_path(context_key)
        path.write_text("\n\n".join(turns) + "\n", encoding="utf-8")

    @staticmethod
    def _split_turns(content: str) -> list[str]:
        if not content.strip():
            return []
        parts = content.split(_TURN_MARKER)
        turns: list[str] = []
        for idx, part in enumerate(parts):
            cleaned = part.strip()
            if not cleaned:
                continue
            if idx == 0 and not content.startswith(_TURN_MARKER):
                turns.append(cleaned)
            else:
                turns.append(f"{_TURN_MARKER}{cleaned}")
        return turns

    def clear_context(self, context_key: str) -> None:
        path = self._context_path(context_key)
        if path.exists():
            path.unlink()

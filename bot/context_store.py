from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

_SAFE_KEY_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_TURN_MARKER = "### ["
_HISTORY_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.md$")


class ContextStore:
    """Stores per-chat/topic short-term context, daily history archive, and default agent."""

    def __init__(
        self,
        workspace_dir: Path,
        max_turns: int = 12,
        history_retention_days: int = 30,
    ) -> None:
        self.contexts_dir = workspace_dir / ".contexts"
        self.contexts_dir.mkdir(parents=True, exist_ok=True)
        self.history_dir = workspace_dir / ".history"
        self.history_dir.mkdir(parents=True, exist_ok=True)
        self.state_file = self.contexts_dir / "state.json"
        self.max_turns = max_turns
        self.history_retention_days = max(1, history_retention_days)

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

    def append_history(
        self,
        context_key: str,
        agent_name: str,
        user_message: str,
        assistant_reply: str = "",
        status: str = "OK",
        error: str = "",
        model: str = "",
        timestamp: datetime | None = None,
        tz_name: str = "Asia/Ho_Chi_Minh",
    ) -> Path:
        """Append a full turn or error record to the daily archive in `workspace/.history/`."""
        tz = ZoneInfo(tz_name)
        current = timestamp.astimezone(tz) if timestamp is not None else datetime.now(tz)
        date_str = current.strftime("%Y-%m-%d")
        ts_str = current.strftime("%Y-%m-%d %H:%M:%S")

        path = self.history_dir / f"{date_str}.md"
        is_new_file = not path.exists()

        meta_parts = [ts_str, context_key, f"@{agent_name}", status]
        if model.strip():
            meta_parts.append(f"model={model.strip()}")

        lines = [f"## [{' | '.join(meta_parts)}]"]
        cleaned_user = user_message.strip()
        if cleaned_user:
            lines.append(f"- **User:** {cleaned_user}")

        cleaned_reply = assistant_reply.strip()
        if cleaned_reply:
            if len(cleaned_reply) > 12000:
                cleaned_reply = cleaned_reply[:12000].rstrip() + "\n...[truncated]"
            lines.append(f"- **Agent:**\n{cleaned_reply}")

        cleaned_error = error.strip()
        if cleaned_error:
            if len(cleaned_error) > 3000:
                cleaned_error = cleaned_error[:3000].rstrip() + "...[truncated]"
            lines.append(f"- **Error:** {cleaned_error}")

        entry = "\n".join(lines) + "\n\n"
        with path.open("a", encoding="utf-8") as fh:
            if is_new_file:
                fh.write(f"# Nhật ký hội thoại & lỗi — {date_str}\n\n")
            fh.write(entry)

        if is_new_file:
            self.prune_old_history(now=current, tz_name=tz_name)

        return path

    def prune_old_history(
        self,
        keep_days: int | None = None,
        now: datetime | None = None,
        tz_name: str = "Asia/Ho_Chi_Minh",
    ) -> int:
        """Delete daily history files older than `keep_days`."""
        days = max(1, keep_days if keep_days is not None else self.history_retention_days)
        tz = ZoneInfo(tz_name)
        current = now.astimezone(tz) if now is not None else datetime.now(tz)
        cutoff_date = (current - timedelta(days=days)).date()

        removed = 0
        for item in self.history_dir.iterdir():
            if not item.is_file():
                continue
            match = _HISTORY_DATE_RE.match(item.name)
            if not match:
                continue
            try:
                file_date = datetime.strptime(match.group(1), "%Y-%m-%d").date()
            except ValueError:
                continue
            if file_date < cutoff_date:
                try:
                    item.unlink()
                    removed += 1
                except OSError:
                    pass
        return removed

    def list_recent_history_files(
        self,
        days: int = 7,
        now: datetime | None = None,
        tz_name: str = "Asia/Ho_Chi_Minh",
    ) -> list[Path]:
        """Return existing daily history files within the last `days` days (oldest first)."""
        tz = ZoneInfo(tz_name)
        current = now.astimezone(tz) if now is not None else datetime.now(tz)
        cutoff_date = (current - timedelta(days=max(1, days) - 1)).date()

        found: list[tuple[datetime, Path]] = []
        for item in self.history_dir.iterdir():
            if not item.is_file():
                continue
            match = _HISTORY_DATE_RE.match(item.name)
            if not match:
                continue
            try:
                parsed = datetime.strptime(match.group(1), "%Y-%m-%d")
            except ValueError:
                continue
            if parsed.date() >= cutoff_date:
                found.append((parsed, item))
        found.sort(key=lambda pair: pair[0])
        return [item for _, item in found]

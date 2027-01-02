from __future__ import annotations

import json
import logging
import os
import re
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

_SAFE_KEY_RE = re.compile(r"[^a-zA-Z0-9_-]+")
_TURN_MARKER = "### ["
_TURN_START_RE = re.compile(r"(?m)^(?=### \[\d{4}-\d{2}-\d{2} \d{2}:\d{2} \| @)")
_HISTORY_DATE_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\.md$")

_PROPOSALS_KEY = "__proposals__"
_SCHEDULER_KEY = "__scheduler__"
_RESTART_KEY = "__restart__"
_CHECKIN_DRAFTS_KEY = "__checkin_drafts__"
_MAX_PROPOSALS = 50


def _excerpt_head_tail(text: str, head: int = 400, tail: int = 1100) -> str:
    """Keep both opening context and final conclusion/proposal of a reply."""
    cleaned = text.strip()
    limit = head + tail
    if len(cleaned) <= limit + 30:
        return cleaned
    return (
        cleaned[:head].rstrip()
        + "\n...[lược bớt phần giữa]...\n"
        + cleaned[-tail:].lstrip()
    )


class ContextStore:
    """Stores per-chat/topic short-term context, daily history archive, and persistent state."""

    def __init__(
        self,
        workspace_dir: Path,
        max_turns: int = 12,
        max_chars: int = 12000,
        history_retention_days: int = 30,
    ) -> None:
        self.workspace_dir = workspace_dir
        self.contexts_dir = workspace_dir / ".contexts"
        self.contexts_dir.mkdir(parents=True, exist_ok=True)
        self.debates_dir = self.contexts_dir / "debates"
        self.debates_dir.mkdir(parents=True, exist_ok=True)
        self.history_dir = workspace_dir / ".history"
        self.history_dir.mkdir(parents=True, exist_ok=True)
        self.state_file = self.contexts_dir / "state.json"
        self.max_turns = max(1, max_turns)
        self.max_chars = max(1000, max_chars)
        self.history_retention_days = max(1, history_retention_days)

    @staticmethod
    def make_key(chat_id: int, thread_id: int | None = None) -> str:
        if thread_id is None:
            return f"chat_{chat_id}"
        return f"chat_{chat_id}_topic_{thread_id}"

    def _context_path(self, context_key: str) -> Path:
        safe_key = _SAFE_KEY_RE.sub("_", context_key)
        return self.contexts_dir / f"{safe_key}.md"

    def _load_state(self) -> dict[str, Any]:
        if not self.state_file.exists():
            return {}
        try:
            data = json.loads(self.state_file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
            raise ValueError("state.json root is not a dict")
        except (json.JSONDecodeError, ValueError, OSError) as exc:
            # Preserve corrupt file for diagnosis instead of silently wiping it
            backup = self.state_file.with_name(
                f"state.corrupt.{int(time.time())}.json"
            )
            try:
                os.replace(self.state_file, backup)
                logger.warning(
                    "Corrupt state.json backed up to %s (%s)", backup.name, exc
                )
            except OSError:
                logger.warning("Failed to back up corrupt state.json (%s)", exc)
            return {}

    def _save_state(self, state: dict[str, Any]) -> None:
        tmp_path = self.state_file.with_name(
            f".state.{os.getpid()}.{time.time_ns()}.tmp"
        )
        tmp_path.write_text(
            json.dumps(state, ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        os.replace(tmp_path, self.state_file)

    # ---------- Per-chat default agent & model overrides ----------

    def get_default_agent(self, context_key: str, fallback: str) -> str:
        state = self._load_state()
        entry = state.get(context_key)
        if isinstance(entry, dict) and entry.get("default_agent"):
            return str(entry["default_agent"])
        return fallback

    def set_default_agent(self, context_key: str, agent_name: str) -> None:
        state = self._load_state()
        entry = state.get(context_key, {})
        if not isinstance(entry, dict):
            entry = {}
        entry["default_agent"] = agent_name
        state[context_key] = entry
        self._save_state(state)

    def get_model_override(
        self, context_key: str, agent_name: str
    ) -> tuple[str, str]:
        state = self._load_state()
        entry = state.get(context_key)
        if not isinstance(entry, dict):
            return "", ""
        models = entry.get("models")
        if not isinstance(models, dict):
            return "", ""
        item = models.get(agent_name)
        if isinstance(item, dict):
            return str(item.get("model") or ""), str(item.get("effort") or "")
        if isinstance(item, str):
            return item, ""
        return "", ""

    def list_model_overrides(self, context_key: str) -> dict[str, tuple[str, str]]:
        state = self._load_state()
        entry = state.get(context_key)
        if not isinstance(entry, dict):
            return {}
        models = entry.get("models")
        if not isinstance(models, dict):
            return {}
        out: dict[str, tuple[str, str]] = {}
        for agent, item in models.items():
            if isinstance(item, dict):
                out[agent] = (str(item.get("model") or ""), str(item.get("effort") or ""))
            elif isinstance(item, str) and item:
                out[agent] = (item, "")
        return out

    def set_model_override(
        self,
        context_key: str,
        agent_name: str,
        model: str,
        effort: str = "",
    ) -> None:
        state = self._load_state()
        entry = state.get(context_key)
        if not isinstance(entry, dict):
            entry = {}
        models = entry.get("models")
        if not isinstance(models, dict):
            models = {}
        models[agent_name] = {"model": model, "effort": effort}
        entry["models"] = models
        state[context_key] = entry
        self._save_state(state)

    def clear_model_override(
        self, context_key: str, agent_name: str | None = None
    ) -> None:
        state = self._load_state()
        entry = state.get(context_key)
        if not isinstance(entry, dict):
            return
        models = entry.get("models")
        if not isinstance(models, dict):
            return
        if agent_name is None:
            entry.pop("models", None)
        else:
            models.pop(agent_name, None)
            if not models:
                entry.pop("models", None)
        state[context_key] = entry
        self._save_state(state)

    # ---------- Persistent proposals ----------

    def _prune_proposals_inplace(
        self, proposals: dict[str, dict[str, Any]], now_ts: float
    ) -> None:
        expired = [
            pid
            for pid, item in proposals.items()
            if not isinstance(item, dict)
            or float(item.get("expires_at") or 0) <= now_ts
        ]
        for pid in expired:
            proposals.pop(pid, None)
        if len(proposals) > _MAX_PROPOSALS:
            ordered = sorted(
                proposals.items(),
                key=lambda kv: float(kv[1].get("created_at") or 0),
            )
            for pid, _ in ordered[: len(proposals) - _MAX_PROPOSALS]:
                proposals.pop(pid, None)

    def save_proposal(
        self,
        proposal_id: str,
        payload: dict[str, Any],
        ttl_hours: int = 72,
    ) -> None:
        now_ts = time.time()
        state = self._load_state()
        proposals = state.get(_PROPOSALS_KEY)
        if not isinstance(proposals, dict):
            proposals = {}
        self._prune_proposals_inplace(proposals, now_ts)
        entry = dict(payload)
        entry.setdefault("created_at", now_ts)
        entry["expires_at"] = now_ts + max(1, ttl_hours) * 3600
        proposals[proposal_id] = entry
        self._prune_proposals_inplace(proposals, now_ts)
        state[_PROPOSALS_KEY] = proposals
        self._save_state(state)

    def pop_proposal(self, proposal_id: str) -> Optional[dict[str, Any]]:
        now_ts = time.time()
        state = self._load_state()
        proposals = state.get(_PROPOSALS_KEY)
        if not isinstance(proposals, dict):
            return None
        self._prune_proposals_inplace(proposals, now_ts)
        item = proposals.pop(proposal_id, None)
        state[_PROPOSALS_KEY] = proposals
        self._save_state(state)
        return item if isinstance(item, dict) else None

    # ---------- Persistent scheduler state ----------

    def get_scheduler_state(self) -> dict[str, Any]:
        state = self._load_state()
        sched = state.get(_SCHEDULER_KEY)
        if not isinstance(sched, dict):
            return {}
        return dict(sched)

    def set_scheduler_enabled(self, enabled: bool) -> None:
        state = self._load_state()
        sched = state.get(_SCHEDULER_KEY)
        if not isinstance(sched, dict):
            sched = {}
        sched["enabled"] = bool(enabled)
        state[_SCHEDULER_KEY] = sched
        self._save_state(state)

    def set_scheduler_last_slot(self, job_id: str, slot_iso: str) -> None:
        state = self._load_state()
        sched = state.get(_SCHEDULER_KEY)
        if not isinstance(sched, dict):
            sched = {}
        last_slots = sched.get("last_slots")
        if not isinstance(last_slots, dict):
            last_slots = {}
        last_slots[job_id] = slot_iso
        sched["last_slots"] = last_slots
        sched["initialized"] = True
        state[_SCHEDULER_KEY] = sched
        self._save_state(state)

    def clear_scheduler_last_slot(self, job_id: str, previous_slot: str | None) -> None:
        state = self._load_state()
        sched = state.get(_SCHEDULER_KEY)
        if not isinstance(sched, dict):
            return
        last_slots = sched.get("last_slots")
        if not isinstance(last_slots, dict):
            return
        if previous_slot:
            last_slots[job_id] = previous_slot
        else:
            last_slots.pop(job_id, None)
        sched["last_slots"] = last_slots
        state[_SCHEDULER_KEY] = sched
        self._save_state(state)

    def mark_scheduler_initialized(self) -> None:
        state = self._load_state()
        sched = state.get(_SCHEDULER_KEY)
        if not isinstance(sched, dict):
            sched = {}
        if sched.get("initialized"):
            return
        sched["initialized"] = True
        state[_SCHEDULER_KEY] = sched
        self._save_state(state)

    # ---------- Persistent restart marker ----------

    def save_restart_marker(
        self,
        chat_id: int,
        thread_id: int | None,
        update_id: int | None = None,
    ) -> None:
        state = self._load_state()
        state[_RESTART_KEY] = {
            "chat_id": chat_id,
            "thread_id": thread_id,
            "update_id": update_id,
            "requested_at": time.time(),
        }
        self._save_state(state)

    def pop_restart_marker(self, max_age_seconds: float = 300.0) -> Optional[dict[str, Any]]:
        state = self._load_state()
        marker = state.pop(_RESTART_KEY, None)
        if marker is None:
            return None
        self._save_state(state)
        if not isinstance(marker, dict):
            return None
        requested_at = float(marker.get("requested_at") or 0)
        if max_age_seconds > 0 and (time.time() - requested_at) > max_age_seconds:
            return None
        return marker

    # ---------- Evening check-in multi-select draft state ----------

    def get_checkin_draft(self, date_str: str) -> list[str]:
        state = self._load_state()
        drafts = state.get(_CHECKIN_DRAFTS_KEY)
        if not isinstance(drafts, dict):
            return []
        items = drafts.get(date_str)
        if not isinstance(items, list):
            return []
        return [str(x) for x in items]

    def set_checkin_draft(self, date_str: str, session_ids: list[str]) -> None:
        state = self._load_state()
        drafts = state.get(_CHECKIN_DRAFTS_KEY)
        if not isinstance(drafts, dict):
            drafts = {}
        # Keep only recent drafts (max 14 dates)
        if len(drafts) >= 14 and date_str not in drafts:
            for old_key in sorted(drafts.keys())[:-13]:
                drafts.pop(old_key, None)
        drafts[date_str] = list(dict.fromkeys(str(x) for x in session_ids))
        state[_CHECKIN_DRAFTS_KEY] = drafts
        self._save_state(state)

    def clear_checkin_draft(self, date_str: str) -> None:
        state = self._load_state()
        drafts = state.get(_CHECKIN_DRAFTS_KEY)
        if not isinstance(drafts, dict) or date_str not in drafts:
            return
        drafts.pop(date_str, None)
        state[_CHECKIN_DRAFTS_KEY] = drafts
        self._save_state(state)

    # ---------- Short-term conversation context ----------

    def read_context(self, context_key: str) -> str:
        path = self._context_path(context_key)
        if not path.exists():
            return ""
        raw = path.read_text(encoding="utf-8").strip()
        if len(raw) <= self.max_chars:
            return raw
        turns = self._split_turns(raw)
        trimmed = self._trim_turns(turns)
        return "\n\n".join(trimmed).strip()

    def _trim_turns(self, turns: list[str]) -> list[str]:
        kept = turns[-self.max_turns :]
        while len(kept) > 1 and len("\n\n".join(kept)) > self.max_chars:
            kept.pop(0)
        if len(kept) == 1 and len(kept[0]) > self.max_chars:
            kept[0] = kept[0][: self.max_chars].rstrip() + "..."
        return kept

    def append_turn(
        self,
        context_key: str,
        agent_name: str,
        user_message: str,
        assistant_reply: str,
        timestamp: str | None = None,
    ) -> None:
        ts = timestamp or datetime.now().strftime("%Y-%m-%d %H:%M")
        reply_excerpt = _excerpt_head_tail(assistant_reply, head=400, tail=1100)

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
        turns = self._trim_turns(turns)

        path = self._context_path(context_key)
        path.write_text("\n\n".join(turns) + "\n", encoding="utf-8")

    @staticmethod
    def _split_turns(content: str) -> list[str]:
        if not content.strip():
            return []
        if _TURN_START_RE.search(content):
            parts = _TURN_START_RE.split(content)
            return [p.strip() for p in parts if p.strip()]
        # Legacy fallback for tests or older context files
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

    # ---------- Debate transcript archive ----------

    def save_debate_transcript(self, filename: str, content: str) -> Path:
        safe_name = re.sub(r"[^a-zA-Z0-9._-]", "_", filename)
        path = self.debates_dir / safe_name
        path.write_text(content, encoding="utf-8")
        self.prune_old_debates()
        return path

    def prune_old_debates(self, keep_days: int = 30) -> int:
        cutoff = time.time() - max(1, keep_days) * 86400
        removed = 0
        for item in self.debates_dir.iterdir():
            if not item.is_file():
                continue
            try:
                if item.stat().st_mtime < cutoff:
                    item.unlink()
                    removed += 1
            except OSError:
                pass
        return removed

    # ---------- Daily history archive ----------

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

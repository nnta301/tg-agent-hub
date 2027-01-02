from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv


def _parse_allowed_user_ids(raw: str) -> set[int]:
    ids: set[int] = set()
    for part in raw.split(","):
        cleaned = part.strip()
        if not cleaned:
            continue
        ids.add(int(cleaned))
    return ids


def _parse_csv_tuple(raw: str) -> tuple[str, ...]:
    return tuple(part.strip() for part in raw.split(",") if part.strip())


def _parse_bool(raw: str) -> bool:
    return raw.strip().lower() in {"1", "true", "yes", "on"}


@dataclass(frozen=True)
class Config:
    telegram_bot_token: str
    allowed_user_ids: set[int]
    default_agent: str
    timezone: str
    debounce_seconds: float
    cli_timeout_seconds: int
    cli_idle_timeout_seconds: int
    agy_bin: str
    agy_model: str
    agy_mode: str
    agy_allow_commands: tuple[str, ...]
    agy_skip_permissions: bool
    claude_bin: str
    claude_add_dirs: tuple[str, ...]
    claude_allowed_tools: tuple[str, ...]
    codex_bin: str
    daily_briefing_chat_id: int | None
    morning_briefing_time: str
    evening_checkin_time: str
    weekly_review_day: str
    weekly_review_time: str
    weekly_review_model: str
    history_retention_days: int
    project_root: Path
    workspace_dir: Path
    # Optional fields appended at the end for backward compatibility with direct Config(...) calls
    claude_model: str = ""
    claude_effort: str = ""
    codex_model: str = ""
    context_max_chars: int = 12000
    proposal_ttl_hours: int = 72
    daily_catchup_hours: float = 3.0
    weekly_catchup_hours: float = 12.0
    weekly_catchup_min_hour: int = 7
    document_retention_hours: int = 24
    evening_checkin_late_days: tuple[str, ...] = ("t3", "t6")
    evening_checkin_late_time: str = "22:45"
    study_step4_enabled: bool = False

    @classmethod
    def from_env(cls, env_path: Path | None = None) -> "Config":
        project_root = Path(__file__).resolve().parent.parent
        load_dotenv(dotenv_path=env_path or (project_root / ".env"), override=True)

        token = os.getenv("TELEGRAM_BOT_TOKEN", "").strip()
        raw_ids = os.getenv("ALLOWED_USER_IDS", "").strip()
        allowed_ids = _parse_allowed_user_ids(raw_ids) if raw_ids else set()

        default_agent = os.getenv("DEFAULT_AGENT", "agy").strip().lower() or "agy"
        timezone = os.getenv("TIMEZONE", "Asia/Ho_Chi_Minh").strip() or "Asia/Ho_Chi_Minh"
        debounce_seconds = float(os.getenv("DEBOUNCE_SECONDS", "2.5"))
        cli_timeout_seconds = int(os.getenv("CLI_TIMEOUT_SECONDS", "900"))
        cli_idle_timeout_seconds = int(os.getenv("CLI_IDLE_TIMEOUT_SECONDS", "180"))

        agy_bin = os.getenv("AGY_BIN", "agy").strip() or "agy"
        agy_model = os.getenv("AGY_MODEL", "").strip()
        agy_mode = os.getenv("AGY_MODE", "auto").strip() or "auto"
        agy_allow_commands = _parse_csv_tuple(os.getenv("AGY_ALLOW_COMMANDS", "gcalendar"))
        agy_skip_permissions = _parse_bool(os.getenv("AGY_SKIP_PERMISSIONS", "false"))
        claude_bin = os.getenv("CLAUDE_BIN", "claude").strip() or "claude"
        claude_model = os.getenv("CLAUDE_MODEL", "").strip()
        claude_effort = os.getenv("CLAUDE_EFFORT", "").strip().lower()
        claude_add_dirs = _parse_csv_tuple(os.getenv("CLAUDE_ADD_DIRS", ""))
        claude_allowed_tools = _parse_csv_tuple(os.getenv("CLAUDE_ALLOWED_TOOLS", ""))
        codex_bin = os.getenv("CODEX_BIN", "codex").strip() or "codex"
        codex_model = os.getenv("CODEX_MODEL", "").strip()
        raw_briefing_chat = os.getenv("DAILY_BRIEFING_CHAT_ID", "").strip()
        daily_briefing_chat_id = int(raw_briefing_chat) if raw_briefing_chat else None
        morning_briefing_time = os.getenv("MORNING_BRIEFING_TIME", "07:00").strip()
        evening_checkin_time = os.getenv("EVENING_CHECKIN_TIME", "22:05").strip()
        evening_checkin_late_days = _parse_csv_tuple(
            os.getenv("EVENING_CHECKIN_LATE_DAYS", "t3,t6")
        )
        evening_checkin_late_time = os.getenv("EVENING_CHECKIN_LATE_TIME", "22:45").strip()
        study_step4_enabled = _parse_bool(os.getenv("STUDY_STEP4_ENABLED", "false"))
        weekly_review_day = os.getenv("WEEKLY_REVIEW_DAY", "sun").strip() or "sun"
        weekly_review_time = os.getenv("WEEKLY_REVIEW_TIME", "21:00").strip()
        weekly_review_model = (
            os.getenv("WEEKLY_REVIEW_MODEL", "gemini-4-neon-high").strip()
            or "gemini-4-neon-high"
        )
        history_retention_days = max(1, int(os.getenv("HISTORY_RETENTION_DAYS", "30")))
        context_max_chars = max(1000, int(os.getenv("CONTEXT_MAX_CHARS", "12000")))
        proposal_ttl_hours = max(1, int(os.getenv("PROPOSAL_TTL_HOURS", "72")))
        daily_catchup_hours = max(0.0, float(os.getenv("SCHEDULER_DAILY_CATCHUP_HOURS", "3")))
        weekly_catchup_hours = max(0.0, float(os.getenv("SCHEDULER_WEEKLY_CATCHUP_HOURS", "12")))
        weekly_catchup_min_hour = max(
            0, min(23, int(os.getenv("SCHEDULER_WEEKLY_MIN_HOUR", "7")))
        )
        document_retention_hours = max(
            1, int(os.getenv("DOCUMENT_RETENTION_HOURS", "24"))
        )

        workspace_dir = project_root / "workspace"
        return cls(
            telegram_bot_token=token,
            allowed_user_ids=allowed_ids,
            default_agent=default_agent,
            timezone=timezone,
            debounce_seconds=debounce_seconds,
            cli_timeout_seconds=cli_timeout_seconds,
            cli_idle_timeout_seconds=cli_idle_timeout_seconds,
            agy_bin=agy_bin,
            agy_model=agy_model,
            agy_mode=agy_mode,
            agy_allow_commands=agy_allow_commands,
            agy_skip_permissions=agy_skip_permissions,
            claude_bin=claude_bin,
            claude_add_dirs=claude_add_dirs,
            claude_allowed_tools=claude_allowed_tools,
            codex_bin=codex_bin,
            daily_briefing_chat_id=daily_briefing_chat_id,
            morning_briefing_time=morning_briefing_time,
            evening_checkin_time=evening_checkin_time,
            weekly_review_day=weekly_review_day,
            weekly_review_time=weekly_review_time,
            weekly_review_model=weekly_review_model,
            history_retention_days=history_retention_days,
            project_root=project_root,
            workspace_dir=workspace_dir,
            claude_model=claude_model,
            claude_effort=claude_effort,
            codex_model=codex_model,
            context_max_chars=context_max_chars,
            proposal_ttl_hours=proposal_ttl_hours,
            daily_catchup_hours=daily_catchup_hours,
            weekly_catchup_hours=weekly_catchup_hours,
            weekly_catchup_min_hour=weekly_catchup_min_hour,
            document_retention_hours=document_retention_hours,
            evening_checkin_late_days=evening_checkin_late_days,
            evening_checkin_late_time=evening_checkin_late_time,
            study_step4_enabled=study_step4_enabled,
        )

    def effective_briefing_chat_id(self) -> int | None:
        if self.daily_briefing_chat_id is not None:
            return self.daily_briefing_chat_id
        if self.allowed_user_ids:
            return min(self.allowed_user_ids)
        return None

    def validate_for_run(self) -> None:
        if not self.telegram_bot_token:
            raise ValueError(
                "Thiếu TELEGRAM_BOT_TOKEN trong file .env (lấy từ @BotFather)."
            )
        if not self.allowed_user_ids:
            raise ValueError(
                "Thiếu ALLOWED_USER_IDS trong file .env (điền Telegram user_id của bạn để bảo mật)."
            )
        if not self.workspace_dir.exists():
            raise ValueError(f"Không tìm thấy thư mục workspace: {self.workspace_dir}")

from __future__ import annotations

import logging
import os
import re
from collections.abc import Iterable
from logging.handlers import RotatingFileHandler
from pathlib import Path

_TG_BOT_TOKEN_RE = re.compile(r"bot\d+:[A-Za-z0-9_-]{20,}")
_BARE_TG_TOKEN_RE = re.compile(r"\b\d{7,12}:[A-Za-z0-9_-]{30,}\b")
_LOG_FORMAT = "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"


def redact_secrets(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Replace Telegram bot tokens and explicit secrets with safe placeholders."""
    if not text:
        return text
    result = text
    for secret in extra_secrets:
        cleaned = (secret or "").strip()
        if cleaned and cleaned in result:
            result = result.replace(cleaned, "<REDACTED_TOKEN>")
    result = _TG_BOT_TOKEN_RE.sub("bot<REDACTED>", result)
    result = _BARE_TG_TOKEN_RE.sub("<REDACTED_TOKEN>", result)
    return result


class RedactingFormatter(logging.Formatter):
    """Formatter that redacts tokens across msg, args, and rendered tracebacks."""

    def __init__(
        self,
        fmt: str = _LOG_FORMAT,
        extra_secrets: Iterable[str] = (),
    ) -> None:
        super().__init__(fmt)
        self._extra_secrets = tuple(
            s.strip() for s in extra_secrets if isinstance(s, str) and s.strip()
        )

    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        return redact_secrets(rendered, self._extra_secrets)


def configure_logging(
    project_root: Path,
    extra_secrets: Iterable[str] = (),
) -> Path:
    """Configure rotating file + console logging with universal token redaction."""
    logs_dir = project_root / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_file = logs_dir / "bot.log"

    formatter = RedactingFormatter(_LOG_FORMAT, extra_secrets=extra_secrets)
    root = logging.getLogger()
    root.setLevel(logging.INFO)

    if not root.handlers:
        stream_handler = logging.StreamHandler()
        stream_handler.setFormatter(formatter)
        root.addHandler(stream_handler)

        file_handler = RotatingFileHandler(
            log_file,
            maxBytes=2 * 1024 * 1024,
            backupCount=3,
            encoding="utf-8",
        )
        file_handler.setFormatter(formatter)
        root.addHandler(file_handler)
    else:
        for handler in root.handlers:
            handler.setFormatter(formatter)

    # Avoid logging full Telegram Bot API URLs (which contain the bot token)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    return log_file


def close_file_handlers() -> None:
    """Flush and close FileHandlers before self-restart on Windows."""
    root = logging.getLogger()
    for handler in list(root.handlers):
        try:
            handler.flush()
        except Exception:
            pass
        if isinstance(handler, logging.FileHandler):
            try:
                handler.close()
                root.removeHandler(handler)
            except Exception:
                pass


def redact_log_file(log_path: Path, extra_secrets: Iterable[str] = ()) -> int:
    """Redact plaintext tokens in an existing log file in place. Returns number of lines changed."""
    if not log_path.exists():
        return 0
    lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
    changed = 0
    out_lines: list[str] = []
    for line in lines:
        cleaned = redact_secrets(line, extra_secrets)
        if cleaned != line:
            changed += 1
        out_lines.append(cleaned)
    if changed:
        tmp_path = log_path.with_suffix(log_path.suffix + ".tmp")
        tmp_path.write_text("".join(out_lines), encoding="utf-8")
        os.replace(tmp_path, log_path)
    return changed

from __future__ import annotations

import logging
import os
import subprocess
import sys
from pathlib import Path

from bot.attachments import (
    PendingAttachment,
    PendingImage,
    build_image_instruction,
    extract_pending_image,
    select_image_agent,
)
from bot.config import Config
from bot.hub import TelegramAgentHub
from bot.logging_setup import close_file_handlers, configure_logging, redact_log_file

logger = logging.getLogger("tg-agent-hub")

__all__ = [
    "PendingAttachment",
    "PendingImage",
    "TelegramAgentHub",
    "build_image_instruction",
    "configure_logging",
    "extract_pending_image",
    "main",
    "select_image_agent",
]


def _spawn_replacement_process(project_root: Path) -> None:
    """Launch a fresh detached `python -m bot.main` process after current instance shuts down."""
    cmd = [sys.executable, "-m", "bot.main"]
    kwargs: dict = {
        "cwd": str(project_root),
        "stdin": subprocess.DEVNULL,
        "stdout": subprocess.DEVNULL,
        "stderr": subprocess.DEVNULL,
    }
    if os.name == "nt":
        creationflags = (
            getattr(subprocess, "DETACHED_PROCESS", 0)
            | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            | getattr(subprocess, "CREATE_NO_WINDOW", 0)
        )
        kwargs["creationflags"] = creationflags
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(cmd, **kwargs)


def main(argv: list[str] | None = None) -> None:
    args = list(sys.argv[1:] if argv is None else argv)
    config = Config.from_env()

    if "--check" in args:
        config.validate_for_run()
        hub = TelegramAgentHub(config)
        hub.build_application()
        print("TG_AGENT_HUB_CHECK_OK")
        return

    try:
        redact_log_file(
            config.project_root / "logs" / "bot.log",
            extra_secrets=(config.telegram_bot_token,),
        )
    except OSError:
        pass
    configure_logging(config.project_root, extra_secrets=(config.telegram_bot_token,))
    config.validate_for_run()
    hub = TelegramAgentHub(config)
    hub.run()

    if hub.restart_requested:
        logger.info("Polling stopped cleanly; spawning replacement tg-agent-hub process...")
        close_file_handlers()
        _spawn_replacement_process(config.project_root)


if __name__ == "__main__":
    main()

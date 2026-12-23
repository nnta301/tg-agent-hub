from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

_HHMM_RE = re.compile(r"^(\d{1,2}):(\d{2})$")

ScheduledCallback = Callable[[], Awaitable[None]]


def parse_hhmm(value: str) -> tuple[int, int] | None:
    """Parse `HH:MM` (24-hour clock). Returns `(hour, minute)` or `None`."""
    cleaned = value.strip()
    if not cleaned:
        return None
    match = _HHMM_RE.match(cleaned)
    if not match:
        return None
    hour = int(match.group(1))
    minute = int(match.group(2))
    if not (0 <= hour <= 23 and 0 <= minute <= 59):
        return None
    return hour, minute


def seconds_until_next(
    hour: int,
    minute: int,
    tz_name: str,
    now: datetime | None = None,
) -> float:
    """Compute seconds from `now` until the next occurrence of `hour:minute` in `tz_name`."""
    tz = ZoneInfo(tz_name)
    current = now.astimezone(tz) if now is not None else datetime.now(tz)
    target = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= current:
        target += timedelta(days=1)
    return (target - current).total_seconds()


@dataclass
class DailyJob:
    name: str
    hour: int
    minute: int
    callback: ScheduledCallback

    @property
    def label(self) -> str:
        return f"{self.hour:02d}:{self.minute:02d}"


class DailyScheduler:
    """Lightweight asyncio scheduler for daily morning/evening check-ins."""

    def __init__(self, tz_name: str, jobs: list[DailyJob] | None = None) -> None:
        self.tz_name = tz_name
        self.jobs: list[DailyJob] = list(jobs) if jobs else []
        self._enabled: bool = True
        self._tasks: list[asyncio.Task[None]] = []

    @property
    def enabled(self) -> bool:
        return self._enabled

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = enabled

    def add_job(self, name: str, hhmm: str, callback: ScheduledCallback) -> bool:
        parsed = parse_hhmm(hhmm)
        if parsed is None:
            return False
        hour, minute = parsed
        self.jobs.append(DailyJob(name=name, hour=hour, minute=minute, callback=callback))
        return True

    def describe(self) -> str:
        if not self.jobs:
            return "Chưa cấu hình khung giờ nhắc lịch nào (chỉnh MORNING_BRIEFING_TIME / EVENING_CHECKIN_TIME trong .env)."
        status = "🟢 Đang bật" if self._enabled else "⏸️ Đang tạm tắt"
        lines = [f"⏰ Lịch nhắc chủ động ({status}, múi giờ {self.tz_name}):"]
        for job in self.jobs:
            lines.append(f"• {job.name}: {job.label} hằng ngày")
        lines.append("\nDùng /schedule on hoặc /schedule off để bật/tắt nhanh.")
        return "\n".join(lines)

    def start(self) -> None:
        if self._tasks:
            return
        for job in self.jobs:
            task = asyncio.create_task(self._run_job_loop(job))
            self._tasks.append(task)
        if self._tasks:
            logger.info("Started %d daily scheduler job(s)", len(self._tasks))

    async def stop(self) -> None:
        tasks = list(self._tasks)
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_job_loop(self, job: DailyJob) -> None:
        while True:
            wait_seconds = seconds_until_next(job.hour, job.minute, self.tz_name)
            logger.info(
                "Scheduler job '%s' scheduled for %s (in %.0fs)",
                job.name,
                job.label,
                wait_seconds,
            )
            try:
                await asyncio.sleep(wait_seconds)
            except asyncio.CancelledError:
                return

            if self._enabled:
                try:
                    logger.info("Triggering scheduled job '%s'", job.name)
                    await job.callback()
                except Exception:
                    logger.exception("Scheduled job '%s' failed", job.name)
            else:
                logger.info("Skipped scheduled job '%s' (scheduler paused)", job.name)

            # Avoid firing twice in the same minute
            try:
                await asyncio.sleep(61)
            except asyncio.CancelledError:
                return

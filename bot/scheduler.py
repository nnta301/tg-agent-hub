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

WEEKDAY_NAMES_VI = (
    "Thứ Hai",
    "Thứ Ba",
    "Thứ Tư",
    "Thứ Năm",
    "Thứ Sáu",
    "Thứ Bảy",
    "Chủ Nhật",
)

_WEEKDAY_ALIASES: dict[str, int] = {
    "0": 0,
    "mon": 0,
    "monday": 0,
    "t2": 0,
    "thu2": 0,
    "thu 2": 0,
    "thứ 2": 0,
    "thứ hai": 0,
    "1": 1,
    "tue": 1,
    "tues": 1,
    "tuesday": 1,
    "t3": 1,
    "thu3": 1,
    "thu 3": 1,
    "thứ 3": 1,
    "thứ ba": 1,
    "2": 2,
    "wed": 2,
    "wednesday": 2,
    "t4": 2,
    "thu4": 2,
    "thu 4": 2,
    "thứ 4": 2,
    "thứ tư": 2,
    "3": 3,
    "thu": 3,
    "thur": 3,
    "thurs": 3,
    "thursday": 3,
    "t5": 3,
    "thu5": 3,
    "thu 5": 3,
    "thứ 5": 3,
    "thứ năm": 3,
    "4": 4,
    "fri": 4,
    "friday": 4,
    "t6": 4,
    "thu6": 4,
    "thu 6": 4,
    "thứ 6": 4,
    "thứ sáu": 4,
    "5": 5,
    "sat": 5,
    "saturday": 5,
    "t7": 5,
    "thu7": 5,
    "thu 7": 5,
    "thứ 7": 5,
    "thứ bảy": 5,
    "6": 6,
    "sun": 6,
    "sunday": 6,
    "cn": 6,
    "chunhat": 6,
    "chu nhat": 6,
    "chủ nhật": 6,
}

ScheduledCallback = Callable[[], Awaitable[None]]


def parse_weekday(value: str | int) -> int | None:
    """Parse a weekday into Python's 0 (Monday) .. 6 (Sunday) range."""
    if isinstance(value, int):
        return value if 0 <= value <= 6 else None
    cleaned = re.sub(r"\s+", " ", value.strip().lower())
    if not cleaned:
        return None
    return _WEEKDAY_ALIASES.get(cleaned)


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
    weekday: int | None = None,
) -> float:
    """Compute seconds from `now` until the next occurrence of `hour:minute` (daily or weekly) in `tz_name`."""
    tz = ZoneInfo(tz_name)
    current = now.astimezone(tz) if now is not None else datetime.now(tz)
    if weekday is None:
        target = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if target <= current:
            target += timedelta(days=1)
        return (target - current).total_seconds()

    if not (0 <= weekday <= 6):
        raise ValueError(f"Invalid weekday: {weekday}")
    days_ahead = (weekday - current.weekday()) % 7
    target = (current + timedelta(days=days_ahead)).replace(
        hour=hour, minute=minute, second=0, microsecond=0
    )
    if target <= current:
        target += timedelta(days=7)
    return (target - current).total_seconds()


@dataclass
class DailyJob:
    name: str
    hour: int
    minute: int
    callback: ScheduledCallback
    weekday: int | None = None

    @property
    def label(self) -> str:
        return f"{self.hour:02d}:{self.minute:02d}"

    @property
    def schedule_text(self) -> str:
        if self.weekday is None:
            return f"{self.label} hằng ngày"
        return f"{WEEKDAY_NAMES_VI[self.weekday]} {self.label} hằng tuần"


class DailyScheduler:
    """Lightweight asyncio scheduler for daily and weekly proactive jobs."""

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

    def add_job(
        self,
        name: str,
        hhmm: str,
        callback: ScheduledCallback,
        weekday: int | None = None,
    ) -> bool:
        parsed = parse_hhmm(hhmm)
        if parsed is None:
            return False
        if weekday is not None and not (0 <= weekday <= 6):
            return False
        hour, minute = parsed
        self.jobs.append(
            DailyJob(
                name=name,
                hour=hour,
                minute=minute,
                callback=callback,
                weekday=weekday,
            )
        )
        return True

    def add_weekly_job(
        self,
        name: str,
        weekday: str | int,
        hhmm: str,
        callback: ScheduledCallback,
    ) -> bool:
        parsed_day = parse_weekday(weekday)
        if parsed_day is None:
            return False
        return self.add_job(name=name, hhmm=hhmm, callback=callback, weekday=parsed_day)

    def describe(self) -> str:
        if not self.jobs:
            return "Chưa cấu hình khung giờ nhắc lịch nào (chỉnh MORNING_BRIEFING_TIME / EVENING_CHECKIN_TIME / WEEKLY_REVIEW_TIME trong .env)."
        status = "🟢 Đang bật" if self._enabled else "⏸️ Đang tạm tắt"
        lines = [f"⏰ Lịch tự động ({status}, múi giờ {self.tz_name}):"]
        for job in self.jobs:
            lines.append(f"• {job.name}: {job.schedule_text}")
        lines.append("\nDùng /schedule on hoặc /schedule off để bật/tắt nhanh.")
        return "\n".join(lines)

    def start(self) -> None:
        if self._tasks:
            return
        for job in self.jobs:
            task = asyncio.create_task(self._run_job_loop(job))
            self._tasks.append(task)
        if self._tasks:
            logger.info("Started %d scheduled job(s)", len(self._tasks))

    async def stop(self) -> None:
        tasks = list(self._tasks)
        self._tasks.clear()
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    async def _run_job_loop(self, job: DailyJob) -> None:
        while True:
            wait_seconds = seconds_until_next(
                job.hour,
                job.minute,
                self.tz_name,
                weekday=job.weekday,
            )
            logger.info(
                "Scheduler job '%s' scheduled for %s (in %.0fs)",
                job.name,
                job.schedule_text,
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

from __future__ import annotations

import asyncio
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Optional
from zoneinfo import ZoneInfo

if TYPE_CHECKING:
    from bot.context_store import ContextStore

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

WEEKDAY_SHORT_VI = ("T2", "T3", "T4", "T5", "T6", "T7", "CN")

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
    weekday_times: dict[int, tuple[int, int]] | None = None,
) -> float:
    """Compute seconds from `now` until the next occurrence of `hour:minute` (daily or weekly) in `tz_name`."""
    tz = ZoneInfo(tz_name)
    current = now.astimezone(tz) if now is not None else datetime.now(tz)
    if weekday is None:
        if weekday_times:
            h_today, m_today = weekday_times.get(current.weekday(), (hour, minute))
            target = current.replace(hour=h_today, minute=m_today, second=0, microsecond=0)
            if target <= current:
                next_day = current + timedelta(days=1)
                h_next, m_next = weekday_times.get(next_day.weekday(), (hour, minute))
                target = next_day.replace(hour=h_next, minute=m_next, second=0, microsecond=0)
            return (target - current).total_seconds()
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


def most_recent_slot(
    hour: int,
    minute: int,
    tz_name: str,
    now: datetime,
    weekday: int | None = None,
    weekday_times: dict[int, tuple[int, int]] | None = None,
) -> datetime:
    """Return the most recent scheduled occurrence `<= now` in `tz_name`."""
    tz = ZoneInfo(tz_name)
    current = now.astimezone(tz)
    if weekday is None:
        if weekday_times:
            h_today, m_today = weekday_times.get(current.weekday(), (hour, minute))
            slot = current.replace(hour=h_today, minute=m_today, second=0, microsecond=0)
            if slot > current:
                prev_day = current - timedelta(days=1)
                h_prev, m_prev = weekday_times.get(prev_day.weekday(), (hour, minute))
                slot = prev_day.replace(hour=h_prev, minute=m_prev, second=0, microsecond=0)
            return slot
        slot = current.replace(hour=hour, minute=minute, second=0, microsecond=0)
        if slot > current:
            slot -= timedelta(days=1)
        return slot

    days_back = (current.weekday() - weekday) % 7
    slot = (current - timedelta(days=days_back)).replace(
        hour=hour, minute=minute, second=0, microsecond=0
    )
    if slot > current:
        slot -= timedelta(days=7)
    return slot


@dataclass
class DailyJob:
    name: str
    hour: int
    minute: int
    callback: ScheduledCallback
    weekday: int | None = None
    job_id: str = ""
    catchup_hours: float = 3.0
    catchup_same_day: bool = True
    catchup_min_hour: int = 0
    weekday_times: dict[int, tuple[int, int]] | None = None

    def __post_init__(self) -> None:
        if not self.job_id:
            self.job_id = re.sub(r"[^a-zA-Z0-9_-]+", "_", self.name.lower()).strip("_") or "job"

    @property
    def label(self) -> str:
        return f"{self.hour:02d}:{self.minute:02d}"

    @property
    def schedule_text(self) -> str:
        if self.weekday is None:
            if self.weekday_times:
                grouped: dict[str, list[str]] = {}
                for wd in sorted(self.weekday_times):
                    h, m = self.weekday_times[wd]
                    hm = f"{h:02d}:{m:02d}"
                    if hm == self.label:
                        continue
                    grouped.setdefault(hm, []).append(WEEKDAY_SHORT_VI[wd])
                if grouped:
                    notes = "; ".join(f"{'/'.join(days)}: {hm}" for hm, days in grouped.items())
                    return f"{self.label} hằng ngày ({notes})"
            return f"{self.label} hằng ngày"
        return f"{WEEKDAY_NAMES_VI[self.weekday]} {self.label} hằng tuần"


class DailyScheduler:
    """Real-clock polling scheduler with persistent catch-up & anti-duplicate tracking."""

    def __init__(
        self,
        tz_name: str,
        jobs: list[DailyJob] | None = None,
        context_store: Optional["ContextStore"] = None,
        tick_seconds: float = 30.0,
        now_fn: Optional[Callable[[], datetime]] = None,
        maintenance_callback: Optional[ScheduledCallback] = None,
    ) -> None:
        self.tz_name = tz_name
        self.jobs: list[DailyJob] = list(jobs) if jobs else []
        self._store = context_store
        self._tick_seconds = max(1.0, tick_seconds)
        self._now_fn = now_fn or (lambda: datetime.now(ZoneInfo(self.tz_name)))
        self._maintenance_callback = maintenance_callback
        self._last_maintenance_day: str = ""
        self._enabled: bool = True
        self._last_slots: dict[str, str] = {}
        self._initialized: bool = False
        self._in_flight: set[str] = set()
        self._task: Optional[asyncio.Task[None]] = None
        self._load_persisted_state()

    def _load_persisted_state(self) -> None:
        if self._store is None:
            return
        saved = self._store.get_scheduler_state()
        if not saved:
            return
        if "enabled" in saved:
            self._enabled = bool(saved["enabled"])
        last_slots = saved.get("last_slots")
        if isinstance(last_slots, dict):
            self._last_slots = {str(k): str(v) for k, v in last_slots.items()}
        self._initialized = bool(saved.get("initialized") or self._last_slots)

    @property
    def enabled(self) -> bool:
        return self._enabled

    @property
    def last_slots(self) -> dict[str, str]:
        return dict(self._last_slots)

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)
        if self._store is not None:
            self._store.set_scheduler_enabled(self._enabled)

    def add_job(
        self,
        name: str,
        hhmm: str,
        callback: ScheduledCallback,
        weekday: int | None = None,
        job_id: str = "",
        catchup_hours: float = 3.0,
        catchup_same_day: bool = True,
        catchup_min_hour: int = 0,
        weekday_times: dict[int, tuple[int, int]] | None = None,
    ) -> bool:
        parsed = parse_hhmm(hhmm)
        if parsed is None:
            return False
        if weekday is not None and not (0 <= weekday <= 6):
            return False
        clean_overrides: dict[int, tuple[int, int]] | None = None
        if weekday_times:
            clean_overrides = {}
            for wd, hm in weekday_times.items():
                if not (0 <= wd <= 6):
                    return False
                h, m = hm
                if not (0 <= h <= 23 and 0 <= m <= 59):
                    return False
                clean_overrides[wd] = (h, m)
        hour, minute = parsed
        self.jobs.append(
            DailyJob(
                name=name,
                hour=hour,
                minute=minute,
                callback=callback,
                weekday=weekday,
                job_id=job_id,
                catchup_hours=catchup_hours,
                catchup_same_day=catchup_same_day,
                catchup_min_hour=catchup_min_hour,
                weekday_times=clean_overrides,
            )
        )
        return True

    def add_weekly_job(
        self,
        name: str,
        weekday: str | int,
        hhmm: str,
        callback: ScheduledCallback,
        job_id: str = "",
        catchup_hours: float = 12.0,
        catchup_min_hour: int = 7,
    ) -> bool:
        parsed_day = parse_weekday(weekday)
        if parsed_day is None:
            return False
        return self.add_job(
            name=name,
            hhmm=hhmm,
            callback=callback,
            weekday=parsed_day,
            job_id=job_id,
            catchup_hours=catchup_hours,
            catchup_same_day=False,
            catchup_min_hour=catchup_min_hour,
        )

    def describe(self) -> str:
        if not self.jobs:
            return "Chưa cấu hình khung giờ nhắc lịch nào (chỉnh MORNING_BRIEFING_TIME / EVENING_CHECKIN_TIME / WEEKLY_REVIEW_TIME trong .env)."
        status = "🟢 Đang bật" if self._enabled else "⏸️ Đang tạm tắt"
        lines = [f"⏰ Lịch tự động ({status}, múi giờ {self.tz_name}):"]
        for job in self.jobs:
            last = self._last_slots.get(job.job_id)
            last_note = f" · gần nhất: {last[:16].replace('T', ' ')}" if last else ""
            lines.append(f"• {job.name}: {job.schedule_text}{last_note}")
        lines.append("\nDùng /schedule on hoặc /schedule off để bật/tắt nhanh.")
        return "\n".join(lines)

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        if not self.jobs and self._maintenance_callback is None:
            return
        self._task = asyncio.create_task(self._ticker_loop())
        logger.info("Started real-clock scheduler with %d job(s)", len(self.jobs))

    async def stop(self) -> None:
        if self._task is None:
            return
        task = self._task
        self._task = None
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    def _is_due_now(self, job: DailyJob, current: datetime, allow_catchup: bool) -> Optional[datetime]:
        slot = most_recent_slot(
            job.hour,
            job.minute,
            self.tz_name,
            now=current,
            weekday=job.weekday,
            weekday_times=job.weekday_times,
        )
        slot_iso = slot.isoformat()
        if self._last_slots.get(job.job_id) == slot_iso:
            return None

        elapsed = (current - slot).total_seconds()
        if elapsed < 0:
            return None

        # On-time window: within 90 seconds of the exact scheduled minute
        if elapsed <= 90.0:
            return slot

        if not allow_catchup or job.catchup_hours <= 0:
            return None
        if elapsed > job.catchup_hours * 3600.0:
            return None
        if job.catchup_same_day and slot.date() != current.date():
            return None
        if job.catchup_min_hour > 0 and current.hour < job.catchup_min_hour:
            return None
        return slot

    async def check_once(self, now: datetime | None = None) -> list[str]:
        """Evaluate all jobs against `now` and run due/catch-up jobs. Returns list of triggered job_ids."""
        tz = ZoneInfo(self.tz_name)
        current = now.astimezone(tz) if now is not None else self._now_fn().astimezone(tz)

        if self._maintenance_callback is not None:
            day_key = current.strftime("%Y-%m-%d")
            if day_key != self._last_maintenance_day:
                self._last_maintenance_day = day_key
                try:
                    await self._maintenance_callback()
                except Exception:
                    logger.exception("Daily maintenance callback failed")

        # On a brand-new state (first boot ever), do not fire catch-up bursts for earlier slots;
        # record baseline and allow future on-time triggers and future restarts to catch up.
        allow_catchup = self._initialized
        if not self._initialized:
            self._initialized = True
            if self._store is not None:
                self._store.mark_scheduler_initialized()

        if not self._enabled:
            return []

        triggered: list[str] = []
        for job in self.jobs:
            if job.job_id in self._in_flight:
                continue
            slot = self._is_due_now(job, current, allow_catchup=allow_catchup)
            if slot is None:
                continue

            slot_iso = slot.isoformat()
            prev_slot = self._last_slots.get(job.job_id)
            self._last_slots[job.job_id] = slot_iso
            if self._store is not None:
                self._store.set_scheduler_last_slot(job.job_id, slot_iso)

            is_catchup = (current - slot).total_seconds() > 90.0
            self._in_flight.add(job.job_id)
            try:
                logger.info(
                    "Triggering scheduled job '%s' (slot=%s, catchup=%s)",
                    job.name,
                    slot_iso,
                    is_catchup,
                )
                await job.callback()
                triggered.append(job.job_id)
            except Exception:
                logger.exception("Scheduled job '%s' failed; rolling back slot marker", job.name)
                if prev_slot is not None:
                    self._last_slots[job.job_id] = prev_slot
                else:
                    self._last_slots.pop(job.job_id, None)
                if self._store is not None:
                    self._store.clear_scheduler_last_slot(job.job_id, prev_slot)
            finally:
                self._in_flight.discard(job.job_id)

        return triggered

    async def _ticker_loop(self) -> None:
        while True:
            try:
                await self.check_once()
            except asyncio.CancelledError:
                return
            except Exception:
                logger.exception("Unexpected error in scheduler tick")
            try:
                await asyncio.sleep(self._tick_seconds)
            except asyncio.CancelledError:
                return

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable

logger = logging.getLogger(__name__)

BatchHandler = Callable[[str, list[str]], Awaitable[None]]
ExclusiveTaskFactory = Callable[[], Awaitable[None]]


class ChatQueueManager:
    """Debounces rapid messages and serializes execution per chat/topic key."""

    def __init__(self, debounce_seconds: float, handler: BatchHandler) -> None:
        self.debounce_seconds = max(0.0, debounce_seconds)
        self._handler = handler
        self._pending: dict[str, list[str]] = {}
        self._timers: dict[str, asyncio.Task[None]] = {}
        self._running_tasks: dict[str, asyncio.Task[None]] = {}
        self._locks: dict[str, asyncio.Lock] = {}

    def _get_lock(self, key: str) -> asyncio.Lock:
        lock = self._locks.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[key] = lock
        return lock

    def enqueue(self, key: str, message: str) -> None:
        self._pending.setdefault(key, []).append(message)

        existing_timer = self._timers.get(key)
        if existing_timer is not None and not existing_timer.done():
            existing_timer.cancel()

        self._timers[key] = asyncio.create_task(self._flush_after_delay(key))

    async def _flush_after_delay(self, key: str) -> None:
        try:
            if self.debounce_seconds > 0:
                await asyncio.sleep(self.debounce_seconds)
        except asyncio.CancelledError:
            return

        messages = self._pending.pop(key, [])
        self._timers.pop(key, None)
        if not messages:
            return

        lock = self._get_lock(key)
        async with lock:
            task = asyncio.create_task(self._handler(key, messages))
            self._running_tasks[key] = task
            try:
                await task
            except asyncio.CancelledError:
                logger.info("Cancelled queued task for key=%s", key)
            except Exception:
                logger.exception("Unhandled error in batch handler for key=%s", key)
            finally:
                if self._running_tasks.get(key) is task:
                    self._running_tasks.pop(key, None)

    def schedule_exclusive(self, key: str, coro_factory: ExclusiveTaskFactory) -> asyncio.Task[None]:
        """Run a dedicated task serialized on `key`'s lock without debouncing."""
        return asyncio.create_task(self.run_exclusive(key, coro_factory))

    async def run_exclusive(self, key: str, coro_factory: ExclusiveTaskFactory) -> None:
        """Acquire `key`'s lock and execute `coro_factory` as a cancellable active task."""
        lock = self._get_lock(key)
        async with lock:
            task = asyncio.create_task(coro_factory())
            self._running_tasks[key] = task
            try:
                await task
            except asyncio.CancelledError:
                logger.info("Cancelled exclusive task for key=%s", key)
            except Exception:
                logger.exception("Unhandled error in exclusive task for key=%s", key)
            finally:
                if self._running_tasks.get(key) is task:
                    self._running_tasks.pop(key, None)

    def cancel(self, key: str) -> bool:
        """Cancel pending debounce buffer and/or active running task for key."""
        cancelled_any = False

        timer = self._timers.pop(key, None)
        if timer is not None and not timer.done():
            timer.cancel()
            cancelled_any = True

        if self._pending.pop(key, None):
            cancelled_any = True

        running = self._running_tasks.get(key)
        if running is not None and not running.done():
            running.cancel()
            cancelled_any = True

        return cancelled_any

    async def shutdown(self) -> None:
        for timer in list(self._timers.values()):
            if not timer.done():
                timer.cancel()
        self._timers.clear()
        self._pending.clear()

        running = [t for t in self._running_tasks.values() if not t.done()]
        for task in running:
            task.cancel()
        if running:
            await asyncio.gather(*running, return_exceptions=True)
        self._running_tasks.clear()

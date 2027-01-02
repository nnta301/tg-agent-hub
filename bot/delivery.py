from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional

from telegram import InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest, Conflict, NetworkError, RetryAfter, TimedOut

from bot.context_store import ContextStore
from bot.utils import markdown_to_telegram_html, split_markdown_for_telegram

if TYPE_CHECKING:
    from telegram import Bot

logger = logging.getLogger("tg-agent-hub.delivery")

_RETRY_DELAYS = (1.5, 3.0, 6.0, 10.0)  # 5 attempts total (~20.5s + network wait ≈ 30s)
_TRANSIENT_EXC_NAMES = frozenset(
    {"ConnectError", "ReadTimeout", "WriteTimeout", "PoolTimeout", "RemoteProtocolError"}
)


def _retry_after_seconds(value: Any) -> float:
    if isinstance(value, timedelta):
        return max(0.5, value.total_seconds())
    try:
        return max(0.5, float(value))
    except (TypeError, ValueError):
        return 3.0


class LiveStatusTracker:
    """Throttles live Telegram status message edits while an agent streams progress."""

    def __init__(self, status_msg: Any, initial_text: str, min_interval: float = 2.5) -> None:
        self._msg = status_msg
        self._current_text = initial_text
        self._last_rendered = initial_text
        self._last_edit_at = 0.0
        self._min_interval = min_interval
        self._started_at = time.monotonic()

    async def update(self, new_text: str, force: bool = False) -> None:
        if self._msg is None:
            return
        if not new_text or (new_text == self._current_text and not force):
            return
        self._current_text = new_text
        now = time.monotonic()
        if not force and (now - self._last_edit_at) < self._min_interval:
            return
        await self._render(new_text)

    async def tick(self) -> None:
        if self._msg is None:
            return
        elapsed = int(time.monotonic() - self._started_at)
        await self._render(f"{self._current_text} ({elapsed}s)")

    async def delete(self) -> None:
        if self._msg is None:
            return
        try:
            await self._msg.delete()
        except Exception:
            pass

    async def _render(self, text: str) -> None:
        if self._msg is None or text == self._last_rendered:
            return
        try:
            await self._msg.edit_text(text)
            self._last_rendered = text
            self._last_edit_at = time.monotonic()
        except Exception:
            pass


async def keep_status_alive(tracker: LiveStatusTracker, interval: int = 30) -> None:
    while True:
        try:
            await asyncio.sleep(interval)
        except asyncio.CancelledError:
            return
        await tracker.tick()


async def send_status_safe(
    bot: "Bot",
    chat_id: int,
    thread_id: Optional[int],
    text: str,
) -> Optional[Any]:
    """Send a transient status message; never fail the turn on a temporary network hiccup."""
    try:
        return await bot.send_message(
            chat_id=chat_id,
            message_thread_id=thread_id,
            text=text,
        )
    except Exception as exc:
        logger.warning("Failed to send live status message (%s); continuing without live status", exc)
        return None


async def _send_chunk_with_retry(
    bot: "Bot",
    chat_id: int,
    thread_id: Optional[int],
    text: str,
    parse_mode: Optional[str],
    reply_markup: Optional[InlineKeyboardMarkup],
) -> None:
    max_attempts = len(_RETRY_DELAYS) + 1
    for attempt in range(max_attempts):
        try:
            kwargs: dict[str, Any] = {
                "chat_id": chat_id,
                "message_thread_id": thread_id,
                "text": text,
                "reply_markup": reply_markup,
            }
            if parse_mode is not None:
                kwargs["parse_mode"] = parse_mode
            await bot.send_message(**kwargs)
            return
        except BadRequest:
            # Must be caught BEFORE NetworkError (BadRequest inherits from TelegramError, not NetworkError,
            # while TimedOut inherits from NetworkError). Never retry malformed HTML.
            raise
        except RetryAfter as exc:
            if attempt >= max_attempts - 1:
                raise
            delay = _retry_after_seconds(exc.retry_after) + 0.5
            logger.warning("Telegram RetryAfter %.1fs (attempt %d/%d)", delay, attempt + 1, max_attempts)
            await asyncio.sleep(delay)
        except (TimedOut, NetworkError) as exc:
            if attempt >= max_attempts - 1:
                raise
            delay = _RETRY_DELAYS[attempt]
            logger.warning(
                "Transient Telegram send error (%s: %s); retrying in %.1fs (%d/%d)",
                type(exc).__name__,
                exc,
                delay,
                attempt + 1,
                max_attempts,
            )
            await asyncio.sleep(delay)


async def send_telegram_reply(
    bot: "Bot",
    chat_id: int,
    thread_id: Optional[int],
    text: str,
    context_store: Optional[ContextStore] = None,
    tz_name: str = "Asia/Ho_Chi_Minh",
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> None:
    """Split Markdown safely, render to Telegram HTML, and deliver with retry & plain-text fallback."""
    chunks = split_markdown_for_telegram(text)
    last_idx = len(chunks) - 1
    for idx, chunk in enumerate(chunks):
        markup = reply_markup if idx == last_idx else None
        html_chunk = markdown_to_telegram_html(chunk)
        try:
            await _send_chunk_with_retry(
                bot=bot,
                chat_id=chat_id,
                thread_id=thread_id,
                text=html_chunk,
                parse_mode=ParseMode.HTML,
                reply_markup=markup,
            )
        except BadRequest as exc:
            logger.warning("HTML send failed (%s); falling back to plain text", exc)
            try:
                await _send_chunk_with_retry(
                    bot=bot,
                    chat_id=chat_id,
                    thread_id=thread_id,
                    text=chunk,
                    parse_mode=None,
                    reply_markup=markup,
                )
            except Exception as fallback_exc:
                logger.exception("Plain-text Telegram send also failed")
                if context_store is not None:
                    context_store.append_history(
                        context_key=ContextStore.make_key(chat_id, thread_id),
                        agent_name="bot",
                        user_message="[Telegram Send Failure]",
                        assistant_reply=chunk[:500],
                        status="SEND_ERROR",
                        error=f"HTML: {exc} | Plain: {fallback_exc}",
                        tz_name=tz_name,
                    )
                raise
        except Exception as send_exc:
            logger.exception("Telegram send_message failed after retries")
            if context_store is not None:
                context_store.append_history(
                    context_key=ContextStore.make_key(chat_id, thread_id),
                    agent_name="bot",
                    user_message="[Telegram Send Failure]",
                    assistant_reply=chunk[:500],
                    status="SEND_ERROR",
                    error=str(send_exc),
                    tz_name=tz_name,
                )
            raise


async def send_document_safe(
    bot: "Bot",
    chat_id: int,
    thread_id: Optional[int],
    file_path: Path,
    filename: str,
    caption: str = "",
) -> bool:
    """Upload a small local file (e.g., debate transcript .txt) with retry."""
    max_attempts = 3
    for attempt in range(max_attempts):
        try:
            with file_path.open("rb") as fh:
                await bot.send_document(
                    chat_id=chat_id,
                    message_thread_id=thread_id,
                    document=fh,
                    filename=filename,
                    caption=caption[:1000] if caption else None,
                )
            return True
        except RetryAfter as exc:
            if attempt >= max_attempts - 1:
                break
            await asyncio.sleep(_retry_after_seconds(exc.retry_after) + 0.5)
        except (TimedOut, NetworkError):
            if attempt >= max_attempts - 1:
                break
            await asyncio.sleep(_RETRY_DELAYS[attempt])
        except Exception:
            logger.warning("Failed to send document %s", filename, exc_info=True)
            return False
    return False


class ErrorDedupHandler:
    """Telegram Application error handler that collapses noisy transient network tracebacks."""

    def __init__(self, dedup_window_seconds: float = 300.0) -> None:
        self._dedup_window = dedup_window_seconds
        self._last_seen: dict[str, tuple[float, int]] = {}

    @staticmethod
    def _is_transient_network_error(exc: BaseException) -> bool:
        if isinstance(exc, (TimedOut, NetworkError)) and not isinstance(exc, BadRequest):
            return True
        cls_name = type(exc).__name__
        if cls_name in _TRANSIENT_EXC_NAMES:
            return True
        text = str(exc).lower()
        return any(
            marker in text
            for marker in ("bad gateway", "getaddrinfo", "timed out", "connection reset", "502", "503", "504")
        )

    async def __call__(self, update: object, context: Any) -> None:
        exc = getattr(context, "error", None)
        if exc is None:
            return

        if isinstance(exc, Conflict):
            logger.error(
                "Telegram Conflict: phát hiện hơn 1 tiến trình bot cùng polling token này (%s)",
                exc,
            )
            return

        if self._is_transient_network_error(exc):
            key = f"{type(exc).__name__}:{str(exc)[:120]}"
            now = time.monotonic()
            prev = self._last_seen.get(key)
            if prev is not None and (now - prev[0]) < self._dedup_window:
                self._last_seen[key] = (prev[0], prev[1] + 1)
                return
            suppressed = prev[1] if prev is not None else 0
            self._last_seen[key] = (now, 0)
            extra = f" (đã gộp {suppressed} lỗi trùng trước đó)" if suppressed else ""
            logger.warning(
                "Transient Telegram network error (%s): %s%s",
                type(exc).__name__,
                exc,
                extra,
            )
            return

        logger.error("Unhandled Telegram application error", exc_info=exc)

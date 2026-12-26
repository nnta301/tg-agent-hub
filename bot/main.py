from __future__ import annotations

import asyncio
import logging
import time
import uuid
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (
    Application,
    ApplicationBuilder,
    CallbackQueryHandler,
    CommandHandler,
    ContextTypes,
    MessageHandler,
    filters,
)

from adapters import BaseAgentAdapter, create_adapters
from bot.config import Config
from bot.context_store import ContextStore
from bot.queue import ChatQueueManager
from bot.router import parse_agent_prefix
from bot.scheduler import DailyScheduler, WEEKDAY_NAMES_VI, parse_weekday
from bot.utils import (
    build_prompt,
    extract_confirm_marker,
    markdown_to_telegram_html,
    split_telegram_message,
    strip_ansi,
)

logger = logging.getLogger("tg-agent-hub")


class _LiveStatusTracker:
    """Throttles live Telegram status message edits while agent streams progress."""

    def __init__(self, status_msg, initial_text: str, min_interval: float = 2.5) -> None:
        self._msg = status_msg
        self._current_text = initial_text
        self._last_rendered = initial_text
        self._last_edit_at = 0.0
        self._min_interval = min_interval
        self._started_at = time.monotonic()

    async def update(self, new_text: str, force: bool = False) -> None:
        if not new_text or (new_text == self._current_text and not force):
            return
        self._current_text = new_text
        now = time.monotonic()
        if not force and (now - self._last_edit_at) < self._min_interval:
            return
        await self._render(new_text)

    async def tick(self) -> None:
        elapsed = int(time.monotonic() - self._started_at)
        await self._render(f"{self._current_text} ({elapsed}s)")

    async def _render(self, text: str) -> None:
        if text == self._last_rendered:
            return
        try:
            await self._msg.edit_text(text)
            self._last_rendered = text
            self._last_edit_at = time.monotonic()
        except Exception:
            pass


def configure_logging(project_root: Path) -> None:
    logs_dir = project_root / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    log_file = logs_dir / "bot.log"

    formatter = logging.Formatter(
        "%(asctime)s | %(levelname)-8s | %(name)s | %(message)s"
    )
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    if root.handlers:
        return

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

    # Avoid logging full Telegram Bot API URLs (which contain the bot token)
    logging.getLogger("httpx").setLevel(logging.WARNING)


class TelegramAgentHub:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.adapters: dict[str, BaseAgentAdapter] = create_adapters(config)
        self.context_store = ContextStore(
            config.workspace_dir,
            history_retention_days=config.history_retention_days,
        )
        self.voice_dir = config.workspace_dir / ".voice"
        self.voice_dir.mkdir(parents=True, exist_ok=True)
        self.queue = ChatQueueManager(
            debounce_seconds=config.debounce_seconds,
            handler=self._process_batch,
        )
        self.scheduler = DailyScheduler(tz_name=config.timezone)
        self._register_scheduled_jobs()
        self._chat_meta: dict[str, tuple[int, Optional[int], Optional[str]]] = {}
        self._pending_proposals: dict[
            str, tuple[str, str, int, Optional[int], Optional[str]]
        ] = {}
        self._application: Optional[Application] = None

    def _register_scheduled_jobs(self) -> None:
        briefing_chat_id = self.config.effective_briefing_chat_id()
        if briefing_chat_id is None:
            return
        if self.config.morning_briefing_time:
            self.scheduler.add_job(
                name="Tổng hợp sáng",
                hhmm=self.config.morning_briefing_time,
                callback=self._run_morning_briefing,
            )
        if self.config.evening_checkin_time:
            self.scheduler.add_job(
                name="Tổng kết tối",
                hhmm=self.config.evening_checkin_time,
                callback=self._run_evening_checkin,
            )
        if self.config.weekly_review_time:
            added = self.scheduler.add_weekly_job(
                name="Rà soát & đề xuất tuần",
                weekday=self.config.weekly_review_day,
                hhmm=self.config.weekly_review_time,
                callback=self._run_weekly_review,
            )
            if not added:
                logger.warning(
                    "Invalid weekly review schedule: day=%r time=%r",
                    self.config.weekly_review_day,
                    self.config.weekly_review_time,
                )

    def _is_authorized(self, update: Update) -> bool:
        user = update.effective_user
        if user is None:
            return False
        if user.id not in self.config.allowed_user_ids:
            logger.warning("Ignored message from unauthorized user_id=%s", user.id)
            return False
        return True

    @staticmethod
    def _context_key_from_update(
        update: Update,
    ) -> tuple[str, int, Optional[int], Optional[str]]:
        chat_id = update.effective_chat.id if update.effective_chat else 0
        msg = update.effective_message
        thread_id = msg.message_thread_id if msg and msg.is_topic_message else None
        topic_name = None
        if (
            msg
            and msg.reply_to_message
            and msg.reply_to_message.forum_topic_created
            and msg.reply_to_message.forum_topic_created.name
        ):
            topic_name = msg.reply_to_message.forum_topic_created.name
        return ContextStore.make_key(chat_id, thread_id), chat_id, thread_id, topic_name

    def _get_default_agent(self, context_key: str) -> str:
        fallback = (
            self.config.default_agent
            if self.config.default_agent in self.adapters
            else next(iter(self.adapters))
        )
        selected = self.context_store.get_default_agent(context_key, fallback)
        return selected if selected in self.adapters else fallback

    def _pick_calendar_agent(self, context_key: str) -> str:
        agy_adapter = self.adapters.get("agy")
        if agy_adapter is not None and agy_adapter.is_available():
            return "agy"
        return self._get_default_agent(context_key)

    async def _run_morning_briefing(self) -> None:
        chat_id = self.config.effective_briefing_chat_id()
        if chat_id is None or self._application is None:
            return
        context_key = ContextStore.make_key(chat_id, None)
        self._chat_meta[context_key] = (chat_id, None, None)
        agent_name = self._pick_calendar_agent(context_key)
        await self._send_reply(chat_id, None, "☀️ **Chào buổi sáng!** Mình đang tổng hợp lịch hôm nay cho bạn...")
        prompt = (
            f"@{agent_name} Hãy gửi bản tóm tắt LỊCH HÔM NAY buổi sáng: "
            "kiểm tra Google Calendar bằng `gcalendar readonly today` (nếu có gcalendar) "
            "và đối chiếu với `workspace/schedule/routine.md`, `exams.md`, `tasks.md`, `study/plan.md`. "
            "Nêu rõ 3 việc quan trọng nhất trong ngày và cảnh báo nếu có lịch thi hoặc xung đột."
        )
        self.queue.enqueue(context_key, prompt)

    async def _run_evening_checkin(self) -> None:
        chat_id = self.config.effective_briefing_chat_id()
        if chat_id is None or self._application is None:
            return
        context_key = ContextStore.make_key(chat_id, None)
        self._chat_meta[context_key] = (chat_id, None, None)
        agent_name = self._pick_calendar_agent(context_key)
        prompt = (
            f"@{agent_name} Hãy gửi bản TỔNG KẾT CUỐI NGÀY: "
            "kiểm tra Google Calendar NGÀY MAI (nếu có gcalendar) cùng `workspace/schedule/exams.md`, `tasks.md`. "
            "Liệt kê ngắn gọn lịch ngày mai, các deadline sắp tới, và hỏi tôi hôm nay đã hoàn thành những việc nào để cập nhật lại kế hoạch."
        )
        self.queue.enqueue(context_key, prompt)

    def _build_weekly_review_prompt(self) -> str:
        history_files = self.context_store.list_recent_history_files(
            days=7,
            tz_name=self.config.timezone,
        )
        if history_files:
            history_list = ", ".join(f.name for f in history_files)
            history_note = f"Các file nhật ký 7 ngày gần nhất hiện có trong `workspace/.history/`: {history_list}."
        else:
            history_note = (
                "Thư mục `workspace/.history/` hiện chưa có đủ dữ liệu nhiều ngày; "
                "hãy kết hợp đọc thêm các file trong `workspace/.contexts/`."
            )

        repo_root = self.config.project_root
        log_file = repo_root / "logs" / "bot.log"
        return (
            "Hãy thực hiện BÁO CÁO RÀ SOÁT & CỐ VẤN NÂNG CẤP HÀNG TUẦN (Weekly Self-Improvement) "
            f"cho hệ thống `tg-agent-hub` (thư mục gốc repo: `{repo_root}`).\n\n"
            "### 1. Nguồn dữ liệu cần tự đọc trước khi viết báo cáo\n"
            f"- Nhật ký hội thoại & lỗi 7 ngày gần nhất: `{self.config.workspace_dir / '.history'}` ({history_note}) "
            f"và ngữ cảnh gần đây tại `{self.config.workspace_dir / '.contexts'}`.\n"
            f"- Log hệ thống & lỗi gửi tin: `{log_file}` (rà các lượt lỗi, timeout, vướng quyền, gửi Telegram thất bại hoặc bot không phản hồi).\n"
            f"- Mã nguồn & cấu hình repo: `{repo_root / 'bot'}`, `{repo_root / 'adapters'}`, `{repo_root / 'scripts'}`, "
            f"`{repo_root / '.env.example'}`, `{repo_root / 'README.md'}`, `{self.config.workspace_dir / 'AGENTS.md'}`.\n"
            f"- Ý tưởng & bộ nhớ dùng chung: `{self.config.workspace_dir / 'ideas'}` cùng các file trong `workspace/schedule/` và `workspace/study/`.\n\n"
            "### 2. Trình bày báo cáo gọn, dễ đọc trên iPhone theo đúng 6 hạng mục\n"
            "1. **Chẩn đoán lỗi & tin nhắn không gửi/không phản hồi được:** Chỉ rõ các sự cố đã xảy ra trong tuần, nguyên nhân gốc và cách vá dứt điểm.\n"
            "2. **Tự đánh giá repo (`tg-agent-hub`):** Điểm yếu, nút thắt hoặc chỗ cần tối ưu trong code, cấu hình, `AGENTS.md`, `workspace/`.\n"
            "3. **Tính năng người dùng từng yêu cầu nhưng chưa có trong repo:** Đối chiếu yêu cầu trong lịch sử chat với code hiện tại để không bỏ sót.\n"
            "4. **Đánh giá cách người dùng đang sử dụng bot:** Chỉ ra thói quen chưa tối ưu hoặc tính năng/lệnh có sẵn chưa tận dụng hết, kèm gợi ý cụ thể.\n"
            "5. **Nhắc lại ý tưởng đã nghĩ ra nhưng chưa làm:** Quét `workspace/ideas/` và các ý tưởng người dùng từng nhắc trong chat nhưng chưa triển khai.\n"
            "6. **Đề xuất nâng cấp theo độ ưu tiên:** Chia rõ nhóm **Nên làm ngay** và **Để sau**.\n\n"
            "### 3. Nguyên tắc an toàn bắt buộc\n"
            "- **CHỈ báo cáo và đề xuất** — tuyệt đối KHÔNG tự ý sửa mã nguồn, `.env`, lịch hay file dữ liệu trong lượt này.\n"
            "- Nếu có nhóm cải tiến/sửa lỗi cụ thể có thể làm ngay khi người dùng duyệt, hãy kết thúc bằng đúng 1 dòng riêng `[NEED_CONFIRM]` "
            "để bot hiện nút xác nhận trên Telegram."
        )

    async def _run_weekly_review(self) -> None:
        chat_id = self.config.effective_briefing_chat_id()
        if chat_id is None or self._application is None:
            return
        context_key = ContextStore.make_key(chat_id, None)
        self._chat_meta[context_key] = (chat_id, None, None)
        await self.queue.run_exclusive(
            context_key,
            lambda: self._execute_weekly_review(
                context_key=context_key,
                chat_id=chat_id,
                thread_id=None,
                topic_name=None,
                trigger_label="[Tự động 21:00 Chủ nhật] Rà soát & đề xuất nâng cấp tuần",
            ),
        )

    async def _execute_weekly_review(
        self,
        context_key: str,
        chat_id: int,
        thread_id: Optional[int],
        topic_name: Optional[str],
        trigger_label: str,
    ) -> None:
        if self._application is None:
            return
        agy_adapter = self.adapters.get("agy")
        review_model = self.config.weekly_review_model
        if agy_adapter is None or not agy_adapter.is_available():
            err_msg = "Không tìm thấy CLI `agy` để chạy rà soát tuần."
            self.context_store.append_history(
                context_key=context_key,
                agent_name="agy",
                user_message=trigger_label,
                status="UNAVAILABLE",
                error=err_msg,
                model=review_model,
                tz_name=self.config.timezone,
            )
            await self._send_reply(chat_id, thread_id, f"❌ {err_msg}")
            return

        base_status = (
            f"🔍 Đang rà soát & đề xuất nâng cấp tuần bằng @agy ({review_model})..."
        )
        status_msg = await self._application.bot.send_message(
            chat_id=chat_id,
            message_thread_id=thread_id,
            text=base_status,
        )
        tracker = _LiveStatusTracker(status_msg, base_status)
        heartbeat = asyncio.create_task(self._keep_status_alive(tracker))

        prompt = build_prompt(
            user_message=self._build_weekly_review_prompt(),
            recent_context="",
            tz_name=self.config.timezone,
            topic_name=topic_name,
        )

        try:
            result = await agy_adapter.run(
                prompt=prompt,
                workspace_dir=self.config.workspace_dir,
                timeout=self.config.cli_timeout_seconds,
                idle_timeout=self.config.cli_idle_timeout_seconds,
                on_status=tracker.update,
                task_key=context_key,
                model=review_model,
            )
        finally:
            heartbeat.cancel()
            try:
                await heartbeat
            except asyncio.CancelledError:
                pass
            try:
                await status_msg.delete()
            except Exception:
                pass

        await self._deliver_agent_result(
            result=result,
            context_key=context_key,
            agent_name="agy",
            chat_id=chat_id,
            thread_id=thread_id,
            topic_name=topic_name,
            user_log_label=trigger_label,
            model=review_model,
        )

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or not update.effective_message:
            return
        context_key, _, _, _ = self._context_key_from_update(update)
        current = self._get_default_agent(context_key)
        msg = (
            "👋 Chào mừng đến với **tg-agent-hub**!\n\n"
            f"• Agent mặc định hiện tại: `@{current}`\n"
            "• Nhắn chữ **hoặc gửi tin nhắn thoại (Voice Note)** để cập nhật lịch học, lịch thi, chỉnh thời gian biểu, lập kế hoạch ôn tập hoặc brainstorm ý tưởng repo.\n"
            "• Dùng tiền tố `@agy` / `@claude` / `@codex` để gọi đích danh 1 agent cho riêng tin nhắn đó.\n\n"
            "**Các lệnh nhanh:**\n"
            "/today — Xem lịch hôm nay (Google Calendar + workspace)\n"
            "/week — Tổng hợp lịch 7 ngày tới, lịch thi & việc ưu tiên\n"
            "/review — Chạy ngay báo cáo rà soát & đề xuất nâng cấp tuần\n"
            "/schedule — Xem hoặc bật/tắt lịch tự động (sáng, tối, rà soát tuần)\n"
            "/use <agent> — Đổi agent mặc định\n"
            "/status — Xem trạng thái các agent trên máy\n"
            "/new — Làm mới ngữ cảnh hội thoại (không xóa file lịch)\n"
            "/cancel — Hủy tác vụ đang chờ / đang chạy\n"
            "/help — Hiện lại hướng dẫn này"
        )
        await self._send_reply(
            update.effective_chat.id,
            update.effective_message.message_thread_id
            if update.effective_message.is_topic_message
            else None,
            msg,
        )

    async def cmd_today(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or not update.effective_message:
            return
        context_key, chat_id, thread_id, topic_name = self._context_key_from_update(update)
        self._chat_meta[context_key] = (chat_id, thread_id, topic_name)
        agent_name = self._pick_calendar_agent(context_key)
        prompt = (
            f"@{agent_name} Hãy tổng hợp lịch HÔM NAY cho tôi: "
            "kiểm tra Google Calendar bằng `gcalendar readonly today` (nếu có gcalendar) "
            "và đối chiếu với `workspace/schedule/routine.md`, `exams.md`, `tasks.md`. "
            "Trình bày ngắn gọn, rõ khung giờ và cảnh báo nếu có lịch trùng."
        )
        self.queue.enqueue(context_key, prompt)

    async def cmd_week(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or not update.effective_message:
            return
        context_key, chat_id, thread_id, topic_name = self._context_key_from_update(update)
        self._chat_meta[context_key] = (chat_id, thread_id, topic_name)
        agent_name = self._pick_calendar_agent(context_key)
        prompt = (
            f"@{agent_name} Hãy tổng hợp kế hoạch 7 NGÀY TỚI cho tôi: "
            "kiểm tra sự kiện trên Google Calendar bằng `gcalendar readonly events` (nếu có gcalendar) "
            "và đối chiếu với `workspace/schedule/routine.md`, `exams.md`, `tasks.md`, `study/plan.md`. "
            "Liệt kê ngắn gọn theo từng ngày, nhấn mạnh lịch thi và các việc ưu tiên cao."
        )
        self.queue.enqueue(context_key, prompt)

    async def cmd_review(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or not update.effective_message:
            return
        context_key, chat_id, thread_id, topic_name = self._context_key_from_update(update)
        self._chat_meta[context_key] = (chat_id, thread_id, topic_name)
        self.queue.schedule_exclusive(
            context_key,
            lambda: self._execute_weekly_review(
                context_key=context_key,
                chat_id=chat_id,
                thread_id=thread_id,
                topic_name=topic_name,
                trigger_label="/review — Rà soát & đề xuất nâng cấp tuần (thủ công)",
            ),
        )

    async def cmd_schedule(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self._is_authorized(update) or not update.effective_message:
            return
        if context.args:
            arg = context.args[0].lower()
            if arg == "on":
                self.scheduler.set_enabled(True)
                await update.effective_message.reply_text("🟢 Đã bật toàn bộ lịch tự động (sáng, tối & rà soát tuần).")
                return
            if arg == "off":
                self.scheduler.set_enabled(False)
                await update.effective_message.reply_text("⏸️ Đã tạm tắt toàn bộ lịch tự động.")
                return
        await update.effective_message.reply_text(self.scheduler.describe())

    async def cmd_use(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or not update.effective_message:
            return
        context_key, _, _, _ = self._context_key_from_update(update)
        if not context.args:
            current = self._get_default_agent(context_key)
            names = ", ".join(f"@{name}" for name in self.adapters)
            await update.effective_message.reply_text(
                f"Agent mặc định hiện tại: @{current}\n"
                f"Cách đổi: /use <agent> (hỗ trợ: {names})"
            )
            return

        target = context.args[0].lstrip("@").lower()
        if target not in self.adapters:
            names = ", ".join(self.adapters.keys())
            await update.effective_message.reply_text(
                f"Không hỗ trợ agent '{target}'. Chọn một trong: {names}"
            )
            return

        self.context_store.set_default_agent(context_key, target)
        adapter = self.adapters[target]
        if adapter.is_available():
            await update.effective_message.reply_text(
                f"✅ Đã chuyển agent mặc định sang @{target}."
            )
        else:
            await update.effective_message.reply_text(
                f"⚠️ Đã đặt mặc định là @{target}, nhưng chưa tìm thấy lệnh '{adapter.binary}' trên máy.\n"
                "Hãy cài CLI hoặc cập nhật đường dẫn trong file .env."
            )

    async def cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or not update.effective_message:
            return
        context_key, _, _, _ = self._context_key_from_update(update)
        current = self._get_default_agent(context_key)
        lines = [f"📊 **Trạng thái tg-agent-hub** (mặc định: `@{current}`):"]
        for name, adapter in self.adapters.items():
            mark = "✅ sẵn sàng" if adapter.is_available() else "❌ chưa thấy CLI"
            star = " (đang chọn)" if name == current else ""
            lines.append(f"• `@{name}`{star}: {mark} — `{adapter.binary}`")
        lines.append(f"\n• Workspace: `{self.config.workspace_dir}`")
        lines.append(f"• Múi giờ: `{self.config.timezone}`")
        lines.append(
            f"• Debounce: {self.config.debounce_seconds}s | "
            f"Idle timeout: {self.config.cli_idle_timeout_seconds}s | "
            f"Max timeout: {self.config.cli_timeout_seconds}s"
        )
        lines.append(
            f"• Nhắc sáng–tối: {self.config.morning_briefing_time or 'tắt'} / {self.config.evening_checkin_time or 'tắt'}"
            f" ({'bật' if self.scheduler.enabled else 'tạm tắt'})"
        )
        weekly_day_idx = parse_weekday(self.config.weekly_review_day)
        weekly_day_label = (
            WEEKDAY_NAMES_VI[weekly_day_idx]
            if weekly_day_idx is not None
            else self.config.weekly_review_day
        )
        weekly_label = (
            f"{weekly_day_label} {self.config.weekly_review_time} (`{self.config.weekly_review_model}`)"
            if self.config.weekly_review_time
            else "tắt"
        )
        lines.append(f"• Rà soát tuần: {weekly_label}")
        await self._send_reply(
            update.effective_chat.id,
            update.effective_message.message_thread_id
            if update.effective_message.is_topic_message
            else None,
            "\n".join(lines),
        )

    async def cmd_new(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or not update.effective_message:
            return
        context_key, _, _, _ = self._context_key_from_update(update)
        self.context_store.clear_context(context_key)
        await update.effective_message.reply_text(
            "🧹 Đã xóa ngữ cảnh ngắn hạn của chat/topic này. Các file trong workspace/ vẫn được giữ nguyên."
        )

    async def cmd_cancel(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or not update.effective_message:
            return
        context_key, _, _, _ = self._context_key_from_update(update)
        queue_cancelled = self.queue.cancel(context_key)
        adapter_cancelled = False
        for adapter in self.adapters.values():
            if await adapter.cancel_task(context_key):
                adapter_cancelled = True

        if queue_cancelled or adapter_cancelled:
            await update.effective_message.reply_text("🛑 Đã hủy tác vụ hiện tại.")
        else:
            await update.effective_message.reply_text("ℹ️ Hiện không có tác vụ nào đang chạy.")

    async def handle_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or not update.effective_message:
            return
        text = (update.effective_message.text or "").strip()
        if not text:
            return

        context_key, chat_id, thread_id, topic_name = self._context_key_from_update(update)
        self._chat_meta[context_key] = (chat_id, thread_id, topic_name)
        self.queue.enqueue(context_key, text)

    @staticmethod
    async def _keep_status_alive(
        tracker: _LiveStatusTracker,
        interval: int = 30,
    ) -> None:
        while True:
            try:
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                return
            await tracker.tick()

    async def handle_voice(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or not update.effective_message:
            return
        if self._application is None:
            return

        msg = update.effective_message
        media = msg.voice or msg.audio
        if media is None:
            return

        context_key, chat_id, thread_id, topic_name = self._context_key_from_update(update)
        self._chat_meta[context_key] = (chat_id, thread_id, topic_name)

        agy_adapter = self.adapters.get("agy")
        if agy_adapter is None or not agy_adapter.is_available():
            self.context_store.append_history(
                context_key=context_key,
                agent_name="agy",
                user_message="[Tin nhắn thoại]" + (f" {msg.caption}" if msg.caption else ""),
                status="UNAVAILABLE",
                error="Thiếu CLI agy để xử lý tin nhắn thoại.",
                tz_name=self.config.timezone,
            )
            await self._send_reply(
                chat_id,
                thread_id,
                "❌ Tính năng xử lý tin nhắn thoại cần `@agy` (chưa tìm thấy CLI `agy` trên máy).",
            )
            return

        ext = ".ogg"
        if msg.audio and msg.audio.file_name:
            candidate_ext = Path(msg.audio.file_name).suffix.lower()
            if candidate_ext in {".ogg", ".mp3", ".m4a", ".wav", ".aac", ".flac", ".opus"}:
                ext = candidate_ext

        audio_path = self.voice_dir / f"{media.file_unique_id}{ext}"
        initial_status = "🎙️ Đang nghe và xử lý tin nhắn thoại bằng @agy..."
        status_msg = await self._application.bot.send_message(
            chat_id=chat_id,
            message_thread_id=thread_id,
            text=initial_status,
        )
        tracker = _LiveStatusTracker(status_msg, initial_status)
        heartbeat = asyncio.create_task(self._keep_status_alive(tracker))

        try:
            tg_file = await context.bot.get_file(media.file_id)
            await tg_file.download_to_drive(custom_path=str(audio_path))

            caption = (msg.caption or "").strip()
            user_instruction = (
                f"Người dùng vừa gửi một tin nhắn thoại được lưu tại `{audio_path}`.\n"
                "Hãy dùng công cụ `read_file` để nghe file âm thanh này, mở đầu câu trả lời "
                'bằng 1 dòng `🎙️ Đã nghe: "..."`, sau đó thực hiện đúng yêu cầu của người dùng '
                "(kiểm tra Google Calendar / workspace nếu liên quan đến lịch)."
            )
            if caption:
                user_instruction += f"\nChú thích kèm theo từ người dùng: {caption}"

            recent_context = self.context_store.read_context(context_key)
            prompt = build_prompt(
                user_message=user_instruction,
                recent_context=recent_context,
                tz_name=self.config.timezone,
                topic_name=topic_name,
            )

            result = await agy_adapter.run(
                prompt=prompt,
                workspace_dir=self.config.workspace_dir,
                timeout=self.config.cli_timeout_seconds,
                idle_timeout=self.config.cli_idle_timeout_seconds,
                on_status=tracker.update,
                task_key=context_key,
            )
        except Exception as exc:
            logger.exception("Voice note handling failed")
            self.context_store.append_history(
                context_key=context_key,
                agent_name="agy",
                user_message="[Tin nhắn thoại]" + (f" {msg.caption}" if msg.caption else ""),
                status="VOICE_ERROR",
                error=str(exc),
                tz_name=self.config.timezone,
            )
            await self._send_reply(
                chat_id,
                thread_id,
                f"❌ Không xử lý được tin nhắn thoại: {exc}",
            )
            return
        finally:
            heartbeat.cancel()
            try:
                await heartbeat
            except asyncio.CancelledError:
                pass
            try:
                await status_msg.delete()
            except Exception:
                pass
            try:
                if audio_path.exists():
                    audio_path.unlink()
            except OSError:
                pass

        await self._deliver_agent_result(
            result=result,
            context_key=context_key,
            agent_name="agy",
            chat_id=chat_id,
            thread_id=thread_id,
            topic_name=topic_name,
            user_log_label="[Tin nhắn thoại]" + (f" {msg.caption}" if msg.caption else ""),
            model=agy_adapter.model,
        )

    async def handle_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self._is_authorized(update):
            return
        query = update.callback_query
        if query is None or not query.data:
            return
        await query.answer()

        parts = query.data.split(":", 1)
        if len(parts) != 2:
            return
        action, proposal_id = parts

        try:
            await query.edit_message_reply_markup(reply_markup=None)
        except Exception:
            pass

        proposal = self._pending_proposals.pop(proposal_id, None)
        if proposal is None:
            if query.message:
                await query.message.reply_text(
                    "ℹ️ Đề xuất này đã được xử lý trước đó hoặc đã hết hạn."
                )
            return

        context_key, agent_name, chat_id, thread_id, topic_name = proposal
        if action == "reject":
            await self._send_reply(
                chat_id,
                thread_id,
                "❌ Đã hủy phương án đề xuất, không có thay đổi nào được ghi.",
            )
            return

        if action == "confirm":
            self._chat_meta[context_key] = (chat_id, thread_id, topic_name)
            await self._send_reply(
                chat_id,
                thread_id,
                f"✅ Đã xác nhận — đang thực hiện bằng `@{agent_name}`...",
            )
            self.queue.enqueue(
                context_key,
                f"@{agent_name} Người dùng đã xác nhận phương án bạn vừa đề xuất ở lượt trước. "
                "Hãy tiến hành cập nhật vào workspace và Google Calendar (nếu có gcalendar) ngay, "
                "sau đó báo lại kết quả kèm link sự kiện.",
            )

    async def _send_reply(
        self,
        chat_id: int,
        thread_id: Optional[int],
        text: str,
        reply_markup: Optional[InlineKeyboardMarkup] = None,
    ) -> None:
        if self._application is None:
            return
        chunks = split_telegram_message(text)
        last_idx = len(chunks) - 1
        for idx, chunk in enumerate(chunks):
            markup = reply_markup if idx == last_idx else None
            html_chunk = markdown_to_telegram_html(chunk)
            try:
                await self._application.bot.send_message(
                    chat_id=chat_id,
                    message_thread_id=thread_id,
                    text=html_chunk,
                    parse_mode=ParseMode.HTML,
                    reply_markup=markup,
                )
            except BadRequest as exc:
                logger.warning("HTML send failed (%s); falling back to plain text", exc)
                try:
                    await self._application.bot.send_message(
                        chat_id=chat_id,
                        message_thread_id=thread_id,
                        text=chunk,
                        reply_markup=markup,
                    )
                except Exception as fallback_exc:
                    logger.exception("Plain-text Telegram send also failed")
                    self.context_store.append_history(
                        context_key=ContextStore.make_key(chat_id, thread_id),
                        agent_name="bot",
                        user_message="[Telegram Send Failure]",
                        assistant_reply=chunk[:500],
                        status="SEND_ERROR",
                        error=f"HTML: {exc} | Plain: {fallback_exc}",
                        tz_name=self.config.timezone,
                    )
                    raise
            except Exception as send_exc:
                logger.exception("Telegram send_message failed")
                self.context_store.append_history(
                    context_key=ContextStore.make_key(chat_id, thread_id),
                    agent_name="bot",
                    user_message="[Telegram Send Failure]",
                    assistant_reply=chunk[:500],
                    status="SEND_ERROR",
                    error=str(send_exc),
                    tz_name=self.config.timezone,
                )
                raise

    async def _deliver_agent_result(
        self,
        result,
        context_key: str,
        agent_name: str,
        chat_id: int,
        thread_id: Optional[int],
        topic_name: Optional[str],
        user_log_label: str,
        model: str = "",
    ) -> None:
        if result.cancelled:
            self.context_store.append_history(
                context_key=context_key,
                agent_name=agent_name,
                user_message=user_log_label,
                status="CANCELLED",
                error=strip_ansi(result.error),
                model=model,
                tz_name=self.config.timezone,
            )
            return

        if not result.success:
            err_text = strip_ansi(result.error) or "Không rõ nguyên nhân."
            self.context_store.append_history(
                context_key=context_key,
                agent_name=agent_name,
                user_message=user_log_label,
                assistant_reply=strip_ansi(result.output),
                status="TIMEOUT" if result.timed_out else "ERROR",
                error=err_text,
                model=model,
                tz_name=self.config.timezone,
            )
            await self._send_reply(
                chat_id,
                thread_id,
                f"❌ @{agent_name} gặp lỗi:\n{err_text}",
            )
            return

        clean_output = strip_ansi(result.output)
        if not clean_output:
            stderr_text = strip_ansi(result.error)
            if stderr_text:
                self.context_store.append_history(
                    context_key=context_key,
                    agent_name=agent_name,
                    user_message=user_log_label,
                    status="EMPTY",
                    error=stderr_text,
                    model=model,
                    tz_name=self.config.timezone,
                )
                await self._send_reply(
                    chat_id,
                    thread_id,
                    f"⚠️ @{agent_name} không trả về nội dung:\n{stderr_text}",
                )
                return

        raw_reply = clean_output or "✅ Đã hoàn tất (không có nội dung trả về)."
        reply_text, needs_confirm = extract_confirm_marker(raw_reply)
        if not reply_text:
            reply_text = "✅ Đã hoàn tất (không có nội dung trả về)."

        self.context_store.append_turn(
            context_key=context_key,
            agent_name=agent_name,
            user_message=user_log_label,
            assistant_reply=reply_text,
        )
        self.context_store.append_history(
            context_key=context_key,
            agent_name=agent_name,
            user_message=user_log_label,
            assistant_reply=reply_text,
            status="OK_CONFIRM" if needs_confirm else "OK",
            model=model,
            tz_name=self.config.timezone,
        )

        reply_markup: Optional[InlineKeyboardMarkup] = None
        if needs_confirm:
            proposal_id = uuid.uuid4().hex[:8]
            self._pending_proposals[proposal_id] = (
                context_key,
                agent_name,
                chat_id,
                thread_id,
                topic_name,
            )
            reply_markup = InlineKeyboardMarkup(
                [
                    [
                        InlineKeyboardButton(
                            "✅ Xác nhận thực hiện",
                            callback_data=f"confirm:{proposal_id}",
                        ),
                        InlineKeyboardButton(
                            "❌ Hủy bỏ",
                            callback_data=f"reject:{proposal_id}",
                        ),
                    ]
                ]
            )

        await self._send_reply(
            chat_id,
            thread_id,
            reply_text,
            reply_markup=reply_markup,
        )

    async def _process_batch(self, context_key: str, messages: list[str]) -> None:
        if self._application is None:
            return
        meta = self._chat_meta.get(context_key)
        if meta is None:
            return
        chat_id, thread_id, topic_name = meta

        combined = "\n".join(m.strip() for m in messages if m.strip())
        if not combined:
            return

        default_agent = self._get_default_agent(context_key)
        agent_name, cleaned_message = parse_agent_prefix(
            combined, self.adapters.keys(), default_agent
        )
        if not cleaned_message:
            await self._send_reply(
                chat_id,
                thread_id,
                f"Bạn vừa gọi @{agent_name} nhưng chưa kèm nội dung yêu cầu.",
            )
            return

        adapter = self.adapters[agent_name]
        if not adapter.is_available():
            self.context_store.append_history(
                context_key=context_key,
                agent_name=agent_name,
                user_message=cleaned_message,
                status="UNAVAILABLE",
                error=f"Không tìm thấy CLI '{adapter.binary}' cho @{agent_name}.",
                tz_name=self.config.timezone,
            )
            await self._send_reply(
                chat_id,
                thread_id,
                f"❌ Không tìm thấy CLI '{adapter.binary}' cho @{agent_name}. "
                "Dùng /status để kiểm tra agent khả dụng hoặc /use <agent> để đổi.",
            )
            return

        base_status = f"⏳ Đang kết nối @{agent_name}..."
        status_msg = await self._application.bot.send_message(
            chat_id=chat_id,
            message_thread_id=thread_id,
            text=base_status,
        )
        tracker = _LiveStatusTracker(status_msg, base_status)
        heartbeat = asyncio.create_task(self._keep_status_alive(tracker))

        recent_context = self.context_store.read_context(context_key)
        prompt = build_prompt(
            user_message=cleaned_message,
            recent_context=recent_context,
            tz_name=self.config.timezone,
            topic_name=topic_name,
        )

        try:
            result = await adapter.run(
                prompt=prompt,
                workspace_dir=self.config.workspace_dir,
                timeout=self.config.cli_timeout_seconds,
                idle_timeout=self.config.cli_idle_timeout_seconds,
                on_status=tracker.update,
                task_key=context_key,
            )
        finally:
            heartbeat.cancel()
            try:
                await heartbeat
            except asyncio.CancelledError:
                pass
            try:
                await status_msg.delete()
            except Exception:
                pass

        await self._deliver_agent_result(
            result=result,
            context_key=context_key,
            agent_name=agent_name,
            chat_id=chat_id,
            thread_id=thread_id,
            topic_name=topic_name,
            user_log_label=cleaned_message,
            model=adapter.model,
        )

    async def _post_init(self, application: Application) -> None:
        self.scheduler.start()

    async def _post_shutdown(self, application: Application) -> None:
        logger.info("Shutting down scheduler, queue, and active subprocesses...")
        await self.scheduler.stop()
        await self.queue.shutdown()
        await asyncio.gather(
            *(adapter.kill_all_processes() for adapter in self.adapters.values()),
            return_exceptions=True,
        )

    def build_application(self) -> Application:
        app = (
            ApplicationBuilder()
            .token(self.config.telegram_bot_token)
            .post_init(self._post_init)
            .post_shutdown(self._post_shutdown)
            .build()
        )
        app.add_handler(CommandHandler(["start", "help"], self.cmd_start))
        app.add_handler(CommandHandler("today", self.cmd_today))
        app.add_handler(CommandHandler("week", self.cmd_week))
        app.add_handler(CommandHandler("review", self.cmd_review))
        app.add_handler(CommandHandler("schedule", self.cmd_schedule))
        app.add_handler(CommandHandler("use", self.cmd_use))
        app.add_handler(CommandHandler(["status", "agents"], self.cmd_status))
        app.add_handler(CommandHandler("new", self.cmd_new))
        app.add_handler(CommandHandler("cancel", self.cmd_cancel))
        app.add_handler(CallbackQueryHandler(self.handle_callback))
        app.add_handler(MessageHandler(filters.VOICE | filters.AUDIO, self.handle_voice))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, self.handle_text))
        self._application = app
        return app

    def run(self) -> None:
        app = self.build_application()
        logger.info(
            "Starting tg-agent-hub (default_agent=@%s, workspace=%s)",
            self.config.default_agent,
            self.config.workspace_dir,
        )
        app.run_polling(drop_pending_updates=False)


def main() -> None:
    config = Config.from_env()
    configure_logging(config.project_root)
    config.validate_for_run()
    hub = TelegramAgentHub(config)
    hub.run()


if __name__ == "__main__":
    main()

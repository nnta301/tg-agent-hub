from __future__ import annotations

import asyncio
import logging
import re
import subprocess
import sys
import time
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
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
from bot.attachments import (
    BINARY_DOC_CAPABLE_AGENTS,
    IMAGE_CAPABLE_AGENTS,
    MAX_TELEGRAM_FILE_BYTES,
    PendingAttachment,
    SUPPORTED_DOCUMENT_EXTENSIONS,
    build_document_instruction,
    build_image_instruction,
    build_voice_instruction,
    cleanup_stale_files,
    describe_unsupported_message,
    extract_docx_text,
    extract_pending_document,
    extract_pending_image,
    extract_pending_voice,
    safe_dest_path,
    sanitize_filename,
    select_media_agent,
)
from bot.checkin import (
    CHECKIN_CALLBACK_PREFIX,
    handle_checkin_callback,
    send_evening_study_checkin,
)
from bot.config import Config
from bot.context_store import ContextStore
from bot.debate import DebateOrchestrator, parse_debate_args
from bot.delivery import (
    ErrorDedupHandler,
    LiveStatusTracker,
    keep_status_alive,
    send_document_safe,
    send_status_safe,
    send_telegram_reply,
)
from bot.jobs import execute_weekly_review, run_evening_checkin, run_morning_briefing
from bot.models import (
    ModelAliasError,
    ModelResolution,
    describe_model_aliases,
    resolve_model_spec,
)
from bot.queue import ChatQueueManager
from bot.router import parse_agent_route
from bot.scheduler import DailyScheduler, WEEKDAY_NAMES_VI, parse_hhmm, parse_weekday
from bot.utils import (
    build_prompt,
    extract_confirm_marker,
    extract_restart_marker,
    strip_ansi,
)

logger = logging.getLogger("tg-agent-hub")

_IMAGE_TOKEN_PREFIX = "\x00__TG_IMAGE__:"
_DOC_TOKEN_PREFIX = "\x00__TG_DOC__:"
_CALENDAR_HINT_RE = re.compile(
    r"google\s+calendar|gcalendar|lịch\s+thi|thời\s+khóa\s+biểu|dời\s+lịch|cập\s+nhật\s+lịch|buổi\s+học|sự\s+kiện",
    re.IGNORECASE,
)


def _git_short_commit(project_root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(project_root),
            capture_output=True,
            text=True,
            timeout=3,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except Exception:
        pass
    return "unknown"


def _format_uptime(seconds: float) -> str:
    total = max(0, int(seconds))
    days, rem = divmod(total, 86400)
    hours, rem = divmod(rem, 3600)
    mins, secs = divmod(rem, 60)
    if days:
        return f"{days}d {hours}h {mins}m"
    if hours:
        return f"{hours}h {mins}m"
    if mins:
        return f"{mins}m {secs}s"
    return f"{secs}s"


class TelegramAgentHub:
    def __init__(self, config: Config) -> None:
        self.config = config
        self.adapters: dict[str, BaseAgentAdapter] = create_adapters(config)
        self.context_store = ContextStore(
            config.workspace_dir,
            max_chars=config.context_max_chars,
            history_retention_days=config.history_retention_days,
        )
        self.voice_dir = config.workspace_dir / ".voice"
        self.voice_dir.mkdir(parents=True, exist_ok=True)
        self.images_dir = config.workspace_dir / ".images"
        self.images_dir.mkdir(parents=True, exist_ok=True)
        self.files_dir = config.workspace_dir / ".files"
        self.files_dir.mkdir(parents=True, exist_ok=True)

        self.queue = ChatQueueManager(
            debounce_seconds=config.debounce_seconds,
            handler=self._process_batch,
        )
        self.scheduler = DailyScheduler(
            tz_name=config.timezone,
            context_store=self.context_store,
            maintenance_callback=self._run_daily_maintenance,
        )
        self._register_scheduled_jobs()
        self.debate_orchestrator = DebateOrchestrator(
            adapters=self.adapters,
            context_store=self.context_store,
            workspace_dir=config.workspace_dir,
            tz_name=config.timezone,
            idle_timeout_seconds=config.cli_idle_timeout_seconds,
        )

        self._chat_meta: dict[str, tuple[int, Optional[int], Optional[str]]] = {}
        self._staged_images: dict[str, dict[str, PendingAttachment]] = {}
        self._staged_docs: dict[str, dict[str, PendingAttachment]] = {}
        self._application: Optional[Application] = None
        self._error_handler = ErrorDedupHandler()
        self._started_at = time.monotonic()
        self._restart_requested = False
        self._ignore_update_id: Optional[int] = None

    @property
    def restart_requested(self) -> bool:
        return self._restart_requested

    def _register_scheduled_jobs(self) -> None:
        briefing_chat_id = self.config.effective_briefing_chat_id()
        if briefing_chat_id is None:
            return
        if self.config.morning_briefing_time:
            self.scheduler.add_job(
                name="Tổng hợp sáng",
                hhmm=self.config.morning_briefing_time,
                callback=self._run_morning_briefing,
                job_id="morning_briefing",
                catchup_hours=self.config.daily_catchup_hours,
                catchup_same_day=True,
            )
        if self.config.evening_checkin_time:
            evening_overrides: dict[int, tuple[int, int]] = {}
            late_parsed = parse_hhmm(self.config.evening_checkin_late_time)
            if late_parsed is not None:
                for raw_day in self.config.evening_checkin_late_days:
                    wd = parse_weekday(raw_day)
                    if wd is not None:
                        evening_overrides[wd] = late_parsed
            self.scheduler.add_job(
                name="Tổng kết & điểm danh tối",
                hhmm=self.config.evening_checkin_time,
                callback=self._run_evening_checkin,
                job_id="evening_checkin",
                catchup_hours=self.config.daily_catchup_hours,
                catchup_same_day=True,
                weekday_times=evening_overrides or None,
            )
        if self.config.weekly_review_time:
            added = self.scheduler.add_weekly_job(
                name="Rà soát & đề xuất tuần",
                weekday=self.config.weekly_review_day,
                hhmm=self.config.weekly_review_time,
                callback=self._run_weekly_review,
                job_id="weekly_review",
                catchup_hours=self.config.weekly_catchup_hours,
                catchup_min_hour=self.config.weekly_catchup_min_hour,
            )
            if not added:
                logger.warning(
                    "Invalid weekly review schedule: day=%r time=%r",
                    self.config.weekly_review_day,
                    self.config.weekly_review_time,
                )

    async def _run_daily_maintenance(self) -> None:
        removed_docs = cleanup_stale_files(
            self.files_dir, self.config.document_retention_hours
        )
        removed_imgs = cleanup_stale_files(self.images_dir, 1.0)
        removed_voice = cleanup_stale_files(self.voice_dir, 1.0)
        removed_debates = self.context_store.prune_old_debates(30)
        if any((removed_docs, removed_imgs, removed_voice, removed_debates)):
            logger.info(
                "Maintenance cleanup: docs=%d images=%d voice=%d debates=%d",
                removed_docs,
                removed_imgs,
                removed_voice,
                removed_debates,
            )

    def _is_authorized(self, update: Update) -> bool:
        if self._ignore_update_id is not None and update.update_id == self._ignore_update_id:
            logger.info("Skipping pre-restart update_id=%s", update.update_id)
            self._ignore_update_id = None
            return False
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

    def _resolve_effective_model(
        self,
        context_key: str,
        agent_name: str,
        explicit_spec: str = "",
    ) -> ModelResolution:
        """Priority: explicit `@agent:spec` > chat `/model` override > adapter `.env` default."""
        if explicit_spec:
            return resolve_model_spec(agent_name, explicit_spec)
        override_model, override_effort = self.context_store.get_model_override(
            context_key, agent_name
        )
        if override_model or override_effort:
            return ModelResolution(model=override_model, effort=override_effort)
        adapter = self.adapters.get(agent_name)
        if adapter is not None:
            return ModelResolution(
                model=getattr(adapter, "model", ""),
                effort=getattr(adapter, "effort", ""),
            )
        return ModelResolution(model="", effort="")

    def _pick_calendar_agent(self, context_key: str) -> str:
        agy_adapter = self.adapters.get("agy")
        if agy_adapter is not None and agy_adapter.is_available():
            return "agy"
        return self._get_default_agent(context_key)

    async def _run_morning_briefing(self) -> None:
        await run_morning_briefing(self)

    async def _run_evening_checkin(self) -> None:
        await run_evening_checkin(self)

    async def _run_weekly_review(self) -> None:
        chat_id = self.config.effective_briefing_chat_id()
        if chat_id is None or self._application is None:
            return
        context_key = ContextStore.make_key(chat_id, None)
        self._chat_meta[context_key] = (chat_id, None, None)
        await self.queue.run_exclusive(
            context_key,
            lambda: execute_weekly_review(
                hub=self,
                context_key=context_key,
                chat_id=chat_id,
                thread_id=None,
                topic_name=None,
                trigger_label="[Tự động 21:00 Chủ nhật] Rà soát & đề xuất nâng cấp tuần",
            ),
        )

    # ---------- Commands ----------

    async def cmd_start(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or not update.effective_message:
            return
        context_key, _, _, _ = self._context_key_from_update(update)
        current = self._get_default_agent(context_key)
        msg = (
            "👋 Chào mừng đến với **tg-agent-hub**!\n\n"
            f"• Agent mặc định hiện tại: `@{current}`\n"
            "• Gửi chữ, **hình ảnh** (ảnh thường/file gốc/album), **tài liệu** (`.pdf`, `.docx`, `.txt`, `.md`, `.json`, code...) hoặc **Voice Note**.\n"
            "• Chọn nhanh agent & model từng tin: `@agy:neon-high ...`, `@claude:opus-high ...`, `@codex ...`.\n\n"
            "**Các lệnh nhanh:**\n"
            "/today — Xem lịch hôm nay (Google Calendar + workspace)\n"
            "/week — Tổng hợp lịch 7 ngày tới, lịch thi & việc ưu tiên\n"
            "/checkin — Mở thẻ điểm danh ôn tập hôm nay (0 token AI)\n"
            "/debate `[x3]` `<chủ đề>` — Phản biện 2–3 vòng giữa 2 agent (read-only)\n"
            "/model — Xem/đổi model mặc định theo từng agent\n"
            "/review — Chạy ngay báo cáo rà soát & đề xuất nâng cấp tuần\n"
            "/schedule — Xem hoặc bật/tắt lịch tự động (sáng, tối, rà soát tuần)\n"
            "/use `<agent>` — Đổi agent mặc định\n"
            "/status — Xem trạng thái, phiên bản & lịch chạy\n"
            "/restart — Khởi động lại bot an toàn (có kiểm tra trước)\n"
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
        await self._notify_if_busy(context_key, chat_id, thread_id)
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
        await self._notify_if_busy(context_key, chat_id, thread_id)
        self.queue.enqueue(context_key, prompt)

    async def cmd_checkin(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or not update.effective_message:
            return
        _, chat_id, thread_id, _ = self._context_key_from_update(update)
        target_date = context.args[0].strip() if context.args else None
        try:
            await send_evening_study_checkin(
                hub=self,
                chat_id=chat_id,
                thread_id=thread_id,
                target_date=target_date,
            )
        except Exception as exc:
            logger.exception("/checkin failed")
            await self._send_reply(chat_id, thread_id, f"❌ Không mở được thẻ điểm danh: {exc}")

    async def cmd_review(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or not update.effective_message:
            return
        context_key, chat_id, thread_id, topic_name = self._context_key_from_update(update)
        self._chat_meta[context_key] = (chat_id, thread_id, topic_name)
        await self._notify_if_busy(context_key, chat_id, thread_id)
        self.queue.schedule_exclusive(
            context_key,
            lambda: execute_weekly_review(
                hub=self,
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
                await update.effective_message.reply_text(
                    "🟢 Đã bật toàn bộ lịch tự động (sáng, tối & rà soát tuần) và lưu vào cấu hình."
                )
                return
            if arg == "off":
                self.scheduler.set_enabled(False)
                await update.effective_message.reply_text(
                    "⏸️ Đã tạm tắt toàn bộ lịch tự động (vẫn giữ nguyên sau khi restart)."
                )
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

    async def cmd_model(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or not update.effective_message:
            return
        context_key, chat_id, thread_id, _ = self._context_key_from_update(update)
        args = list(context.args or [])

        if not args:
            lines = ["🎛️ **Cấu hình model hiện tại (chat/topic này):**"]
            overrides = self.context_store.list_model_overrides(context_key)
            for name, adapter in self.adapters.items():
                if name in overrides:
                    m, e = overrides[name]
                    res = ModelResolution(m, e)
                    src = "override `/model`"
                else:
                    res = ModelResolution(
                        getattr(adapter, "model", ""),
                        getattr(adapter, "effort", ""),
                    )
                    src = "mặc định `.env`/CLI"
                lines.append(f"• `@{name}`: `{res.display}` ({src})")
            lines.append("")
            lines.append(describe_model_aliases())
            await self._send_reply(chat_id, thread_id, "\n".join(lines))
            return

        first = args[0].lower().lstrip("@")
        if first == "reset":
            target_agent = args[1].lower().lstrip("@") if len(args) >= 2 else None
            if target_agent and target_agent not in self.adapters:
                await self._send_reply(
                    chat_id,
                    thread_id,
                    f"❌ Không có agent `@{target_agent}`.",
                )
                return
            self.context_store.clear_model_override(context_key, target_agent)
            if target_agent:
                await self._send_reply(
                    chat_id, thread_id, f"♻️ Đã đặt lại model của `@{target_agent}` về mặc định."
                )
            else:
                await self._send_reply(
                    chat_id, thread_id, "♻️ Đã đặt lại model của tất cả agent về mặc định."
                )
            return

        if first in self.adapters:
            if len(args) < 2:
                res = self._resolve_effective_model(context_key, first)
                await self._send_reply(
                    chat_id,
                    thread_id,
                    f"Model hiện tại của `@{first}`: `{res.display}`.\n"
                    f"Cách đổi: `/model {first} <alias|model_id>` hoặc `/model reset {first}`.",
                )
                return
            target_agent = first
            spec = args[1]
        else:
            target_agent = self._get_default_agent(context_key)
            spec = args[0]

        try:
            resolved = resolve_model_spec(target_agent, spec)
        except ModelAliasError as exc:
            await self._send_reply(chat_id, thread_id, f"❌ {exc}")
            return

        self.context_store.set_model_override(
            context_key, target_agent, resolved.model, resolved.effort
        )
        await self._send_reply(
            chat_id,
            thread_id,
            f"✅ Đã đặt model cho `@{target_agent}` trong chat này: `{resolved.display}`.",
        )

    async def cmd_debate(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or not update.effective_message:
            return
        context_key, chat_id, thread_id, topic_name = self._context_key_from_update(update)
        self._chat_meta[context_key] = (chat_id, thread_id, topic_name)

        raw_text = update.effective_message.text or ""
        # Strip leading `/debate` or `/debate@botname`
        raw_args = re.sub(r"^/debate(?:@\S+)?\s*", "", raw_text, count=1).strip()
        default_agent = self._get_default_agent(context_key)

        try:
            spec = parse_debate_args(raw_args, set(self.adapters.keys()), default_agent)
        except (ValueError, ModelAliasError) as exc:
            await self._send_reply(chat_id, thread_id, f"❌ {exc}")
            return

        await self._notify_if_busy(context_key, chat_id, thread_id)
        self.queue.schedule_exclusive(
            context_key,
            lambda: self._execute_debate(
                spec=spec,
                context_key=context_key,
                chat_id=chat_id,
                thread_id=thread_id,
                topic_name=topic_name,
                default_agent=default_agent,
            ),
        )

    async def _execute_debate(
        self,
        spec,
        context_key: str,
        chat_id: int,
        thread_id: Optional[int],
        topic_name: Optional[str],
        default_agent: str,
    ) -> None:
        if self._application is None:
            return
        base_status = (
            f"⚔️ Đang khởi chạy `/debate` ({spec.rounds} vòng, read-only): "
            f"@{spec.agent_a} ↔ @{spec.agent_b}..."
        )
        status_msg = await send_status_safe(self._application.bot, chat_id, thread_id, base_status)
        tracker = LiveStatusTracker(status_msg, base_status)
        heartbeat = asyncio.create_task(keep_status_alive(tracker))
        recent_context = self.context_store.read_context(context_key)
        user_label = f"/debate ({spec.rounds} vòng) {spec.topic}"

        try:
            summary, transcript_path, judge_model = await self.debate_orchestrator.run(
                spec=spec,
                context_key=context_key,
                default_agent=default_agent,
                recent_context=recent_context,
                on_status=tracker.update,
            )
        except asyncio.CancelledError:
            self.context_store.append_history(
                context_key=context_key,
                agent_name="debate",
                user_message=user_label,
                status="CANCELLED",
                tz_name=self.config.timezone,
            )
            return
        except Exception as exc:
            logger.exception("/debate failed")
            self.context_store.append_history(
                context_key=context_key,
                agent_name="debate",
                user_message=user_label,
                status="ERROR",
                error=str(exc),
                tz_name=self.config.timezone,
            )
            await self._send_reply(chat_id, thread_id, f"❌ `/debate` gặp lỗi: {exc}")
            return
        finally:
            heartbeat.cancel()
            try:
                await heartbeat
            except asyncio.CancelledError:
                pass
            await tracker.delete()

        cleaned_summary, needs_confirm = extract_confirm_marker(summary)
        self.context_store.append_turn(
            context_key=context_key,
            agent_name=default_agent,
            user_message=user_label,
            assistant_reply=cleaned_summary,
        )
        self.context_store.append_history(
            context_key=context_key,
            agent_name=default_agent,
            user_message=user_label,
            assistant_reply=cleaned_summary,
            status="OK_CONFIRM" if needs_confirm else "OK",
            model=judge_model,
            tz_name=self.config.timezone,
        )

        reply_markup: Optional[InlineKeyboardMarkup] = None
        if needs_confirm:
            proposal_id = uuid.uuid4().hex[:8]
            self.context_store.save_proposal(
                proposal_id,
                {
                    "context_key": context_key,
                    "agent_name": default_agent,
                    "model": judge_model,
                    "effort": "",
                    "chat_id": chat_id,
                    "thread_id": thread_id,
                    "topic_name": topic_name,
                    "proposal_text": cleaned_summary,
                    "debate_file": str(transcript_path),
                },
                ttl_hours=self.config.proposal_ttl_hours,
            )
            reply_markup = self._build_confirm_keyboard(proposal_id)

        await self._send_reply(
            chat_id,
            thread_id,
            cleaned_summary,
            reply_markup=reply_markup,
        )
        txt_name = transcript_path.stem + ".txt"
        await send_document_safe(
            bot=self._application.bot,
            chat_id=chat_id,
            thread_id=thread_id,
            file_path=transcript_path,
            filename=txt_name,
            caption=f"📄 Toàn văn phiên /debate ({spec.rounds} vòng)",
        )

    async def _run_restart_preflight(self) -> tuple[bool, str]:
        """Run `python -m bot.main --check` before restarting so broken code never kills bot."""
        try:
            proc = await asyncio.create_subprocess_exec(
                sys.executable,
                "-m",
                "bot.main",
                "--check",
                cwd=str(self.config.project_root),
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout_b, stderr_b = await asyncio.wait_for(proc.communicate(), timeout=20.0)
        except asyncio.TimeoutError:
            return False, "Kiểm tra khởi chạy (`--check`) quá 20 giây."
        except OSError as exc:
            return False, f"Không chạy được kiểm tra trước restart: {exc}"

        if proc.returncode != 0:
            err = (
                stderr_b.decode("utf-8", errors="replace").strip()
                or stdout_b.decode("utf-8", errors="replace").strip()
                or f"Mã lỗi {proc.returncode}"
            )
            return False, err[-800:]
        return True, ""

    async def _initiate_safe_restart(
        self,
        chat_id: int,
        thread_id: Optional[int],
        update_id: Optional[int],
        force: bool = False,
    ) -> None:
        if self._application is None:
            return
        if not force and self.queue.any_busy():
            await self._send_reply(
                chat_id,
                thread_id,
                "⚠️ Hiện đang có tác vụ AI chạy dở. Chờ xong rồi gọi `/restart`, hoặc dùng `/restart now` để khởi động lại ngay.",
            )
            return

        ok, err = await self._run_restart_preflight()
        if not ok:
            await self._send_reply(
                chat_id,
                thread_id,
                f"❌ **Hủy restart vì kiểm tra code lỗi** (bot hiện tại vẫn chạy bình thường):\n```\n{err}\n```",
            )
            return

        self.context_store.save_restart_marker(
            chat_id=chat_id,
            thread_id=thread_id,
            update_id=update_id,
        )
        await self._send_reply(
            chat_id,
            thread_id,
            "🔄 Kiểm tra code OK — đang khởi động lại `tg-agent-hub` an toàn. Chờ 5–10 giây sẽ có tin báo khi bot lên lại...",
        )
        self._restart_requested = True
        self._application.stop_running()

    async def cmd_restart(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or not update.effective_message:
            return
        _, chat_id, thread_id, _ = self._context_key_from_update(update)
        force = bool(context.args and context.args[0].lower() in {"now", "force", "-f"})
        await self._initiate_safe_restart(
            chat_id=chat_id,
            thread_id=thread_id,
            update_id=update.update_id,
            force=force,
        )

    async def cmd_status(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or not update.effective_message:
            return
        context_key, chat_id, thread_id, _ = self._context_key_from_update(update)
        current = self._get_default_agent(context_key)
        commit = _git_short_commit(self.config.project_root)
        uptime = _format_uptime(time.monotonic() - self._started_at)

        lines = [
            f"📊 **Trạng thái tg-agent-hub** (`{commit}` · chạy `{uptime}`)",
            f"• Mặc định: `@{current}`",
        ]
        for name, adapter in self.adapters.items():
            mark = "✅ sẵn sàng" if adapter.is_available() else "❌ chưa thấy CLI"
            star = " (đang chọn)" if name == current else ""
            res = self._resolve_effective_model(context_key, name)
            lines.append(f"• `@{name}`{star}: {mark} · model: `{res.display}`")

        lines.append(f"\n• Workspace: `{self.config.workspace_dir}`")
        lines.append(f"• Múi giờ: `{self.config.timezone}`")
        lines.append(
            f"• Debounce: {self.config.debounce_seconds}s | "
            f"Idle: {self.config.cli_idle_timeout_seconds}s | "
            f"Max: {self.config.cli_timeout_seconds}s"
        )
        evening_label = self.config.evening_checkin_time or "tắt"
        if self.config.evening_checkin_time and self.config.evening_checkin_late_time and self.config.evening_checkin_late_days:
            late_days = "/".join(d.upper() for d in self.config.evening_checkin_late_days)
            evening_label = f"{evening_label} ({late_days}: {self.config.evening_checkin_late_time})"
        lines.append(
            f"• Nhắc sáng–tối: {self.config.morning_briefing_time or 'tắt'} / {evening_label}"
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
        last_slots = self.scheduler.last_slots
        if last_slots:
            summary_slots = ", ".join(
                f"{k}={v[:16].replace('T', ' ')}" for k, v in sorted(last_slots.items())
            )
            lines.append(f"• Job gần nhất: `{summary_slots}`")
        await self._send_reply(chat_id, thread_id, "\n".join(lines))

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
        had_staged = bool(self._staged_images.pop(context_key, None)) or bool(
            self._staged_docs.pop(context_key, None)
        )
        adapter_cancelled = False
        for adapter in self.adapters.values():
            if await adapter.cancel_task(context_key):
                adapter_cancelled = True

        if queue_cancelled or adapter_cancelled or had_staged:
            await update.effective_message.reply_text("🛑 Đã hủy tác vụ hiện tại.")
        else:
            await update.effective_message.reply_text("ℹ️ Hiện không có tác vụ nào đang chạy.")

    async def handle_unknown_command(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self._is_authorized(update) or not update.effective_message:
            return
        cmd = (update.effective_message.text or "").split()[0]
        await update.effective_message.reply_text(
            f"❓ Không nhận diện được lệnh {cmd}. Gõ /help để xem danh sách lệnh hỗ trợ."
        )

    # ---------- Message handlers ----------

    async def _notify_if_busy(
        self, context_key: str, chat_id: int, thread_id: Optional[int]
    ) -> None:
        if self._application is not None and self.queue.is_busy(context_key):
            await send_status_safe(
                self._application.bot,
                chat_id,
                thread_id,
                "⏳ Chat đang xử lý lượt trước — yêu cầu mới đã vào hàng đợi (gõ /cancel để hủy).",
            )

    async def handle_text(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or not update.effective_message:
            return
        text = (update.effective_message.text or "").strip()
        if not text:
            return

        context_key, chat_id, thread_id, topic_name = self._context_key_from_update(update)
        self._chat_meta[context_key] = (chat_id, thread_id, topic_name)
        await self._notify_if_busy(context_key, chat_id, thread_id)
        self.queue.enqueue(context_key, text)

    async def handle_image(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or not update.effective_message:
            return

        msg = update.effective_message
        spec = extract_pending_image(msg)
        if spec is None:
            return

        context_key, chat_id, thread_id, topic_name = self._context_key_from_update(update)
        self._chat_meta[context_key] = (chat_id, thread_id, topic_name)

        caption = (msg.caption or "").strip()
        if spec.file_size is not None and spec.file_size > MAX_TELEGRAM_FILE_BYTES:
            err_msg = (
                "Ảnh vượt quá giới hạn 20 MB của Telegram Bot API nên bot không tải được. "
                "Hãy gửi dạng ảnh thường (đã nén) hoặc giảm dung lượng rồi thử lại nhé."
            )
            self.context_store.append_history(
                context_key=context_key,
                agent_name="bot",
                user_message="[Hình ảnh]" + (f" {caption}" if caption else ""),
                status="IMAGE_ERROR",
                error=err_msg,
                tz_name=self.config.timezone,
            )
            await self._send_reply(chat_id, thread_id, f"❌ {err_msg}")
            return

        token = uuid.uuid4().hex
        self._staged_images.setdefault(context_key, {})[token] = spec
        self.queue.enqueue(context_key, f"{_IMAGE_TOKEN_PREFIX}{token}")
        if caption:
            self.queue.enqueue(context_key, caption)

    async def handle_document(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        if not self._is_authorized(update) or not update.effective_message:
            return
        msg = update.effective_message
        spec = extract_pending_document(msg)
        if spec is None:
            await self.handle_unsupported(update, context)
            return

        context_key, chat_id, thread_id, topic_name = self._context_key_from_update(update)
        self._chat_meta[context_key] = (chat_id, thread_id, topic_name)

        caption = (msg.caption or "").strip()
        if spec.file_size is not None and spec.file_size > MAX_TELEGRAM_FILE_BYTES:
            err_msg = (
                f"Tệp `{spec.original_name or 'document'}` vượt quá giới hạn 20 MB của Telegram Bot API."
            )
            self.context_store.append_history(
                context_key=context_key,
                agent_name="bot",
                user_message=f"[Tệp: {spec.original_name}] {caption}".strip(),
                status="DOC_ERROR",
                error=err_msg,
                tz_name=self.config.timezone,
            )
            await self._send_reply(chat_id, thread_id, f"❌ {err_msg}")
            return

        token = uuid.uuid4().hex
        self._staged_docs.setdefault(context_key, {})[token] = spec
        self.queue.enqueue(context_key, f"{_DOC_TOKEN_PREFIX}{token}")
        if caption:
            self.queue.enqueue(context_key, caption)

    async def handle_voice(self, update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
        """Enqueue voice processing on `ChatQueueManager` so PTB never blocks `/cancel`."""
        if not self._is_authorized(update) or not update.effective_message:
            return
        if self._application is None:
            return

        msg = update.effective_message
        spec = extract_pending_voice(msg)
        if spec is None:
            return

        context_key, chat_id, thread_id, topic_name = self._context_key_from_update(update)
        self._chat_meta[context_key] = (chat_id, thread_id, topic_name)
        caption = (msg.caption or "").strip()

        if spec.file_size is not None and spec.file_size > MAX_TELEGRAM_FILE_BYTES:
            err_msg = "Tin nhắn thoại vượt quá giới hạn 20 MB của Telegram Bot API."
            await self._send_reply(chat_id, thread_id, f"❌ {err_msg}")
            return

        agy_adapter = self.adapters.get("agy")
        if agy_adapter is None or not agy_adapter.is_available():
            self.context_store.append_history(
                context_key=context_key,
                agent_name="agy",
                user_message="[Tin nhắn thoại]" + (f" {caption}" if caption else ""),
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

        await self._notify_if_busy(context_key, chat_id, thread_id)
        self.queue.schedule_exclusive(
            context_key,
            lambda: self._execute_voice_task(
                spec=spec,
                caption=caption,
                context_key=context_key,
                chat_id=chat_id,
                thread_id=thread_id,
                topic_name=topic_name,
            ),
        )

    async def _execute_voice_task(
        self,
        spec: PendingAttachment,
        caption: str,
        context_key: str,
        chat_id: int,
        thread_id: Optional[int],
        topic_name: Optional[str],
    ) -> None:
        if self._application is None:
            return
        agy_adapter = self.adapters["agy"]
        resolved = self._resolve_effective_model(context_key, "agy")
        safe_name = sanitize_filename(
            f"{uuid.uuid4().hex[:8]}_{spec.file_unique_id}",
            default_stem="voice",
            ext=spec.ext,
        )
        audio_path = safe_dest_path(self.voice_dir, safe_name)

        initial_status = "🎙️ Đang nghe và xử lý tin nhắn thoại bằng @agy..."
        status_msg = await send_status_safe(
            self._application.bot, chat_id, thread_id, initial_status
        )
        tracker = LiveStatusTracker(status_msg, initial_status)
        heartbeat = asyncio.create_task(keep_status_alive(tracker))

        try:
            tg_file = await self._application.bot.get_file(spec.file_id)
            await tg_file.download_to_drive(custom_path=str(audio_path))

            user_instruction = build_voice_instruction(audio_path, caption)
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
                model=resolved.model or None,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Voice note handling failed")
            self.context_store.append_history(
                context_key=context_key,
                agent_name="agy",
                user_message="[Tin nhắn thoại]" + (f" {caption}" if caption else ""),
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
            await tracker.delete()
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
            user_log_label="[Tin nhắn thoại]" + (f" {caption}" if caption else ""),
            model=resolved.model or agy_adapter.model,
        )

    async def handle_unsupported(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self._is_authorized(update) or not update.effective_message:
            return
        _, chat_id, thread_id, _ = self._context_key_from_update(update)
        kind_label = describe_unsupported_message(update.effective_message)
        supported_exts = ", ".join(sorted(SUPPORTED_DOCUMENT_EXTENSIONS))
        await self._send_reply(
            chat_id,
            thread_id,
            f"ℹ️ Bot hiện chưa hỗ trợ xử lý {kind_label}.\n"
            f"Định dạng đang nhận: tin nhắn chữ, Voice Note, hình ảnh (photo/album/file gốc), "
            f"và tài liệu (`{supported_exts}`).",
        )

    # ---------- Callback buttons ----------

    @staticmethod
    def _build_confirm_keyboard(proposal_id: str) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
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

    @staticmethod
    def _build_restart_keyboard(proposal_id: str) -> InlineKeyboardMarkup:
        return InlineKeyboardMarkup(
            [
                [
                    InlineKeyboardButton(
                        "🔄 Khởi động lại bot ngay",
                        callback_data=f"restart_confirm:{proposal_id}",
                    ),
                    InlineKeyboardButton(
                        "❌ Để sau",
                        callback_data=f"restart_cancel:{proposal_id}",
                    ),
                ]
            ]
        )

    async def handle_callback(
        self, update: Update, context: ContextTypes.DEFAULT_TYPE
    ) -> None:
        if not self._is_authorized(update):
            return
        query = update.callback_query
        if query is None or not query.data:
            return
        if query.data.startswith(CHECKIN_CALLBACK_PREFIX):
            await handle_checkin_callback(self, query, query.data)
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

        proposal = self.context_store.pop_proposal(proposal_id)
        if proposal is None:
            if query.message:
                await query.message.reply_text(
                    "ℹ️ Đề xuất này đã được xử lý trước đó hoặc đã hết hạn."
                )
            return

        chat_id = int(proposal["chat_id"])
        thread_id = proposal.get("thread_id")

        if action == "restart_cancel":
            await self._send_reply(
                chat_id, thread_id, "ℹ️ Đã giữ nguyên tiến trình bot hiện tại. Dùng `/restart` bất cứ lúc nào cần."
            )
            return

        if action == "restart_confirm":
            await self._initiate_safe_restart(
                chat_id=chat_id,
                thread_id=thread_id,
                update_id=update.update_id,
                force=False,
            )
            return

        context_key = str(proposal["context_key"])
        agent_name = str(proposal["agent_name"])
        topic_name = proposal.get("topic_name")
        saved_model = str(proposal.get("model") or "")
        saved_effort = str(proposal.get("effort") or "")
        proposal_text = str(proposal.get("proposal_text") or "").strip()
        debate_file = str(proposal.get("debate_file") or "").strip()

        if action == "reject":
            await self._send_reply(
                chat_id,
                thread_id,
                "❌ Đã hủy phương án đề xuất, không có thay đổi nào được ghi.",
            )
            return

        if action == "confirm":
            self._chat_meta[context_key] = (chat_id, thread_id, topic_name)
            model_note = f" (`{saved_model}`)" if saved_model else ""
            await self._send_reply(
                chat_id,
                thread_id,
                f"✅ Đã xác nhận — đang thực hiện bằng `@{agent_name}`{model_note}...",
            )

            prefix = f"@{agent_name}"
            if saved_model:
                prefix = f"@{agent_name}:{saved_model}"
                if saved_effort and agent_name == "claude":
                    prefix = f"{prefix}:{saved_effort}"

            cal_note = (
                " (kiểm tra lại hiện trạng Google Calendar trước khi ghi và trả kèm link sự kiện nếu có tạo/cập nhật)"
                if _CALENDAR_HINT_RE.search(proposal_text)
                else ""
            )
            debate_note = (
                f"\n- Toàn văn phiên thảo luận đã chốt nằm tại: `{debate_file}` (hãy đọc nếu cần chi tiết kỹ thuật)."
                if debate_file and Path(debate_file).exists()
                else ""
            )
            confirm_prompt = (
                f"{prefix} Người dùng đã xác nhận thực hiện phương án đề xuất dưới đây. "
                f"Hãy kiểm tra lại hiện trạng thực tế rồi triển khai đúng phương án đã thống nhất{cal_note}, "
                f"sau đó báo lại kết quả ngắn gọn.{debate_note}\n\n"
                f"--- NGUYÊN VĂN PHƯƠNG ÁN ĐÃ XÁC NHẬN ---\n{proposal_text}"
            )
            self.queue.enqueue(context_key, confirm_prompt)

    # ---------- Delivery & Batch Processing ----------

    async def _send_reply(
        self,
        chat_id: int,
        thread_id: Optional[int],
        text: str,
        reply_markup: Optional[InlineKeyboardMarkup] = None,
    ) -> None:
        if self._application is None:
            return
        await send_telegram_reply(
            bot=self._application.bot,
            chat_id=chat_id,
            thread_id=thread_id,
            text=text,
            context_store=self.context_store,
            tz_name=self.config.timezone,
            reply_markup=reply_markup,
        )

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
        effort: str = "",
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
        reply_text, needs_restart = extract_restart_marker(reply_text)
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
            status="OK_CONFIRM" if needs_confirm else ("OK_RESTART" if needs_restart else "OK"),
            model=model,
            tz_name=self.config.timezone,
        )

        reply_markup: Optional[InlineKeyboardMarkup] = None
        if needs_confirm:
            proposal_id = uuid.uuid4().hex[:8]
            self.context_store.save_proposal(
                proposal_id,
                {
                    "context_key": context_key,
                    "agent_name": agent_name,
                    "model": model,
                    "effort": effort,
                    "chat_id": chat_id,
                    "thread_id": thread_id,
                    "topic_name": topic_name,
                    "proposal_text": reply_text,
                },
                ttl_hours=self.config.proposal_ttl_hours,
            )
            reply_markup = self._build_confirm_keyboard(proposal_id)
        elif needs_restart:
            proposal_id = uuid.uuid4().hex[:8]
            self.context_store.save_proposal(
                proposal_id,
                {
                    "context_key": context_key,
                    "agent_name": agent_name,
                    "chat_id": chat_id,
                    "thread_id": thread_id,
                    "topic_name": topic_name,
                    "proposal_text": "[NEED_RESTART]",
                },
                ttl_hours=24,
            )
            reply_markup = self._build_restart_keyboard(proposal_id)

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

        image_items: list[PendingAttachment] = []
        doc_items: list[PendingAttachment] = []
        text_parts: list[str] = []
        img_bucket = self._staged_images.get(context_key)
        doc_bucket = self._staged_docs.get(context_key)

        for raw in messages:
            if raw.startswith(_IMAGE_TOKEN_PREFIX):
                token = raw[len(_IMAGE_TOKEN_PREFIX) :]
                if img_bucket is not None:
                    spec = img_bucket.pop(token, None)
                    if spec is not None:
                        image_items.append(spec)
            elif raw.startswith(_DOC_TOKEN_PREFIX):
                token = raw[len(_DOC_TOKEN_PREFIX) :]
                if doc_bucket is not None:
                    spec = doc_bucket.pop(token, None)
                    if spec is not None:
                        doc_items.append(spec)
            else:
                stripped = raw.strip()
                if stripped:
                    text_parts.append(stripped)

        if img_bucket is not None and not img_bucket:
            self._staged_images.pop(context_key, None)
        if doc_bucket is not None and not doc_bucket:
            self._staged_docs.pop(context_key, None)

        combined = "\n".join(text_parts)
        if not combined and not image_items and not doc_items:
            return

        default_agent = self._get_default_agent(context_key)
        if image_items:
            await self._process_image_batch(
                context_key=context_key,
                chat_id=chat_id,
                thread_id=thread_id,
                topic_name=topic_name,
                image_items=image_items,
                combined_caption=combined,
                default_agent=default_agent,
            )
            return

        if doc_items:
            await self._process_document_batch(
                context_key=context_key,
                chat_id=chat_id,
                thread_id=thread_id,
                topic_name=topic_name,
                doc_items=doc_items,
                combined_caption=combined,
                default_agent=default_agent,
            )
            return

        route = parse_agent_route(combined, self.adapters.keys(), default_agent)
        agent_name = route.agent
        cleaned_message = route.message
        if not cleaned_message:
            await self._send_reply(
                chat_id,
                thread_id,
                f"Bạn vừa gọi @{agent_name} nhưng chưa kèm nội dung yêu cầu.",
            )
            return

        try:
            resolved = self._resolve_effective_model(
                context_key, agent_name, explicit_spec=route.model_spec
            )
        except ModelAliasError as exc:
            await self._send_reply(chat_id, thread_id, f"❌ {exc}")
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

        model_tag = f" ({resolved.display})" if resolved.model else ""
        base_status = f"⏳ Đang kết nối @{agent_name}{model_tag}..."
        status_msg = await send_status_safe(self._application.bot, chat_id, thread_id, base_status)
        tracker = LiveStatusTracker(status_msg, base_status)
        heartbeat = asyncio.create_task(keep_status_alive(tracker))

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
                model=resolved.model or None,
                effort=resolved.effort or None,
            )
        finally:
            heartbeat.cancel()
            try:
                await heartbeat
            except asyncio.CancelledError:
                pass
            await tracker.delete()

        await self._deliver_agent_result(
            result=result,
            context_key=context_key,
            agent_name=agent_name,
            chat_id=chat_id,
            thread_id=thread_id,
            topic_name=topic_name,
            user_log_label=cleaned_message,
            model=resolved.model or getattr(adapter, "model", ""),
            effort=resolved.effort or getattr(adapter, "effort", ""),
        )

    async def _process_image_batch(
        self,
        context_key: str,
        chat_id: int,
        thread_id: Optional[int],
        topic_name: Optional[str],
        image_items: list[PendingAttachment],
        combined_caption: str,
        default_agent: str,
    ) -> None:
        if self._application is None:
            return

        agent_name, model_spec, cleaned_caption, route_error = select_media_agent(
            combined_caption,
            self.adapters,
            default_agent,
            capable_agents=IMAGE_CAPABLE_AGENTS,
            media_label="hình ảnh",
        )
        image_tag = "[Hình ảnh]" if len(image_items) == 1 else f"[Hình ảnh x{len(image_items)}]"
        user_log_label = f"{image_tag} {cleaned_caption}".strip()

        if route_error or agent_name is None:
            err_text = route_error or "Không chọn được agent hỗ trợ đọc hình ảnh."
            self.context_store.append_history(
                context_key=context_key,
                agent_name="bot",
                user_message=user_log_label,
                status="UNSUPPORTED",
                error=err_text,
                tz_name=self.config.timezone,
            )
            await self._send_reply(chat_id, thread_id, err_text)
            return

        try:
            resolved = self._resolve_effective_model(
                context_key, agent_name, explicit_spec=model_spec
            )
        except ModelAliasError as exc:
            await self._send_reply(chat_id, thread_id, f"❌ {exc}")
            return

        adapter = self.adapters[agent_name]
        if not adapter.is_available():
            err_text = f"Không tìm thấy CLI '{adapter.binary}' cho @{agent_name}."
            self.context_store.append_history(
                context_key=context_key,
                agent_name=agent_name,
                user_message=user_log_label,
                status="UNAVAILABLE",
                error=err_text,
                tz_name=self.config.timezone,
            )
            await self._send_reply(
                chat_id,
                thread_id,
                f"❌ {err_text} Dùng /status để kiểm tra agent khả dụng hoặc /use <agent> để đổi.",
            )
            return

        base_status = (
            f"🖼️ Đang tải và xem ảnh bằng @{agent_name}..."
            if len(image_items) == 1
            else f"🖼️ Đang tải và xem {len(image_items)} ảnh bằng @{agent_name}..."
        )
        status_msg = await send_status_safe(self._application.bot, chat_id, thread_id, base_status)
        tracker = LiveStatusTracker(status_msg, base_status)
        heartbeat = asyncio.create_task(keep_status_alive(tracker))

        downloaded_paths: list[Path] = []
        try:
            for idx, item in enumerate(image_items, start=1):
                safe_uid = re.sub(r"[^a-zA-Z0-9_-]", "", item.file_unique_id) or f"img{idx}"
                safe_name = sanitize_filename(
                    f"{uuid.uuid4().hex[:8]}_{safe_uid}", default_stem="img", ext=item.ext
                )
                dest = safe_dest_path(self.images_dir, safe_name)
                tg_file = await self._application.bot.get_file(item.file_id)
                await tg_file.download_to_drive(custom_path=str(dest))
                downloaded_paths.append(dest)

            user_instruction = build_image_instruction(downloaded_paths, cleaned_caption)
            recent_context = self.context_store.read_context(context_key)
            prompt = build_prompt(
                user_message=user_instruction,
                recent_context=recent_context,
                tz_name=self.config.timezone,
                topic_name=topic_name,
            )

            result = await adapter.run(
                prompt=prompt,
                workspace_dir=self.config.workspace_dir,
                timeout=self.config.cli_timeout_seconds,
                idle_timeout=self.config.cli_idle_timeout_seconds,
                on_status=tracker.update,
                task_key=context_key,
                model=resolved.model or None,
                effort=resolved.effort or None,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Image handling failed")
            self.context_store.append_history(
                context_key=context_key,
                agent_name=agent_name,
                user_message=user_log_label,
                status="IMAGE_ERROR",
                error=str(exc),
                tz_name=self.config.timezone,
            )
            await self._send_reply(
                chat_id,
                thread_id,
                f"❌ Không xử lý được hình ảnh: {exc}",
            )
            return
        finally:
            heartbeat.cancel()
            try:
                await heartbeat
            except asyncio.CancelledError:
                pass
            await tracker.delete()
            for path in downloaded_paths:
                try:
                    if path.exists():
                        path.unlink()
                except OSError:
                    pass

        await self._deliver_agent_result(
            result=result,
            context_key=context_key,
            agent_name=agent_name,
            chat_id=chat_id,
            thread_id=thread_id,
            topic_name=topic_name,
            user_log_label=user_log_label,
            model=resolved.model or getattr(adapter, "model", ""),
            effort=resolved.effort or getattr(adapter, "effort", ""),
        )

    async def _process_document_batch(
        self,
        context_key: str,
        chat_id: int,
        thread_id: Optional[int],
        topic_name: Optional[str],
        doc_items: list[PendingAttachment],
        combined_caption: str,
        default_agent: str,
    ) -> None:
        if self._application is None:
            return

        has_pdf = any(item.ext == ".pdf" for item in doc_items)
        capable = BINARY_DOC_CAPABLE_AGENTS if has_pdf else frozenset(self.adapters.keys())
        agent_name, model_spec, cleaned_caption, route_error = select_media_agent(
            combined_caption,
            self.adapters,
            default_agent,
            capable_agents=capable,
            media_label="tệp PDF" if has_pdf else "tệp tài liệu",
        )
        names_label = ", ".join(item.original_name or f"file{item.ext}" for item in doc_items)
        user_log_label = f"[Tệp: {names_label}] {cleaned_caption}".strip()

        if route_error or agent_name is None:
            await self._send_reply(
                chat_id, thread_id, route_error or "❌ Không chọn được agent đọc tệp."
            )
            return

        try:
            resolved = self._resolve_effective_model(
                context_key, agent_name, explicit_spec=model_spec
            )
        except ModelAliasError as exc:
            await self._send_reply(chat_id, thread_id, f"❌ {exc}")
            return

        adapter = self.adapters[agent_name]
        if not adapter.is_available():
            await self._send_reply(
                chat_id,
                thread_id,
                f"❌ Không tìm thấy CLI '{adapter.binary}' cho @{agent_name}.",
            )
            return

        base_status = f"📄 Đang tải và đọc {len(doc_items)} tệp bằng @{agent_name}..."
        status_msg = await send_status_safe(self._application.bot, chat_id, thread_id, base_status)
        tracker = LiveStatusTracker(status_msg, base_status)
        heartbeat = asyncio.create_task(keep_status_alive(tracker))

        doc_entries: list[tuple[Path, Optional[Path]]] = []
        try:
            stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
            for idx, item in enumerate(doc_items, start=1):
                safe_name = sanitize_filename(
                    f"{stamp}_{uuid.uuid4().hex[:6]}_{item.original_name or f'doc{idx}'}",
                    default_stem=f"doc{idx}",
                    ext=item.ext,
                )
                dest = safe_dest_path(self.files_dir, safe_name)
                tg_file = await self._application.bot.get_file(item.file_id)
                await tg_file.download_to_drive(custom_path=str(dest))
                extracted: Optional[Path] = None
                if item.ext == ".docx":
                    extracted = extract_docx_text(dest)
                doc_entries.append((dest, extracted))

            user_instruction = build_document_instruction(doc_entries, cleaned_caption)
            recent_context = self.context_store.read_context(context_key)
            prompt = build_prompt(
                user_message=user_instruction,
                recent_context=recent_context,
                tz_name=self.config.timezone,
                topic_name=topic_name,
            )

            result = await adapter.run(
                prompt=prompt,
                workspace_dir=self.config.workspace_dir,
                timeout=self.config.cli_timeout_seconds,
                idle_timeout=self.config.cli_idle_timeout_seconds,
                on_status=tracker.update,
                task_key=context_key,
                model=resolved.model or None,
                effort=resolved.effort or None,
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.exception("Document handling failed")
            self.context_store.append_history(
                context_key=context_key,
                agent_name=agent_name,
                user_message=user_log_label,
                status="DOC_ERROR",
                error=str(exc),
                tz_name=self.config.timezone,
            )
            await self._send_reply(
                chat_id,
                thread_id,
                f"❌ Không xử lý được tệp tài liệu: {exc}",
            )
            return
        finally:
            heartbeat.cancel()
            try:
                await heartbeat
            except asyncio.CancelledError:
                pass
            await tracker.delete()

        # Documents are kept for 24h in workspace/.files/ so follow-up questions can re-read them
        await self._deliver_agent_result(
            result=result,
            context_key=context_key,
            agent_name=agent_name,
            chat_id=chat_id,
            thread_id=thread_id,
            topic_name=topic_name,
            user_log_label=user_log_label,
            model=resolved.model or getattr(adapter, "model", ""),
            effort=resolved.effort or getattr(adapter, "effort", ""),
        )

    # ---------- Lifecycle & Application wiring ----------

    async def _post_init(self, application: Application) -> None:
        await self._run_daily_maintenance()
        marker = self.context_store.pop_restart_marker(max_age_seconds=300.0)
        if marker is not None:
            upd_id = marker.get("update_id")
            if isinstance(upd_id, int):
                self._ignore_update_id = upd_id
            chat_id = marker.get("chat_id")
            thread_id = marker.get("thread_id")
            if isinstance(chat_id, int):
                try:
                    await send_telegram_reply(
                        bot=application.bot,
                        chat_id=chat_id,
                        thread_id=thread_id,
                        text="✅ `tg-agent-hub` đã khởi động lại và sẵn sàng!",
                    )
                except Exception:
                    logger.warning("Failed to send post-restart confirmation", exc_info=True)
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
        new_msg = filters.UpdateType.MESSAGE

        app.add_handler(CommandHandler(["start", "help"], self.cmd_start, filters=new_msg))
        app.add_handler(CommandHandler("today", self.cmd_today, filters=new_msg))
        app.add_handler(CommandHandler("week", self.cmd_week, filters=new_msg))
        app.add_handler(CommandHandler("checkin", self.cmd_checkin, filters=new_msg))
        app.add_handler(CommandHandler("review", self.cmd_review, filters=new_msg))
        app.add_handler(CommandHandler("schedule", self.cmd_schedule, filters=new_msg))
        app.add_handler(CommandHandler("use", self.cmd_use, filters=new_msg))
        app.add_handler(CommandHandler("model", self.cmd_model, filters=new_msg))
        app.add_handler(CommandHandler("debate", self.cmd_debate, filters=new_msg))
        app.add_handler(CommandHandler("restart", self.cmd_restart, filters=new_msg))
        app.add_handler(CommandHandler(["status", "agents"], self.cmd_status, filters=new_msg))
        app.add_handler(CommandHandler("new", self.cmd_new, filters=new_msg))
        app.add_handler(CommandHandler("cancel", self.cmd_cancel, filters=new_msg))
        app.add_handler(MessageHandler(filters.COMMAND & new_msg, self.handle_unknown_command))

        app.add_handler(CallbackQueryHandler(self.handle_callback))

        image_filter = (
            filters.PHOTO
            | filters.Document.IMAGE
            | filters.Document.FileExtension("heic")
            | filters.Document.FileExtension("heif")
            | filters.Document.FileExtension("webp")
            | filters.Document.FileExtension("png")
            | filters.Document.FileExtension("jpg")
            | filters.Document.FileExtension("jpeg")
        )
        app.add_handler(MessageHandler((filters.VOICE | filters.AUDIO) & new_msg, self.handle_voice))
        app.add_handler(MessageHandler(image_filter & new_msg, self.handle_image))
        app.add_handler(MessageHandler(filters.Document.ALL & ~image_filter & new_msg, self.handle_document))
        app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND & new_msg, self.handle_text))
        app.add_handler(
            MessageHandler(
                filters.ALL & ~filters.COMMAND & ~filters.StatusUpdate.ALL & new_msg,
                self.handle_unsupported,
            )
        )
        app.add_error_handler(self._error_handler)
        self._application = app
        return app

    def run(self) -> None:
        app = self.build_application()
        logger.info(
            "Starting tg-agent-hub (default_agent=@%s, workspace=%s)",
            self.config.default_agent,
            self.config.workspace_dir,
        )
        app.run_polling(
            drop_pending_updates=False,
            bootstrap_retries=-1,
            allowed_updates=["message", "callback_query"],
        )

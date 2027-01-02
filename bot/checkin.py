from __future__ import annotations

import logging
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Optional
from zoneinfo import ZoneInfo

from telegram import InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest

from bot.scheduler import WEEKDAY_NAMES_VI
from bot.utils import markdown_to_telegram_html
from scripts.study_progress import (
    CHECKIN_ALL_DONE,
    CHECKIN_LABELS_VI,
    CHECKIN_MISSED_SOME,
    CHECKIN_OFF_WEB,
    CHECKIN_REST,
    CHECKIN_UNKNOWN,
    collect_study_progress,
    evaluate_adjustment_rules,
    format_adjustment_proposal,
    format_compact_web_summary,
    load_daily_snapshot,
    parse_plan_sessions,
    save_checkin_result,
    save_daily_snapshot,
)

if TYPE_CHECKING:
    from telegram import CallbackQuery

    from bot.hub import TelegramAgentHub

logger = logging.getLogger("tg-agent-hub.checkin")

CHECKIN_CALLBACK_PREFIX = "checkin:"


def _format_vi_date(date_str: str) -> str:
    try:
        d = date.fromisoformat(date_str)
        return f"{WEEKDAY_NAMES_VI[d.weekday()]}, {d.strftime('%d/%m/%Y')}"
    except ValueError:
        return date_str


def _short_topic(session: dict[str, Any], max_len: int = 34) -> str:
    title = str(session.get("title") or "").strip()
    if "—" in title:
        topic = title.split("—", 1)[1].strip()
    elif "-" in title:
        topic = title.split("-", 1)[1].strip()
    else:
        topic = title
    if len(topic) <= max_len:
        return topic
    return topic[: max_len - 1].rstrip() + "…"


def build_main_checkin_keyboard(date_str: str) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        [
            [
                InlineKeyboardButton("✅ Đủ hết", callback_data=f"checkin:all:{date_str}"),
                InlineKeyboardButton("⚠️ Lỡ vài phiên", callback_data=f"checkin:pick:{date_str}"),
            ],
            [
                InlineKeyboardButton("😴 Nghỉ hôm nay", callback_data=f"checkin:rest:{date_str}"),
                InlineKeyboardButton("📘 Học ngoài web", callback_data=f"checkin:offweb:{date_str}"),
            ],
        ]
    )


def build_missed_picker_keyboard(
    date_str: str,
    sessions: list[dict[str, Any]],
    selected_ids: set[str],
) -> InlineKeyboardMarkup:
    rows: list[list[InlineKeyboardButton]] = []
    for session in sessions:
        sid = str(session.get("id") or "")
        start = str(session.get("start") or "")
        subj = str(session.get("subject") or "")
        mark = "☑️" if sid in selected_ids else "⬜"
        topic = _short_topic(session, max_len=28)
        label = f"{mark} {start} {subj} — {topic}"
        rows.append(
            [
                InlineKeyboardButton(
                    label[:60],
                    callback_data=f"checkin:tog:{date_str}:{sid}",
                )
            ]
        )

    count_note = f" ({len(selected_ids)})" if selected_ids else ""
    rows.append(
        [
            InlineKeyboardButton(
                f"💾 Lưu phiên bị lỡ{count_note}",
                callback_data=f"checkin:save:{date_str}",
            ),
            InlineKeyboardButton(
                "↩️ Quay lại",
                callback_data=f"checkin:back:{date_str}",
            ),
        ]
    )
    return InlineKeyboardMarkup(rows)


def build_checkin_message(
    report: dict[str, Any],
    checkin_status: str = CHECKIN_UNKNOWN,
    missed_ids: list[str] | None = None,
    picking: bool = False,
    updated_at: str | None = None,
) -> str:
    date_str = str(report.get("date") or "")
    sessions = report.get("planned_sessions") or []
    missed_set = set(missed_ids or [])

    lines: list[str] = [f"📋 **Điểm danh ôn tập — {_format_vi_date(date_str)}**"]

    if sessions:
        lines.append("")
        lines.append("**Phiên trong `plan.md` hôm nay:**")
        for idx, session in enumerate(sessions, start=1):
            sid = str(session.get("id") or "")
            start = str(session.get("start") or "")
            end = str(session.get("end") or "")
            subj = str(session.get("subject") or "")
            topic = _short_topic(session, max_len=55)
            prefix = "❌" if (checkin_status == CHECKIN_MISSED_SOME and sid in missed_set) else f"{idx}."
            lines.append(f"{prefix} `{start}–{end}` **[{subj}]** {topic}")
    else:
        lines.append("")
        lines.append("_Hôm nay không có phiên `[ÔN THI]` trong `plan.md`._")

    web_summary = format_compact_web_summary(report)
    if web_summary:
        lines.append("")
        lines.append("📊 **Dữ liệu web ghi nhận:**")
        lines.append(web_summary)

    lines.append("")
    if picking:
        lines.append("👇 **Tích đúng các phiên bị lỡ** bên dưới rồi bấm **Lưu phiên bị lỡ**:")
    elif checkin_status == CHECKIN_UNKNOWN:
        lines.append("_Bấm nút bên dưới để ghi nhận. Không bấm = **chưa rõ** (không tính là lỡ)._")
    else:
        label = CHECKIN_LABELS_VI.get(checkin_status, checkin_status)
        time_note = f" lúc `{updated_at[11:16]}`" if updated_at and len(updated_at) >= 16 else ""
        if checkin_status == CHECKIN_MISSED_SOME and missed_set:
            lines.append(
                f"📝 **Đã ghi nhận:** {label} ({len(missed_set)} phiên bị lỡ){time_note}."
            )
        else:
            lines.append(f"📝 **Đã ghi nhận:** {label}{time_note}.")

    return "\n".join(lines)


async def _edit_query_message_safe(
    query: "CallbackQuery",
    text: str,
    reply_markup: Optional[InlineKeyboardMarkup] = None,
) -> None:
    html_text = markdown_to_telegram_html(text)
    try:
        await query.edit_message_text(
            text=html_text,
            parse_mode=ParseMode.HTML,
            reply_markup=reply_markup,
        )
    except BadRequest as exc:
        if "message is not modified" in str(exc).lower():
            return
        try:
            await query.edit_message_text(
                text=text,
                parse_mode=None,
                reply_markup=reply_markup,
            )
        except Exception:
            logger.warning("Failed to edit check-in message in plain text", exc_info=True)
    except Exception:
        logger.warning("Failed to edit check-in message", exc_info=True)


async def send_evening_study_checkin(
    hub: "TelegramAgentHub",
    chat_id: int,
    thread_id: Optional[int] = None,
    target_date: str | None = None,
    now: datetime | None = None,
) -> tuple[dict[str, Any], Path]:
    """Thu thập tiến độ web, lưu snapshot ngày và gửi thẻ điểm danh 4 nút (0 token AI)."""
    progress_dir = hub.config.workspace_dir / "study" / "progress"
    report = collect_study_progress(
        workspace_dir=hub.config.workspace_dir,
        target_date=target_date,
        now=now,
        tz_name=hub.config.timezone,
    )
    snap_file = save_daily_snapshot(progress_dir, report)
    date_str = str(report["date"])
    hub.context_store.clear_checkin_draft(date_str)

    text = build_checkin_message(report, checkin_status=CHECKIN_UNKNOWN)
    markup = build_main_checkin_keyboard(date_str)
    await hub._send_reply(chat_id, thread_id, text, reply_markup=markup)
    return report, snap_file


def _load_or_build_snapshot(
    hub: "TelegramAgentHub",
    date_str: str,
) -> dict[str, Any]:
    progress_dir = hub.config.workspace_dir / "study" / "progress"
    existing = load_daily_snapshot(progress_dir, date_str)
    if existing is not None:
        if not existing.get("planned_sessions"):
            existing["planned_sessions"] = parse_plan_sessions(
                hub.config.workspace_dir / "study" / "plan.md", date_str
            )
        return existing

    report = collect_study_progress(
        workspace_dir=hub.config.workspace_dir,
        target_date=date_str,
        tz_name=hub.config.timezone,
    )
    save_daily_snapshot(progress_dir, report)
    return report


async def handle_checkin_callback(
    hub: "TelegramAgentHub",
    query: "CallbackQuery",
    data: str,
    now: datetime | None = None,
) -> bool:
    """Xử lý mọi nút callback `checkin:...`. Trả về True nếu đã xử lý."""
    if not data.startswith(CHECKIN_CALLBACK_PREFIX):
        return False

    parts = data.split(":")
    if len(parts) < 3:
        await query.answer("Dữ liệu nút không hợp lệ.")
        return True

    action = parts[1]
    date_str = parts[2]
    extra = parts[3] if len(parts) >= 4 else ""

    progress_dir = hub.config.workspace_dir / "study" / "progress"
    snapshot = _load_or_build_snapshot(hub, date_str)
    sessions: list[dict[str, Any]] = list(snapshot.get("planned_sessions") or [])
    valid_ids = {str(s.get("id")) for s in sessions}

    tz = ZoneInfo(hub.config.timezone)
    current = now.astimezone(tz) if now is not None else datetime.now(tz)

    if action in {"all", "rest", "offweb"}:
        status_map = {
            "all": CHECKIN_ALL_DONE,
            "rest": CHECKIN_REST,
            "offweb": CHECKIN_OFF_WEB,
        }
        chosen_status = status_map[action]
        updated = save_checkin_result(
            progress_dir=progress_dir,
            date_str=date_str,
            status=chosen_status,
            missed_session_ids=[],
            planned_sessions=sessions,
            tz_name=hub.config.timezone,
            now=current,
        )
        hub.context_store.clear_checkin_draft(date_str)
        label = CHECKIN_LABELS_VI[chosen_status]
        await query.answer(f"Đã ghi nhận: {label}")
        final_text = build_checkin_message(
            updated,
            checkin_status=chosen_status,
            missed_ids=[],
            updated_at=updated.get("checkin", {}).get("updated_at"),
        )
        await _edit_query_message_safe(query, final_text, reply_markup=None)
        hub.context_store.append_history(
            context_key="checkin",
            agent_name="bot",
            user_message=f"[Điểm danh tối {date_str}] {label}",
            status="OK",
            tz_name=hub.config.timezone,
            timestamp=current,
        )
        return True

    if action == "pick":
        if not sessions:
            await query.answer("Hôm nay không có phiên ôn nào trong plan.md để tích.", show_alert=False)
            return True
        prev_missed = [
            sid
            for sid in (snapshot.get("checkin", {}).get("missed_session_ids") or [])
            if sid in valid_ids
        ]
        hub.context_store.set_checkin_draft(date_str, prev_missed)
        await query.answer("Chọn các phiên bị lỡ rồi bấm Lưu.")
        picker_text = build_checkin_message(snapshot, picking=True)
        picker_markup = build_missed_picker_keyboard(date_str, sessions, set(prev_missed))
        await _edit_query_message_safe(query, picker_text, reply_markup=picker_markup)
        return True

    if action == "tog":
        if not extra or extra not in valid_ids:
            await query.answer("Không tìm thấy phiên này.")
            return True
        draft = hub.context_store.get_checkin_draft(date_str)
        if extra in draft:
            draft = [sid for sid in draft if sid != extra]
        else:
            draft.append(extra)
        hub.context_store.set_checkin_draft(date_str, draft)
        await query.answer()
        picker_markup = build_missed_picker_keyboard(date_str, sessions, set(draft))
        try:
            await query.edit_message_reply_markup(reply_markup=picker_markup)
        except BadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                logger.warning("Failed to update check-in picker keyboard: %s", exc)
        return True

    if action == "back":
        hub.context_store.clear_checkin_draft(date_str)
        await query.answer("Đã quay lại.")
        main_text = build_checkin_message(snapshot, checkin_status=CHECKIN_UNKNOWN)
        await _edit_query_message_safe(
            query,
            main_text,
            reply_markup=build_main_checkin_keyboard(date_str),
        )
        return True

    if action == "save":
        selected = [
            sid for sid in hub.context_store.get_checkin_draft(date_str) if sid in valid_ids
        ]
        if not selected:
            await query.answer(
                "Hãy tích ít nhất 1 phiên bị lỡ (hoặc bấm Quay lại).",
                show_alert=False,
            )
            return True
        updated = save_checkin_result(
            progress_dir=progress_dir,
            date_str=date_str,
            status=CHECKIN_MISSED_SOME,
            missed_session_ids=selected,
            planned_sessions=sessions,
            tz_name=hub.config.timezone,
            now=current,
        )
        hub.context_store.clear_checkin_draft(date_str)
        await query.answer(f"Đã lưu {len(selected)} phiên bị lỡ.")
        final_text = build_checkin_message(
            updated,
            checkin_status=CHECKIN_MISSED_SOME,
            missed_ids=selected,
            updated_at=updated.get("checkin", {}).get("updated_at"),
        )
        await _edit_query_message_safe(query, final_text, reply_markup=None)
        missed_titles = [
            f"{m.get('start')} {m.get('subject')}"
            for m in (updated.get("checkin", {}).get("missed_sessions") or [])
        ]
        hub.context_store.append_history(
            context_key="checkin",
            agent_name="bot",
            user_message=f"[Điểm danh tối {date_str}] Lỡ {len(selected)} phiên: {', '.join(missed_titles)}",
            status="OK",
            tz_name=hub.config.timezone,
            timestamp=current,
        )
        if hub.config.study_step4_enabled:
            adjustments = evaluate_adjustment_rules(
                updated,
                workspace_dir=hub.config.workspace_dir,
            )
            if adjustments:
                proposal_text = format_adjustment_proposal(adjustments, date_str)
                chat_id = query.message.chat_id if query.message else hub.config.effective_briefing_chat_id()
                thread_id = getattr(query.message, "message_thread_id", None) if query.message else None
                if chat_id is not None:
                    context_key = f"chat_{chat_id}" if thread_id is None else f"chat_{chat_id}_t{thread_id}"
                    proposal_id = uuid.uuid4().hex[:8]
                    agent_name = hub.context_store.get_default_agent(context_key, hub.config.default_agent)
                    hub.context_store.save_proposal(
                        proposal_id,
                        {
                            "context_key": context_key,
                            "agent_name": agent_name,
                            "model": "",
                            "effort": "",
                            "chat_id": chat_id,
                            "thread_id": thread_id,
                            "topic_name": None,
                            "proposal_text": (
                                f"{proposal_text}\n\n"
                                "Hãy CHỈ cập nhật `workspace/study/plan.md` theo đúng các đề xuất trên "
                                "(giữ nguyên giờ ngủ và tổng giờ học nếu là lỡ 1 phiên; "
                                "KHÔNG tự ý sửa Google Calendar trước 20/01/2027)."
                            ),
                        },
                    )
                    await hub._send_reply(
                        chat_id,
                        thread_id,
                        proposal_text,
                        reply_markup=hub._build_confirm_keyboard(proposal_id),
                    )
        return True

    await query.answer("Thao tác điểm danh không hỗ trợ.")
    return True

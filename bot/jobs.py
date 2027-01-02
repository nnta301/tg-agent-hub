from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Optional
from zoneinfo import ZoneInfo

from bot.checkin import send_evening_study_checkin
from bot.context_store import ContextStore
from bot.delivery import LiveStatusTracker, keep_status_alive, send_status_safe
from bot.utils import build_prompt
from scripts.study_progress import (
    collect_study_progress,
    evaluate_adjustment_rules,
    format_adjustment_proposal,
    format_evening_study_summary,
    format_morning_study_summary,
    load_daily_snapshot,
)

if TYPE_CHECKING:
    from bot.hub import TelegramAgentHub

logger = logging.getLogger("tg-agent-hub.jobs")


def build_weekly_review_prompt(hub: "TelegramAgentHub") -> str:
    history_files = hub.context_store.list_recent_history_files(
        days=7,
        tz_name=hub.config.timezone,
    )
    if history_files:
        history_list = ", ".join(f.name for f in history_files)
        history_note = (
            f"Các file nhật ký 7 ngày gần nhất hiện có trong `workspace/.history/`: {history_list}."
        )
    else:
        history_note = (
            "Thư mục `workspace/.history/` hiện chưa có đủ dữ liệu nhiều ngày; "
            "hãy kết hợp đọc thêm các file trong `workspace/.contexts/`."
        )

    repo_root = hub.config.project_root
    log_file = repo_root / "logs" / "bot.log"
    return (
        "Hãy thực hiện BÁO CÁO RÀ SOÁT & CỐ VẤN NÂNG CẤP HÀNG TUẦN (Weekly Self-Improvement) "
        f"cho hệ thống `tg-agent-hub` (thư mục gốc repo: `{repo_root}`).\n\n"
        "### 1. Nguồn dữ liệu cần tự đọc trước khi viết báo cáo\n"
        f"- Nhật ký hội thoại & lỗi 7 ngày gần nhất: `{hub.config.workspace_dir / '.history'}` ({history_note}) "
        f"và ngữ cảnh gần đây tại `{hub.config.workspace_dir / '.contexts'}`.\n"
        f"- Log hệ thống & lỗi gửi tin: `{log_file}` (rà các lượt lỗi, timeout, vướng quyền, gửi Telegram thất bại hoặc bot không phản hồi).\n"
        f"- Mã nguồn & cấu hình repo: `{repo_root / 'bot'}`, `{repo_root / 'adapters'}`, `{repo_root / 'scripts'}`, "
        f"`{repo_root / '.env.example'}`, `{repo_root / 'README.md'}`, `{hub.config.workspace_dir / 'AGENTS.md'}`.\n"
        f"- Ý tưởng & bộ nhớ dùng chung: `{hub.config.workspace_dir / 'ideas'}` cùng các file trong `workspace/schedule/` và `workspace/study/`.\n\n"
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


async def run_morning_briefing(hub: "TelegramAgentHub") -> None:
    chat_id = hub.config.effective_briefing_chat_id()
    if chat_id is None or hub._application is None:
        return
    context_key = ContextStore.make_key(chat_id, None)
    hub._chat_meta[context_key] = (chat_id, None, None)

    study_summary = ""
    step4_note = ""
    try:
        report = collect_study_progress(
            workspace_dir=hub.config.workspace_dir,
            tz_name=hub.config.timezone,
        )
        study_summary = format_morning_study_summary(report)
        if hub.config.study_step4_enabled:
            tz = ZoneInfo(hub.config.timezone)
            yesterday = (datetime.now(tz).date() - timedelta(days=1)).isoformat()
            prev_snap = load_daily_snapshot(
                hub.config.workspace_dir / "study" / "progress",
                yesterday,
            )
            source_report = prev_snap if prev_snap is not None else report
            adjustments = evaluate_adjustment_rules(
                source_report,
                workspace_dir=hub.config.workspace_dir,
            )
            if adjustments:
                step4_text = format_adjustment_proposal(adjustments, str(source_report.get("date") or yesterday))
                step4_note = (
                    "\n\n[Đề xuất điều chỉnh Bước 4 tính sẵn bằng Python — "
                    "trình bày ngắn gọn phương án CHỈ cập nhật `workspace/study/plan.md` "
                    "(KHÔNG sửa Google Calendar trước 20/01/2027) và kết thúc bằng đúng 1 dòng `[NEED_CONFIRM]` "
                    "để người dùng duyệt]:\n"
                    f"{step4_text}"
                )
    except Exception:
        logger.exception("Failed to build morning study progress summary; continuing without it")

    agent_name = hub._pick_calendar_agent(context_key)
    study_note = (
        "\n\n[Tiến độ ôn thi do bot tính sẵn bằng Python — đã gửi ngay trong tin chào sáng, "
        "không cần lặp lại nguyên khối, chỉ bám theo khi chốt 3 việc ưu tiên nhất]:\n"
        f"{study_summary}"
        if study_summary
        else ""
    )
    prompt = (
        f"@{agent_name} Hãy gửi bản tóm tắt LỊCH HÔM NAY buổi sáng: "
        "kiểm tra Google Calendar bằng `gcalendar readonly today` (nếu có gcalendar) "
        "và đối chiếu với `workspace/schedule/routine.md`, `exams.md`, `tasks.md`, `study/plan.md`. "
        "Nêu rõ 3 việc quan trọng nhất trong ngày và cảnh báo nếu có lịch thi hoặc xung đột."
        f"{study_note}{step4_note}"
    )
    # Enqueue first so a transient failure on the greeting never drops the morning briefing!
    hub.queue.enqueue(context_key, prompt)
    greeting = "☀️ **Chào buổi sáng!** Mình đang tổng hợp lịch hôm nay cho bạn..."
    if study_summary:
        greeting = f"{greeting}\n\n{study_summary}"
    try:
        await hub._send_reply(chat_id, None, greeting)
    except Exception:
        logger.warning("Morning briefing greeting failed; main briefing job is still queued")


async def run_evening_checkin(hub: "TelegramAgentHub") -> None:
    chat_id = hub.config.effective_briefing_chat_id()
    if chat_id is None or hub._application is None:
        return
    context_key = ContextStore.make_key(chat_id, None)
    hub._chat_meta[context_key] = (chat_id, None, None)

    snapshot_note = ""
    try:
        report, snap_path = await send_evening_study_checkin(hub, chat_id, None)
        evening_summary = format_evening_study_summary(report)
        snapshot_note = (
            f" (Bot đã gửi thẻ điểm danh 4 nút và lưu tiến độ web hôm nay vào "
            f"`workspace/study/progress/{snap_path.name}` — không cần lặp lại câu hỏi điểm danh hôm nay.)"
            "\n\n[Tóm tắt tiến độ tối ≤ 6 dòng do Python tính sẵn — đưa ngắn gọn phần chính "
            "& giữ nguyên mốc dữ liệu web mới nhất, không bịa thêm số liệu]:\n"
            f"{evening_summary}"
        )
    except Exception:
        logger.exception("Failed to send evening study check-in card; continuing with evening summary")

    agent_name = hub._pick_calendar_agent(context_key)
    prompt = (
        f"@{agent_name} Hãy gửi bản TỔNG KẾT CUỐI NGÀY ngắn gọn: "
        "kiểm tra Google Calendar NGÀY MAI (nếu có gcalendar) cùng `workspace/schedule/exams.md`, `tasks.md`. "
        "Liệt kê ngắn gọn lịch ngày mai và các deadline sắp tới."
        f"{snapshot_note}"
    )
    hub.queue.enqueue(context_key, prompt)


async def execute_weekly_review(
    hub: "TelegramAgentHub",
    context_key: str,
    chat_id: int,
    thread_id: Optional[int],
    topic_name: Optional[str],
    trigger_label: str,
) -> None:
    if hub._application is None:
        return
    agy_adapter = hub.adapters.get("agy")
    review_model = hub.config.weekly_review_model
    if agy_adapter is None or not agy_adapter.is_available():
        err_msg = "Không tìm thấy CLI `agy` để chạy rà soát tuần."
        hub.context_store.append_history(
            context_key=context_key,
            agent_name="agy",
            user_message=trigger_label,
            status="UNAVAILABLE",
            error=err_msg,
            model=review_model,
            tz_name=hub.config.timezone,
        )
        await hub._send_reply(chat_id, thread_id, f"❌ {err_msg}")
        return

    base_status = f"🔍 Đang rà soát & đề xuất nâng cấp tuần bằng @agy ({review_model})..."
    status_msg = await send_status_safe(hub._application.bot, chat_id, thread_id, base_status)
    tracker = LiveStatusTracker(status_msg, base_status)
    heartbeat = asyncio.create_task(keep_status_alive(tracker))

    prompt = build_prompt(
        user_message=build_weekly_review_prompt(hub),
        recent_context="",
        tz_name=hub.config.timezone,
        topic_name=topic_name,
    )

    try:
        result = await agy_adapter.run(
            prompt=prompt,
            workspace_dir=hub.config.workspace_dir,
            timeout=hub.config.cli_timeout_seconds,
            idle_timeout=hub.config.cli_idle_timeout_seconds,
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
        await tracker.delete()

    await hub._deliver_agent_result(
        result=result,
        context_key=context_key,
        agent_name="agy",
        chat_id=chat_id,
        thread_id=thread_id,
        topic_name=topic_name,
        user_log_label=trigger_label,
        model=review_model,
    )

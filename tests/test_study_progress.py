from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

import pytest

from bot.checkin import (
    build_main_checkin_keyboard,
    handle_checkin_callback,
    send_evening_study_checkin,
)
from bot.config import Config
from bot.context_store import ContextStore
from bot.hub import TelegramAgentHub
from bot.scheduler import DailyScheduler, parse_hhmm, parse_weekday
from scripts.study_progress import (
    CHECKIN_ALL_DONE,
    CHECKIN_MISSED_SOME,
    CHECKIN_OFF_WEB,
    CHECKIN_REST,
    CHECKIN_UNKNOWN,
    STATUS_NO_DATA,
    STATUS_READ_ERROR,
    STATUS_STUDIED,
    SubjectSource,
    _SYNC_SUBJECTS,
    collect_study_progress,
    evaluate_adjustment_rules,
    format_adjustment_proposal,
    format_evening_study_summary,
    format_morning_study_summary,
    load_daily_snapshot,
    parse_plan_sessions,
    save_daily_snapshot,
)

VN_TZ = ZoneInfo("Asia/Ho_Chi_Minh")


def _ms(year: int, month: int, day: int, hour: int = 10, minute: int = 0) -> int:
    return int(datetime(year, month, day, hour, minute, tzinfo=VN_TZ).timestamp() * 1000)


def _make_workspace(tmp_path: Path) -> Path:
    ws = tmp_path / "workspace"
    (ws / "study").mkdir(parents=True)
    (ws / "schedule").mkdir(parents=True)
    (ws / "study" / "plan.md").write_text(
        "# Kế hoạch ôn tập cuối kỳ (23/12/2026 – 20/01/2027)\n\n"
        "- **T3, 29/12:**\n"
        "  - `07:30–09:30`: IT3190 ML & KPDL — Đánh giá mô hình, mạng nơ-ron\n"
        "  - `10:15–11:30`: SSH1151 TTHCM — **Vòng 1:** Ôn lặp nhanh Chương 3–4 ([Calendar](https://example.com))\n"
        "  - `17:30–19:00`: IT3090 CSDL — SQL truy vấn & Phụ thuộc hàm\n"
        "- **T7, 09/01:**\n"
        "  - `13:30–15:00`: IT3090 CSDL — Ôn đệm SQL & chuẩn hóa (đổi gió giữa các phiên TTHCM)\n"
        "  - **`15:00–17:00`: [THI] IT3170 — Thuật toán ứng dụng**\n",
        encoding="utf-8",
    )
    (ws / "schedule" / "exams.md").write_text(
        "# Lịch thi\n\n## Sắp tới\n"
        "- **[2027-01-06 | 12:30 - 14:30]** **IT3190 — Nhập môn ML & KPDL**\n"
        "- **[2027-01-12 | 12:30 - 14:30]** **IT3090 — Cơ sở dữ liệu**\n"
        "- **[2027-01-20 | 15:00 - 17:00]** **IT4735 — IoT và ứng dụng**\n\n"
        "## Đã xong\n"
        "- ~~**[2026-12-23]**~~ Bảo vệ ML\n",
        encoding="utf-8",
    )
    return ws


def _make_sources(tmp_path: Path) -> dict[str, SubjectSource]:
    root = tmp_path / "study_apps"
    return {
        "ML": SubjectSource(
            code="ML",
            title="ML",
            kind="sync_json",
            data_dir=root / "ML" / "du-lieu",
            web_dir=root / "ML" / "on-tap",
            sync_cfg=_SYNC_SUBJECTS["ML"],
        ),
        "TTHCM": SubjectSource(
            code="TTHCM",
            title="TTHCM",
            kind="jsonl_tthcm",
            data_dir=root / "TTHCM" / "du-lieu",
        ),
        "CSDL": SubjectSource(
            code="CSDL",
            title="CSDL",
            kind="sync_json",
            data_dir=root / "CSDL" / "du-lieu",
            web_dir=root / "CSDL" / "OnTap",
            sync_cfg=_SYNC_SUBJECTS["CSDL"],
        ),
        "IELTS": SubjectSource(
            code="IELTS",
            title="IELTS",
            kind="jsonl_ielts",
            data_dir=root / "IELTS" / "du-lieu",
        ),
        "IoT": SubjectSource(
            code="IoT",
            title="IoT",
            kind="sync_json",
            data_dir=root / "IoT" / "du-lieu",
            web_dir=root / "IoT" / "OnTap",
            sync_cfg=_SYNC_SUBJECTS["IoT"],
        ),
    }


def test_missing_files_corrupt_json_and_isolation(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    sources = _make_sources(tmp_path)

    # Corrupt ML JSON file + corrupt TTHCM JSONL line, while CSDL has valid data today
    sources["ML"].data_dir.mkdir(parents=True)
    (sources["ML"].data_dir / "HOST-win.json").write_text("{broken json", encoding="utf-8")

    sources["TTHCM"].data_dir.mkdir(parents=True)
    (sources["TTHCM"].data_dir / "bad.jsonl").write_text("{not valid json\n", encoding="utf-8")

    sources["CSDL"].data_dir.mkdir(parents=True)
    (sources["CSDL"].data_dir / "HOST-win.json").write_text(
        json.dumps(
            {
                "v": 1,
                "host": "HOST-win",
                "keys": {
                    "ans/q1": {"t": _ms(2026, 12, 29, 18, 0), "v": {"n": 1, "k": 1, "ok": 1, "d": "2026-12-29"}},
                    "ans/q2": {"t": _ms(2026, 12, 29, 18, 5), "v": {"n": 1, "k": 0, "ok": 0, "d": "2026-12-29"}},
                    "box/q2": {"t": _ms(2026, 12, 29, 18, 5), "v": {"lv": 0, "due": "2026-12-29"}},
                },
            }
        ),
        encoding="utf-8",
    )

    report = collect_study_progress(
        workspace_dir=ws,
        target_date="2026-12-29",
        now=datetime(2026, 12, 29, 22, 45, tzinfo=VN_TZ),
        sources=sources,
    )

    # Corrupt subjects report lỗi đọc without crashing others
    assert report["subjects"]["ML"]["status"] == STATUS_READ_ERROR
    assert len(report["subjects"]["ML"]["errors"]) == 1
    assert report["subjects"]["TTHCM"]["status"] == STATUS_READ_ERROR
    assert len(report["subjects"]["TTHCM"]["errors"]) == 1

    # Missing directories report chưa ghi nhận
    assert report["subjects"]["IoT"]["status"] == STATUS_NO_DATA
    assert report["subjects"]["IELTS"]["status"] == STATUS_NO_DATA

    # Valid subject works cleanly
    csdl = report["subjects"]["CSDL"]
    assert csdl["status"] == STATUS_STUDIED
    assert csdl["today_questions"] == 2
    assert csdl["today_correct"] == 1
    assert csdl["today_accuracy_pct"] == 50
    assert csdl["due_count"] == 1
    assert csdl["days_to_exam"] == 14


def test_merged_old_json_not_counted_as_today_and_onedrive_conflict_merge(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    sources = _make_sources(tmp_path)

    # Simulate "Gộp JSON cũ" done TODAY (t = 2026-12-29 21:00) importing answers from 2026-12-26!
    sync_t_today = _ms(2026, 12, 29, 21, 0)
    sources["CSDL"].data_dir.mkdir(parents=True)
    (sources["CSDL"].data_dir / "HOST-win.json").write_text(
        json.dumps(
            {
                "v": 1,
                "host": "HOST-win",
                "keys": {
                    "ans/old1": {"t": sync_t_today, "v": {"n": 1, "k": 1, "ok": 1, "d": "2026-12-26"}},
                    "ans/old2": {"t": sync_t_today, "v": {"n": 1, "k": 0, "ok": 0, "d": "2026-12-26"}},
                    "box/old2": {"t": sync_t_today, "v": {"lv": 0, "due": "2026-12-27"}},
                },
            }
        ),
        encoding="utf-8",
    )

    # OneDrive conflict copy for ML: two files with different t for same question; newer wins, old `last` not counted today
    sources["ML"].data_dir.mkdir(parents=True)
    (sources["ML"].data_dir / "HOST-win.json").write_text(
        json.dumps(
            {
                "v": 1,
                "host": "HOST-win",
                "keys": {
                    "q/m1": {
                        "t": sync_t_today,
                        "v": {"n": 1, "c": 0, "streak": 0, "wrong": True, "last": _ms(2026, 12, 26, 9, 0), "lv": 0, "due": "2026-12-27"},
                    },
                },
            }
        ),
        encoding="utf-8",
    )
    (sources["ML"].data_dir / "HOST-win-Copy.json").write_text(
        json.dumps(
            {
                "v": 1,
                "host": "HOST-arch",
                "keys": {
                    "q/m1": {
                        "t": sync_t_today + 5000,
                        "v": {"n": 2, "c": 1, "streak": 1, "wrong": True, "last": _ms(2026, 12, 27, 9, 0), "lv": 1, "due": "2026-12-30"},
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    # Duplicate event IDs across OneDrive JSONL conflict copies in TTHCM + settings-only event
    sources["TTHCM"].data_dir.mkdir(parents=True)
    ev_settings = json.dumps({"id": "set1", "t": sync_t_today, "date": "2026-12-29", "type": "settings", "set": {"theme": "dark"}})
    ev_bd = json.dumps({"id": "bd1", "t": _ms(2026, 12, 29, 10, 30), "date": "2026-12-29", "type": "bocde", "bdId": "b01", "status": "right"})
    ev_bd_skip = json.dumps({"id": "bd2", "t": _ms(2026, 12, 29, 10, 31), "date": "2026-12-29", "type": "bocde", "bdId": "b02", "status": "skipped"})
    (sources["TTHCM"].data_dir / "a.jsonl").write_text(f"{ev_settings}\n{ev_bd}\n", encoding="utf-8")
    (sources["TTHCM"].data_dir / "a-conflict.jsonl").write_text(f"{ev_bd}\n{ev_bd_skip}\n", encoding="utf-8")

    report = collect_study_progress(
        workspace_dir=ws,
        target_date="2026-12-29",
        now=datetime(2026, 12, 29, 22, 45, tzinfo=VN_TZ),
        sources=sources,
    )

    # Old merged data MUST NOT count as studied today!
    assert report["subjects"]["CSDL"]["status"] == STATUS_NO_DATA
    assert report["subjects"]["CSDL"]["today_questions"] == 0
    assert report["subjects"]["CSDL"]["due_count"] == 1
    assert report["subjects"]["CSDL"]["last_activity_date"] == "2026-12-26"

    # ML conflict copy resolved to newer t (lv=1, due=2026-12-30 -> NOT due on 2026-12-29), and NOT studied today!
    assert report["subjects"]["ML"]["status"] == STATUS_NO_DATA
    assert report["subjects"]["ML"]["today_questions"] == 0
    assert report["subjects"]["ML"]["due_count"] == 0
    assert report["subjects"]["ML"]["last_activity_date"] == "2026-12-27"

    # TTHCM deduplicated conflict copy & skipped counted in denominator (1 right / 2 total = 50%)
    tthcm = report["subjects"]["TTHCM"]
    assert tthcm["status"] == STATUS_STUDIED
    assert tthcm["today_questions"] == 2
    assert tthcm["today_correct"] == 1
    assert tthcm["today_accuracy_pct"] == 50


def test_iot_millisecond_due_dates_and_accuracy(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    sources = _make_sources(tmp_path)
    now_dt = datetime(2026, 12, 29, 22, 45, tzinfo=VN_TZ)

    sources["IoT"].data_dir.mkdir(parents=True)
    (sources["IoT"].data_dir / "HOST-win.json").write_text(
        json.dumps(
            {
                "v": 1,
                "host": "HOST-win",
                "keys": {
                    # q1: wrong today, due immediately (due == last <= now) -> DUE, last_ok=False
                    "q/i1": {
                        "t": _ms(2026, 12, 29, 20, 0),
                        "v": {"n": 1, "c": 0, "streak": 0, "wrong": True, "ever": True, "last": _ms(2026, 12, 29, 20, 0), "due": _ms(2026, 12, 29, 20, 0)},
                    },
                    # q2: was wrong yesterday, due midnight today (<= now) -> DUE, not done today
                    "q/i2": {
                        "t": _ms(2026, 12, 28, 20, 0),
                        "v": {"n": 2, "c": 1, "streak": 1, "wrong": True, "ever": True, "last": _ms(2026, 12, 28, 20, 0), "due": _ms(2026, 12, 29, 0, 0)},
                    },
                    # q3: answered right today when due -> streak=1, due tomorrow midnight (> now) -> NOT DUE, last_ok=True
                    "q/i3": {
                        "t": _ms(2026, 12, 29, 20, 10),
                        "v": {"n": 2, "c": 1, "streak": 1, "wrong": True, "ever": True, "last": _ms(2026, 12, 29, 20, 10), "due": _ms(2026, 12, 30, 0, 0)},
                    },
                    # q4: never wrong, answered right today (wrong=False, streak=0) -> NOT DUE, last_ok=True
                    "q/i4": {
                        "t": _ms(2026, 12, 29, 20, 15),
                        "v": {"n": 1, "c": 1, "streak": 0, "wrong": False, "ever": False, "last": _ms(2026, 12, 29, 20, 15), "due": 0},
                    },
                },
            }
        ),
        encoding="utf-8",
    )

    report = collect_study_progress(
        workspace_dir=ws,
        target_date="2026-12-29",
        now=now_dt,
        sources=sources,
    )
    iot = report["subjects"]["IoT"]
    assert iot["status"] == STATUS_STUDIED
    assert iot["today_questions"] == 3  # i1, i3, i4
    assert iot["today_correct"] == 2  # i3, i4
    assert iot["today_accuracy_pct"] == 67
    assert iot["due_count"] == 2  # i1, i2 (NOT i3 which is due 2026-12-30)


def test_parse_plan_sessions_subject_detection_and_excludes_exams(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    sessions_29 = parse_plan_sessions(ws / "study" / "plan.md", "2026-12-29")
    assert [s["subject"] for s in sessions_29] == ["ML", "TTHCM", "CSDL"]
    assert [s["id"] for s in sessions_29] == ["s0", "s1", "s2"]

    sessions_09 = parse_plan_sessions(ws / "study" / "plan.md", "2027-01-09")
    # Must classify as CSDL despite '(đổi gió giữa các phiên TTHCM)' AND exclude `[THI]`
    assert len(sessions_09) == 1
    assert sessions_09[0]["subject"] == "CSDL"


@pytest.mark.asyncio
async def test_scheduler_tue_fri_2245_and_other_days_2205(tmp_path: Path) -> None:
    store = ContextStore(tmp_path)
    fired: list[str] = []

    async def on_evening() -> None:
        fired.append("evening")

    sched = DailyScheduler("Asia/Ho_Chi_Minh", context_store=store)
    late_hm = parse_hhmm("22:45")
    assert late_hm is not None
    overrides = {
        parse_weekday("t3"): late_hm,
        parse_weekday("t6"): late_hm,
    }
    assert sched.add_job(
        name="Tổng kết & điểm danh tối",
        hhmm="22:05",
        callback=on_evening,
        job_id="evening_checkin",
        catchup_hours=3.0,
        catchup_same_day=True,
        weekday_times=overrides,
    )
    assert "22:05 hằng ngày (T3/T6: 22:45)" in sched.describe()

    # Baseline boot on Tue 2026-12-29 10:00
    assert await sched.check_once(datetime(2026, 12, 29, 10, 0, tzinfo=VN_TZ)) == []

    # Tue 2026-12-29 at 22:05 -> MUST NOT fire (Tue is 22:45)
    assert await sched.check_once(datetime(2026, 12, 29, 22, 5, tzinfo=VN_TZ)) == []
    # Tue 2026-12-29 at 22:45 -> MUST fire
    assert await sched.check_once(datetime(2026, 12, 29, 22, 45, tzinfo=VN_TZ)) == ["evening_checkin"]

    # Wed 2026-12-30 at 22:05 -> MUST fire (normal day)
    assert await sched.check_once(datetime(2026, 12, 30, 22, 5, tzinfo=VN_TZ)) == ["evening_checkin"]

    # Fri 2027-01-01 at 22:05 -> MUST NOT fire (Fri is 22:45)
    assert await sched.check_once(datetime(2027, 1, 1, 22, 5, tzinfo=VN_TZ)) == []
    # Fri 2027-01-01 at 22:45 -> MUST fire
    assert await sched.check_once(datetime(2027, 1, 1, 22, 45, tzinfo=VN_TZ)) == ["evening_checkin"]
    assert len(fired) == 3


@pytest.mark.asyncio
async def test_evening_checkin_buttons_and_missed_session_picker(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    cfg = Config(
        telegram_bot_token="123:ABC",
        allowed_user_ids={999},
        default_agent="agy",
        timezone="Asia/Ho_Chi_Minh",
        debounce_seconds=0.1,
        cli_timeout_seconds=60,
        cli_idle_timeout_seconds=30,
        agy_bin="agy",
        agy_model="",
        agy_mode="auto",
        agy_allow_commands=(),
        agy_skip_permissions=False,
        claude_bin="claude",
        claude_add_dirs=(),
        claude_allowed_tools=(),
        codex_bin="codex",
        daily_briefing_chat_id=999,
        morning_briefing_time="",
        evening_checkin_time="",
        weekly_review_day="sun",
        weekly_review_time="",
        weekly_review_model="gemini-4-neon-high",
        history_retention_days=30,
        project_root=tmp_path,
        workspace_dir=ws,
    )
    hub = TelegramAgentHub(cfg)

    sent_messages: list[tuple[str, object]] = []

    async def fake_send_reply(chat_id, thread_id, text, reply_markup=None):
        sent_messages.append((text, reply_markup))

    hub._send_reply = fake_send_reply  # type: ignore[method-assign]

    now_dt = datetime(2026, 12, 29, 22, 45, tzinfo=VN_TZ)
    report, snap_path = await send_evening_study_checkin(
        hub=hub,
        chat_id=999,
        target_date="2026-12-29",
        now=now_dt,
    )
    assert snap_path.exists()
    snap = load_daily_snapshot(ws / "study" / "progress", "2026-12-29")
    assert snap is not None
    # Before clicking anything -> status is "unknown" (chưa rõ)
    assert snap["checkin"]["status"] == CHECKIN_UNKNOWN
    assert len(sent_messages) == 1
    assert sent_messages[0][1] is not None

    # Fake CallbackQuery recording answers & edits
    answers: list[str] = []
    edits: list[tuple[str | None, object]] = []

    class FakeQuery:
        async def answer(self, text: str = "", show_alert: bool = False) -> None:
            answers.append(text)

        async def edit_message_text(self, text: str, parse_mode=None, reply_markup=None) -> None:
            edits.append((text, reply_markup))

        async def edit_message_reply_markup(self, reply_markup=None) -> None:
            edits.append((None, reply_markup))

    q = FakeQuery()

    # 1. Click "Lỡ vài phiên" -> opens picker
    assert await handle_checkin_callback(hub, q, "checkin:pick:2026-12-29", now=now_dt) is True
    assert edits[-1][1] is not None

    # 2. Try saving with 0 selected -> blocked, status still unknown
    assert await handle_checkin_callback(hub, q, "checkin:save:2026-12-29", now=now_dt) is True
    assert "ít nhất 1 phiên" in answers[-1]
    assert load_daily_snapshot(ws / "study" / "progress", "2026-12-29")["checkin"]["status"] == CHECKIN_UNKNOWN

    # 3. Toggle s0 (ML) and s2 (CSDL), toggle s0 off then back on -> save
    await handle_checkin_callback(hub, q, "checkin:tog:2026-12-29:s0", now=now_dt)
    await handle_checkin_callback(hub, q, "checkin:tog:2026-12-29:s2", now=now_dt)
    await handle_checkin_callback(hub, q, "checkin:save:2026-12-29", now=now_dt)

    saved = load_daily_snapshot(ws / "study" / "progress", "2026-12-29")
    assert saved is not None
    assert saved["checkin"]["status"] == CHECKIN_MISSED_SOME
    assert saved["checkin"]["missed_session_ids"] == ["s0", "s2"]
    assert [m["subject"] for m in saved["checkin"]["missed_sessions"]] == ["ML", "CSDL"]
    assert edits[-1][1] is None  # keyboard removed after finalizing

    # 4. Saving web progress snapshot again MUST preserve checkin!
    save_daily_snapshot(ws / "study" / "progress", report)
    reloaded = load_daily_snapshot(ws / "study" / "progress", "2026-12-29")
    assert reloaded is not None
    assert reloaded["checkin"]["status"] == CHECKIN_MISSED_SOME
    assert reloaded["checkin"]["missed_session_ids"] == ["s0", "s2"]

    # 5. Also verify direct buttons ("all", "rest", "offweb")
    for action, expected in [
        ("all", CHECKIN_ALL_DONE),
        ("rest", CHECKIN_REST),
        ("offweb", CHECKIN_OFF_WEB),
    ]:
        await handle_checkin_callback(hub, q, f"checkin:{action}:2026-12-29", now=now_dt)
        snap_after = load_daily_snapshot(ws / "study" / "progress", "2026-12-29")
        assert snap_after["checkin"]["status"] == expected
        assert snap_after["checkin"]["missed_session_ids"] == []


def test_format_morning_and_evening_summaries_max_6_lines() -> None:
    report = {
        "date": "2026-12-29",
        "latest_data_at": "2026-12-29T14:05:12+07:00",
        "planned_sessions": [
            {
                "id": "s0",
                "index": 0,
                "start": "07:30",
                "end": "09:30",
                "subject": "ML",
                "title": "IT3190 ML & KPDL — Đánh giá mô hình, mạng nơ-ron",
            },
            {
                "id": "s1",
                "index": 1,
                "start": "17:30",
                "end": "19:00",
                "subject": "CSDL",
                "title": "IT3090 CSDL — SQL truy vấn",
            },
        ],
        "subjects": {
            "ML": {
                "status": STATUS_STUDIED,
                "today_questions": 16,
                "today_correct": 8,
                "today_accuracy_pct": 50,
                "due_count": 12,
                "days_to_exam": 8,
                "exam_date": "2027-01-06",
                "errors": [],
            },
            "CSDL": {
                "status": STATUS_NO_DATA,
                "today_questions": 0,
                "today_correct": 0,
                "today_accuracy_pct": None,
                "due_count": 11,
                "days_to_exam": 14,
                "exam_date": "2027-01-12",
                "errors": ["broken.json: invalid"],
            },
        },
        "checkin": {
            "status": CHECKIN_MISSED_SOME,
            "missed_session_ids": ["s1"],
        },
    }

    morning = format_morning_study_summary(report, daily_due_cap=20)
    morning_lines = morning.splitlines()
    assert len(morning_lines) <= 6
    assert "ML (06/01 — còn 8 ngày)" in morning
    assert "23 câu" in morning and "20/ngày" in morning
    assert "07:30–09:30" in morning
    assert "Lỗi đọc" in morning
    assert "2026-12-29 14:05" in morning

    evening = format_evening_study_summary(report, daily_due_cap=20)
    evening_lines = evening.splitlines()
    assert len(evening_lines) <= 6
    assert "2 phiên" in evening
    assert "ML 16c (50%)" in evening
    assert "lỗi đọc" in evening.lower()
    assert "Lỡ vài phiên (1 phiên)" in evening
    assert "2026-12-29 14:05" in evening

    # Without read error -> triggers low accuracy (<60% with >=15 questions) insight
    report["subjects"]["CSDL"]["errors"] = []
    evening_low_acc = format_evening_study_summary(report, daily_due_cap=20)
    assert "chữa câu sai" in evening_low_acc


def test_step4_adjustment_rules_all_five(tmp_path: Path) -> None:
    ws = tmp_path / "workspace"
    (ws / "study" / "progress").mkdir(parents=True)
    (ws / "study" / "plan.md").write_text(
        "# Kế hoạch ôn tập cuối kỳ (23/12/2026 – 20/01/2027)\n\n"
        "- **T5, 07/01:**\n"
        "  - `20:15–21:45`: IT3170 TTƯD — Rà nhanh dạng bài & template code\n"
        "- **T6, 08/01:**\n"
        "  - `08:30–11:30`: SSH1151 TTHCM — Vòng 2: Nạp trọng tâm Chương 4–6\n"
        "- **T7, 09/01:**\n"
        "  - `07:30–10:30`: SSH1151 TTHCM — Vòng 3: Test mù dàn ý\n"
        "  - `13:30–15:00`: IT3090 CSDL — Ôn đệm SQL & chuẩn hóa\n"
        "- **CN, 10/01:**\n"
        "  - `13:30–15:30`: IT3090 CSDL — Tổng ôn trọng tâm\n",
        encoding="utf-8",
    )

    # 1) TTUD missed + low accuracy + due cap exceeded
    report_ttud = {
        "date": "2027-01-07",
        "planned_sessions": [
            {"id": "s0", "index": 0, "start": "20:15", "end": "21:45", "subject": "TTUD", "title": "IT3170 TTƯD — Rà nhanh"}
        ],
        "subjects": {
            "CSDL": {"today_questions": 18, "today_accuracy_pct": 50, "due_count": 14, "days_to_exam": 5},
            "TTHCM": {"today_questions": 0, "today_accuracy_pct": None, "due_count": 9, "days_to_exam": 3},
        },
        "checkin": {
            "status": CHECKIN_MISSED_SOME,
            "missed_session_ids": ["s0"],
            "missed_sessions": [
                {"id": "s0", "index": 0, "start": "20:15", "end": "21:45", "subject": "TTUD", "title": "IT3170 TTƯD — Rà nhanh"}
            ],
        },
    }
    adjs = evaluate_adjustment_rules(report_ttud, workspace_dir=ws, recent_snapshots=[])
    rules = {a["rule"] for a in adjs}
    assert "ttud_missed" in rules
    assert "low_accuracy" in rules
    assert "due_cap_exceeded" in rules
    proposal = format_adjustment_proposal(adjs, "2027-01-07")
    assert "TTƯD" in proposal
    assert "20/01/2027" in proposal
    assert "plan.md" in proposal

    # 2) Single missed -> carry topic to next session of same subject (no extra hours)
    report_single = {
        "date": "2027-01-08",
        "planned_sessions": [
            {"id": "s0", "index": 0, "start": "08:30", "end": "11:30", "subject": "TTHCM", "title": "SSH1151 TTHCM — Vòng 2"}
        ],
        "subjects": {},
        "checkin": {
            "status": CHECKIN_MISSED_SOME,
            "missed_session_ids": ["s0"],
            "missed_sessions": [
                {"id": "s0", "index": 0, "start": "08:30", "end": "11:30", "subject": "TTHCM", "title": "SSH1151 TTHCM — Vòng 2"}
            ],
        },
    }
    adjs_single = evaluate_adjustment_rules(report_single, workspace_dir=ws, recent_snapshots=[])
    assert [a["rule"] for a in adjs_single] == ["single_missed"]
    assert "09/01 07:30–10:30" in adjs_single[0]["message"]
    assert "không tăng giờ" in adjs_single[0]["message"]

    # 3) Consecutive missed (2 adjacent sessions same day)
    report_consec = {
        "date": "2027-01-09",
        "planned_sessions": [
            {"id": "s0", "index": 0, "start": "07:30", "end": "10:30", "subject": "TTHCM", "title": "TTHCM — Test mù"},
            {"id": "s1", "index": 1, "start": "13:30", "end": "15:00", "subject": "CSDL", "title": "CSDL — Ôn đệm"},
        ],
        "subjects": {},
        "checkin": {
            "status": CHECKIN_MISSED_SOME,
            "missed_session_ids": ["s0", "s1"],
            "missed_sessions": [
                {"id": "s0", "index": 0, "start": "07:30", "end": "10:30", "subject": "TTHCM", "title": "TTHCM — Test mù"},
                {"id": "s1", "index": 1, "start": "13:30", "end": "15:00", "subject": "CSDL", "title": "CSDL — Ôn đệm"},
            ],
        },
    }
    adjs_consec = evaluate_adjustment_rules(report_consec, workspace_dir=ws, recent_snapshots=[])
    assert any(a["rule"] == "consecutive_missed" for a in adjs_consec)
    assert any("48h" in a["message"] for a in adjs_consec)


@pytest.mark.asyncio
async def test_checkin_save_triggers_step4_proposal_when_enabled(tmp_path: Path) -> None:
    ws = _make_workspace(tmp_path)
    store = ContextStore(ws)
    cfg = Config(
        telegram_bot_token="dummy",
        allowed_user_ids={1},
        default_agent="agy",
        timezone="Asia/Ho_Chi_Minh",
        debounce_seconds=0.1,
        cli_timeout_seconds=60,
        cli_idle_timeout_seconds=30,
        agy_bin="agy",
        agy_model="",
        agy_mode="auto",
        agy_allow_commands=(),
        agy_skip_permissions=False,
        claude_bin="claude",
        claude_add_dirs=(),
        claude_allowed_tools=(),
        codex_bin="codex",
        daily_briefing_chat_id=1,
        morning_briefing_time="07:00",
        evening_checkin_time="22:05",
        weekly_review_day="sun",
        weekly_review_time="21:00",
        weekly_review_model="gemini-4-neon-high",
        history_retention_days=30,
        project_root=tmp_path,
        workspace_dir=ws,
        study_step4_enabled=True,
    )
    sent: list[tuple[str, object]] = []

    class _FakeHub:
        config = cfg
        context_store = store
        _build_confirm_keyboard = staticmethod(TelegramAgentHub._build_confirm_keyboard)

        async def _send_reply(self, chat_id, thread_id, text, reply_markup=None):
            sent.append((text, reply_markup))

    class _FakeQuery:
        message = SimpleNamespace(chat_id=1, message_thread_id=None)

        async def answer(self, *args, **kwargs):
            return None

        async def edit_message_text(self, *args, **kwargs):
            return None

    hub = _FakeHub()
    sessions = parse_plan_sessions(ws / "study" / "plan.md", "2026-12-29")
    save_daily_snapshot(
        ws / "study" / "progress",
        {
            "date": "2026-12-29",
            "planned_sessions": sessions,
            "subjects": {},
        },
    )
    store.set_checkin_draft("2026-12-29", ["s2"])

    handled = await handle_checkin_callback(hub, _FakeQuery(), "checkin:save:2026-12-29")
    assert handled is True
    assert len(sent) == 1
    assert "Đề xuất điều chỉnh kế hoạch ôn tập" in sent[0][0]
    assert sent[0][1] is not None  # Has confirm/reject inline keyboard
    assert "20/01/2027" in sent[0][0]

"""Thu thập tiến độ ôn tập thuần Python cho 5 web ôn thi (CSDL, IoT, ML, TTHCM, IELTS).

Thiết kế an toàn OneDrive & không tốn quota AI:
- Kiểm tra từng file JSON/JSONL trước khi gộp để phát hiện file hỏng (`lỗi đọc`).
- Gộp bản ghi LWW theo từng khóa giống `_on-tap-chung/server.py` (chịu được bản sao xung đột OneDrive).
- Đọc ngày làm bài từ từng câu (`d` ở CSDL, `last` ms ở ML/IoT, `date` ở TTHCM/IELTS) thay vì mốc đồng bộ `t`
  để tránh tính nhầm bài cũ sau thao tác "Gộp JSON cũ".
- Xử lý đúng định dạng hạn ôn từng môn: `YYYY-MM-DD` ở CSDL/ML/TTHCM/IELTS và epoch mili giây ở IoT.
- Lưu snapshot hằng ngày (kết hợp cả tiến độ web & kết quả điểm danh Telegram) vào
  `workspace/study/progress/YYYY-MM-DD.json`.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Mapping
from zoneinfo import ZoneInfo

DEFAULT_TZ = "Asia/Ho_Chi_Minh"

DEFAULT_SEMESTER_ROOT = Path(r"D:\OneDrive\Documents\HUST\2026.1")
DEFAULT_IELTS_ROOT = Path(r"D:\OneDrive\Documents\ielts")

STATUS_STUDIED = "có học"
STATUS_NO_DATA = "chưa ghi nhận"
STATUS_READ_ERROR = "lỗi đọc"

CHECKIN_UNKNOWN = "unknown"
CHECKIN_ALL_DONE = "all_done"
CHECKIN_MISSED_SOME = "missed_some"
CHECKIN_REST = "rest"
CHECKIN_OFF_WEB = "off_web"

CHECKIN_LABELS_VI: dict[str, str] = {
    CHECKIN_UNKNOWN: "chưa rõ",
    CHECKIN_ALL_DONE: "Đủ hết",
    CHECKIN_MISSED_SOME: "Lỡ vài phiên",
    CHECKIN_REST: "Nghỉ hôm nay",
    CHECKIN_OFF_WEB: "Học ngoài web",
}

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_PLAN_RANGE_RE = re.compile(r"\((\d{2})/(\d{2})/(\d{4})\s*[–-]\s*(\d{2})/(\d{2})/(\d{4})\)")
_PLAN_DAY_RE = re.compile(r"^\s*-\s+\*\*(?:T[2-7]|CN),\s*(\d{2})/(\d{2}):\*\*")
_PLAN_ITEM_RE = re.compile(r"^\s+-\s+(?:\*\*)?`(\d{2}:\d{2})\s*[–-]\s*(\d{2}:\d{2})`:\s*(.+?)(?:\*\*)?\s*$")
_EXAM_LINE_RE = re.compile(r"^\s*-\s+\*\*\[(\d{4}-\d{2}-\d{2})\s*\|[^\]]+\]\*\*\s*(.+)$")
_MD_LINK_RE = re.compile(r"\s*\(\[[^\]]+\]\([^)]+\)\)")
_ITALIC_NOTE_RE = re.compile(r"\s*\*\([^)]*\)\*")

# Cấu hình đồng bộ tương thích 100% với `_on-tap-chung/server.py`
_SYNC_SUBJECTS: dict[str, dict[str, Any]] = {
    "CSDL": {
        "title": "IT3090 — Cơ sở dữ liệu",
        "subject_dir": "CSDL",
        "web_dir": "OnTap",
        "map_fields": ("ans", "box", "sql", "tl", "task", "exam", "fd", "doc", "vong", "viec"),
        "scalar_fields": ("theme", "chedo", "dang"),
        "hist_field": None,
        "seed_glob": "tien-do-csdl-*.json",
    },
    "IoT": {
        "title": "IT4735 — IoT và Ứng dụng",
        "subject_dir": "IoT",
        "web_dir": "OnTap",
        "map_fields": ("q", "vong", "gen"),
        "scalar_fields": ("run", "essay", "noEssay", "theme"),
        "hist_field": "hist",
        "seed_glob": "tien-do-iot-*.json",
    },
    "ML": {
        "title": "IT3190 — Nhập môn ML & KPDL",
        "subject_dir": "ML",
        "web_dir": "on-tap",
        "map_fields": ("q", "ticks", "unlock", "gen", "vong", "weak"),
        "scalar_fields": ("run", "theme"),
        "hist_field": "hist",
        "seed_glob": "tien-do-ml-*.json",
    },
}

_TTHCM_SRS_GAPS = (0, 1, 1, 2, 3, 5)
_IELTS_SRS_GAPS = (0, 1, 2, 4, 7, 10)


@dataclass(frozen=True)
class SubjectSource:
    code: str
    title: str
    kind: str  # "sync_json" | "jsonl_tthcm" | "jsonl_ielts"
    data_dir: Path
    web_dir: Path | None = None
    sync_cfg: dict[str, Any] | None = None


def default_subject_sources(
    semester_root: Path = DEFAULT_SEMESTER_ROOT,
    ielts_root: Path = DEFAULT_IELTS_ROOT,
) -> dict[str, SubjectSource]:
    return {
        "ML": SubjectSource(
            code="ML",
            title=_SYNC_SUBJECTS["ML"]["title"],
            kind="sync_json",
            data_dir=semester_root / "ML" / "du-lieu",
            web_dir=semester_root / "ML" / "on-tap",
            sync_cfg=_SYNC_SUBJECTS["ML"],
        ),
        "TTHCM": SubjectSource(
            code="TTHCM",
            title="SSH1151 — Tư tưởng Hồ Chí Minh",
            kind="jsonl_tthcm",
            data_dir=semester_root / "TTHCM" / "OnTap" / "du-lieu",
            web_dir=semester_root / "TTHCM" / "OnTap",
        ),
        "CSDL": SubjectSource(
            code="CSDL",
            title=_SYNC_SUBJECTS["CSDL"]["title"],
            kind="sync_json",
            data_dir=semester_root / "CSDL" / "du-lieu",
            web_dir=semester_root / "CSDL" / "OnTap",
            sync_cfg=_SYNC_SUBJECTS["CSDL"],
        ),
        "IELTS": SubjectSource(
            code="IELTS",
            title="IELTS 4.5–5.5",
            kind="jsonl_ielts",
            data_dir=ielts_root / "du-lieu",
            web_dir=ielts_root,
        ),
        "IoT": SubjectSource(
            code="IoT",
            title=_SYNC_SUBJECTS["IoT"]["title"],
            kind="sync_json",
            data_dir=semester_root / "IoT" / "du-lieu",
            web_dir=semester_root / "IoT" / "OnTap",
            sync_cfg=_SYNC_SUBJECTS["IoT"],
        ),
    }


# ---------- Date & Time Helpers ----------


def _is_valid_ymd(value: Any) -> bool:
    if not isinstance(value, str) or not _DATE_RE.match(value):
        return False
    try:
        date.fromisoformat(value)
        return True
    except ValueError:
        return False


def _add_days(ymd: str, days: int) -> str:
    return (date.fromisoformat(ymd) + timedelta(days=days)).isoformat()


def _ms_to_dt(ms: Any, tz: ZoneInfo) -> datetime | None:
    if not isinstance(ms, (int, float)) or isinstance(ms, bool) or ms <= 0:
        return None
    try:
        return datetime.fromtimestamp(ms / 1000.0, tz=tz)
    except (OSError, OverflowError, ValueError):
        return None


def _ms_to_ymd(ms: Any, tz: ZoneInfo) -> str | None:
    dt = _ms_to_dt(ms, tz)
    return dt.strftime("%Y-%m-%d") if dt is not None else None


def _end_of_day_ms(target_date: str, tz: ZoneInfo) -> int:
    d = date.fromisoformat(target_date)
    end_dt = datetime(d.year, d.month, d.day, 23, 59, 59, 999000, tzinfo=tz)
    return int(end_dt.timestamp() * 1000)


def _format_iso_ms(ms: int, tz: ZoneInfo) -> str | None:
    dt = _ms_to_dt(ms, tz)
    return dt.replace(microsecond=0).isoformat() if dt is not None else None


def _calc_pct(correct: int, total: int) -> int | None:
    if total <= 0:
        return None
    return round((correct / total) * 100)


# ---------- Plan & Exams Parsers ----------


def _match_subject_code(text: str) -> str:
    upper = text.upper()
    if "IT3190" in upper or re.search(r"\bML\b", upper) or "KPDL" in upper:
        return "ML"
    if "SSH1151" in upper or "TTHCM" in upper or "TƯ TƯỞNG" in upper:
        return "TTHCM"
    if "IT3090" in upper or "CSDL" in upper or "CƠ SỞ DỮ LIỆU" in upper:
        return "CSDL"
    if "IT4735" in upper or re.search(r"\bIOT\b", upper):
        return "IoT"
    if "IELTS" in upper:
        return "IELTS"
    if "IT3170" in upper or "TTƯD" in upper or "TTUD" in upper or "THUẬT TOÁN" in upper:
        return "TTUD"
    if "PROJECT 1" in upper or "ROUTECRAFT" in upper:
        return "P1"
    return "OTHER"


def detect_subject_code(text: str) -> str:
    # Ưu tiên phần tên môn trước dấu "—" hoặc "(" để ghi chú cuối dòng không làm lệch môn
    head = re.split(r"\s+[—–-]\s+|\(", text, maxsplit=1)[0]
    code = _match_subject_code(head)
    if code != "OTHER":
        return code
    return _match_subject_code(text)


def _clean_session_title(raw: str) -> str:
    cleaned = _MD_LINK_RE.sub("", raw)
    cleaned = _ITALIC_NOTE_RE.sub("", cleaned)
    cleaned = cleaned.replace("**", "").strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned


def _infer_plan_year(
    month: int,
    day: int,
    span: tuple[date, date] | None,
    fallback_year: int,
) -> int:
    if span is not None:
        start_d, end_d = span
        for y in range(start_d.year, end_d.year + 1):
            try:
                cand = date(y, month, day)
            except ValueError:
                continue
            if start_d <= cand <= end_d:
                return y
    return fallback_year


def parse_plan_sessions(plan_path: Path, target_date: str) -> list[dict[str, Any]]:
    """Trích danh sách phiên ôn tập theo ngày từ `workspace/study/plan.md` (bỏ qua dòng `[THI]`)."""
    if not plan_path.exists() or not _is_valid_ymd(target_date):
        return []
    try:
        text = plan_path.read_text(encoding="utf-8")
    except OSError:
        return []

    target_d = date.fromisoformat(target_date)
    span: tuple[date, date] | None = None
    m_range = _PLAN_RANGE_RE.search(text)
    if m_range:
        try:
            d1 = date(int(m_range.group(3)), int(m_range.group(2)), int(m_range.group(1)))
            d2 = date(int(m_range.group(6)), int(m_range.group(5)), int(m_range.group(4)))
            span = (d1, d2)
        except ValueError:
            span = None

    sessions: list[dict[str, Any]] = []
    in_target_day = False

    for line in text.splitlines():
        if line.startswith("## ") or line.startswith("### "):
            in_target_day = False
            continue

        day_match = _PLAN_DAY_RE.match(line)
        if day_match:
            dd = int(day_match.group(1))
            mm = int(day_match.group(2))
            yy = _infer_plan_year(mm, dd, span, target_d.year)
            in_target_day = (yy == target_d.year and mm == target_d.month and dd == target_d.day)
            continue

        if not in_target_day:
            continue

        item_match = _PLAN_ITEM_RE.match(line)
        if not item_match:
            continue

        start_hm, end_hm, desc = item_match.group(1), item_match.group(2), item_match.group(3)
        if "[THI]" in desc.upper() or "[BẢO VỆ]" in desc.upper():
            continue

        title = _clean_session_title(desc)
        subject = detect_subject_code(title)
        idx = len(sessions)
        sessions.append(
            {
                "id": f"s{idx}",
                "index": idx,
                "start": start_hm,
                "end": end_hm,
                "subject": subject,
                "title": title,
            }
        )

    return sessions


def parse_upcoming_exams(exams_path: Path, target_date: str) -> dict[str, dict[str, Any]]:
    """Đọc lịch thi sắp tới từ `workspace/schedule/exams.md` (bỏ mục `## Đã xong`)."""
    if not exams_path.exists() or not _is_valid_ymd(target_date):
        return {}
    try:
        lines = exams_path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}

    target_d = date.fromisoformat(target_date)
    found: dict[str, list[date]] = {}
    for line in lines:
        if line.strip().lower().startswith("## đã xong"):
            break
        m = _EXAM_LINE_RE.match(line)
        if not m:
            continue
        exam_date_str, desc = m.group(1), m.group(2)
        if not _is_valid_ymd(exam_date_str):
            continue
        subj = detect_subject_code(desc)
        if subj == "OTHER":
            continue
        found.setdefault(subj, []).append(date.fromisoformat(exam_date_str))

    result: dict[str, dict[str, Any]] = {}
    for subj, dates in found.items():
        dates.sort()
        upcoming = [d for d in dates if d >= target_d]
        chosen = upcoming[0] if upcoming else dates[-1]
        result[subj] = {
            "exam_date": chosen.isoformat(),
            "days_to_exam": (chosen - target_d).days,
        }
    return result


# ---------- Sync JSON Merge (CSDL / IoT / ML) ----------


def _hist_item_key(item: Any) -> str:
    if not isinstance(item, dict):
        return ""
    start = item.get("start")
    kind = item.get("kind") or "mix"
    if isinstance(start, (int, float)) and start > 0:
        return f"{int(start)}:{kind}"
    end = item.get("end")
    if isinstance(end, (int, float)) and end > 0:
        return f"end-{int(end)}:{kind}"
    return ""


def _flatten_state(state: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    flat: dict[str, Any] = {}
    if not isinstance(state, dict):
        return flat
    for field in cfg["map_fields"]:
        bucket = state.get(field)
        if isinstance(bucket, dict):
            for k, v in bucket.items():
                flat[f"{field}/{k}"] = v
    for field in cfg["scalar_fields"]:
        if field in state and state[field] is not None:
            flat[f"_scalar/{field}"] = state[field]
    hist_field = cfg.get("hist_field")
    if hist_field and isinstance(state.get(hist_field), list):
        for item in state[hist_field]:
            hk = _hist_item_key(item)
            if hk:
                flat[f"{hist_field}/{hk}"] = item
    return flat


def _unflatten_keys(entries: dict[str, dict[str, Any]], cfg: dict[str, Any]) -> dict[str, Any]:
    state: dict[str, Any] = {"v": 1}
    for field in cfg["map_fields"]:
        state[field] = {}
    hist_field = cfg.get("hist_field")
    if hist_field:
        state[hist_field] = []

    map_set = set(cfg["map_fields"])
    scalar_set = set(cfg["scalar_fields"])
    hist_items: list[dict[str, Any]] = []

    for full_key, rec in entries.items():
        if not isinstance(rec, dict) or rec.get("x"):
            continue
        if "/" not in full_key:
            continue
        prefix, sub = full_key.split("/", 1)
        val = rec.get("v")
        if prefix in map_set:
            state[prefix][sub] = val
        elif prefix == "_scalar" and sub in scalar_set:
            state[sub] = val
        elif hist_field and prefix == hist_field and isinstance(val, dict):
            hist_items.append(val)

    if hist_field:
        hist_items.sort(key=lambda h: (h.get("start") or 0, h.get("end") or 0))
        state[hist_field] = hist_items
    return state


def _load_sync_subject_state(
    source: SubjectSource,
) -> tuple[dict[str, Any], list[str], int, float | None, bool]:
    """Đọc và kiểm tra từng file JSON trước khi gộp LWW.

    Trả về `(state, errors, valid_file_count, latest_mtime_sec, used_seed_only)`.
    """
    cfg = source.sync_cfg or {}
    errors: list[str] = []
    merged: dict[str, dict[str, Any]] = {}
    sources: dict[str, str] = {}
    valid_host_files = 0
    latest_mtime: float | None = None

    if source.data_dir.exists() and source.data_dir.is_dir():
        for path in sorted(source.data_dir.glob("*.json")):
            if not path.is_file() or path.name.startswith("."):
                continue
            try:
                raw_text = path.read_text(encoding="utf-8")
                doc = json.loads(raw_text)
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                errors.append(f"{path.name}: lỗi đọc JSON ({exc})")
                continue
            if not isinstance(doc, dict) or not isinstance(doc.get("keys"), dict):
                errors.append(f"{path.name}: cấu trúc JSON không hợp lệ (thiếu dict 'keys')")
                continue

            valid_host_files += 1
            try:
                mtime = path.stat().st_mtime
                if latest_mtime is None or mtime > latest_mtime:
                    latest_mtime = mtime
            except OSError:
                pass

            host_tag = str(doc.get("host") or path.stem)
            for k, rec in doc["keys"].items():
                if not isinstance(rec, dict):
                    continue
                t = rec.get("t")
                if not isinstance(t, (int, float)) or isinstance(t, bool) or t < 0:
                    continue
                t_int = int(t)
                cur = merged.get(k)
                if cur is None or t_int > cur["t"] or (
                    t_int == cur["t"] and host_tag > sources.get(k, "")
                ):
                    merged[k] = (
                        {"t": t_int, "x": 1}
                        if rec.get("x")
                        else {"t": t_int, "v": rec.get("v")}
                    )
                    sources[k] = host_tag

    # Nạp bản xuất tay legacy (seed) ở t=1 để dữ liệu mới hơn trong du-lieu/ luôn thắng
    seed_used = False
    seed_glob = cfg.get("seed_glob")
    if seed_glob and source.web_dir and source.web_dir.exists():
        candidates = sorted(
            source.web_dir.glob(seed_glob),
            key=lambda p: p.stat().st_mtime if p.exists() else 0,
            reverse=True,
        )
        for seed_path in candidates:
            if not seed_path.is_file():
                continue
            try:
                seed_doc = json.loads(seed_path.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
                errors.append(f"{seed_path.name}: lỗi đọc file seed ({exc})")
                continue
            if not isinstance(seed_doc, dict) or seed_doc.get("v") != 1:
                errors.append(f"{seed_path.name}: file seed thiếu 'v': 1")
                continue
            flat = _flatten_state(seed_doc, cfg)
            for k, v in flat.items():
                if k not in merged:
                    merged[k] = {"t": 1, "v": v}
            seed_used = True
            try:
                mtime = seed_path.stat().st_mtime
                if latest_mtime is None or mtime > latest_mtime:
                    latest_mtime = mtime
            except OSError:
                pass
            break

    state = _unflatten_keys(merged, cfg)
    valid_total = valid_host_files + (1 if seed_used else 0)
    return state, errors, valid_total, latest_mtime, (seed_used and valid_host_files == 0)


# ---------- Per-Subject Analyzers ----------


def _analyze_csdl(
    source: SubjectSource,
    target_date: str,
    tz: ZoneInfo,
) -> dict[str, Any]:
    state, errors, valid_files, latest_mtime, seed_only = _load_sync_subject_state(source)
    ans = state.get("ans") if isinstance(state.get("ans"), dict) else {}
    box = state.get("box") if isinstance(state.get("box"), dict) else {}
    vong = state.get("vong") if isinstance(state.get("vong"), dict) else {}
    exam = state.get("exam") if isinstance(state.get("exam"), dict) else {}

    today_q = 0
    today_correct = 0
    total_q = 0
    total_correct = 0
    last_dates: list[str] = []

    for rec in ans.values():
        if not isinstance(rec, dict):
            continue
        total_q += 1
        is_ok = bool(rec.get("ok"))
        if is_ok:
            total_correct += 1
        d = rec.get("d")
        if _is_valid_ymd(d):
            last_dates.append(d)
            if d == target_date:
                today_q += 1
                if is_ok:
                    today_correct += 1

    today_rounds = 0
    for rec in vong.values():
        if isinstance(rec, dict):
            xong = rec.get("xong")
            if _is_valid_ymd(xong):
                last_dates.append(xong)
                if xong == target_date:
                    today_rounds += 1

    today_exams = 0
    last_exam_ms = 0
    for ex_rec in exam.values():
        if not isinstance(ex_rec, dict):
            continue
        for part_key in ("mc", "tl"):
            part = ex_rec.get(part_key)
            if isinstance(part, dict):
                end_ms = part.get("end")
                ymd_end = _ms_to_ymd(end_ms, tz)
                if ymd_end:
                    last_dates.append(ymd_end)
                    if isinstance(end_ms, (int, float)) and int(end_ms) > last_exam_ms:
                        last_exam_ms = int(end_ms)
                    if ymd_end == target_date:
                        today_exams += 1

    due_count = 0
    for rec in box.values():
        if not isinstance(rec, dict):
            continue
        due = rec.get("due")
        if _is_valid_ymd(due) and due <= target_date:
            due_count += 1

    has_today = (today_q > 0) or (today_rounds > 0) or (today_exams > 0)
    status = _resolve_status(has_today=has_today, errors=errors)
    last_activity_date = max(last_dates) if last_dates else None
    last_activity_at = _format_iso_ms(last_exam_ms, tz) if last_exam_ms > 0 else last_activity_date

    return {
        "subject": source.code,
        "title": source.title,
        "status": status,
        "today_questions": today_q,
        "today_correct": today_correct,
        "today_accuracy_pct": _calc_pct(today_correct, today_q),
        "today_exams": today_exams,
        "today_rounds": today_rounds,
        "total_questions": total_q,
        "total_accuracy_pct": _calc_pct(total_correct, total_q),
        "due_count": due_count,
        "last_activity_date": last_activity_date,
        "last_activity_at": last_activity_at,
        "latest_file_mtime": _format_iso_ms(int(latest_mtime * 1000), tz) if latest_mtime else None,
        "valid_files": valid_files,
        "seed_only": seed_only,
        "errors": errors,
    }


def _is_iot_due(due_val: Any, ref_ms: int, target_date: str) -> bool:
    if due_val is None or due_val == "" or due_val == 0:
        return True
    if isinstance(due_val, (int, float)) and not isinstance(due_val, bool):
        return due_val <= ref_ms
    if _is_valid_ymd(due_val):
        return due_val <= target_date
    return False


def _analyze_ml_or_iot(
    source: SubjectSource,
    target_date: str,
    tz: ZoneInfo,
    ref_ms: int,
) -> dict[str, Any]:
    is_iot = source.code == "IoT"
    state, errors, valid_files, latest_mtime, seed_only = _load_sync_subject_state(source)
    q_map = state.get("q") if isinstance(state.get("q"), dict) else {}
    hist = state.get("hist") if isinstance(state.get("hist"), list) else []

    today_q = 0
    today_correct = 0
    total_q = 0
    total_correct = 0
    due_count = 0
    last_ms = 0

    for rec in q_map.values():
        if not isinstance(rec, dict):
            continue
        n = rec.get("n") or 0
        if not isinstance(n, (int, float)) or n <= 0:
            continue
        total_q += 1

        wrong = bool(rec.get("wrong"))
        streak = rec.get("streak") or 0
        q_last = rec.get("last") or 0
        q_due = rec.get("due")

        if is_iot:
            # IoT record(): sai -> wrong=true, streak=0, due=last; đúng khi chưa wrong -> wrong=false, streak=0
            # đúng khi wrong & đến hạn -> streak>=1 (hoặc clear wrong); đúng sớm -> due > last
            due_num = q_due if isinstance(q_due, (int, float)) and not isinstance(q_due, bool) else 0
            last_num = q_last if isinstance(q_last, (int, float)) and not isinstance(q_last, bool) else 0
            last_ok = (not wrong) or (streak > 0) or (due_num > last_num)
        else:
            # ML SRS.record(): sai -> streak=0; đúng -> c++, streak++
            c = rec.get("c") or 0
            last_ok = (streak > 0) or ((not wrong) and c >= n)

        if last_ok:
            total_correct += 1

        if wrong:
            if is_iot:
                if _is_iot_due(q_due, ref_ms, target_date):
                    due_count += 1
            else:
                if not q_due or (_is_valid_ymd(q_due) and q_due <= target_date):
                    due_count += 1

        if isinstance(q_last, (int, float)) and not isinstance(q_last, bool) and q_last > 0:
            q_last_int = int(q_last)
            if q_last_int > last_ms:
                last_ms = q_last_int
            if _ms_to_ymd(q_last_int, tz) == target_date:
                today_q += 1
                if last_ok:
                    today_correct += 1

    today_exams = 0
    for item in hist:
        if not isinstance(item, dict):
            continue
        end_ms = item.get("end") or item.get("start") or 0
        if isinstance(end_ms, (int, float)) and not isinstance(end_ms, bool) and end_ms > 0:
            end_int = int(end_ms)
            if end_int > last_ms:
                last_ms = end_int
            if _ms_to_ymd(end_int, tz) == target_date:
                today_exams += 1

    has_today = (today_q > 0) or (today_exams > 0)
    status = _resolve_status(has_today=has_today, errors=errors)
    last_activity_at = _format_iso_ms(last_ms, tz) if last_ms > 0 else None
    last_activity_date = _ms_to_ymd(last_ms, tz) if last_ms > 0 else None

    return {
        "subject": source.code,
        "title": source.title,
        "status": status,
        "today_questions": today_q,
        "today_correct": today_correct,
        "today_accuracy_pct": _calc_pct(today_correct, today_q),
        "today_exams": today_exams,
        "today_rounds": 0,
        "total_questions": total_q,
        "total_accuracy_pct": _calc_pct(total_correct, total_q),
        "due_count": due_count,
        "last_activity_date": last_activity_date,
        "last_activity_at": last_activity_at,
        "latest_file_mtime": _format_iso_ms(int(latest_mtime * 1000), tz) if latest_mtime else None,
        "valid_files": valid_files,
        "seed_only": seed_only,
        "errors": errors,
    }


# ---------- JSONL Analyzers (TTHCM & IELTS) ----------


def _load_jsonl_events(data_dir: Path) -> tuple[list[dict[str, Any]], list[str], int, float | None]:
    """Đọc mọi file `**/*.jsonl`, báo lỗi dòng/file hỏng và bỏ trùng theo `id`."""
    errors: list[str] = []
    seen: dict[str, dict[str, Any]] = {}
    valid_files = 0
    latest_mtime: float | None = None

    if data_dir.exists() and data_dir.is_dir():
        for path in sorted(data_dir.glob("**/*.jsonl")):
            if not path.is_file() or path.name.startswith("."):
                continue
            try:
                lines = path.read_text(encoding="utf-8").splitlines()
            except (OSError, UnicodeDecodeError) as exc:
                errors.append(f"{path.name}: lỗi đọc JSONL ({exc})")
                continue

            file_had_error = False
            for idx, line in enumerate(lines, start=1):
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    ev = json.loads(stripped)
                except json.JSONDecodeError as exc:
                    errors.append(f"{path.name}:{idx}: dòng JSON hỏng ({exc})")
                    file_had_error = True
                    continue
                if not isinstance(ev, dict) or not ev.get("id"):
                    errors.append(f"{path.name}:{idx}: sự kiện thiếu 'id' hoặc sai kiểu")
                    file_had_error = True
                    continue
                seen[str(ev["id"])] = ev

            if not file_had_error:
                valid_files += 1
            try:
                mtime = path.stat().st_mtime
                if latest_mtime is None or mtime > latest_mtime:
                    latest_mtime = mtime
            except OSError:
                pass

    events = sorted(seen.values(), key=lambda e: e.get("t", 0) or 0)
    return events, errors, valid_files, latest_mtime


def _event_date(ev: dict[str, Any], tz: ZoneInfo) -> str | None:
    d = ev.get("date") or ev.get("on")
    if _is_valid_ymd(d):
        return d
    return _ms_to_ymd(ev.get("t"), tz)


def _analyze_tthcm(
    source: SubjectSource,
    target_date: str,
    tz: ZoneInfo,
) -> dict[str, Any]:
    events, errors, valid_files, latest_mtime = _load_jsonl_events(source.data_dir)

    srs: dict[str, dict[str, Any]] = {}
    bocde_all: dict[str, str] = {}
    bocde_today: dict[str, str] = {}
    today_srs_reviews = 0
    today_srs_ok = 0
    today_other_events = 0
    today_exams = 0
    last_ms = 0
    last_dates: list[str] = []

    for ev in events:
        ev_type = ev.get("type")
        if not ev_type or ev_type == "settings":
            continue
        ev_date = _event_date(ev, tz)
        t_ms = ev.get("t") or 0
        if isinstance(t_ms, (int, float)) and not isinstance(t_ms, bool) and t_ms > last_ms:
            last_ms = int(t_ms)
        if ev_date:
            last_dates.append(ev_date)

        is_today = ev_date == target_date

        if ev_type == "bocde":
            bd_id = str(ev.get("bdId") or "")
            st = str(ev.get("status") or "wrong")
            if bd_id:
                bocde_all[bd_id] = st
                if is_today:
                    bocde_today[bd_id] = st
        elif ev_type == "srsAdd":
            item_id = str(ev.get("itemId") or "")
            if item_id:
                srs[item_id] = {
                    "box": 0,
                    "due": ev_date or target_date,
                    "removed": False,
                }
                if is_today:
                    today_other_events += 1
        elif ev_type == "srsReview":
            item_id = str(ev.get("itemId") or "")
            if item_id and item_id in srs:
                g = int(ev.get("g") or 0)
                dt = ev_date or target_date
                cur = srs[item_id]
                if g == 0:
                    cur["box"] = 0
                    cur["due"] = dt
                elif g == 1:
                    cur["box"] = max(1, min(cur["box"], 2))
                    cur["due"] = _add_days(dt, 1)
                else:
                    cur["box"] = min(cur["box"] + 1, len(_TTHCM_SRS_GAPS) - 1)
                    cur["due"] = _add_days(dt, _TTHCM_SRS_GAPS[cur["box"]])
                cur["removed"] = False
                if is_today:
                    today_srs_reviews += 1
                    if g >= 2:
                        today_srs_ok += 1
        elif ev_type == "srsRemove":
            item_id = str(ev.get("itemId") or "")
            if item_id and item_id in srs:
                srs[item_id]["removed"] = True
        elif ev_type == "exam":
            if is_today:
                today_exams += 1
        else:
            # cloze, rubric, grade, task, note
            if is_today:
                today_other_events += 1

    today_q = len(bocde_today) + today_srs_reviews
    today_correct = sum(1 for st in bocde_today.values() if st == "right") + today_srs_ok
    total_q = len(bocde_all)
    total_correct = sum(1 for st in bocde_all.values() if st == "right")

    due_count = sum(
        1
        for rec in srs.values()
        if not rec.get("removed") and _is_valid_ymd(rec.get("due")) and rec["due"] <= target_date
    )

    has_today = (today_q > 0) or (today_exams > 0) or (today_other_events > 0)
    status = _resolve_status(has_today=has_today, errors=errors)
    last_activity_date = max(last_dates) if last_dates else (_ms_to_ymd(last_ms, tz) if last_ms > 0 else None)
    last_activity_at = _format_iso_ms(last_ms, tz) if last_ms > 0 else last_activity_date

    return {
        "subject": source.code,
        "title": source.title,
        "status": status,
        "today_questions": today_q,
        "today_correct": today_correct,
        "today_accuracy_pct": _calc_pct(today_correct, today_q),
        "today_exams": today_exams,
        "today_events": today_other_events,
        "total_questions": total_q,
        "total_accuracy_pct": _calc_pct(total_correct, total_q),
        "due_count": due_count,
        "last_activity_date": last_activity_date,
        "last_activity_at": last_activity_at,
        "latest_file_mtime": _format_iso_ms(int(latest_mtime * 1000), tz) if latest_mtime else None,
        "valid_files": valid_files,
        "seed_only": False,
        "errors": errors,
    }


def _analyze_ielts(
    source: SubjectSource,
    target_date: str,
    tz: ZoneInfo,
) -> dict[str, Any]:
    events, errors, valid_files, latest_mtime = _load_jsonl_events(source.data_dir)

    cards: dict[str, dict[str, Any]] = {}
    today_cards: dict[str, int] = {}
    today_exams = 0
    today_other_events = 0
    last_ms = 0
    last_dates: list[str] = []

    for ev in events:
        ev_type = ev.get("type")
        if not ev_type or ev_type == "settings":
            continue
        ev_date = _event_date(ev, tz)
        t_ms = ev.get("t") or 0
        if isinstance(t_ms, (int, float)) and not isinstance(t_ms, bool) and t_ms > last_ms:
            last_ms = int(t_ms)
        if ev_date:
            last_dates.append(ev_date)

        is_today = ev_date == target_date

        if ev_type == "card":
            card_id = str(ev.get("card") or "")
            if not card_id:
                continue
            g = int(ev.get("g") or 0)
            dt = ev_date or target_date
            cur = cards.setdefault(card_id, {"box": 0, "due": dt, "last_g": g})
            if g == 0:
                cur["box"] = 0
            elif g == 1:
                cur["box"] = max(1, min(cur["box"], 2))
            else:
                cur["box"] = min(cur["box"] + 1, len(_IELTS_SRS_GAPS) - 1)
            gap = 1 if g == 1 else _IELTS_SRS_GAPS[cur["box"]]
            cur["due"] = _add_days(dt, gap)
            cur["last_g"] = g
            if is_today:
                today_cards[card_id] = g
        elif ev_type == "test":
            if is_today:
                today_exams += 1
        else:
            # quiz, grade, error, errorDone, task
            if is_today:
                today_other_events += 1

    today_q = len(today_cards)
    today_correct = sum(1 for g in today_cards.values() if g >= 2)
    total_q = len(cards)
    total_correct = sum(1 for c in cards.values() if c.get("last_g", 0) >= 2)
    due_count = sum(
        1 for c in cards.values() if _is_valid_ymd(c.get("due")) and c["due"] <= target_date
    )

    has_today = (today_q > 0) or (today_exams > 0) or (today_other_events > 0)
    status = _resolve_status(has_today=has_today, errors=errors)
    last_activity_date = max(last_dates) if last_dates else (_ms_to_ymd(last_ms, tz) if last_ms > 0 else None)
    last_activity_at = _format_iso_ms(last_ms, tz) if last_ms > 0 else last_activity_date

    return {
        "subject": source.code,
        "title": source.title,
        "status": status,
        "today_questions": today_q,
        "today_correct": today_correct,
        "today_accuracy_pct": _calc_pct(today_correct, today_q),
        "today_exams": today_exams,
        "today_events": today_other_events,
        "total_questions": total_q,
        "total_accuracy_pct": _calc_pct(total_correct, total_q),
        "due_count": due_count,
        "last_activity_date": last_activity_date,
        "last_activity_at": last_activity_at,
        "latest_file_mtime": _format_iso_ms(int(latest_mtime * 1000), tz) if latest_mtime else None,
        "valid_files": valid_files,
        "seed_only": False,
        "errors": errors,
    }


def _resolve_status(has_today: bool, errors: list[str]) -> str:
    if has_today:
        return STATUS_STUDIED
    if errors:
        return STATUS_READ_ERROR
    return STATUS_NO_DATA


# ---------- Aggregation & Snapshot Persistence ----------


def collect_study_progress(
    workspace_dir: Path,
    target_date: str | None = None,
    now: datetime | None = None,
    tz_name: str = DEFAULT_TZ,
    sources: Mapping[str, SubjectSource] | None = None,
) -> dict[str, Any]:
    """Thu thập toàn bộ tiến độ web + lịch phiên trong ngày + ngày thi."""
    tz = ZoneInfo(tz_name)
    current = now.astimezone(tz) if now is not None else datetime.now(tz)
    day_str = target_date if target_date and _is_valid_ymd(target_date) else current.strftime("%Y-%m-%d")

    if now is not None and day_str == current.strftime("%Y-%m-%d"):
        ref_ms = int(current.timestamp() * 1000)
    else:
        ref_ms = _end_of_day_ms(day_str, tz)

    plan_sessions = parse_plan_sessions(workspace_dir / "study" / "plan.md", day_str)
    exams = parse_upcoming_exams(workspace_dir / "schedule" / "exams.md", day_str)

    active_sources = dict(sources) if sources is not None else default_subject_sources()
    subjects_out: dict[str, dict[str, Any]] = {}
    latest_data_candidates: list[str] = []

    for code, src in active_sources.items():
        if src.kind == "sync_json":
            if code == "CSDL":
                item = _analyze_csdl(src, day_str, tz)
            else:
                item = _analyze_ml_or_iot(src, day_str, tz, ref_ms=ref_ms)
        elif src.kind == "jsonl_tthcm":
            item = _analyze_tthcm(src, day_str, tz)
        elif src.kind == "jsonl_ielts":
            item = _analyze_ielts(src, day_str, tz)
        else:
            continue

        exam_info = exams.get(code)
        item["exam_date"] = exam_info["exam_date"] if exam_info else None
        item["days_to_exam"] = exam_info["days_to_exam"] if exam_info else None
        subjects_out[code] = item

        if item.get("latest_file_mtime"):
            latest_data_candidates.append(str(item["latest_file_mtime"]))

    latest_data_at = max(latest_data_candidates) if latest_data_candidates else None

    return {
        "date": day_str,
        "generated_at": current.replace(microsecond=0).isoformat(),
        "timezone": tz_name,
        "latest_data_at": latest_data_at,
        "planned_sessions": plan_sessions,
        "subjects": subjects_out,
    }


def snapshot_path(progress_dir: Path, date_str: str) -> Path:
    return progress_dir / f"{date_str}.json"


def load_daily_snapshot(progress_dir: Path, date_str: str) -> dict[str, Any] | None:
    path = snapshot_path(progress_dir, date_str)
    if not path.exists():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else None
    except (OSError, json.JSONDecodeError, ValueError):
        return None


def _write_json_atomic(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{time.time_ns()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, path)


def save_daily_snapshot(
    progress_dir: Path,
    report: dict[str, Any],
) -> Path:
    """Lưu snapshot vào `workspace/study/progress/YYYY-MM-DD.json`, giữ nguyên `checkin` đã có."""
    date_str = str(report["date"])
    path = snapshot_path(progress_dir, date_str)
    existing = load_daily_snapshot(progress_dir, date_str) or {}

    merged = dict(existing)
    merged.update(report)
    if "checkin" not in merged or not isinstance(merged["checkin"], dict):
        merged["checkin"] = {
            "status": CHECKIN_UNKNOWN,
            "missed_session_ids": [],
            "missed_sessions": [],
            "updated_at": None,
        }
    _write_json_atomic(path, merged)
    return path


def save_checkin_result(
    progress_dir: Path,
    date_str: str,
    status: str,
    missed_session_ids: list[str] | None = None,
    planned_sessions: list[dict[str, Any]] | None = None,
    tz_name: str = DEFAULT_TZ,
    now: datetime | None = None,
) -> dict[str, Any]:
    """Lưu kết quả điểm danh từ nút bấm Telegram vào snapshot ngày (giữ nguyên dữ liệu web)."""
    tz = ZoneInfo(tz_name)
    current = now.astimezone(tz) if now is not None else datetime.now(tz)
    path = snapshot_path(progress_dir, date_str)
    existing = load_daily_snapshot(progress_dir, date_str) or {"date": date_str}

    if planned_sessions is not None and not existing.get("planned_sessions"):
        existing["planned_sessions"] = planned_sessions

    sessions = existing.get("planned_sessions") or []
    by_id = {str(s.get("id")): s for s in sessions if isinstance(s, dict)}
    clean_missed_ids = [sid for sid in (missed_session_ids or []) if sid in by_id] if by_id else list(missed_session_ids or [])
    missed_details = [by_id[sid] for sid in clean_missed_ids if sid in by_id]

    checkin = {
        "status": status,
        "missed_session_ids": clean_missed_ids,
        "missed_sessions": missed_details,
        "updated_at": current.replace(microsecond=0).isoformat(),
    }
    existing["checkin"] = checkin
    _write_json_atomic(path, existing)
    return existing


def _format_dm(exam_date: str | None) -> str:
    if not exam_date or not _is_valid_ymd(exam_date):
        return ""
    d = date.fromisoformat(exam_date)
    return d.strftime("%d/%m")


def _nearest_exam_item(report: dict[str, Any]) -> tuple[str, dict[str, Any]] | None:
    subjects = report.get("subjects") or {}
    candidates: list[tuple[int, str, dict[str, Any]]] = []
    for code, item in subjects.items():
        if not isinstance(item, dict):
            continue
        days = item.get("days_to_exam")
        if isinstance(days, int) and days >= 0:
            candidates.append((days, str(code), item))
    if not candidates:
        return None
    candidates.sort(key=lambda t: (t[0], t[1]))
    _, code, item = candidates[0]
    return code, item


def _due_items_sorted(report: dict[str, Any]) -> list[tuple[str, int]]:
    subjects = report.get("subjects") or {}
    rows: list[tuple[int, str, int]] = []
    for code, item in subjects.items():
        if not isinstance(item, dict):
            continue
        due = int(item.get("due_count") or 0)
        if due <= 0:
            continue
        days = item.get("days_to_exam")
        sort_days = days if isinstance(days, int) and days >= 0 else 9999
        rows.append((sort_days, str(code), due))
    rows.sort(key=lambda t: (t[0], -t[2], t[1]))
    return [(code, due) for _, code, due in rows]


def _short_session_label(session: dict[str, Any], max_len: int = 48) -> str:
    title = str(session.get("title") or "").strip()
    if "—" in title:
        topic = title.split("—", 1)[1].strip()
    elif "-" in title:
        topic = title.split("-", 1)[1].strip()
    else:
        topic = title
    if len(topic) > max_len:
        topic = topic[: max_len - 1].rstrip() + "…"
    start = str(session.get("start") or "")
    end = str(session.get("end") or "")
    subj = str(session.get("subject") or "")
    return f"`{start}–{end}` [{subj}] {topic}".strip()


def format_morning_study_summary(
    report: dict[str, Any],
    daily_due_cap: int = 20,
) -> str:
    """Tóm tắt tiến độ buổi sáng (≤ 6 dòng): môn thi gần nhất, câu quá hạn, việc đầu tiên."""
    lines: list[str] = ["📊 **Tiến độ ôn thi (sáng)**"]

    nearest = _nearest_exam_item(report)
    if nearest is not None:
        code, item = nearest
        days = int(item["days_to_exam"])
        dm = _format_dm(item.get("exam_date"))
        when = f"{dm} — còn {days} ngày" if days > 0 else f"{dm} — **hôm nay**"
        lines.append(f"🎯 **Thi gần nhất:** {code} ({when})")
    else:
        lines.append("🎯 **Thi gần nhất:** chưa có lịch thi sắp tới trong `exams.md`.")

    due_rows = _due_items_sorted(report)
    total_due = sum(due for _, due in due_rows)
    if total_due > 0:
        breakdown = ", ".join(f"{code}: {due}" for code, due in due_rows)
        if total_due > daily_due_cap:
            lines.append(
                f"🔁 **Quá hạn:** {total_due} câu (trần **{daily_due_cap}/ngày**, ưu tiên môn gần thi · {breakdown})"
            )
        else:
            lines.append(f"🔁 **Quá hạn:** {total_due} câu ({breakdown})")
    else:
        lines.append("🔁 **Quá hạn:** 0 câu.")

    sessions = report.get("planned_sessions") or []
    if sessions:
        lines.append(f"▶️ **Việc đầu tiên:** {_short_session_label(sessions[0])}")
    else:
        lines.append("▶️ **Việc đầu tiên:** hôm nay không có phiên ôn trong `plan.md`.")

    subjects = report.get("subjects") or {}
    err_parts = [
        f"{code} ({len(item.get('errors') or [])} file)"
        for code, item in subjects.items()
        if isinstance(item, dict) and (item.get("errors") or [])
    ]
    if err_parts:
        lines.append(f"⚠️ **Lỗi đọc:** {', '.join(err_parts)}")

    latest = report.get("latest_data_at")
    if latest:
        stamp = str(latest)[:16].replace("T", " ")
        lines.append(f"_Dữ liệu web mới nhất: {stamp}_")

    return "\n".join(lines[:6])


def format_evening_study_summary(
    report: dict[str, Any],
    daily_due_cap: int = 20,
) -> str:
    """Tóm tắt tiến độ buổi tối (≤ 6 dòng): kế hoạch vs thực tế, 1 nhận xét, mốc dữ liệu."""
    lines: list[str] = ["📊 **Tiến độ ôn thi (tối)**"]

    sessions = report.get("planned_sessions") or []
    subjects = report.get("subjects") or {}
    studied_parts: list[str] = []
    low_acc_subjects: list[tuple[str, int, int]] = []
    err_codes: list[str] = []

    for code in ("ML", "TTHCM", "CSDL", "IELTS", "IoT"):
        item = subjects.get(code)
        if not isinstance(item, dict):
            continue
        if item.get("status") == STATUS_READ_ERROR or (item.get("errors") or []):
            err_codes.append(code)
        if item.get("status") == STATUS_STUDIED:
            q = int(item.get("today_questions") or 0)
            acc = item.get("today_accuracy_pct")
            if q > 0 and acc is not None:
                studied_parts.append(f"{code} {q}c ({acc}%)")
                if q >= 15 and int(acc) < 60:
                    low_acc_subjects.append((code, int(acc), q))
            else:
                studied_parts.append(f"{code} (có học)")

    actual_text = ", ".join(studied_parts) if studied_parts else "chưa ghi nhận"
    lines.append(f"📌 **Kế hoạch vs thực tế:** {len(sessions)} phiên `plan.md` · web: {actual_text}")

    due_rows = _due_items_sorted(report)
    total_due = sum(due for _, due in due_rows)
    nearest = _nearest_exam_item(report)
    due_text = (
        f"{total_due} câu ({', '.join(f'{c}: {d}' for c, d in due_rows)})"
        if total_due > 0
        else "0 câu"
    )
    if nearest is not None:
        ncode, nitem = nearest
        ndays = int(nitem["days_to_exam"])
        lines.append(f"🔁 **Quá hạn:** {due_text} · gần nhất: {ncode} (còn {ndays} ngày)")
    else:
        lines.append(f"🔁 **Quá hạn:** {due_text}")

    checkin = report.get("checkin") if isinstance(report.get("checkin"), dict) else {}
    checkin_status = str(checkin.get("status") or CHECKIN_UNKNOWN)

    if err_codes:
        insight = f"Kiểm tra file lỗi đọc ở {', '.join(err_codes)} trước khi ôn tiếp."
    elif low_acc_subjects:
        c, acc, q = low_acc_subjects[0]
        insight = f"{c} đúng {acc}% ({q} câu) — phiên sau ưu tiên chữa câu sai."
    elif total_due > daily_due_cap:
        insight = f"Quá hạn > {daily_due_cap} câu — giữ trần {daily_due_cap} câu/ngày, ưu tiên môn gần thi."
    elif not studied_parts and sessions:
        insight = "Web chưa ghi nhận bài hôm nay — nếu học ngoài web/file:// hãy bấm điểm danh."
    elif nearest is not None and int(nearest[1]["days_to_exam"]) <= 7:
        insight = f"{nearest[0]} chỉ còn {int(nearest[1]['days_to_exam'])} ngày — ưu tiên môn này trước."
    else:
        insight = "Giữ nhịp hiện tại, không dồn giờ ngủ để bù bài."
    lines.append(f"💡 **Nhận xét:** {insight}")

    if checkin_status != CHECKIN_UNKNOWN:
        label = CHECKIN_LABELS_VI.get(checkin_status, checkin_status)
        missed = checkin.get("missed_session_ids") or []
        if checkin_status == CHECKIN_MISSED_SOME and missed:
            lines.append(f"📝 **Điểm danh:** {label} ({len(missed)} phiên)")
        else:
            lines.append(f"📝 **Điểm danh:** {label}")

    latest = report.get("latest_data_at")
    if latest:
        stamp = str(latest)[:16].replace("T", " ")
        lines.append(f"_Dữ liệu web mới nhất: {stamp}_")

    return "\n".join(lines[:6])


def format_compact_web_summary(report: dict[str, Any]) -> str:
    """Tạo tóm tắt siêu gọn về dữ liệu web để gắn vào tin nhắn điểm danh hoặc CLI."""
    subjects = report.get("subjects") or {}
    parts: list[str] = []
    for code in ("ML", "TTHCM", "CSDL", "IELTS", "IoT"):
        item = subjects.get(code)
        if not isinstance(item, dict):
            continue
        st = item.get("status", STATUS_NO_DATA)
        due = int(item.get("due_count") or 0)
        q = int(item.get("today_questions") or 0)
        acc = item.get("today_accuracy_pct")
        errs = item.get("errors") or []

        if st == STATUS_READ_ERROR:
            parts.append(f"• **{code}:** ⚠️ lỗi đọc ({len(errs)} file)")
        elif st == STATUS_STUDIED:
            detail = f"{q} câu" if q > 0 else "có hoạt động"
            if acc is not None and q > 0:
                detail += f" ({acc}%)"
            if due > 0:
                detail += f" · {due} quá hạn"
            if errs:
                detail += f" · ⚠️ {len(errs)} lỗi file"
            parts.append(f"• **{code}:** ✅ {detail}")
        else:
            extra = f" · {due} câu quá hạn" if due > 0 else ""
            parts.append(f"• **{code}:** chưa ghi nhận{extra}")

    latest = report.get("latest_data_at")
    if latest:
        stamp = str(latest)[:16].replace("T", " ")
        parts.append(f"_Dữ liệu web mới nhất: {stamp}_")
    return "\n".join(parts)


# ---------- Step 4: Rule-Based Adjustment Proposals ----------


def find_upcoming_plan_sessions(
    plan_path: Path,
    from_date: str,
    horizon_days: int = 14,
) -> list[dict[str, Any]]:
    """Liệt kê các phiên ôn tập từ sau `from_date` trong `horizon_days` ngày tới."""
    if not _is_valid_ymd(from_date):
        return []
    start_d = date.fromisoformat(from_date)
    upcoming: list[dict[str, Any]] = []
    for offset in range(1, max(1, horizon_days) + 1):
        day_str = (start_d + timedelta(days=offset)).isoformat()
        for session in parse_plan_sessions(plan_path, day_str):
            item = dict(session)
            item["date"] = day_str
            upcoming.append(item)
    return upcoming


def _find_next_session_for_subject(
    upcoming_sessions: list[dict[str, Any]],
    subject: str,
) -> dict[str, Any] | None:
    for session in upcoming_sessions:
        if session.get("subject") == subject:
            return session
    return None


def load_recent_snapshots(
    progress_dir: Path,
    target_date: str,
    days: int = 3,
) -> list[dict[str, Any]]:
    """Đọc các snapshot gần nhất (trước `target_date`) theo thứ tự cũ → mới."""
    if not _is_valid_ymd(target_date):
        return []
    target_d = date.fromisoformat(target_date)
    snaps: list[dict[str, Any]] = []
    for offset in range(days, 0, -1):
        day_str = (target_d - timedelta(days=offset)).isoformat()
        snap = load_daily_snapshot(progress_dir, day_str)
        if snap is not None:
            snaps.append(snap)
    return snaps


def evaluate_adjustment_rules(
    report: dict[str, Any],
    workspace_dir: Path,
    daily_due_cap: int = 20,
    min_accuracy_questions: int = 15,
    low_accuracy_threshold: int = 60,
    recent_snapshots: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Đánh giá 5 luật điều chỉnh Bước 4 (thuần Python, không tự sửa file hay Calendar).

    1. Lỡ buổi TTƯD `07/01` (hoặc bất kỳ phiên TTƯD nào) → báo ngay mức ưu tiên cao.
    2. Lỡ 2 phiên liên tiếp → đề xuất đổi 1 phiên trong 48h tới.
    3. Lỡ 1 phiên → chuyển chủ đề sang phiên sau cùng môn (không tăng giờ).
    4. Đúng `<60%` (`>=15` câu) → phiên sau cùng môn ưu tiên chữa lỗi.
    5. Quá hạn `>20` câu/ngày → giữ trần `20 câu/ngày`, ưu tiên môn thi gần nhất.
    """
    date_str = str(report.get("date") or "")
    if not _is_valid_ymd(date_str):
        return []

    plan_path = workspace_dir / "study" / "plan.md"
    upcoming = find_upcoming_plan_sessions(plan_path, date_str, horizon_days=14)
    prev_snaps = (
        list(recent_snapshots)
        if recent_snapshots is not None
        else load_recent_snapshots(workspace_dir / "study" / "progress", date_str, days=2)
    )

    checkin = report.get("checkin") if isinstance(report.get("checkin"), dict) else {}
    checkin_status = str(checkin.get("status") or CHECKIN_UNKNOWN)
    missed_today: list[dict[str, Any]] = []
    if checkin_status == CHECKIN_MISSED_SOME:
        raw_missed = checkin.get("missed_sessions") or []
        missed_today = [dict(s) for s in raw_missed if isinstance(s, dict)]

    # Ghi nhận số lần lỡ trước hôm nay (để bắt chuỗi 2 phiên liên tiếp qua ngày)
    prev_day_str = _add_days(date_str, -1)
    prev_day_snap = next((s for s in reversed(prev_snaps) if s.get("date") == prev_day_str), None)
    prev_missed_last = False
    prev_missed_subjects: set[str] = set()
    if prev_day_snap is not None:
        p_checkin = prev_day_snap.get("checkin") if isinstance(prev_day_snap.get("checkin"), dict) else {}
        if p_checkin.get("status") == CHECKIN_MISSED_SOME:
            p_planned = prev_day_snap.get("planned_sessions") or []
            p_missed_ids = {str(x) for x in (p_checkin.get("missed_session_ids") or [])}
            if p_planned:
                last_sid = str(p_planned[-1].get("id") or "")
                prev_missed_last = last_sid in p_missed_ids
            for pm in p_checkin.get("missed_sessions") or []:
                if isinstance(pm, dict) and pm.get("subject"):
                    prev_missed_subjects.add(str(pm["subject"]))

    adjustments: list[dict[str, Any]] = []
    handled_missed_ids: set[str] = set()

    # Luật 1: Lỡ buổi TTƯD (đặc biệt 07/01 — buổi duy nhất trước thi 08/01)
    for m in missed_today:
        if str(m.get("subject") or "") == "TTUD":
            sid = str(m.get("id") or "")
            handled_missed_ids.add(sid)
            adjustments.append(
                {
                    "rule": "ttud_missed",
                    "severity": "critical",
                    "subject": "TTUD",
                    "date": date_str,
                    "missed": m,
                    "target_session": None,
                    "message": (
                        f"🚨 **CẢNH BÁO NGAY:** Lỡ buổi **TTƯD** `{m.get('start', '')}–{m.get('end', '')}` "
                        f"ngày `{_format_dm(date_str)}` — đây là buổi ôn duy nhất trước kỳ thi **08/01**. "
                        "Đề xuất xếp bù khẩn vào 1 slot trống trong 24h (không cắt giờ ngủ)."
                    ),
                }
            )

    # Luật 2: Lỡ 2 phiên liên tiếp (cùng ngày liền kề, nối tiếp từ cuối ngày hôm qua, hoặc 2 ngày liền cùng môn)
    today_sorted = sorted(missed_today, key=lambda s: int(s.get("index", 0)))
    consecutive_pairs: list[tuple[dict[str, Any], dict[str, Any]]] = []
    for i in range(len(today_sorted) - 1):
        idx_a = int(today_sorted[i].get("index", -10))
        idx_b = int(today_sorted[i + 1].get("index", -10))
        if idx_b == idx_a + 1:
            consecutive_pairs.append((today_sorted[i], today_sorted[i + 1]))

    cross_day_consecutive: list[dict[str, Any]] = []
    if prev_missed_last and today_sorted and int(today_sorted[0].get("index", -1)) == 0:
        cross_day_consecutive.append(today_sorted[0])
    for m in today_sorted:
        subj = str(m.get("subject") or "")
        if subj and subj in prev_missed_subjects and m not in cross_day_consecutive:
            cross_day_consecutive.append(m)

    if consecutive_pairs or cross_day_consecutive:
        for a, b in consecutive_pairs:
            handled_missed_ids.add(str(a.get("id") or ""))
            handled_missed_ids.add(str(b.get("id") or ""))
        for m in cross_day_consecutive:
            handled_missed_ids.add(str(m.get("id") or ""))

        subj_hint = (
            str(consecutive_pairs[0][1].get("subject") or "")
            if consecutive_pairs
            else str(cross_day_consecutive[0].get("subject") or "")
        )
        next_48h = [
            s
            for s in upcoming
            if s.get("date") in {_add_days(date_str, 1), _add_days(date_str, 2)}
        ]
        target_48h = _find_next_session_for_subject(next_48h, subj_hint) or (next_48h[0] if next_48h else None)
        target_note = (
            f"`{_format_dm(target_48h['date'])} {target_48h['start']}–{target_48h['end']}` [{target_48h['subject']}]"
            if target_48h
            else "1 khung giờ rảnh trong 48h tới"
        )
        adjustments.append(
            {
                "rule": "consecutive_missed",
                "severity": "high",
                "subject": subj_hint,
                "date": date_str,
                "missed": consecutive_pairs[0][1] if consecutive_pairs else cross_day_consecutive[0],
                "target_session": target_48h,
                "message": (
                    f"⚠️ **Lỡ 2 phiên liên tiếp ({subj_hint or 'nhiều môn'}):** "
                    f"Đề xuất đổi 1 phiên trong **48h tới** (gợi ý: {target_note}) trong `plan.md`, "
                    "không dồn bù mù quáng sang sáng mai."
                ),
            }
        )

    # Luật 3: Lỡ 1 phiên → chuyển chủ đề sang phiên sau cùng môn (không tăng giờ)
    for m in today_sorted:
        sid = str(m.get("id") or "")
        if sid in handled_missed_ids:
            continue
        subj = str(m.get("subject") or "")
        next_s = _find_next_session_for_subject(upcoming, subj) if subj else None
        topic = str(m.get("title") or "").strip()
        if "—" in topic:
            topic = topic.split("—", 1)[1].strip()
        if next_s is not None:
            target_label = f"`{_format_dm(next_s['date'])} {next_s['start']}–{next_s['end']}`"
            msg = (
                f"🔁 **Lỡ 1 phiên {subj}:** Chuyển chủ đề _{topic}_ sang phiên sau cùng môn "
                f"({target_label}) — **không tăng giờ học**."
            )
        else:
            msg = (
                f"🔁 **Lỡ 1 phiên {subj}:** Không còn phiên {subj} nào khác trong `plan.md` 14 ngày tới — "
                f"cần rà lại chủ đề _{topic}_ bằng tay."
            )
        adjustments.append(
            {
                "rule": "single_missed",
                "severity": "medium",
                "subject": subj,
                "date": date_str,
                "missed": m,
                "target_session": next_s,
                "message": msg,
            }
        )

    # Luật 4: Đúng < 60% (>= 15 câu) → phiên sau cùng môn ưu tiên chữa lỗi
    subjects = report.get("subjects") or {}
    for code in ("ML", "TTHCM", "CSDL", "IELTS", "IoT"):
        item = subjects.get(code)
        if not isinstance(item, dict):
            continue
        q = int(item.get("today_questions") or 0)
        acc = item.get("today_accuracy_pct")
        if q >= min_accuracy_questions and acc is not None and int(acc) < low_accuracy_threshold:
            next_s = _find_next_session_for_subject(upcoming, code)
            target_note = (
                f"phiên `{_format_dm(next_s['date'])} {next_s['start']}–{next_s['end']}`"
                if next_s
                else "phiên tiếp theo cùng môn"
            )
            adjustments.append(
                {
                    "rule": "low_accuracy",
                    "severity": "medium",
                    "subject": code,
                    "date": date_str,
                    "accuracy_pct": int(acc),
                    "questions": q,
                    "target_session": next_s,
                    "message": (
                        f"🩺 **Tỷ lệ đúng thấp ({code}: {int(acc)}% / {q} câu):** "
                        f"Đề xuất chuyển {target_note} sang **ưu tiên chữa câu sai**, tạm dừng nhồi bài mới."
                    ),
                }
            )

    # Luật 5: Trần 20 câu quá hạn/ngày, ưu tiên môn thi gần nhất
    due_rows = _due_items_sorted(report)
    total_due = sum(due for _, due in due_rows)
    if total_due > daily_due_cap:
        breakdown = ", ".join(f"{c}: {d}" for c, d in due_rows)
        priority = due_rows[0][0] if due_rows else ""
        adjustments.append(
            {
                "rule": "due_cap_exceeded",
                "severity": "info",
                "subject": priority,
                "date": date_str,
                "total_due": total_due,
                "daily_due_cap": daily_due_cap,
                "message": (
                    f"📦 **Trần quá hạn ({total_due} câu > {daily_due_cap}/ngày):** "
                    f"Giữ trần **{daily_due_cap} câu/ngày**, ưu tiên môn thi gần nhất (**{priority}** · {breakdown})."
                ),
            }
        )

    return adjustments


def format_adjustment_proposal(
    adjustments: list[dict[str, Any]],
    target_date: str,
    daily_due_cap: int = 20,
) -> str:
    """Định dạng đề xuất điều chỉnh `plan.md` (Bước 4) chờ duyệt 2 bước."""
    if not adjustments:
        return ""
    lines = [
        f"🛠️ **Đề xuất điều chỉnh kế hoạch ôn tập (Bước 4 — {_format_dm(target_date)})**",
        "",
    ]
    for adj in adjustments:
        lines.append(f"- {adj['message']}")
    lines.extend(
        [
            "",
            f"_Lưu ý an toàn: Chỉ cập nhật `workspace/study/plan.md` sau khi bạn bấm xác nhận (trần {daily_due_cap} câu quá hạn/ngày). "
            "Tuyệt đối KHÔNG tự sửa Google Calendar trước `20/01/2027`._",
        ]
    )
    return "\n".join(lines)


# ---------- CLI Entrypoint ----------


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description="Đọc tiến độ ôn tập từ 5 web ôn thi và lưu snapshot ngày.")
    parser.add_argument("--date", default=None, help="Ngày cần kiểm tra (YYYY-MM-DD, mặc định hôm nay)")
    parser.add_argument(
        "--workspace",
        default=str(Path(__file__).resolve().parent.parent / "workspace"),
        help="Đường dẫn thư mục workspace/",
    )
    parser.add_argument("--save", action="store_true", help="Lưu snapshot vào workspace/study/progress/YYYY-MM-DD.json")
    parser.add_argument("--json", action="store_true", help="In kết quả dạng JSON")
    args = parser.parse_args(argv)

    workspace_dir = Path(args.workspace).resolve()
    report = collect_study_progress(workspace_dir=workspace_dir, target_date=args.date)
    if args.save:
        saved_path = save_daily_snapshot(workspace_dir / "study" / "progress", report)
        report["snapshot_path"] = str(saved_path)

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(f"=== Tiến độ ôn tập ngày {report['date']} ===")
        sessions = report.get("planned_sessions") or []
        print(f"Phiên trong plan.md: {len(sessions)}")
        for s in sessions:
            print(f"  - {s['start']}–{s['end']} [{s['subject']}] {s['title']}")
        print(format_compact_web_summary(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

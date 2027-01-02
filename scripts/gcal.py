"""Shared Google Calendar CLI wrapper for @claude, @codex, and shell scripts (Phase 3).

Safety guarantees enforced in code:
- NO `delete` subcommand and NO `--attendee` option.
- All start/end timestamps MUST be RFC3339 with explicit `+07:00` offset.
- Uses the official `gcalendar` binary directly (zero LLM-in-the-middle).
- Supports `--dry-run` for deterministic testing and pre-flight verification.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Optional

_RFC3339_VN_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+07:00$")
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


def validate_rfc3339_vn(value: str, field_name: str) -> str:
    cleaned = value.strip()
    if not _RFC3339_VN_RE.match(cleaned):
        raise ValueError(
            f"Tham số `{field_name}` phải đúng định dạng RFC3339 múi giờ +07:00 "
            f"(vd: 2027-01-06T12:30:00+07:00), nhận được: {value!r}"
        )
    return cleaned


def validate_date(value: str) -> str:
    cleaned = value.strip()
    if not _DATE_RE.match(cleaned):
        raise ValueError(
            f"Tham số `--date` phải có dạng YYYY-MM-DD (vd: 2027-01-06), nhận được: {value!r}"
        )
    return cleaned


def find_gcalendar_binary() -> Optional[str]:
    override = os.environ.get("GCALENDAR_BIN", "").strip()
    if override and Path(override).is_file():
        return override
    found = shutil.which("gcalendar")
    if found:
        return found
    plugin_script = (
        Path.home()
        / ".gemini"
        / "config"
        / "plugins"
        / "gcalendar"
        / "skills"
        / "gcalendar"
        / "scripts"
        / ("gcalendar.cmd" if os.name == "nt" else "gcalendar")
    )
    if plugin_script.is_file():
        return str(plugin_script)
    return None


def build_gcalendar_args(ns: argparse.Namespace) -> list[str]:
    cmd = ns.command
    if cmd == "status":
        return ["auth", "status"]
    if cmd == "today":
        return ["readonly", "today", "--json"]
    if cmd == "events":
        args = ["readonly", "events", "--max", str(ns.max), "--json"]
        if ns.date:
            args.extend(["--date", validate_date(ns.date)])
        elif ns.start or ns.end:
            if not (ns.start and ns.end):
                raise ValueError("Cần truyền đủ cả `--start` và `--end` khi lọc theo khoảng thời gian.")
            args.extend([
                "--start",
                validate_rfc3339_vn(ns.start, "--start"),
                "--end",
                validate_rfc3339_vn(ns.end, "--end"),
            ])
        return args
    if cmd == "conflicts":
        return [
            "readonly",
            "conflicts",
            "--start",
            validate_rfc3339_vn(ns.start, "--start"),
            "--end",
            validate_rfc3339_vn(ns.end, "--end"),
            "--json",
        ]
    if cmd == "create":
        args = [
            "mutate",
            "create",
            "--summary",
            ns.title.strip(),
            "--start",
            validate_rfc3339_vn(ns.start, "--start"),
            "--end",
            validate_rfc3339_vn(ns.end, "--end"),
            "--json",
        ]
        if ns.description:
            args.extend(["--description", ns.description])
        if ns.location:
            args.extend(["--location", ns.location])
        return args
    if cmd == "update":
        args = ["mutate", "update", "--event-id", ns.id.strip(), "--json"]
        if ns.title:
            args.extend(["--summary", ns.title.strip()])
        if ns.start:
            args.extend(["--start", validate_rfc3339_vn(ns.start, "--start")])
        if ns.end:
            args.extend(["--end", validate_rfc3339_vn(ns.end, "--end")])
        if ns.description is not None:
            args.extend(["--description", ns.description])
        if ns.location is not None:
            args.extend(["--location", ns.location])
        return args
    raise ValueError(f"Lệnh không hỗ trợ: {cmd}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gcal",
        description="Shared safe Google Calendar wrapper (no delete, no --attendee, strict +07:00).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Print validated gcalendar command JSON without executing.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    sub.add_parser("status", help="Check direct gcalendar authentication status.")
    sub.add_parser("today", help="List today's Google Calendar events (JSON).")

    p_events = sub.add_parser("events", help="List events for a date or RFC3339 range.")
    p_events.add_argument("--date", default="", help="YYYY-MM-DD")
    p_events.add_argument("--start", default="", help="RFC3339 +07:00")
    p_events.add_argument("--end", default="", help="RFC3339 +07:00")
    p_events.add_argument("--max", type=int, default=50)

    p_conf = sub.add_parser("conflicts", help="Check scheduling conflicts in a time range.")
    p_conf.add_argument("--start", required=True, help="RFC3339 +07:00")
    p_conf.add_argument("--end", required=True, help="RFC3339 +07:00")

    p_create = sub.add_parser("create", help="Create a calendar event (no attendees).")
    p_create.add_argument("--title", required=True)
    p_create.add_argument("--start", required=True, help="RFC3339 +07:00")
    p_create.add_argument("--end", required=True, help="RFC3339 +07:00")
    p_create.add_argument("--description", default="")
    p_create.add_argument("--location", default="")

    p_update = sub.add_parser("update", help="Update an existing calendar event.")
    p_update.add_argument("--id", required=True)
    p_update.add_argument("--title", default="")
    p_update.add_argument("--start", default="")
    p_update.add_argument("--end", default="")
    p_update.add_argument("--description", default=None)
    p_update.add_argument("--location", default=None)

    return parser


def main(argv: list[str] | None = None) -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8", errors="replace")

    parser = build_parser()
    ns = parser.parse_args(argv)

    try:
        gcal_args = build_gcalendar_args(ns)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    binary = find_gcalendar_binary()
    if ns.dry_run:
        print(
            json.dumps(
                {"dry_run": True, "binary": binary or "gcalendar", "args": gcal_args},
                ensure_ascii=False,
            )
        )
        return 0

    if not binary:
        print(
            "ERROR: Không tìm thấy CLI `gcalendar` trên máy. "
            "Hãy dùng `@agy` để thao tác Google Calendar hoặc cài plugin gcalendar.",
            file=sys.stderr,
        )
        return 2

    cmd = [binary, *gcal_args]
    if os.name == "nt" and binary.lower().endswith(".cmd"):
        cmd = ["cmd", "/c", binary, *gcal_args]

    proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace")
    combined_err = (proc.stderr or "").strip()
    if proc.returncode != 0:
        if "no credentials found" in combined_err.lower() or "not logged in" in combined_err.lower():
            print(
                "ERROR: CLI `gcalendar` ngoài @agy chưa đăng nhập.\n"
                "- Để dùng Google Calendar từ @claude/@codex: chạy 1 lần `gcalendar auth login` bằng tài khoản Google Calendar (`<email-của-bạn>`) rồi chạy smoke test `scripts\\gcal.cmd events --date 2027-01-06`.\n"
                "- Hoặc tạm thời chuyển sang gọi `@agy` cho các thao tác lịch.",
                file=sys.stderr,
            )
            return 2
        if combined_err:
            print(combined_err, file=sys.stderr)
        elif proc.stdout.strip():
            print(proc.stdout.strip(), file=sys.stderr)
        return proc.returncode

    if proc.stdout:
        print(proc.stdout, end="")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

from __future__ import annotations

import html
import re
from datetime import datetime
from zoneinfo import ZoneInfo

_ANSI_ESCAPE_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
_CONFIRM_MARKER_RE = re.compile(r"^\s*\[NEED_CONFIRM\]\s*$", re.IGNORECASE | re.MULTILINE)
_RESTART_MARKER_RE = re.compile(r"^\s*\[NEED_RESTART\]\s*$", re.IGNORECASE | re.MULTILINE)
_FILE_LINK_RE = re.compile(r"\[([^\]]+)\]\(file:///[^)]+\)")
_CODE_BLOCK_RE = re.compile(r"```(?:[a-zA-Z0-9_+-]+)?\n?([\s\S]*?)```")
_INLINE_CODE_RE = re.compile(r"`([^`\n]+)`")
_WEB_LINK_RE = re.compile(r"\[([^\]]+)\]\((https?://[^)\s]+)\)")
_HEADING_RE = re.compile(r"^#{1,6}\s+(.+)$", re.MULTILINE)
_BOLD_RE = re.compile(r"\*\*(.+?)\*\*", re.DOTALL)
_ITALIC_RE = re.compile(r"(?<!\*)\*([^*\n]+?)\*(?!\*)")
_FENCE_OPEN_RE = re.compile(r"^```([a-zA-Z0-9_+-]*)\s*$")
_HTML_TAG_RE = re.compile(r"<[^>]+>")

_WEEKDAYS_VI = (
    "Thứ Hai",
    "Thứ Ba",
    "Thứ Tư",
    "Thứ Năm",
    "Thứ Sáu",
    "Thứ Bảy",
    "Chủ Nhật",
)


def strip_ansi(text: str) -> str:
    """Remove ANSI escape codes and normalize CRLF line endings."""
    cleaned = text.replace("\r\n", "\n").replace("\r", "\n")
    return _ANSI_ESCAPE_RE.sub("", cleaned).strip()


def extract_confirm_marker(text: str) -> tuple[str, bool]:
    """Detect and strip `[NEED_CONFIRM]` marker lines from an agent reply."""
    if not _CONFIRM_MARKER_RE.search(text):
        return text.strip(), False
    cleaned = _CONFIRM_MARKER_RE.sub("", text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, True


def extract_restart_marker(text: str) -> tuple[str, bool]:
    """Detect and strip `[NEED_RESTART]` marker lines from an agent reply."""
    if not _RESTART_MARKER_RE.search(text):
        return text.strip(), False
    cleaned = _RESTART_MARKER_RE.sub("", text)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return cleaned, True


def utf16_len(text: str) -> int:
    """Compute UTF-16 code unit length as measured by Telegram Bot API."""
    return len(text.encode("utf-16-le")) // 2


def markdown_to_telegram_html(text: str) -> str:
    """Convert common Markdown output into clean Telegram HTML."""
    # Replace local file:/// links with inline code labels (cleaner on mobile)
    normalized = _FILE_LINK_RE.sub(r"`\1`", text)

    placeholders: list[str] = []

    def _store_placeholder(html_snippet: str) -> str:
        idx = len(placeholders)
        placeholders.append(html_snippet)
        return f"\x00PH{idx}\x00"

    def _replace_code_block(match: re.Match[str]) -> str:
        code = html.escape(match.group(1).strip("\n"))
        return _store_placeholder(f"<pre><code>{code}</code></pre>")

    def _replace_inline_code(match: re.Match[str]) -> str:
        code = html.escape(match.group(1))
        return _store_placeholder(f"<code>{code}</code>")

    working = _CODE_BLOCK_RE.sub(_replace_code_block, normalized)
    working = _INLINE_CODE_RE.sub(_replace_inline_code, working)

    # Escape HTML in remaining prose before applying Telegram tags
    working = html.escape(working, quote=False)

    # Convert web links [text](https://...)
    def _replace_web_link(match: re.Match[str]) -> str:
        label = match.group(1)
        url = html.escape(match.group(2), quote=True)
        return f'<a href="{url}">{label}</a>'

    working = _WEB_LINK_RE.sub(_replace_web_link, working)

    # Headings -> bold lines
    working = _HEADING_RE.sub(r"<b>\1</b>", working)

    # Bold & italic
    working = _BOLD_RE.sub(r"<b>\1</b>", working)
    working = _ITALIC_RE.sub(r"<i>\1</i>", working)

    # Restore protected code snippets
    for idx, snippet in enumerate(placeholders):
        working = working.replace(f"\x00PH{idx}\x00", snippet)

    return working


def rendered_utf16_len(markdown_text: str) -> int:
    """Measure visible UTF-16 length after Telegram HTML entity parsing."""
    rendered_html = markdown_to_telegram_html(markdown_text)
    visible = html.unescape(_HTML_TAG_RE.sub("", rendered_html))
    return utf16_len(visible)


def split_telegram_message(text: str, max_len: int = 4000) -> list[str]:
    """Split text into chunks safely below Telegram's 4,096-character limit."""
    if not text:
        return [""]
    if len(text) <= max_len:
        return [text]

    chunks: list[str] = []
    remaining = text
    while len(remaining) > max_len:
        cut = remaining.rfind("\n\n", 0, max_len)
        if cut == -1 or cut < max_len // 3:
            cut = remaining.rfind("\n", 0, max_len)
        if cut == -1 or cut < max_len // 3:
            cut = remaining.rfind(" ", 0, max_len)
        if cut == -1 or cut <= 0:
            cut = max_len

        chunk = remaining[:cut].rstrip()
        if chunk:
            chunks.append(chunk)
        remaining = remaining[cut:].lstrip()

    if remaining:
        chunks.append(remaining)
    return chunks


def split_markdown_for_telegram(text: str, max_utf16: int = 3800) -> list[str]:
    """Split Markdown cleanly before HTML conversion, keeping UTF-16 <= max_utf16
    and properly closing/reopening fenced code blocks across chunk boundaries.
    """
    if not text:
        return [""]
    if utf16_len(text) <= max_utf16 and rendered_utf16_len(text) <= max_utf16:
        return [text]

    lines = text.splitlines(keepends=True)
    chunks: list[str] = []
    buf: list[str] = []
    open_fence_lang: str | None = None  # None when outside a fenced code block

    def _fits(candidate: str) -> bool:
        return utf16_len(candidate) <= max_utf16 and rendered_utf16_len(candidate) <= max_utf16

    def _flush() -> None:
        if not buf:
            return
        body = "".join(buf).rstrip("\n")
        if open_fence_lang is not None:
            body = f"{body}\n```"
        if body.strip():
            chunks.append(body)
        buf.clear()
        if open_fence_lang is not None:
            buf.append(f"```{open_fence_lang}\n")

    def _split_long_line(raw_line: str) -> list[str]:
        parts: list[str] = []
        rest = raw_line
        # Reserve room for closing fence when inside code block
        safe_budget = max(200, max_utf16 - 40)
        while utf16_len(rest) > safe_budget:
            # Find a clean split index using UTF-16 budget
            lo, hi = 1, len(rest)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if utf16_len(rest[:mid]) <= safe_budget:
                    lo = mid
                else:
                    hi = mid - 1
            cut = rest.rfind(" ", 0, lo)
            if cut < lo // 2:
                cut = lo
            parts.append(rest[:cut].rstrip() + "\n")
            rest = rest[cut:].lstrip()
        if rest:
            parts.append(rest)
        return parts

    for raw_line in lines:
        stripped = raw_line.strip()
        fence_match = _FENCE_OPEN_RE.match(stripped)
        is_fence_line = fence_match is not None

        sub_lines = [raw_line] if is_fence_line or utf16_len(raw_line) <= max_utf16 - 40 else _split_long_line(raw_line)

        for piece in sub_lines:
            closing_reserve = "\n```" if (open_fence_lang is not None and not is_fence_line) else ""
            candidate = "".join(buf) + piece + closing_reserve
            if buf and not _fits(candidate):
                _flush()
            buf.append(piece)

        if is_fence_line:
            if open_fence_lang is None:
                open_fence_lang = fence_match.group(1) if fence_match else ""
            else:
                open_fence_lang = None

    if buf:
        body = "".join(buf).rstrip("\n")
        if open_fence_lang is not None and not body.endswith("```"):
            body = f"{body}\n```"
        if body.strip() and body.strip() != "```":
            chunks.append(body)

    return chunks or [text]


def format_local_now(tz_name: str, now: datetime | None = None) -> str:
    """Format current local datetime with Vietnamese weekday and timezone offset."""
    tz = ZoneInfo(tz_name)
    current = now.astimezone(tz) if now is not None else datetime.now(tz)
    weekday = _WEEKDAYS_VI[current.weekday()]
    offset = current.strftime("%z")
    offset_formatted = f"{offset[:3]}:{offset[3:]}" if len(offset) == 5 else offset
    return (
        f"{weekday}, {current.strftime('%Y-%m-%d %H:%M')} "
        f"({tz_name}, UTC{offset_formatted})"
    )


def build_prompt(
    user_message: str,
    recent_context: str = "",
    tz_name: str = "Asia/Ho_Chi_Minh",
    topic_name: str | None = None,
    now: datetime | None = None,
) -> str:
    """Build a self-contained prompt with real-time clock, rules pointer, and recent context."""
    time_line = format_local_now(tz_name, now=now)
    parts = [
        f"[Thời gian hiện tại]: {time_line}",
        "[Nguồn hướng dẫn]: Đọc file AGENTS.md và các file liên quan trong thư mục workspace này trước khi trả lời hoặc chỉnh sửa lịch.",
        "[Quy tắc phản hồi]: Trả lời bằng tiếng Việt ngắn gọn, rõ ràng, phù hợp màn hình điện thoại Telegram. Không chèn link file:/// (chỉ ghi tên file ngắn gọn như routine.md). Nếu yêu cầu mới chỉ là hỏi nháp hoặc làm xáo trộn nhiều lịch quan trọng, hãy đề xuất phương án và hỏi xác nhận trước khi ghi đè.",
    ]
    if topic_name:
        parts.append(f"[Topic Telegram hiện tại]: {topic_name}")
    if recent_context.strip():
        parts.append(
            "[Ngữ cảnh các lượt trao đổi gần đây trong cùng chat/topic]:\n"
            + recent_context.strip()
        )
    parts.append(f"[Tin nhắn người dùng]:\n{user_message.strip()}")
    return "\n\n".join(parts)

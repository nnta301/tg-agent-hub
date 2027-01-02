from __future__ import annotations

import logging
import re
import time
import xml.etree.ElementTree as ET
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Optional

from adapters.base import BaseAgentAdapter
from bot.router import parse_agent_route

logger = logging.getLogger("tg-agent-hub.attachments")

IMAGE_CAPABLE_AGENTS = frozenset({"agy", "claude"})
BINARY_DOC_CAPABLE_AGENTS = frozenset({"agy", "claude"})
MAX_TELEGRAM_FILE_BYTES = 20 * 1024 * 1024  # Telegram Bot API getFile download limit

SUPPORTED_IMAGE_EXTENSIONS = frozenset(
    {".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".heic", ".heif"}
)
SUPPORTED_DOCUMENT_EXTENSIONS = frozenset(
    {
        ".pdf",
        ".docx",
        ".txt",
        ".md",
        ".json",
        ".csv",
        ".py",
        ".js",
        ".ts",
        ".tex",
        ".log",
        ".yaml",
        ".yml",
    }
)
SUPPORTED_AUDIO_EXTENSIONS = frozenset(
    {".ogg", ".mp3", ".m4a", ".wav", ".aac", ".flac", ".opus"}
)

_MIME_TO_IMAGE_EXT = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/webp": ".webp",
    "image/gif": ".gif",
    "image/bmp": ".bmp",
    "image/heic": ".heic",
    "image/heif": ".heif",
}

_MIME_TO_DOC_EXT = {
    "application/pdf": ".pdf",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document": ".docx",
    "text/plain": ".txt",
    "text/markdown": ".md",
    "application/json": ".json",
    "text/csv": ".csv",
    "text/x-python": ".py",
    "application/javascript": ".js",
    "text/javascript": ".js",
    "application/x-yaml": ".yaml",
    "text/yaml": ".yaml",
}

_WINDOWS_RESERVED_NAMES = frozenset(
    {
        "con", "prn", "aux", "nul",
        *(f"com{i}" for i in range(1, 10)),
        *(f"lpt{i}" for i in range(1, 10)),
    }
)


@dataclass(frozen=True)
class PendingAttachment:
    kind: str  # "image" | "document" | "voice"
    file_id: str
    file_unique_id: str
    ext: str
    file_size: int | None = None
    media_group_id: str | None = None
    original_name: str | None = None


# Backward-compatible alias
PendingImage = PendingAttachment


def sanitize_filename(name: str, default_stem: str = "file", ext: str = "") -> str:
    """Return a Windows/POSIX-safe filename stripped of traversal and reserved names."""
    base = Path(name or "").name
    stem = Path(base).stem if base else default_stem
    suffix = ext or (Path(base).suffix.lower() if base else "")
    safe_stem = re.sub(r"[^a-zA-Z0-9._-]+", "_", stem).strip("._-")
    if not safe_stem or safe_stem.lower() in _WINDOWS_RESERVED_NAMES:
        safe_stem = default_stem
    safe_stem = safe_stem[:50]
    safe_ext = re.sub(r"[^a-zA-Z0-9.]+", "", suffix.lower())[:12]
    if safe_ext and not safe_ext.startswith("."):
        safe_ext = "." + safe_ext
    return f"{safe_stem}{safe_ext}"


def safe_dest_path(target_dir: Path, filename: str) -> Path:
    """Build destination path inside `target_dir` and enforce containment."""
    resolved_dir = target_dir.resolve()
    dest = (resolved_dir / filename).resolve()
    if not dest.is_relative_to(resolved_dir):
        raise ValueError(f"Unsafe destination path outside {resolved_dir}")
    return dest


def extract_pending_image(msg: Any) -> Optional[PendingAttachment]:
    """Extract image metadata from a Telegram photo or image-document message."""
    if msg is None:
        return None

    photos = getattr(msg, "photo", None)
    if photos:
        largest = photos[-1]
        return PendingAttachment(
            kind="image",
            file_id=largest.file_id,
            file_unique_id=largest.file_unique_id,
            ext=".jpg",
            file_size=getattr(largest, "file_size", None),
            media_group_id=getattr(msg, "media_group_id", None),
        )

    doc = getattr(msg, "document", None)
    if doc is not None:
        mime = (getattr(doc, "mime_type", None) or "").lower()
        file_name = getattr(doc, "file_name", None) or ""
        candidate_ext = Path(file_name).suffix.lower()
        if mime.startswith("image/") or candidate_ext in SUPPORTED_IMAGE_EXTENSIONS:
            ext = (
                candidate_ext
                if candidate_ext in SUPPORTED_IMAGE_EXTENSIONS
                else _MIME_TO_IMAGE_EXT.get(mime, ".jpg")
            )
            return PendingAttachment(
                kind="image",
                file_id=doc.file_id,
                file_unique_id=doc.file_unique_id,
                ext=ext,
                file_size=getattr(doc, "file_size", None),
                media_group_id=getattr(msg, "media_group_id", None),
                original_name=file_name or None,
            )

    return None


def extract_pending_document(msg: Any) -> Optional[PendingAttachment]:
    """Extract supported non-image document metadata (PDF, DOCX, text/code/JSON)."""
    if msg is None:
        return None
    doc = getattr(msg, "document", None)
    if doc is None:
        return None
    if extract_pending_image(msg) is not None:
        return None

    mime = (getattr(doc, "mime_type", None) or "").lower()
    file_name = getattr(doc, "file_name", None) or ""
    candidate_ext = Path(file_name).suffix.lower()

    ext = ""
    if candidate_ext in SUPPORTED_DOCUMENT_EXTENSIONS:
        ext = candidate_ext
    elif mime in _MIME_TO_DOC_EXT:
        ext = _MIME_TO_DOC_EXT[mime]

    if not ext:
        return None

    return PendingAttachment(
        kind="document",
        file_id=doc.file_id,
        file_unique_id=doc.file_unique_id,
        ext=ext,
        file_size=getattr(doc, "file_size", None),
        media_group_id=getattr(msg, "media_group_id", None),
        original_name=file_name or f"document{ext}",
    )


def extract_pending_voice(msg: Any) -> Optional[PendingAttachment]:
    """Extract voice or audio attachment metadata."""
    if msg is None:
        return None
    media = getattr(msg, "voice", None) or getattr(msg, "audio", None)
    if media is None:
        return None
    ext = ".ogg"
    audio = getattr(msg, "audio", None)
    original_name = getattr(audio, "file_name", None) if audio else None
    if original_name:
        candidate_ext = Path(original_name).suffix.lower()
        if candidate_ext in SUPPORTED_AUDIO_EXTENSIONS:
            ext = candidate_ext
    return PendingAttachment(
        kind="voice",
        file_id=media.file_id,
        file_unique_id=media.file_unique_id,
        ext=ext,
        file_size=getattr(media, "file_size", None),
        original_name=original_name,
    )


def extract_docx_text(docx_path: Path) -> Optional[Path]:
    """Extract plain text from a `.docx` file into a sibling `.txt` using stdlib only."""
    try:
        with zipfile.ZipFile(docx_path, "r") as zf:
            xml_bytes = zf.read("word/document.xml")
        root = ET.fromstring(xml_bytes)
        paragraphs: list[str] = []
        for elem in root.iter():
            tag = elem.tag.rsplit("}", 1)[-1]
            if tag == "p":
                texts = [
                    node.text
                    for node in elem.iter()
                    if node.tag.rsplit("}", 1)[-1] == "t" and node.text
                ]
                line = "".join(texts).strip()
                if line:
                    paragraphs.append(line)
            elif tag == "tr":
                cells: list[str] = []
                for tc in elem:
                    if tc.tag.rsplit("}", 1)[-1] != "tc":
                        continue
                    cell_text = " ".join(
                        node.text.strip()
                        for node in tc.iter()
                        if node.tag.rsplit("}", 1)[-1] == "t" and node.text and node.text.strip()
                    )
                    if cell_text:
                        cells.append(cell_text)
                if cells:
                    paragraphs.append(" | ".join(cells))
        txt_path = docx_path.with_suffix(".extracted.txt")
        txt_path.write_text("\n".join(paragraphs), encoding="utf-8")
        return txt_path
    except Exception as exc:
        logger.warning("Failed to extract text from docx %s: %s", docx_path.name, exc)
        return None


def select_image_agent(
    text: str,
    adapters: dict[str, BaseAgentAdapter],
    default_agent: str,
) -> tuple[Optional[str], str, Optional[str]]:
    """Choose an image-capable agent from optional `@agent[:model]` caption prefix or defaults."""
    agent, _, cleaned, err = select_media_agent(
        text=text,
        adapters=adapters,
        default_agent=default_agent,
        capable_agents=IMAGE_CAPABLE_AGENTS,
        media_label="hình ảnh",
    )
    return agent, cleaned, err


def select_media_agent(
    text: str,
    adapters: dict[str, BaseAgentAdapter],
    default_agent: str,
    capable_agents: frozenset[str],
    media_label: str = "tệp đính kèm",
) -> tuple[Optional[str], str, str, Optional[str]]:
    """Choose a capable agent and optional model spec from caption prefix or defaults.

    Returns `(agent_name, model_spec, cleaned_caption, error_message)`.
    """
    route = parse_agent_route(text, adapters.keys(), default_agent)

    if route.explicit_agent:
        if route.agent not in capable_agents:
            supported = ", ".join(f"`@{name}`" for name in sorted(capable_agents))
            return (
                None,
                "",
                route.message,
                f"❌ `@{route.agent}` hiện chưa hỗ trợ đọc trực tiếp {media_label} qua bot. "
                f"Hãy dùng {supported} hoặc bỏ tiền tố `@{route.agent}` để bot tự chọn.",
            )
        return route.agent, route.model_spec, route.message, None

    cleaned_text = text.strip()
    if default_agent in capable_agents:
        adapter = adapters.get(default_agent)
        if adapter is not None and adapter.is_available():
            return default_agent, "", cleaned_text, None

    for candidate in ("agy", "claude", "codex"):
        if candidate not in capable_agents:
            continue
        adapter = adapters.get(candidate)
        if adapter is not None and adapter.is_available():
            return candidate, "", cleaned_text, None

    if default_agent in capable_agents and default_agent in adapters:
        return default_agent, "", cleaned_text, None
    for candidate in ("agy", "claude", "codex"):
        if candidate in capable_agents and candidate in adapters:
            return candidate, "", cleaned_text, None

    supported = ", ".join(f"`@{name}`" for name in sorted(capable_agents))
    return (
        None,
        "",
        cleaned_text,
        f"❌ Hiện chưa có agent hỗ trợ đọc {media_label} ({supported}) được cấu hình.",
    )


def build_image_instruction(image_paths: list[Path], caption: str) -> str:
    """Build user instruction telling the agent to read downloaded temporary image files."""
    if len(image_paths) == 1:
        header = (
            f"Người dùng vừa gửi 1 hình ảnh được lưu tại `{image_paths[0]}`.\n"
            "Hãy dùng công cụ đọc file (`read_file` hoặc `Read`) để xem kỹ nội dung hình ảnh này."
        )
    else:
        bullet_lines = "\n".join(
            f"- Ảnh {idx}: `{path}`" for idx, path in enumerate(image_paths, start=1)
        )
        header = (
            f"Người dùng vừa gửi {len(image_paths)} hình ảnh được lưu tại:\n"
            f"{bullet_lines}\n"
            "Hãy dùng công cụ đọc file (`read_file` hoặc `Read`) để xem kỹ toàn bộ các hình ảnh theo đúng thứ tự."
        )

    cleaned_caption = caption.strip()
    if cleaned_caption:
        return f"{header}\n\nYêu cầu / chú thích từ người dùng:\n{cleaned_caption}"

    return (
        f"{header}\n\n"
        "Người dùng không kèm chú thích. Hãy mô tả/tóm tắt ngắn gọn nội dung quan trọng trong ảnh "
        "(nếu là lịch thi hoặc thời khóa biểu thì đối chiếu lịch hiện có và đề xuất kèm `[NEED_CONFIRM]` trước khi ghi đè; "
        "nếu là đề bài hoặc ảnh lỗi thì phân tích và hỗ trợ; "
        "nếu chưa rõ mục đích thì hỏi ngắn người dùng muốn làm gì tiếp)."
    )


def build_document_instruction(
    doc_entries: list[tuple[Path, Optional[Path]]],
    caption: str,
) -> str:
    """Build instruction for reading 1 or more downloaded documents (with optional .docx .txt extracts)."""
    lines: list[str] = []
    for idx, (orig_path, extracted_txt) in enumerate(doc_entries, start=1):
        if extracted_txt is not None:
            lines.append(
                f"- Tệp {idx}: `{orig_path}` (bản trích văn bản thuần sẵn sàng đọc: `{extracted_txt}`)"
            )
        else:
            lines.append(f"- Tệp {idx}: `{orig_path}`")

    header = (
        f"Người dùng vừa gửi {len(doc_entries)} tệp tài liệu được lưu tạm trong `workspace/.files/` (giữ 24 giờ):\n"
        + "\n".join(lines)
        + "\nHãy dùng công cụ đọc file (`read_file` hoặc `Read`) để đọc nội dung tệp trên "
        "(với `.docx` nên đọc bản `.extracted.txt` đã trích sẵn)."
    )
    cleaned_caption = caption.strip()
    if cleaned_caption:
        return f"{header}\n\nYêu cầu / chú thích từ người dùng:\n{cleaned_caption}"
    return (
        f"{header}\n\n"
        "Người dùng không kèm chú thích. Hãy tóm tắt ngắn gọn nội dung chính của tệp và hỏi cần hỗ trợ gì tiếp."
    )


def build_voice_instruction(audio_path: Path, caption: str) -> str:
    instruction = (
        f"Người dùng vừa gửi một tin nhắn thoại được lưu tại `{audio_path}`.\n"
        "Hãy dùng công cụ `read_file` để nghe file âm thanh này, mở đầu câu trả lời "
        'bằng 1 dòng `🎙️ Đã nghe: "..."`, sau đó thực hiện đúng yêu cầu của người dùng '
        "(kiểm tra Google Calendar / workspace nếu liên quan đến lịch)."
    )
    cleaned = caption.strip()
    if cleaned:
        instruction += f"\nChú thích kèm theo từ người dùng: {cleaned}"
    return instruction


def describe_unsupported_message(msg: Any) -> str:
    """Return human-readable Vietnamese label for unsupported Telegram media types."""
    if getattr(msg, "video", None) or getattr(msg, "video_note", None):
        return "video"
    if getattr(msg, "sticker", None):
        return "sticker"
    if getattr(msg, "animation", None):
        return "GIF / animation"
    if getattr(msg, "contact", None):
        return "danh bạ"
    if getattr(msg, "location", None) or getattr(msg, "venue", None):
        return "vị trí"
    if getattr(msg, "poll", None):
        return "bình chọn (poll)"
    doc = getattr(msg, "document", None)
    if doc is not None:
        fname = getattr(doc, "file_name", None) or "tệp không rõ định dạng"
        return f"tệp `{fname}`"
    return "định dạng tin nhắn này"


def cleanup_stale_files(directory: Path, max_age_hours: float) -> int:
    """Delete files in `directory` older than `max_age_hours`."""
    if not directory.exists():
        return 0
    cutoff = time.time() - max(0.0, max_age_hours) * 3600.0
    removed = 0
    for item in directory.iterdir():
        if not item.is_file():
            continue
        try:
            if item.stat().st_mtime < cutoff:
                item.unlink()
                removed += 1
        except OSError:
            pass
    return removed

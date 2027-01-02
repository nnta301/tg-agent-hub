from __future__ import annotations

import asyncio
import logging
import re
import shlex
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Optional
from zoneinfo import ZoneInfo

from adapters.base import AgentResult, BaseAgentAdapter, StatusCallback
from bot.context_store import ContextStore
from bot.models import ModelAliasError, parse_agent_model_token, resolve_model_spec
from bot.utils import format_local_now, strip_ansi

logger = logging.getLogger("tg-agent-hub.debate")

_DEBATE_TURN_TIMEOUT = 900  # 15 minutes per agent turn
_PROJECT_PATH_RE = re.compile(r"`([A-Za-z]:\\[^`\n]+)`")


@dataclass(frozen=True)
class DebateSpec:
    rounds: int
    agent_a: str
    model_spec_a: str
    agent_b: str
    model_spec_b: str
    topic: str


def _normalize_ios_dashes(text: str) -> str:
    """Convert iOS auto-replaced em-dash / en-dash before flags back to `--`."""
    return re.sub(r"(^|\s)[—–](rounds|a|b)\b", r"\1--\2", text)


def parse_debate_args(
    raw_text: str,
    available_names: set[str],
    default_agent: str,
) -> DebateSpec:
    """Parse `/debate [x2|x3|--rounds N] [--a agy:neon] [--b claude:opus-high] <topic>`."""
    normalized = _normalize_ios_dashes(raw_text.strip())
    if not normalized:
        raise ValueError(
            "Thiếu chủ đề cho `/debate`.\n"
            "Cách dùng: `/debate <chủ đề>` hoặc `/debate x3 <chủ đề>` "
            "hoặc `/debate --a agy:neon --b claude:opus-high <chủ đề>`."
        )

    try:
        tokens = shlex.split(normalized)
    except ValueError:
        tokens = normalized.split()

    rounds = 2
    agent_a = "agy" if "agy" in available_names else default_agent
    model_spec_a = "neon-high" if agent_a == "agy" else ""
    agent_b = "claude" if "claude" in available_names else default_agent
    model_spec_b = "opus-high" if agent_b == "claude" else ""

    topic_tokens: list[str] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        low = tok.lower()
        if not topic_tokens and low in {"x2", "x3"}:
            rounds = int(low[1])
            i += 1
            continue
        if low in {"--rounds", "-r"} and i + 1 < len(tokens):
            try:
                parsed = int(tokens[i + 1])
            except ValueError as exc:
                raise ValueError("Số vòng `--rounds` phải là `2` hoặc `3`.") from exc
            if parsed not in {2, 3}:
                raise ValueError("Số vòng `/debate` chỉ hỗ trợ `2` hoặc `3`.")
            rounds = parsed
            i += 2
            continue
        if low == "--a" and i + 1 < len(tokens):
            agent_a, model_spec_a = parse_agent_model_token(tokens[i + 1], available_names)
            i += 2
            continue
        if low == "--b" and i + 1 < len(tokens):
            agent_b, model_spec_b = parse_agent_model_token(tokens[i + 1], available_names)
            i += 2
            continue
        topic_tokens.extend(tokens[i:])
        break

    topic = " ".join(topic_tokens).strip()
    if not topic:
        raise ValueError("Thiếu chủ đề thảo luận sau các tùy chọn `/debate`.")

    # Validate model specs eagerly so invalid alias fails fast with helpful message
    if model_spec_a:
        resolve_model_spec(agent_a, model_spec_a)
    if model_spec_b:
        resolve_model_spec(agent_b, model_spec_b)

    return DebateSpec(
        rounds=rounds,
        agent_a=agent_a,
        model_spec_a=model_spec_a,
        agent_b=agent_b,
        model_spec_b=model_spec_b,
        topic=topic,
    )


def detect_extra_dirs_for_topic(topic: str, projects_md_path: Path) -> tuple[str, ...]:
    """Scan `workspace/projects.md` to add matching local repo dirs for read-only `/debate`."""
    if not projects_md_path.exists():
        return ()
    topic_lower = topic.lower()
    extra: list[str] = []
    seen: set[str] = set()
    try:
        lines = projects_md_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ()

    for line in lines:
        matches = _PROJECT_PATH_RE.findall(line)
        if not matches:
            continue
        line_lower = line.lower()
        # Match if any keyword token from the line's project name or folder name appears in topic
        for raw_path in matches:
            p = Path(raw_path)
            if not p.exists():
                continue
            folder_name = p.name.lower()
            parent_name = p.parent.name.lower()
            keywords = {folder_name}
            if folder_name in {"ontap", "on-tap", "app"} and parent_name:
                keywords.add(parent_name)
            # Also extract bold labels like **CSDL** or `routecraft-cvrp`
            for kw in re.findall(r"\*\*([^*]+)\*\*", line_lower):
                for part in re.split(r"[/\s,()]+", kw):
                    if len(part) >= 2:
                        keywords.add(part)
            if any(kw and len(kw) >= 2 and kw in topic_lower for kw in keywords):
                resolved = str(p)
                if resolved not in seen:
                    seen.add(resolved)
                    extra.append(resolved)
    return tuple(extra)


def _format_side_label(agent: str, model: str, effort: str) -> str:
    if model and effort:
        return f"@{agent} ({model}, effort={effort})"
    if model:
        return f"@{agent} ({model})"
    return f"@{agent}"


class DebateOrchestrator:
    """Runs multi-round parallel read-only debate between two agents and synthesizes consensus."""

    def __init__(
        self,
        adapters: dict[str, BaseAgentAdapter],
        context_store: ContextStore,
        workspace_dir: Path,
        tz_name: str,
        idle_timeout_seconds: int = 600,
    ) -> None:
        self.adapters = adapters
        self.context_store = context_store
        self.workspace_dir = workspace_dir
        self.tz_name = tz_name
        self.idle_timeout_seconds = max(180, idle_timeout_seconds)

    async def run(
        self,
        spec: DebateSpec,
        context_key: str,
        default_agent: str,
        recent_context: str = "",
        on_status: StatusCallback | None = None,
    ) -> tuple[str, Path, str]:
        """Execute debate rounds and return `(summary_markdown, transcript_path, judge_model)`."""
        res_a = resolve_model_spec(spec.agent_a, spec.model_spec_a)
        res_b = resolve_model_spec(spec.agent_b, spec.model_spec_b)

        adapter_a = self.adapters.get(spec.agent_a)
        adapter_b = self.adapters.get(spec.agent_b)
        if adapter_a is None or not adapter_a.is_available():
            raise RuntimeError(f"Agent `@{spec.agent_a}` không khả dụng trên máy.")
        if adapter_b is None or not adapter_b.is_available():
            raise RuntimeError(f"Agent `@{spec.agent_b}` không khả dụng trên máy.")

        label_a = _format_side_label(spec.agent_a, res_a.model or adapter_a.model, res_a.effort or adapter_a.effort)
        label_b = _format_side_label(spec.agent_b, res_b.model or adapter_b.model, res_b.effort or adapter_b.effort)

        extra_dirs = detect_extra_dirs_for_topic(
            spec.topic, self.workspace_dir / "projects.md"
        )
        time_line = format_local_now(self.tz_name)
        ctx_block = (
            f"\n[Ngữ cảnh gần đây]:\n{recent_context.strip()}\n"
            if recent_context.strip()
            else ""
        )

        transcript_sections: list[str] = [
            f"# Phiên thảo luận /debate ({spec.rounds} vòng)",
            f"- Thời gian: {time_line}",
            f"- Bên A: {label_a}",
            f"- Bên B: {label_b}",
            f"- Chủ đề: {spec.topic}",
        ]
        if extra_dirs:
            transcript_sections.append(f"- Thư mục đọc thêm: {', '.join(extra_dirs)}")

        async def _notify(msg: str) -> None:
            if on_status:
                try:
                    await on_status(msg)
                except Exception:
                    pass

        async def _call_side(
            adapter: BaseAgentAdapter,
            model: str,
            effort: str,
            prompt: str,
            sub_key: str,
        ) -> AgentResult:
            return await adapter.run(
                prompt=prompt,
                workspace_dir=self.workspace_dir,
                timeout=_DEBATE_TURN_TIMEOUT,
                idle_timeout=self.idle_timeout_seconds,
                task_key=f"{context_key}#{sub_key}",
                model=model or None,
                effort=effort or None,
                read_only=True,
                extra_dirs=extra_dirs,
            )

        # ---- Round 1: Independent parallel analysis ----
        await _notify(f"⚔️ Vòng 1/{spec.rounds}: {label_a} và {label_b} đang phân tích độc lập...")
        r1_prompt_template = (
            f"[Thời gian hiện tại]: {time_line}\n"
            f"{ctx_block}\n"
            "Bạn đang tham gia VÒNG 1 (phân tích độc lập) của phiên thảo luận phản biện kỹ thuật 2 bên.\n"
            "QUY TẮC BẮT BUỘC:\n"
            "- CHỈ ĐỌC tài liệu/mã nguồn cần thiết, TUYỆT ĐỐI KHÔNG sửa file hay chạy lệnh ghi/cập nhật lịch.\n"
            "- Viết tiếng Việt súc tích, thực chiến (khoảng ≤ 800 từ), nêu rõ: (1) Bẫy/rủi ro ngầm, "
            "(2) Đề xuất hướng làm hiệu quả nhất, (3) Điểm muốn chất vấn bên còn lại ở Vòng 2.\n\n"
            f"[Chủ đề thảo luận]:\n{spec.topic}"
        )

        r1_a, r1_b = await asyncio.gather(
            _call_side(adapter_a, res_a.model, res_a.effort, r1_prompt_template, "r1a"),
            _call_side(adapter_b, res_b.model, res_b.effort, r1_prompt_template, "r1b"),
        )
        if r1_a.cancelled or r1_b.cancelled:
            raise asyncio.CancelledError()

        out_r1_a = strip_ansi(r1_a.output) if r1_a.success else f"[LỖI Vòng 1 của {label_a}: {strip_ansi(r1_a.error)}]"
        out_r1_b = strip_ansi(r1_b.output) if r1_b.success else f"[LỖI Vòng 1 của {label_b}: {strip_ansi(r1_b.error)}]"

        transcript_sections.append(f"## Vòng 1 — {label_a}\n\n{out_r1_a}")
        transcript_sections.append(f"## Vòng 1 — {label_b}\n\n{out_r1_b}")

        prev_a, prev_b = out_r1_a, out_r1_b

        # ---- Round 2 (and optional Round 3): Parallel cross-critique ----
        for r_idx in range(2, spec.rounds + 1):
            await _notify(f"⚔️ Vòng {r_idx}/{spec.rounds}: {label_a} ↔ {label_b} đang phản biện chéo...")
            p_a = (
                f"[Thời gian hiện tại]: {time_line}\n"
                f"Bạn là {label_a} trong VÒNG {r_idx}/{spec.rounds} (phản biện chéo & chốt đồng thuận).\n"
                "CHỈ ĐỌC, KHÔNG sửa file. Trả lời ≤ 800 từ: nêu rõ điểm đồng ý, điểm phản biện, "
                "lỗi bạn vừa phát hiện ra và phương án chốt đề xuất.\n\n"
                f"[Chủ đề]: {spec.topic}\n\n"
                f"=== Bài vòng trước của bạn ({label_a}) ===\n{prev_a}\n\n"
                f"=== Bài vòng trước của đối tác ({label_b}) ===\n{prev_b}"
            )
            p_b = (
                f"[Thời gian hiện tại]: {time_line}\n"
                f"Bạn là {label_b} trong VÒNG {r_idx}/{spec.rounds} (phản biện chéo & chốt đồng thuận).\n"
                "CHỈ ĐỌC, KHÔNG sửa file. Trả lời ≤ 800 từ: nêu rõ điểm đồng ý, điểm phản biện, "
                "lỗi bạn vừa phát hiện ra và phương án chốt đề xuất.\n\n"
                f"[Chủ đề]: {spec.topic}\n\n"
                f"=== Bài vòng trước của bạn ({label_b}) ===\n{prev_b}\n\n"
                f"=== Bài vòng trước của đối tác ({label_a}) ===\n{prev_a}"
            )
            cur_a, cur_b = await asyncio.gather(
                _call_side(adapter_a, res_a.model, res_a.effort, p_a, f"r{r_idx}a"),
                _call_side(adapter_b, res_b.model, res_b.effort, p_b, f"r{r_idx}b"),
            )
            if cur_a.cancelled or cur_b.cancelled:
                raise asyncio.CancelledError()

            prev_a = strip_ansi(cur_a.output) if cur_a.success else f"[LỖI Vòng {r_idx} của {label_a}: {strip_ansi(cur_a.error)}]"
            prev_b = strip_ansi(cur_b.output) if cur_b.success else f"[LỖI Vòng {r_idx} của {label_b}: {strip_ansi(cur_b.error)}]"
            transcript_sections.append(f"## Vòng {r_idx} — {label_a}\n\n{prev_a}")
            transcript_sections.append(f"## Vòng {r_idx} — {label_b}\n\n{prev_b}")

        # ---- Final synthesis by default agent of the chat ----
        judge_agent = default_agent if default_agent in {spec.agent_a, spec.agent_b} else spec.agent_a
        judge_adapter = self.adapters[judge_agent]
        if judge_agent == spec.agent_a:
            judge_model, judge_effort = res_a.model, res_a.effort
        else:
            judge_model, judge_effort = res_b.model, res_b.effort

        await _notify(f"⚖️ Đang tổng hợp bản chốt đồng thuận bằng @{judge_agent}...")
        synth_prompt = (
            f"[Thời gian hiện tại]: {time_line}\n"
            f"Hãy tổng hợp kết quả thảo luận {spec.rounds} vòng giữa {label_a} và {label_b} "
            "thành BẢN CHỐT ngắn gọn, dễ đọc trên điện thoại Telegram (≤ 500 từ, không chèn link `file:///`).\n"
            "CHỈ TỔNG HỢP, KHÔNG sửa file.\n"
            "Bắt buộc có 4 mục:\n"
            "1. **Điểm đã đồng thuận**\n"
            "2. **Điểm còn bất đồng / đánh đổi** (nêu trung thực nếu còn hoặc ghi rõ 2 bên đã đồng thuận 100%)\n"
            "3. **Phương án chốt đề xuất** (rõ từng bước ngắn gọn)\n"
            "4. Nếu có hành động chỉnh sửa file/code/lịch chờ người dùng duyệt, kết thúc bằng đúng 1 dòng riêng `[NEED_CONFIRM]`.\n\n"
            f"[Chủ đề]: {spec.topic}\n\n"
            f"=== Kết quả vòng cuối của {label_a} ===\n{prev_a}\n\n"
            f"=== Kết quả vòng cuối của {label_b} ===\n{prev_b}"
        )

        synth_res = await _call_side(judge_adapter, judge_model, judge_effort, synth_prompt, "synth")
        if synth_res.cancelled:
            raise asyncio.CancelledError()

        if synth_res.success and strip_ansi(synth_res.output):
            summary = strip_ansi(synth_res.output)
        else:
            summary = (
                f"⚠️ Bước tổng hợp gặp lỗi ({strip_ansi(synth_res.error)}). "
                "Xem toàn văn 2 bên trong tệp đính kèm.\n\n"
                f"**{label_a} (tóm lược):**\n{prev_a[:1200]}\n\n"
                f"**{label_b} (tóm lược):**\n{prev_b[:1200]}"
            )

        transcript_sections.append(f"## Bản chốt tổng hợp (@{judge_agent})\n\n{summary}")

        tz = ZoneInfo(self.tz_name)
        stamp = datetime.now(tz).strftime("%Y%m%d-%H%M%S")
        fname = f"debate_{stamp}_{uuid.uuid4().hex[:6]}.md"
        transcript_path = self.context_store.save_debate_transcript(
            fname, "\n\n---\n\n".join(transcript_sections) + "\n"
        )
        return summary, transcript_path, judge_model or judge_adapter.model

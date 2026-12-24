"""Parses real-time WeChat PC screenshots into structured chat state via Multimodal Vision LLM."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Any

from PIL import Image

from app.ai.llm_client import LLMClient, endpoint_ready
from app.config import AppConfig
from app.screen.visual_detector import detect_bottom_bubble_side_hint
from app.screen.win32_capture import crop_normalized_roi, resize_for_vision

VISION_SYSTEM_PROMPT = """你是高精度微信桌面截图解析器，严格只输出合法 JSON，不输出任何解释。"""

VISION_USER_PROMPT = """提取微信截图顶部标题与底部最近1~5条聊天气泡，严格输出 JSON：
{
  "chat_title": "顶部标题栏好友名或群名",
  "is_group": false,
  "messages": [
    {"side": "left", "sender": "发送者", "text": "气泡文字", "msg_type": "text"}
  ]
}
颜色规则：白色气泡(左侧头像)一律 side="left"；绿色气泡(右侧头像)一律 side="right"；时间/系统提示 side="center"。只输出 JSON。"""


VISION_USER_PROMPT_SINGLE_PASS = """看懂微信截图并严格只输出 JSON：
{{
  "chat_title": "顶部好友名或群名",
  "is_group": false,
  "messages": [
    {{"side": "left", "sender": "发送者", "text": "气泡文字", "msg_type": "text"}}
  ],
  "suggested_reply": "若最底部是白色气泡(left)，按人设给1~2句自然口语微信回复；若最底部是绿色气泡(right)则留空"
}}
规则：
1. 白色气泡(头像在左)必须标 side="left"；绿色气泡(头像在右)必须标 side="right"；时间提示标 side="center"。
2. 提取底部最近1~5条消息，最底部气泡务必准确。
3. 人设：{persona}"""


@dataclass
class ParsedBubble:
    side: str  # "left" | "right" | "center"
    sender: str
    text: str
    msg_type: str = "text"

    def to_dict(self) -> dict[str, Any]:
        return {
            "side": self.side,
            "sender": self.sender,
            "text": self.text,
            "msg_type": self.msg_type,
        }


@dataclass
class ChatScreenSnapshot:
    chat_title: str
    is_group: bool
    messages: list[ParsedBubble] = field(default_factory=list)
    parser_mode: str = "vision_llm"  # "vision_llm" | "vision_single_pass" | "simulator_ground_truth"
    suggested_reply: str = ""
    raw_response: str = ""

    @property
    def last_non_center_bubble(self) -> ParsedBubble | None:
        for m in reversed(self.messages):
            if m.side in ("left", "right") and m.text.strip():
                return m
        return None

    @property
    def last_bubble_side(self) -> str:
        b = self.last_non_center_bubble
        return b.side if b else "none"

    @property
    def trailing_incoming_bubbles(self) -> list[ParsedBubble]:
        """All consecutive 'left' (other party) bubbles after the most recent 'right' (self) bubble."""
        out: list[ParsedBubble] = []
        for m in reversed(self.messages):
            if m.side == "center":
                continue
            if m.side == "right":
                break
            if m.side == "left" and m.text.strip():
                out.append(m)
        out.reverse()
        return out

    @property
    def merged_incoming_text(self) -> str:
        bubbles = self.trailing_incoming_bubbles
        if not bubbles:
            return ""
        if self.is_group and len({b.sender for b in bubbles}) > 1:
            return "\n".join(f"{b.sender}: {b.text}" for b in bubbles)
        return "\n".join(b.text for b in bubbles)

    @property
    def last_incoming_sender(self) -> str:
        bubbles = self.trailing_incoming_bubbles
        if not bubbles:
            return ""
        return bubbles[-1].sender or self.chat_title

    def to_dict(self) -> dict[str, Any]:
        return {
            "chat_title": self.chat_title,
            "is_group": self.is_group,
            "last_bubble_side": self.last_bubble_side,
            "last_incoming_sender": self.last_incoming_sender,
            "merged_incoming_text": self.merged_incoming_text,
            "parser_mode": self.parser_mode,
            "suggested_reply": self.suggested_reply,
            "messages": [m.to_dict() for m in self.messages],
        }


def build_focused_chat_crop(image: Image.Image, cfg: AppConfig) -> Image.Image:
    """
    Combine chat_header + chat_messages into one tight, sharp crop of the active chat pane
    so the Vision LLM sees high-resolution Chinese text without distraction from the sidebar.
    """
    w, h = image.size
    hx1, hy1, hx2, hy2 = cfg.screen.roi.chat_header.to_pixels(w, h)
    mx1, my1, mx2, my2 = cfg.screen.roi.chat_messages.to_pixels(w, h)
    x1 = min(hx1, mx1)
    y1 = min(hy1, my1)
    x2 = max(hx2, mx2)
    y2 = max(hy2, my2)
    cropped = image.crop((x1, y1, x2, y2))
    return resize_for_vision(cropped, max_width=cfg.screen.vision_max_width)


def extract_json_object(raw: str) -> dict[str, Any]:
    """Robustly parse JSON returned by various Vision LLMs (handles markdown fences & prose)."""
    text = (raw or "").strip()
    # Strip markdown code fences
    fence = re.search(r"```(?:json)?\s*([\s\S]*?)```", text, re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()

    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except Exception:
        pass

    # Fallback: locate outermost {...}
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        candidate = text[start : end + 1]
        # Clean common trailing commas
        candidate = re.sub(r",\s*([}\]])", r"\1", candidate)
        obj = json.loads(candidate)
        if isinstance(obj, dict):
            return obj
    raise ValueError(f"视觉模型未返回可解析的 JSON: {raw[:220]}")


def _normalize_title(title: str) -> str:
    clean = re.sub(r"\s+", " ", (title or "").strip())
    # Canonicalize trailing group member count e.g. '好友群 (5)' / '好友群(5)' -> '好友群'
    # so SQLite history, echo filters, and contact lookups stay unified under one key.
    clean = re.sub(r"\s*[(\（]\s*\d+\s*[)\）]\s*$", "", clean).strip()
    return clean


def _snapshot_from_dict(data: dict[str, Any], parser_mode: str, raw: str = "") -> ChatScreenSnapshot:
    title = _normalize_title(str(data.get("chat_title", "")))
    is_group = bool(data.get("is_group", False))
    raw_msgs = data.get("messages") or []
    bubbles: list[ParsedBubble] = []
    for item in raw_msgs:
        if not isinstance(item, dict):
            continue
        side = str(item.get("side", "left")).strip().lower()
        if side not in ("left", "right", "center"):
            side = "left"
        text = str(item.get("text", "")).strip()
        if not text:
            continue
        sender = str(item.get("sender", "")).strip()
        if not sender:
            sender = "我" if side == "right" else (title if side == "left" else "系统")
        msg_type = str(item.get("msg_type", "text")).strip() or "text"
        bubbles.append(ParsedBubble(side=side, sender=sender, text=text, msg_type=msg_type))
    suggested = str(data.get("suggested_reply", "")).strip()
    if len(suggested) >= 2 and suggested[0] == suggested[-1] and suggested[0] in ('"', "“", "'"):
        suggested = suggested[1:-1].strip()
    return ChatScreenSnapshot(
        chat_title=title,
        is_group=is_group,
        messages=bubbles,
        parser_mode=parser_mode,
        suggested_reply=suggested,
        raw_response=raw,
    )


class VisionScreenParser:
    """Reads WeChat screenshots using Vision LLM (with fast single-pass parse+reply support)."""

    def __init__(self, llm: LLMClient) -> None:
        self.llm = llm

    async def parse_screenshot(
        self,
        image: Image.Image,
        cfg: AppConfig,
        *,
        mock_screen: Any | None = None,
        prefer_real_vision: bool = True,
        single_pass_reply: bool = False,
        persona_hint: str = "",
    ) -> ChatScreenSnapshot:
        # In simulator mode without a configured Vision API key, use simulated screen state seamlessly
        if cfg.screen.source_mode == "simulator" and mock_screen is not None:
            if not prefer_real_vision or not endpoint_ready(cfg.ai.vision):
                gt = mock_screen.get_active_snapshot_ground_truth()
                return _snapshot_from_dict(gt, parser_mode="simulator_ground_truth")

        focused_img = build_focused_chat_crop(image, cfg)
        bottom_hint = detect_bottom_bubble_side_hint(image, cfg.screen.roi.chat_messages)

        if single_pass_reply:
            persona = (persona_hint or cfg.ai.system_prompt).strip()
            prompt = VISION_USER_PROMPT_SINGLE_PASS.format(persona=persona)
            raw = await self.llm.vision_completion(
                cfg.ai.vision,
                system_prompt=VISION_SYSTEM_PROMPT,
                user_prompt=prompt,
                images=[focused_img],
                temperature=min(0.7, max(0.2, cfg.ai.vision.temperature)),
                max_tokens=360,
            )
            data = extract_json_object(raw)
            snap = _snapshot_from_dict(data, parser_mode="vision_single_pass", raw=raw)
        else:
            raw = await self.llm.vision_completion(
                cfg.ai.vision,
                system_prompt=VISION_SYSTEM_PROMPT,
                user_prompt=VISION_USER_PROMPT,
                images=[focused_img],
                temperature=0.05,
                max_tokens=420,
            )
            data = extract_json_object(raw)
            snap = _snapshot_from_dict(data, parser_mode="vision_llm", raw=raw)

        # Deterministic pixel-level green-bubble ground-truth correction (prevents 7B VLM left/right confusion!)
        last_b = snap.last_non_center_bubble
        if last_b is not None:
            if bottom_hint == "right_green" and last_b.side != "right":
                last_b.side = "right"
                last_b.sender = "我"
            elif bottom_hint == "left_or_other" and last_b.side == "right":
                last_b.side = "left"
        return snap

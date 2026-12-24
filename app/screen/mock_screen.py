"""Synthetic WeChat 4.x desktop screenshot renderer for offline simulator & automated testing."""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from typing import Any

from PIL import Image, ImageDraw, ImageFont


@dataclass
class MockMessage:
    side: str  # "left" | "right" | "center"
    sender: str
    content: str
    timestamp: float = field(default_factory=time.time)


@dataclass
class MockSession:
    chat_name: str
    is_group: bool = False
    unread_count: int = 0
    messages: list[MockMessage] = field(default_factory=list)
    avatar_color: tuple[int, int, int] = (74, 144, 226)


def _font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for path in (r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\simhei.ttf", r"C:\Windows\Fonts\arial.ttf"):
        try:
            return ImageFont.truetype(path, size=size)
        except Exception:
            continue
    return ImageFont.load_default()


class MockWeChatScreen:
    """
    Renders realistic 1080x720 WeChat 4.x desktop frames with real #FA5151 unread badges,
    left white friend bubbles, and right #95EC69 self bubbles so the full screenshot pipeline
    can be tested end-to-end without touching real contacts.
    """

    WIDTH = 1080
    HEIGHT = 720

    def __init__(self) -> None:
        self._lock = threading.RLock()
        self.sessions: dict[str, MockSession] = {
            "文件传输助手": MockSession(
                chat_name="文件传输助手",
                is_group=False,
                unread_count=0,
                avatar_color=(34, 197, 94),
                messages=[
                    MockMessage("center", "系统", "14:20"),
                    MockMessage("left", "文件传输助手", "欢迎使用实时截屏模式！你可以在这里安全演练。"),
                ],
            ),
            "测试好友-小明": MockSession(
                chat_name="测试好友-小明",
                is_group=False,
                unread_count=0,
                avatar_color=(59, 130, 246),
                messages=[
                    MockMessage("left", "测试好友-小明", "在吗？晚上一起吃火锅不？"),
                ],
            ),
            "周末羽毛球群 (5)": MockSession(
                chat_name="周末羽毛球群 (5)",
                is_group=True,
                unread_count=0,
                avatar_color=(168, 85, 247),
                messages=[
                    MockMessage("left", "阿杰", "周六下午3点老地方打球，谁来？"),
                ],
            ),
        }
        self.order: list[str] = list(self.sessions.keys())
        self.active_chat: str = "文件传输助手"

    def ensure_session(self, chat_name: str, is_group: bool = False) -> MockSession:
        with self._lock:
            if chat_name not in self.sessions:
                palette = [(59, 130, 246), (249, 115, 22), (20, 184, 166), (168, 85, 247)]
                color = palette[len(self.sessions) % len(palette)]
                self.sessions[chat_name] = MockSession(
                    chat_name=chat_name, is_group=is_group, avatar_color=color
                )
                self.order.insert(0, chat_name)
            return self.sessions[chat_name]

    def receive_incoming(
        self, chat_name: str, sender: str, content: str, *, is_group: bool = False, switch_to: bool = False
    ) -> None:
        with self._lock:
            sess = self.ensure_session(chat_name, is_group=is_group)
            sess.messages.append(MockMessage("left", sender or chat_name, content))
            # Move to top of session list like real WeChat
            if chat_name in self.order:
                self.order.remove(chat_name)
            self.order.insert(0, chat_name)
            if switch_to:
                self.active_chat = chat_name
                sess.unread_count = 0
            elif self.active_chat != chat_name:
                sess.unread_count += 1

    def send_outgoing(self, text: str, chat_name: str | None = None) -> None:
        with self._lock:
            target = chat_name or self.active_chat
            sess = self.ensure_session(target)
            sess.messages.append(MockMessage("right", "我", text))
            sess.unread_count = 0

    def switch_chat(self, chat_name: str) -> bool:
        with self._lock:
            if chat_name in self.sessions:
                self.active_chat = chat_name
                self.sessions[chat_name].unread_count = 0
                return True
            return False

    def click_relative(self, rel_x: int, rel_y: int) -> str | None:
        """Handle a simulated click inside the session list region."""
        with self._lock:
            # Session list rows start at y=86 (matching real WeChat 4.2 layout), each row height=68
            if 68 <= rel_x <= 345 and rel_y >= 86:
                row_idx = (rel_y - 86) // 68
                if 0 <= row_idx < len(self.order):
                    chosen = self.order[row_idx]
                    self.active_chat = chosen
                    self.sessions[chosen].unread_count = 0
                    return chosen
            return None

    def get_active_snapshot_ground_truth(self) -> dict[str, Any]:
        """Return exact structured ground truth of active chat (used for offline simulator fallback)."""
        with self._lock:
            sess = self.sessions[self.active_chat]
            recent = sess.messages[-8:]
            return {
                "chat_title": sess.chat_name,
                "is_group": sess.is_group,
                "messages": [
                    {"side": m.side, "sender": m.sender, "text": m.content, "msg_type": "text"}
                    for m in recent
                ],
            }

    def render(self) -> Image.Image:
        with self._lock:
            img = Image.new("RGB", (self.WIDTH, self.HEIGHT), (245, 245, 245))
            draw = ImageDraw.Draw(img)
            f_title = _font(17)
            f_body = _font(14)
            f_small = _font(12)
            f_badge = _font(11)

            # 1. Leftmost dark icon sidebar (0..64)
            draw.rectangle([0, 0, 64, self.HEIGHT], fill=(46, 46, 46))
            draw.rounded_rectangle([14, 24, 50, 60], radius=6, fill=(7, 193, 96))
            draw.ellipse([20, 88, 44, 112], fill=(7, 193, 96))
            draw.rectangle([20, 136, 44, 158], fill=(120, 120, 120))

            # 2. Session list column (64..346)
            draw.rectangle([64, 0, 346, self.HEIGHT], fill=(238, 238, 238))
            draw.line([346, 0, 346, self.HEIGHT], fill=(218, 218, 218), width=1)
            # Search box at top
            draw.rounded_rectangle([78, 18, 296, 46], radius=5, fill=(226, 226, 226))
            draw.text((92, 24), "搜索", fill=(130, 130, 130), font=f_small)
            draw.rounded_rectangle([306, 18, 334, 46], radius=5, fill=(226, 226, 226))
            draw.text((315, 22), "+", fill=(100, 100, 100), font=f_body)

            # Session rows (matching real WeChat 4.2 y-offset below search bar)
            y = 86
            for name in self.order[:9]:
                sess = self.sessions[name]
                is_active = name == self.active_chat
                row_bg = (205, 205, 205) if is_active else (238, 238, 238)
                draw.rectangle([65, y, 345, y + 66], fill=row_bg)
                # Avatar square
                ax1, ay1, ax2, ay2 = 78, y + 11, 122, y + 55
                draw.rounded_rectangle([ax1, ay1, ax2, ay2], radius=6, fill=sess.avatar_color)
                draw.text((ax1 + 14, ay1 + 12), name[0], fill=(255, 255, 255), font=f_title)

                # Unread bright red badge (#FA5151) on avatar top-right
                if sess.unread_count > 0:
                    bx, by = ax2 - 1, ay1 + 2
                    r_w = 11 if sess.unread_count < 10 else 15
                    draw.rounded_rectangle([bx - r_w, by - 9, bx + r_w, by + 9], radius=9, fill=(250, 81, 81))
                    label = str(min(99, sess.unread_count))
                    draw.text((bx - 4, by - 7), label, fill=(255, 255, 255), font=f_badge)

                # Contact title & snippet
                draw.text((134, y + 12), name[:13], fill=(24, 24, 24), font=f_body)
                last_txt = sess.messages[-1].content if sess.messages else ""
                draw.text((134, y + 36), last_txt[:15], fill=(135, 135, 135), font=f_small)
                y += 68

            # 3. Right pane header (347..1080, 0..62)
            active = self.sessions[self.active_chat]
            draw.rectangle([347, 0, self.WIDTH, 62], fill=(245, 245, 245))
            draw.line([347, 62, self.WIDTH, 62], fill=(224, 224, 224), width=1)
            draw.text((374, 20), active.chat_name, fill=(20, 20, 20), font=f_title)

            # 4. Right pane messages (347..1080, 63..540)
            draw.rectangle([347, 63, self.WIDTH, 540], fill=(245, 245, 245))
            my = 84
            for msg in active.messages[-6:]:
                if msg.side == "center":
                    draw.text((685, my), msg.content, fill=(160, 160, 160), font=f_small)
                    my += 32
                    continue

                lines = _wrap_text(msg.content, 24)
                line_h = 22
                bubble_w = min(460, max(70, max(len(ln) for ln in lines) * 15 + 28))
                bubble_h = max(38, len(lines) * line_h + 16)

                if msg.side == "left":
                    # Friend avatar + white bubble
                    draw.rounded_rectangle([374, my, 410, my + 36], radius=5, fill=active.avatar_color)
                    if active.is_group:
                        draw.text((424, my - 2), msg.sender, fill=(135, 135, 135), font=f_small)
                        by_top = my + 16
                    else:
                        by_top = my
                    draw.rounded_rectangle(
                        [422, by_top, 422 + bubble_w, by_top + bubble_h],
                        radius=6,
                        fill=(255, 255, 255),
                        outline=(232, 232, 232),
                    )
                    for i, ln in enumerate(lines):
                        draw.text((434, by_top + 9 + i * line_h), ln, fill=(28, 28, 28), font=f_body)
                    my = by_top + bubble_h + 16
                else:
                    # Self avatar + signature WeChat green bubble (#95EC69)
                    bx2 = self.WIDTH - 80
                    bx1 = bx2 - bubble_w
                    draw.rounded_rectangle(
                        [bx1, my, bx2, my + bubble_h],
                        radius=6,
                        fill=(149, 236, 105),
                    )
                    for i, ln in enumerate(lines):
                        draw.text((bx1 + 12, my + 9 + i * line_h), ln, fill=(22, 22, 22), font=f_body)
                    draw.rounded_rectangle([self.WIDTH - 66, my, self.WIDTH - 30, my + 36], radius=5, fill=(7, 193, 96))
                    my += bubble_h + 16

            # 5. Bottom input box (347..1080, 540..720)
            draw.line([347, 540, self.WIDTH, 540], fill=(224, 224, 224), width=1)
            draw.rectangle([347, 541, self.WIDTH, self.HEIGHT], fill=(245, 245, 245))
            draw.text((374, 588), "在此输入消息...", fill=(185, 185, 185), font=f_body)
            draw.rounded_rectangle([960, 672, 1052, 704], radius=5, fill=(232, 232, 232))
            draw.text((982, 679), "发送(S)", fill=(7, 193, 96), font=f_body)

            return img


def _wrap_text(text: str, width: int) -> list[str]:
    out: list[str] = []
    for para in (text or "").splitlines() or [""]:
        while len(para) > width:
            out.append(para[:width])
            para = para[width:]
        out.append(para)
    return out[:4]

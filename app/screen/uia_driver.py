"""Native Windows UI Automation (UIA) driver for WeChat PC (3.9.x & 4.x when Accessibility is active)."""

from __future__ import annotations

import io
import os
import re
import time
from dataclasses import dataclass, field
from typing import Any, Literal

from PIL import Image, ImageDraw, ImageFont

from app.ai.vision_parser import ChatScreenSnapshot, ParsedBubble
from app.config import ScreenROIConfig
from app.screen.win32_capture import WindowInfo, find_primary_wechat_window
from app.screen.win32_input import (
    click_absolute,
    focus_window,
    send_text_to_active_wechat,
)

try:
    import uiautomation as auto

    HAS_UIA = True
except Exception:
    auto = None  # type: ignore[assignment]
    HAS_UIA = False


_UNREAD_RE = re.compile(r"(\d+)\s*条新消息|有新消息|未读")
_SYSTEM_HINTS = (
    "以下为新消息",
    "撤回了一条消息",
    "拍了拍",
    "已成为好友",
    "开启了朋友验证",
    "昨天 ",
    "星期",
)
_TIME_ONLY_RE = re.compile(r"^(?:昨天\s*|前天\s*|星期[一二三四五六日天]\s*|\d{4}年\d{1,2}月\d{1,2}日\s*)?\d{1,2}:\d{2}$")


@dataclass
class UIAUnreadSession:
    name: str
    raw_name: str
    unread_count: int
    click_x: int
    click_y: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "raw_name": self.raw_name,
            "unread_count": self.unread_count,
            "click_x": self.click_x,
            "click_y": self.click_y,
        }


@dataclass
class UIAHealthReport:
    has_uia: bool
    window_found: bool
    process_name: str = ""
    window_title: str = ""
    hwnd: int = 0
    top_children_count: int = 0
    deep_nodes_scanned: int = 0
    has_session_list: bool = False
    has_message_list: bool = False
    has_input_edit: bool = False
    uia_ready: bool = False
    active_chat_title: str = ""
    unread_sessions: list[UIAUnreadSession] = field(default_factory=list)
    hint: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "has_uia": self.has_uia,
            "window_found": self.window_found,
            "process_name": self.process_name,
            "window_title": self.window_title,
            "hwnd": self.hwnd,
            "top_children_count": self.top_children_count,
            "deep_nodes_scanned": self.deep_nodes_scanned,
            "has_session_list": self.has_session_list,
            "has_message_list": self.has_message_list,
            "has_input_edit": self.has_input_edit,
            "uia_ready": self.uia_ready,
            "active_chat_title": self.active_chat_title,
            "unread_sessions": [u.to_dict() for u in self.unread_sessions],
            "hint": self.hint,
        }


def _safe_rect(ctrl: Any) -> tuple[int, int, int, int] | None:
    try:
        r = ctrl.BoundingRectangle
        if r.right > r.left and r.bottom > r.top:
            return (int(r.left), int(r.top), int(r.right), int(r.bottom))
    except Exception:
        pass
    return None


def _walk_controls(root: Any, max_depth: int = 8, max_nodes: int = 260) -> list[tuple[int, Any]]:
    """Bounded BFS walk of UIA controls to keep latency < 40ms."""
    out: list[tuple[int, Any]] = []
    queue: list[tuple[int, Any]] = [(0, root)]
    idx = 0
    while idx < len(queue) and len(out) < max_nodes:
        depth, node = queue[idx]
        idx += 1
        out.append((depth, node))
        if depth >= max_depth:
            continue
        try:
            children = node.GetChildren()
        except Exception:
            children = []
        for ch in children:
            queue.append((depth + 1, ch))
    return out


def _find_key_controls(root: Any, win: WindowInfo) -> dict[str, Any]:
    """Locate session list, message list, input edit, and header title controls for both WeChat 3.9 and 4.x."""
    nodes = _walk_controls(root, max_depth=9, max_nodes=320)
    win_l, win_t, win_r, win_b = win.bbox
    win_w = max(1, win_r - win_l)
    win_h = max(1, win_b - win_t)
    mid_x = win_l + win_w * 0.34

    session_list = None
    message_list = None
    input_edit = None
    header_candidates: list[tuple[int, str]] = []

    list_controls: list[tuple[Any, tuple[int, int, int, int], str]] = []
    edit_controls: list[tuple[Any, tuple[int, int, int, int], str]] = []

    for _depth, ctrl in nodes:
        try:
            ctype = ctrl.ControlTypeName or ""
            name = (ctrl.Name or "").strip()
            aid = (ctrl.AutomationId or "").strip().lower()
        except Exception:
            continue

        rect = _safe_rect(ctrl)
        if ctype == "ListControl":
            if name in ("会话", "Sessions", "Chats") or "session" in aid:
                session_list = ctrl
            elif name in ("消息", "Messages", "Chat Messages") or "message" in aid:
                message_list = ctrl
            if rect:
                list_controls.append((ctrl, rect, name))
        elif ctype in ("EditControl", "DocumentControl"):
            if rect:
                edit_controls.append((ctrl, rect, name))
        elif ctype in ("TextControl", "ButtonControl") and name and rect:
            # Candidate chat header title sits in the top-right band
            cx = (rect[0] + rect[2]) / 2.0
            cy = (rect[1] + rect[3]) / 2.0
            if rect[0] >= mid_x - 30 and win_t <= cy <= win_t + win_h * 0.14:
                if name not in ("最小化", "最大化", "还原", "关闭", "置顶", "取消置顶", "聊天信息", "更多"):
                    header_candidates.append((rect[0], name))

    # Geometric fallbacks when Name/AutomationId differs across WeChat 4.x sub-versions
    if session_list is None:
        left_lists = [c for c, r, _ in list_controls if (r[0] + r[2]) / 2.0 < mid_x and (r[3] - r[1]) > win_h * 0.3]
        if left_lists:
            session_list = left_lists[0]

    if message_list is None:
        right_lists = [
            (c, (r[2] - r[0]) * (r[3] - r[1]))
            for c, r, _ in list_controls
            if (r[0] + r[2]) / 2.0 >= mid_x and (r[3] - r[1]) > win_h * 0.25
        ]
        if right_lists:
            right_lists.sort(key=lambda x: x[1], reverse=True)
            message_list = right_lists[0][0]

    # Pick bottom-right input EditControl (not top-left search box)
    bottom_edits = [
        (c, r, nm)
        for c, r, nm in edit_controls
        if (r[0] + r[2]) / 2.0 >= mid_x and (r[1] + r[3]) / 2.0 >= win_t + win_h * 0.60
    ]
    if bottom_edits:
        bottom_edits.sort(key=lambda x: (x[1][2] - x[1][0]) * (x[1][3] - x[1][1]), reverse=True)
        input_edit = bottom_edits[0][0]

    chat_title = ""
    if header_candidates:
        header_candidates.sort(key=lambda x: x[0])
        chat_title = header_candidates[0][1]
    elif input_edit is not None:
        try:
            en = (input_edit.Name or "").strip()
            if en and en not in ("输入", "搜索", "Edit"):
                chat_title = en
        except Exception:
            pass

    return {
        "nodes_count": len(nodes),
        "session_list": session_list,
        "message_list": message_list,
        "input_edit": input_edit,
        "chat_title": chat_title,
    }


def _clean_session_name(raw_name: str) -> str:
    txt = (raw_name or "").strip()
    # Strip trailing unread / preview annotations common in WeChat UIA list item names
    txt = re.sub(r"\s*\d+\s*条新消息.*$", "", txt)
    txt = re.sub(r"\s*有新消息.*$", "", txt)
    txt = re.sub(r"\s*已置顶\s*$", "", txt)
    first_line = txt.splitlines()[0].strip() if txt else ""
    return first_line or txt


def _extract_unread_sessions(session_list: Any) -> list[UIAUnreadSession]:
    if session_list is None:
        return []
    out: list[UIAUnreadSession] = []
    try:
        items = session_list.GetChildren()
    except Exception:
        return []
    for item in items[:25]:
        try:
            raw = (item.Name or "").strip()
            if not raw:
                continue
            m = _UNREAD_RE.search(raw)
            # Also check child TextControls for numeric unread badge
            badge_num = 0
            if m:
                badge_num = int(m.group(1)) if m.group(1) else 1
            else:
                for sub in item.GetChildren()[:8]:
                    sn = (sub.Name or "").strip()
                    if sn.isdigit() and 1 <= int(sn) <= 999:
                        badge_num = int(sn)
                        break
            if badge_num > 0:
                rect = _safe_rect(item)
                if rect:
                    cx = (rect[0] + rect[2]) // 2
                    cy = (rect[1] + rect[3]) // 2
                    out.append(
                        UIAUnreadSession(
                            name=_clean_session_name(raw),
                            raw_name=raw[:80],
                            unread_count=badge_num,
                            click_x=cx,
                            click_y=cy,
                        )
                    )
        except Exception:
            continue
    return out


def _collect_item_texts(item: Any) -> list[str]:
    texts: list[str] = []
    try:
        root_name = (item.Name or "").strip()
        if root_name:
            texts.append(root_name)
    except Exception:
        pass
    for _d, sub in _walk_controls(item, max_depth=5, max_nodes=35):
        if sub is item:
            continue
        try:
            if sub.ControlTypeName in ("TextControl", "EditControl"):
                t = (sub.Name or "").strip()
                if t and t not in texts:
                    texts.append(t)
        except Exception:
            continue
    return texts


def _parse_message_list(message_list: Any, chat_title: str) -> tuple[list[ParsedBubble], bool]:
    if message_list is None:
        return ([], False)
    list_rect = _safe_rect(message_list)
    if not list_rect:
        return ([], False)
    list_mid_x = (list_rect[0] + list_rect[2]) / 2.0

    try:
        items = message_list.GetChildren()
    except Exception:
        return ([], False)

    bubbles: list[ParsedBubble] = []
    senders_seen: set[str] = set()

    for item in items[-10:]:
        try:
            texts = _collect_item_texts(item)
            if not texts:
                continue
            main_text = texts[0]
            if _TIME_ONLY_RE.match(main_text) or any(h in main_text for h in _SYSTEM_HINTS):
                bubbles.append(ParsedBubble(side="center", sender="系统", text=main_text, msg_type="system"))
                continue

            # Find avatar ButtonControl inside the message row to determine left (friend) vs right (self)
            avatar_btn = None
            avatar_rect = None
            for _d, sub in _walk_controls(item, max_depth=4, max_nodes=25):
                try:
                    if sub.ControlTypeName == "ButtonControl":
                        r = _safe_rect(sub)
                        if r and 20 <= (r[2] - r[0]) <= 64 and 20 <= (r[3] - r[1]) <= 64:
                            avatar_btn = sub
                            avatar_rect = r
                            break
                except Exception:
                    continue

            if avatar_btn is not None and avatar_rect is not None:
                av_cx = (avatar_rect[0] + avatar_rect[2]) / 2.0
                av_name = (avatar_btn.Name or "").strip()
                if av_cx > list_mid_x:
                    side = "right"
                    sender = "我"
                else:
                    side = "left"
                    sender = av_name or chat_title or "对方"
                    if av_name:
                        senders_seen.add(av_name)
            else:
                # Fallback by item text bounding box horizontal position
                ir = _safe_rect(item)
                if ir and ((ir[0] + ir[2]) / 2.0) > list_mid_x + 40:
                    side = "right"
                    sender = "我"
                else:
                    side = "left"
                    sender = chat_title or "对方"

            # Prefer the richest content text that isn't just the sender's own nickname
            content = main_text
            if content == sender and len(texts) > 1:
                content = "\n".join(t for t in texts[1:] if t != sender).strip() or main_text
            bubbles.append(ParsedBubble(side=side, sender=sender, text=content, msg_type="text"))
        except Exception:
            continue

    is_group = bool(re.search(r"\(\d+\)\s*$", chat_title)) or (
        len(senders_seen) > 1 or (len(senders_seen) == 1 and next(iter(senders_seen)) != chat_title)
    )
    return (bubbles, is_group)


def inspect_uia_health(target_processes: list[str] | None = None) -> UIAHealthReport:
    """Inspect whether WeChat's UIA tree is currently exposed and ready for direct reading."""
    if not HAS_UIA or os.name != "nt":
        return UIAHealthReport(
            has_uia=False,
            window_found=False,
            hint="未安装 uiautomation 库，请先执行 pip install uiautomation。",
        )

    procs = target_processes or ["Weixin.exe", "WeChat.exe"]
    win = find_primary_wechat_window(procs)
    if win is None:
        return UIAHealthReport(
            has_uia=True,
            window_found=False,
            hint="未检测到已打开的微信 PC 主窗口，请先登录电脑版微信并保持窗口打开。",
        )

    with auto.UIAutomationInitializerInThread():
        root = auto.ControlFromHandle(win.hwnd)
        if root is None:
            return UIAHealthReport(
                has_uia=True,
                window_found=True,
                process_name=win.process_name,
                window_title=win.title,
                hwnd=win.hwnd,
                hint="无法绑定微信窗口的 UIA 根句柄。",
            )

        try:
            top_children = root.GetChildren()
        except Exception:
            top_children = []

        found = _find_key_controls(root, win)
        unread = _extract_unread_sessions(found["session_list"])
        ready = (found["message_list"] is not None) or (found["session_list"] is not None)

        if ready:
            hint = (
                f"✅ UIA 无障碍直读就绪！已识别微信（{win.process_name}）控件树，"
                f"当前会话：「{found['chat_title'] or '未选中'}」，未读会话 {len(unread)} 个（无需截屏、无需视觉模型）。"
            )
        else:
            hint = (
                f"⚠️ 检测到 {win.process_name}，但其 UIA 内部控件树尚未暴露（仅扫描到 {found['nodes_count']} 个外层容器，无会话/消息节点）。"
                "微信 4.x 默认休眠无障碍树：请按 Win+Ctrl+Enter 打开 Windows 自带「讲述人」2秒后再按 Win+Ctrl+Enter 关闭（必要时重启微信），"
                "然后点击「检测微信窗口」重新检查；若 4.2.1 仍返回 0 子节点，说明该小版本已封闭自绘层 UIA，建议改用微信 3.9.x 或安卓 scrcpy 投屏。"
            )

        return UIAHealthReport(
            has_uia=True,
            window_found=True,
            process_name=win.process_name,
            window_title=win.title,
            hwnd=win.hwnd,
            top_children_count=len(top_children),
            deep_nodes_scanned=found["nodes_count"],
            has_session_list=found["session_list"] is not None,
            has_message_list=found["message_list"] is not None,
            has_input_edit=found["input_edit"] is not None,
            uia_ready=ready,
            active_chat_title=found["chat_title"],
            unread_sessions=unread,
            hint=hint,
        )


def read_wechat_via_uia(
    target_processes: list[str] | None = None,
) -> tuple[WindowInfo, ChatScreenSnapshot, list[UIAUnreadSession], UIAHealthReport]:
    """Read active chat messages and unread sessions directly from Windows UIA (< 40ms, 0 screenshots)."""
    if not HAS_UIA or os.name != "nt":
        raise RuntimeError("未安装 uiautomation 库，无法使用无障碍直读模式")

    procs = target_processes or ["Weixin.exe", "WeChat.exe"]
    win = find_primary_wechat_window(procs)
    if win is None:
        raise RuntimeError("未检测到已打开的微信 PC 主窗口")
    if win.is_minimized:
        raise RuntimeError("微信窗口当前处于最小化状态，请恢复窗口到桌面")

    with auto.UIAutomationInitializerInThread():
        root = auto.ControlFromHandle(win.hwnd)
        if root is None:
            raise RuntimeError("无法获取微信窗口 UIA 句柄")

        try:
            top_children = root.GetChildren()
        except Exception:
            top_children = []

        found = _find_key_controls(root, win)
        unread = _extract_unread_sessions(found["session_list"])
        ready = (found["message_list"] is not None) or (found["session_list"] is not None)

        health = UIAHealthReport(
            has_uia=True,
            window_found=True,
            process_name=win.process_name,
            window_title=win.title,
            hwnd=win.hwnd,
            top_children_count=len(top_children),
            deep_nodes_scanned=found["nodes_count"],
            has_session_list=found["session_list"] is not None,
            has_message_list=found["message_list"] is not None,
            has_input_edit=found["input_edit"] is not None,
            uia_ready=ready,
            active_chat_title=found["chat_title"],
            unread_sessions=unread,
            hint=(
                "UIA 无障碍直读就绪"
                if ready
                else "微信 4.x UIA 控件树未暴露，请按 Win+Ctrl+Enter 唤醒系统讲述人后重试"
            ),
        )

        if not ready:
            raise RuntimeError(
                f"微信（{win.process_name}）当前未暴露 UIA 内部控件树（仅检测到外层容器 {found['nodes_count']} 个）。"
                "请先按 Win+Ctrl+Enter 打开 Windows「讲述人」再关闭以尝试唤醒无障碍树，然后重新检测。"
            )

        bubbles, is_group = _parse_message_list(found["message_list"], found["chat_title"])
        snap = ChatScreenSnapshot(
            chat_title=found["chat_title"],
            is_group=is_group,
            messages=bubbles,
            parser_mode="uia_native",
        )
        return (win, snap, unread, health)


def send_text_via_uia(
    text: str,
    win: WindowInfo,
    roi: ScreenROIConfig,
    *,
    send_hotkey: Literal["enter", "ctrl_enter"] = "enter",
    focus_before_send: bool = True,
    corner_failsafe: bool = True,
) -> None:
    """Focus WeChat's UIA EditControl (or ROI fallback), paste Unicode text, and press send."""
    target_bbox = win.bbox
    if HAS_UIA and os.name == "nt":
        try:
            with auto.UIAutomationInitializerInThread():
                root = auto.ControlFromHandle(win.hwnd)
                if root is not None:
                    found = _find_key_controls(root, win)
                    edit = found.get("input_edit")
                    if edit is not None:
                        er = _safe_rect(edit)
                        if er:
                            # Build a virtual ROI targeting the exact center of the UIA EditControl
                            cx = (er[0] + er[2]) // 2
                            cy = (er[1] + er[3]) // 2
                            if focus_before_send:
                                focus_window(win.hwnd)
                            click_absolute(cx, cy, corner_failsafe=corner_failsafe)
                            # Now paste & send directly using existing clipboard helper without re-clicking
                            from app.screen.win32_input import (
                                VK_CONTROL,
                                VK_RETURN,
                                VK_V,
                                _get_clipboard_text,
                                _press_combo,
                                _press_key,
                                _set_clipboard_text,
                                check_corner_failsafe,
                            )

                            old_clip = _get_clipboard_text()
                            try:
                                _set_clipboard_text(text)
                                time.sleep(0.03)
                                check_corner_failsafe(corner_failsafe)
                                _press_combo(VK_CONTROL, VK_V)
                                time.sleep(0.07)
                                check_corner_failsafe(corner_failsafe)
                                if send_hotkey == "ctrl_enter":
                                    _press_combo(VK_CONTROL, VK_RETURN)
                                else:
                                    _press_key(VK_RETURN)
                                time.sleep(0.05)
                                return
                            finally:
                                if old_clip is not None:
                                    try:
                                        _set_clipboard_text(old_clip)
                                    except Exception:
                                        pass
        except Exception:
            pass

    # Fallback to calibrated ROI point paste
    send_text_to_active_wechat(
        target_bbox,
        roi,
        text,
        hwnd=win.hwnd,
        send_hotkey=send_hotkey,
        focus_before_send=focus_before_send,
        corner_failsafe=corner_failsafe,
    )


def _ui_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for p in (r"C:\Windows\Fonts\msyh.ttc", r"C:\Windows\Fonts\simhei.ttf", r"C:\Windows\Fonts\arial.ttf"):
        try:
            return ImageFont.truetype(p, size=size)
        except Exception:
            continue
    return ImageFont.load_default()


def render_uia_status_card(
    health: UIAHealthReport,
    snapshot: ChatScreenSnapshot | None = None,
) -> bytes:
    """Render a clean real-time UIA live status & chat stream preview image for the Web dashboard."""
    w, h = 920, 560
    img = Image.new("RGB", (w, h), (16, 22, 30))
    draw = ImageDraw.Draw(img)
    f_h = _ui_font(20)
    f_b = _ui_font(15)
    f_s = _ui_font(13)

    # Header bar
    hdr_color = (7, 193, 96) if health.uia_ready else (245, 158, 11)
    draw.rectangle([0, 0, w, 58], fill=(23, 30, 38))
    draw.rectangle([0, 55, w, 58], fill=hdr_color)
    status_title = (
        f"⚡ UIA 无障碍直读模式 · 已连接 {health.process_name}"
        if health.uia_ready
        else f"⚠️ UIA 无障碍直读模式 · 等待微信暴露控件树 ({health.process_name or '未找到窗口'})"
    )
    draw.text((22, 16), status_title, fill=(240, 246, 252), font=f_h)

    if not health.uia_ready:
        draw.rounded_rectangle([24, 82, w - 24, 290], radius=10, fill=(32, 38, 48), outline=(245, 158, 11), width=2)
        lines = [
            f"当前检测状态：进程={health.process_name or '无'} | 顶层子节点={health.top_children_count} | 扫描节点={health.deep_nodes_scanned}",
            f"会话列表节点：{'✅ 已找到' if health.has_session_list else '❌ 未暴露'}   "
            f"消息列表节点：{'✅ 已找到' if health.has_message_list else '❌ 未暴露'}   "
            f"输入框节点：{'✅ 已找到' if health.has_input_edit else '❌ 未暴露'}",
            "",
            "👉 唤醒微信 4.x 无障碍控件树步骤（零注入，系统自带功能）：",
            "  1. 按一次键盘快捷键  Win + Ctrl + Enter  开启 Windows「讲述人」",
            "  2. 等待 2 秒后，再按一次  Win + Ctrl + Enter  关闭「讲述人」",
            "  3. 点击上方「检测微信窗口」或「刷新画面」查看是否已读取到会话与消息",
            "  （如果仍为 0 子节点，请完全退出微信后重开再试；若 4.2.1 彻底封闭自绘 UIA，则需换 3.9.x 或 scrcpy 投屏）",
        ]
        y = 100
        for ln in lines:
            draw.text((40, y), ln, fill=(230, 236, 244), font=f_s)
            y += 23
    else:
        # Left column: unread sessions
        draw.rounded_rectangle([20, 74, 290, h - 20], radius=8, fill=(23, 30, 38), outline=(42, 54, 68))
        draw.text((34, 86), f"未读会话 ({len(health.unread_sessions)})", fill=(125, 211, 252), font=f_b)
        y = 118
        if not health.unread_sessions:
            draw.text((34, y), "暂无未读新消息", fill=(142, 160, 181), font=f_s)
        for u in health.unread_sessions[:10]:
            draw.rounded_rectangle([30, y, 280, y + 36], radius=6, fill=(32, 42, 54))
            draw.text((40, y + 8), f"{u.name[:12]}  ({u.unread_count}条)", fill=(248, 113, 113), font=f_s)
            y += 42

        # Right column: live UIA messages
        draw.rounded_rectangle([306, 74, w - 20, h - 20], radius=8, fill=(23, 30, 38), outline=(42, 54, 68))
        title = snapshot.chat_title if snapshot else health.active_chat_title
        draw.text((324, 86), f"当前聊天：{title or '未识别'}（无需截屏，直接读取文字）", fill=(134, 239, 172), font=f_b)
        y = 120
        msgs = snapshot.messages[-7:] if snapshot else []
        if not msgs:
            draw.text((324, y), "暂无可读消息（请在微信中点开任意聊天窗口）", fill=(142, 160, 181), font=f_s)
        for m in msgs:
            bg = (30, 68, 48) if m.side == "right" else ((35, 45, 58) if m.side == "left" else (24, 30, 38))
            draw.rounded_rectangle([322, y, w - 36, y + 48], radius=6, fill=bg)
            prefix = f"[{m.sender}] " if m.side != "center" else "[系统] "
            txt = (prefix + m.text).replace("\n", " ")[:52]
            draw.text((334, y + 14), txt, fill=(232, 237, 242), font=f_s)
            y += 56

    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=84, optimize=True)
    return buf.getvalue()

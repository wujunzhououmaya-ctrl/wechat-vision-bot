"""Real-time screenshot monitoring loop: grab -> pixel diff & red-dot detect -> debounce -> VLM parse -> AI reply -> GUI send."""

from __future__ import annotations

import asyncio
import random
import threading
import time
from datetime import datetime
from typing import Any

from PIL import Image

from app.ai.chat_engine import ChatEngine, ReplyResult, match_keyword_rule, split_into_bubbles
from app.ai.knowledge import retrieve_knowledge
from app.ai.vision_parser import ChatScreenSnapshot, VisionScreenParser
from app.config import AppConfig, ConfigManager, SCREENSHOT_DIR
from app.database import Database
from app.engine.safety import SafetyGuard, match_chat_entry
from app.screen.mock_screen import MockWeChatScreen
from app.screen.uia_driver import (
    UIAHealthReport,
    UIAUnreadSession,
    inspect_uia_health,
    read_wechat_via_uia,
    render_uia_status_card,
    send_text_via_uia,
)
from app.screen.visual_detector import (
    UnreadDot,
    compute_image_diff,
    detect_bottom_bubble_side_hint,
    detect_unread_red_dots,
    render_annotated_preview,
)
from app.screen.win32_capture import (
    CapturedFrame,
    capture_wechat_screen,
    crop_normalized_roi,
    detect_wechat_environment,
)
from app.screen.win32_input import (
    FailsafeTriggeredError,
    click_window_point,
    get_user_idle_seconds,
    search_and_open_chat,
    send_text_to_active_wechat,
)


PROACTIVE_TOPIC_ANGLES: list[str] = [
    "聊一个完全不同的轻松生活小话题（比如今天最离谱的一件小事、吐槽熬夜/摸鱼）",
    "随口问大家最近有没有在追什么好看的剧、电影或打什么游戏",
    "抛一个轻松搞笑的二选一脑洞问题让大家站队讨论",
    "聊一下周末或放假大家打算去哪儿玩、有没有好去处推荐",
    "轻松调侃一下群里潜水的小伙伴出来冒个泡",
    "聊一聊最近喝到的好喝奶茶、咖啡或者发现的宝藏小店",
    "分享一句幽默接地气的深夜感想，引发大家接梗",
]


class EventBus:
    """Lightweight async fan-out bus for SSE streaming to connected Web consoles."""

    def __init__(self) -> None:
        self._subscribers: set[asyncio.Queue[dict[str, Any]]] = set()

    def subscribe(self) -> asyncio.Queue[dict[str, Any]]:
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=120)
        self._subscribers.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue[dict[str, Any]]) -> None:
        self._subscribers.discard(q)

    def publish(self, event_type: str, data: dict[str, Any]) -> None:
        payload = {"type": event_type, "ts": time.time(), "data": data}
        for q in list(self._subscribers):
            try:
                if q.full():
                    q.get_nowait()
                q.put_nowait(payload)
            except Exception:
                pass


class ScreenBotRunner:
    """Coordinates real-time WeChat screen watching, Vision parsing, AI replies, and Win32 GUI actions."""

    def __init__(
        self,
        config_mgr: ConfigManager,
        db: Database,
        safety: SafetyGuard,
        vision_parser: VisionScreenParser,
        chat_engine: ChatEngine,
        mock_screen: MockWeChatScreen,
        events: EventBus,
    ) -> None:
        self.config_mgr = config_mgr
        self.db = db
        self.safety = safety
        self.vision_parser = vision_parser
        self.chat_engine = chat_engine
        self.mock_screen = mock_screen
        self.events = events

        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()
        self._action_lock = asyncio.Lock()

        # Live frame & telemetry state
        self._frame_lock = threading.RLock()
        self._latest_frame: CapturedFrame | None = None
        self._latest_unread_dots: list[UnreadDot] = []
        self._latest_diff: float = 0.0
        self._latest_bottom_hint: str = "empty"
        self._latest_snapshot: ChatScreenSnapshot | None = None
        self._last_error: str = ""
        self._state_label: str = "待机（未开启自动托管）"
        self._frames_captured: int = 0
        self._vision_calls: int = 0
        self._last_capture_ms: int = 0
        self._last_reply_latency_ms: int = 0

        # Change-detection & debounce state
        self._baseline_chat_crop: Image.Image | None = None
        self._last_uia_sig: str = ""
        self._latest_uia_health: UIAHealthReport | None = None
        self._latest_uia_unread: list[UIAUnreadSession] = []
        self._pending_change: bool = False
        self._first_change_ts: float = 0.0
        self._last_change_ts: float = 0.0
        self._anim_cooldown_until: float = 0.0
        # Cooldown map per vertical row bucket so we don't repeatedly click an excluded unread row
        self._dot_click_cooldown: dict[int, float] = {}
        # Proactive active-chat state
        self._last_proactive_ts: float = 0.0
        self._proactive_streak: int = 0
        self._last_verified_chat_title: str = ""

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._monitor_loop(), name="screen-bot-runner")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    def _log(self, level: str, category: str, detail: str, chat_name: str = "") -> None:
        entry = self.db.add_log(level, category, detail, chat_name=chat_name)
        self.events.publish("log", entry)

    def _set_state(self, label: str, error: str = "") -> None:
        self._state_label = label
        self._last_error = error

    def get_status(self) -> dict[str, Any]:
        cfg = self.config_mgr.get()
        with self._frame_lock:
            frame_info = None
            if self._latest_frame:
                w, h = self._latest_frame.image.size
                frame_info = {
                    "width": w,
                    "height": h,
                    "bbox": list(self._latest_frame.bbox),
                    "source_mode": self._latest_frame.source_mode,
                    "process_name": self._latest_frame.process_name,
                    "window_title": self._latest_frame.window_title,
                    "captured_at": self._latest_frame.captured_at,
                }
            unread_list = [d.to_dict() for d in self._latest_unread_dots]
            snap_dict = self._latest_snapshot.to_dict() if self._latest_snapshot else None
            diff_val = round(self._latest_diff, 2)
            bottom_hint = self._latest_bottom_hint

        return {
            "enabled": cfg.safety.enabled,
            "dry_run": cfg.safety.dry_run,
            "source_mode": cfg.screen.source_mode,
            "state_label": self._state_label,
            "last_error": self._last_error,
            "frames_captured": self._frames_captured,
            "vision_calls": self._vision_calls,
            "last_capture_ms": self._last_capture_ms,
            "last_reply_latency_ms": self._last_reply_latency_ms,
            "latest_diff": diff_val,
            "bottom_bubble_hint": bottom_hint,
            "unread_count": (
                len(self._latest_uia_unread)
                if cfg.screen.source_mode == "wechat_uia"
                else len(unread_list)
            ),
            "unread_dots": unread_list,
            "uia_health": self._latest_uia_health.to_dict() if self._latest_uia_health else None,
            "frame": frame_info,
            "latest_snapshot": snap_dict,
            "paused_chats": self.safety.get_paused_chats(),
            "proactive_enabled": cfg.safety.proactive_enabled,
            "proactive_streak": self._proactive_streak,
            "stats": self.db.get_today_stats(),
        }

    async def capture_preview_jpeg(self, *, show_overlay: bool = True, refresh: bool = True) -> bytes:
        """Capture a fresh frame (or UIA live status card in wechat_uia mode) for the Web dashboard."""
        cfg = self.config_mgr.get()
        if cfg.screen.source_mode == "wechat_uia":
            t0 = time.perf_counter()
            health = await asyncio.to_thread(inspect_uia_health, cfg.screen.target_processes)
            snap: ChatScreenSnapshot | None = None
            if health.uia_ready:
                try:
                    _, snap, unread, health = await asyncio.to_thread(
                        read_wechat_via_uia, cfg.screen.target_processes
                    )
                    with self._frame_lock:
                        self._latest_snapshot = snap
                        self._latest_uia_unread = unread
                except Exception:
                    pass
            self._last_capture_ms = int((time.perf_counter() - t0) * 1000)
            with self._frame_lock:
                self._latest_uia_health = health
                self._latest_uia_unread = health.unread_sessions
            return await asyncio.to_thread(render_uia_status_card, health, snap)

        frame: CapturedFrame | None = None
        dots: list[UnreadDot] = []

        if refresh:
            # Reuse hot frame captured by the fast monitor loop (< 0.45s old) to avoid duplicate BitBlt overhead
            with self._frame_lock:
                if (
                    self._latest_frame is not None
                    and self._latest_frame.source_mode == cfg.screen.source_mode
                    and (time.time() - self._latest_frame.captured_at) < 0.45
                ):
                    frame = self._latest_frame
                    dots = self._latest_unread_dots
            if frame is None:
                try:
                    t0 = time.perf_counter()
                    frame = await asyncio.to_thread(capture_wechat_screen, cfg.screen, self.mock_screen)
                    self._last_capture_ms = int((time.perf_counter() - t0) * 1000)
                    dots = await asyncio.to_thread(
                        detect_unread_red_dots,
                        frame.image,
                        cfg.screen.roi.session_list,
                        cfg.screen.red_dot_min_pixels,
                    )
                    hint = await asyncio.to_thread(
                        detect_bottom_bubble_side_hint, frame.image, cfg.screen.roi.chat_messages
                    )
                    with self._frame_lock:
                        self._latest_frame = frame
                        self._latest_unread_dots = dots
                        self._latest_bottom_hint = hint
                        self._frames_captured += 1
                        self._last_error = ""
                except Exception as e:
                    self._last_error = str(e)
                    with self._frame_lock:
                        frame = self._latest_frame
                        dots = self._latest_unread_dots
                    if frame is None:
                        raise
        else:
            with self._frame_lock:
                frame = self._latest_frame
                dots = self._latest_unread_dots
            if frame is None:
                return await self.capture_preview_jpeg(show_overlay=show_overlay, refresh=True)

        return await asyncio.to_thread(
            render_annotated_preview,
            frame.image,
            cfg.screen.roi,
            dots,
            show_overlay=show_overlay,
        )

    async def _resolve_reply(
        self,
        snap: ChatScreenSnapshot,
        incoming: str,
        sender: str,
        contact: dict[str, Any] | None,
        cfg: AppConfig,
    ) -> ReplyResult:
        """
        Ultra-fast reply resolver:
        1. Tier-1 keyword rules override immediately (0ms).
        2. If single-pass Vision already drafted a reply AND no contact-specific persona override or
           strong Knowledge Base hit requires a 2nd LLM pass, return it immediately (saves 50% latency!).
        3. Otherwise fall back to full ChatEngine (RAG + multi-turn memory + dedicated DeepSeek/LLM).
        """
        rules = self.db.list_rules()
        hit = match_keyword_rule(incoming, rules, chat_name=snap.chat_title, sender=sender)
        if hit:
            reply_text, rule_name = hit
            return ReplyResult(
                reply=reply_text,
                source="rule",
                bubbles=split_into_bubbles(
                    reply_text,
                    enabled=cfg.safety.split_long_reply,
                    max_bubbles=cfg.safety.split_max_bubbles,
                ),
                matched_rule=rule_name,
            )

        use_single_pass = (
            cfg.ai.single_pass_vision_reply
            and not cfg.ai.use_separate_chat_model
            and bool(snap.suggested_reply.strip())
        )
        if use_single_pass:
            rag_hits = (
                retrieve_knowledge(incoming, self.db.list_knowledge(), top_k=cfg.ai.rag_top_k)
                if cfg.ai.enable_knowledge_rag
                else []
            )
            if not rag_hits:
                return ReplyResult(
                    reply=snap.suggested_reply,
                    source="vision_single_pass",
                    bubbles=split_into_bubbles(
                        snap.suggested_reply,
                        enabled=cfg.safety.split_long_reply,
                        max_bubbles=cfg.safety.split_max_bubbles,
                    ),
                    model_used=cfg.ai.vision.model,
                )

        return await self.chat_engine.generate_reply(
            chat_name=snap.chat_title,
            sender=sender,
            incoming_text=incoming,
            is_group=snap.is_group,
            cfg=cfg,
            allow_demo_fallback=(cfg.screen.source_mode == "simulator"),
        )

    async def inspect_once(self, *, draft_reply: bool = True, send_if_allowed: bool = False) -> dict[str, Any]:
        """One-shot manual capture/UIA read + parse + optional AI reply draft/send for instant verification."""
        async with self._action_lock:
            t_start = time.perf_counter()
            cfg = self.config_mgr.get()

            if cfg.screen.source_mode == "wechat_uia":
                win, snap, unread, health = await asyncio.to_thread(
                    read_wechat_via_uia, cfg.screen.target_processes
                )
                with self._frame_lock:
                    self._latest_snapshot = snap
                    self._latest_uia_health = health
                    self._latest_uia_unread = unread
                result: dict[str, Any] = {
                    "snapshot": snap.to_dict(),
                    "unread_dots": [u.to_dict() for u in unread],
                    "uia_health": health.to_dict(),
                    "guard": None,
                    "draft": None,
                    "sent": False,
                    "latency_ms": 0,
                }
                if draft_reply and snap.last_bubble_side == "left" and snap.merged_incoming_text:
                    contact = self.db.get_contact(snap.chat_title)
                    guard = self.safety.check_incoming(
                        snap.chat_title,
                        snap.last_incoming_sender,
                        snap.merged_incoming_text,
                        snap.is_group,
                        cfg.safety,
                        cfg.ai,
                        contact,
                        skip_dedup=True,
                    )
                    result["guard"] = {"allowed": guard.allowed, "reason": guard.reason}
                    if guard.allowed or not send_if_allowed:
                        reply_res = await self.chat_engine.generate_reply(
                            chat_name=snap.chat_title,
                            sender=snap.last_incoming_sender,
                            incoming_text=snap.merged_incoming_text,
                            is_group=snap.is_group,
                            cfg=cfg,
                            allow_demo_fallback=False,
                        )
                        result["draft"] = {
                            "reply": reply_res.reply,
                            "source": reply_res.source,
                            "bubbles": reply_res.bubbles,
                            "matched_rule": reply_res.matched_rule,
                            "rag_hits": reply_res.rag_hits,
                            "model_used": reply_res.model_used,
                        }
                        if send_if_allowed and guard.allowed and not cfg.safety.dry_run:
                            for b in reply_res.bubbles:
                                await asyncio.to_thread(
                                    send_text_via_uia,
                                    b,
                                    win,
                                    cfg.screen.roi,
                                    send_hotkey=cfg.screen.send_hotkey,
                                    focus_before_send=cfg.screen.focus_window_before_send,
                                    corner_failsafe=cfg.screen.corner_failsafe,
                                )
                                self.safety.record_bot_reply(snap.chat_title, b)
                            result["sent"] = True
                elapsed = int((time.perf_counter() - t_start) * 1000)
                self._last_reply_latency_ms = elapsed
                result["latency_ms"] = elapsed
                return result

            frame = await asyncio.to_thread(capture_wechat_screen, cfg.screen, self.mock_screen)
            dots = await asyncio.to_thread(
                detect_unread_red_dots,
                frame.image,
                cfg.screen.roi.session_list,
                cfg.screen.red_dot_min_pixels,
            )
            with self._frame_lock:
                self._latest_frame = frame
                self._latest_unread_dots = dots
                self._frames_captured += 1

            want_single_pass = draft_reply and cfg.ai.single_pass_vision_reply and not cfg.ai.use_separate_chat_model
            snap = await self.vision_parser.parse_screenshot(
                frame.image,
                cfg,
                mock_screen=self.mock_screen,
                single_pass_reply=want_single_pass,
            )
            self._vision_calls += 1
            with self._frame_lock:
                self._latest_snapshot = snap

            result: dict[str, Any] = {
                "snapshot": snap.to_dict(),
                "unread_dots": [d.to_dict() for d in dots],
                "guard": None,
                "draft": None,
                "sent": False,
                "latency_ms": 0,
            }

            if draft_reply and snap.last_bubble_side == "left" and snap.merged_incoming_text:
                contact = self.db.get_contact(snap.chat_title)
                guard = self.safety.check_incoming(
                    snap.chat_title,
                    snap.last_incoming_sender,
                    snap.merged_incoming_text,
                    snap.is_group,
                    cfg.safety,
                    cfg.ai,
                    contact,
                    skip_dedup=True,
                )
                result["guard"] = {"allowed": guard.allowed, "reason": guard.reason}
                if guard.allowed or not send_if_allowed:
                    reply_res = await self._resolve_reply(
                        snap, snap.merged_incoming_text, snap.last_incoming_sender, contact, cfg
                    )
                    result["draft"] = {
                        "reply": reply_res.reply,
                        "source": reply_res.source,
                        "bubbles": reply_res.bubbles,
                        "matched_rule": reply_res.matched_rule,
                        "rag_hits": reply_res.rag_hits,
                        "model_used": reply_res.model_used,
                    }
                    if send_if_allowed and guard.allowed and not cfg.safety.dry_run:
                        await self._deliver_bubbles(frame, snap.chat_title, reply_res.bubbles, cfg)
                        result["sent"] = True
            elapsed = int((time.perf_counter() - t_start) * 1000)
            self._last_reply_latency_ms = elapsed
            result["latency_ms"] = elapsed
            return result

    async def send_manual_or_scheduled(
        self,
        chat_name: str,
        message: str,
        *,
        source: str = "manual",
        use_search_if_needed: bool = True,
    ) -> dict[str, Any]:
        """Send a proactive message (manual button or scheduler) safely respecting dry_run."""
        async with self._action_lock:
            cfg = self.config_mgr.get()
            if cfg.safety.dry_run:
                self.db.add_message(
                    chat_name, "我", "assistant", message, source=source, reply_source="dry_run", dry_run=True
                )
                self._log("info", "dry_run", f"[演练模式未实际发送] 目标「{chat_name}」: {message}", chat_name)
                return {"sent": False, "dry_run": True, "message": message}

            if cfg.screen.source_mode == "simulator":
                self.mock_screen.switch_chat(chat_name)
                self.mock_screen.send_outgoing(message, chat_name=chat_name)
            elif cfg.screen.source_mode == "wechat_uia":
                from app.screen.win32_capture import find_primary_wechat_window

                win = find_primary_wechat_window(cfg.screen.target_processes)
                if win is None:
                    raise RuntimeError("未找到微信主窗口，无法发送消息")
                if use_search_if_needed:
                    await asyncio.to_thread(
                        search_and_open_chat,
                        win.bbox,
                        cfg.screen.roi,
                        chat_name,
                        hwnd=win.hwnd,
                        focus_before_send=cfg.screen.focus_window_before_send,
                        corner_failsafe=cfg.screen.corner_failsafe,
                    )
                await asyncio.to_thread(
                    send_text_via_uia,
                    message,
                    win,
                    cfg.screen.roi,
                    send_hotkey=cfg.screen.send_hotkey,
                    focus_before_send=cfg.screen.focus_window_before_send,
                    corner_failsafe=cfg.screen.corner_failsafe,
                )
            else:
                frame = await asyncio.to_thread(capture_wechat_screen, cfg.screen, self.mock_screen)
                if use_search_if_needed:
                    await asyncio.to_thread(
                        search_and_open_chat,
                        frame.bbox,
                        cfg.screen.roi,
                        chat_name,
                        hwnd=frame.hwnd,
                        focus_before_send=cfg.screen.focus_window_before_send,
                        corner_failsafe=cfg.screen.corner_failsafe,
                    )
                    frame = await asyncio.to_thread(capture_wechat_screen, cfg.screen, self.mock_screen)
                await asyncio.to_thread(
                    send_text_to_active_wechat,
                    frame.bbox,
                    cfg.screen.roi,
                    message,
                    hwnd=frame.hwnd,
                    send_hotkey=cfg.screen.send_hotkey,
                    focus_before_send=cfg.screen.focus_window_before_send,
                    corner_failsafe=cfg.screen.corner_failsafe,
                )

            self.safety.record_bot_reply(chat_name, message)
            rec = self.db.add_message(chat_name, "我", "assistant", message, source=source, reply_source=source)
            self.events.publish("message", rec)
            self._log("info", "send", f"已发送({source})到「{chat_name}」: {message[:80]}", chat_name)
            await self._refresh_baseline_after_send(cfg)
            return {"sent": True, "dry_run": False, "message": message}

    async def _deliver_bubbles(
        self,
        frame: CapturedFrame,
        chat_name: str,
        bubbles: list[str],
        cfg: AppConfig,
    ) -> None:
        for idx, bubble in enumerate(bubbles):
            if idx > 0:
                await asyncio.sleep(cfg.safety.split_pause_sec)
            if cfg.screen.source_mode == "simulator":
                self.mock_screen.send_outgoing(bubble, chat_name=chat_name)
            else:
                await asyncio.to_thread(
                    send_text_to_active_wechat,
                    frame.bbox,
                    cfg.screen.roi,
                    bubble,
                    hwnd=frame.hwnd,
                    send_hotkey=cfg.screen.send_hotkey,
                    focus_before_send=cfg.screen.focus_window_before_send,
                    corner_failsafe=cfg.screen.corner_failsafe,
                )
            self.safety.record_bot_reply(chat_name, bubble)
        await self._refresh_baseline_after_send(cfg)

    async def _refresh_baseline_after_send(self, cfg: AppConfig) -> None:
        """Recapture chat area quickly after sending so our own newly rendered green bubble won't re-trigger diff."""
        await asyncio.sleep(0.18)
        try:
            fresh = await asyncio.to_thread(capture_wechat_screen, cfg.screen, self.mock_screen)
            self._baseline_chat_crop = crop_normalized_roi(fresh.image, cfg.screen.roi.chat_messages)
            with self._frame_lock:
                self._latest_frame = fresh
                self._latest_diff = 0.0
        except Exception:
            pass

    async def _process_active_chat(self, frame: CapturedFrame, cfg: AppConfig) -> None:
        """Run fast Vision parse (single-pass when enabled) on the active chat pane and reply if allowed."""
        t_start = time.perf_counter()
        want_single_pass = cfg.ai.single_pass_vision_reply and not cfg.ai.use_separate_chat_model
        self._set_state("⚡ 视觉单次直出识别中..." if want_single_pass else "正在调用视觉模型读取截图...")
        self.events.publish("status", {"state_label": self._state_label})

        snap = await self.vision_parser.parse_screenshot(
            frame.image,
            cfg,
            mock_screen=self.mock_screen,
            single_pass_reply=want_single_pass,
        )
        self._vision_calls += 1
        with self._frame_lock:
            self._latest_snapshot = snap

        self.events.publish("snapshot", snap.to_dict())

        if not snap.chat_title:
            self._log("warn", "vision", "截图中未识别到有效聊天标题，已跳过")
            return
        self._last_verified_chat_title = snap.chat_title

        # Case 1: Latest bubble is on the RIGHT (self)
        if snap.last_bubble_side == "right":
            last_b = snap.last_non_center_bubble
            if not last_b:
                return
            # Always ignore bot's own recently sent replies (zero infinite self-loop!)
            if self.safety.is_bot_echo(snap.chat_title, last_b.text):
                return
            if not cfg.safety.reply_to_self_messages:
                if self.safety.observe_self_bubble(snap.chat_title, last_b.text, cfg.safety):
                    self._log(
                        "info",
                        "takeover",
                        f"检测到你在「{snap.chat_title}」亲自回复了消息，已自动暂停此会话托管 {cfg.safety.human_takeover_pause_min} 分钟",
                        snap.chat_title,
                    )
                return
            # Self-banter mode ON: user manually typed a message -> reply back to the user!
            incoming = last_b.text
            sender = "主人"
        elif snap.last_bubble_side == "left":
            # Filter out any earlier bot-sent echo bubble that a small VLM may have mislabeled as 'left'
            non_echo = [
                b for b in snap.trailing_incoming_bubbles if not self.safety.is_bot_echo(snap.chat_title, b.text)
            ]
            if not non_echo:
                return
            incoming = (
                "\n".join(f"{b.sender}: {b.text}" for b in non_echo)
                if snap.is_group and len({b.sender for b in non_echo}) > 1
                else "\n".join(b.text for b in non_echo)
            )
            sender = non_echo[-1].sender or snap.chat_title
        else:
            return

        contact = self.db.get_contact(snap.chat_title)
        guard = self.safety.check_incoming(
            snap.chat_title,
            sender,
            incoming,
            snap.is_group,
            cfg.safety,
            cfg.ai,
            contact,
        )
        if not guard.allowed:
            self._log("info", "guard", f"跳过回复「{snap.chat_title}」：{guard.reason}", snap.chat_title)
            self.safety.mark_processed(snap.chat_title, sender, incoming)
            return

        # Save incoming message (reset proactive silence streak whenever a real friend speaks!)
        self._proactive_streak = 0
        self._last_proactive_ts = time.time()
        in_rec = self.db.add_message(
            snap.chat_title,
            sender,
            "user",
            incoming,
            source=cfg.screen.source_mode,
            is_group=snap.is_group,
        )
        self.events.publish("message", in_rec)
        self.safety.mark_processed(snap.chat_title, sender, incoming)

        # Resolve reply (0ms if rule matched or single-pass Vision already drafted it!)
        self._set_state(f"正在准备「{snap.chat_title}」的回复...")
        reply_res = await self._resolve_reply(snap, incoming, sender, contact, cfg)

        out_guard = self.safety.check_outgoing_reply(reply_res.reply, cfg.safety)
        if not out_guard.allowed:
            self._log("warn", "guard", f"拦截发送给「{snap.chat_title}」：{out_guard.reason}", snap.chat_title)
            return

        # Dry-run safety mode: preview drafted reply without clicking or sending
        if cfg.safety.dry_run:
            self._last_reply_latency_ms = int((time.perf_counter() - t_start) * 1000)
            dry_rec = self.db.add_message(
                snap.chat_title,
                "我(演练草稿)",
                "assistant",
                reply_res.reply,
                source=cfg.screen.source_mode,
                reply_source=f"dry_run:{reply_res.source}",
                is_group=snap.is_group,
                dry_run=True,
            )
            self.events.publish("message", dry_rec)
            self._log(
                "info",
                "dry_run",
                f"[演练模式 {self._last_reply_latency_ms}ms] 「{snap.chat_title}」建议回复：{reply_res.reply}",
                snap.chat_title,
            )
            return

        # Optional human-like delay before typing/sending
        delay = random.uniform(
            min(cfg.safety.min_delay_sec, cfg.safety.max_delay_sec),
            max(cfg.safety.min_delay_sec, cfg.safety.max_delay_sec),
        )
        if delay > 0.05:
            self._set_state(f"拟人延迟 {delay:.1f}s 后发送给「{snap.chat_title}」...")
            await asyncio.sleep(delay)

        # User mouse/keyboard idle guard (never steal cursor while human is actively using PC)
        if cfg.screen.source_mode != "simulator" and cfg.screen.user_idle_guard_sec > 0:
            idle = get_user_idle_seconds()
            waited = 0.0
            while idle < cfg.screen.user_idle_guard_sec and waited < 8.0:
                self._set_state(f"检测到你正在操作键鼠，礼让等待中 ({idle:.1f}s)...")
                await asyncio.sleep(0.35)
                waited += 0.35
                idle = get_user_idle_seconds()
            if idle < cfg.screen.user_idle_guard_sec:
                self._log("warn", "idle_guard", f"你正在持续操作电脑，已暂缓向「{snap.chat_title}」自动发送", snap.chat_title)
                return

        if cfg.screen.save_debug_frames:
            try:
                SCREENSHOT_DIR.mkdir(parents=True, exist_ok=True)
                ts_tag = datetime.now().strftime("%Y%m%d_%H%M%S")
                frame.image.save(SCREENSHOT_DIR / f"reply_{ts_tag}.jpg", quality=80)
            except Exception:
                pass

        await self._deliver_bubbles(frame, snap.chat_title, reply_res.bubbles, cfg)
        self._last_reply_latency_ms = int((time.perf_counter() - t_start) * 1000)
        out_rec = self.db.add_message(
            snap.chat_title,
            "我",
            "assistant",
            reply_res.reply,
            source=cfg.screen.source_mode,
            reply_source=reply_res.source,
            is_group=snap.is_group,
        )
        self.events.publish("message", out_rec)
        self._log(
            "info",
            "reply",
            f"已极速回复「{snap.chat_title}」({reply_res.source}, {self._last_reply_latency_ms}ms): {reply_res.reply[:90]}",
            snap.chat_title,
        )

    async def _try_click_unread_dot(self, frame: CapturedFrame, dots: list[UnreadDot], cfg: AppConfig) -> bool:
        """Click the topmost unread red-badge session row (with cooldown to prevent click loops)."""
        now = time.time()
        chosen: UnreadDot | None = None
        for d in dots:
            bucket = d.badge_y // 48
            if now - self._dot_click_cooldown.get(bucket, 0.0) >= 25.0:
                chosen = d
                self._dot_click_cooldown[bucket] = now
                break
        if chosen is None:
            return False

        if cfg.screen.source_mode == "simulator":
            opened = self.mock_screen.click_relative(chosen.click_x, chosen.click_y)
            self._log("info", "unread", f"检测到左侧未读红点，已自动切入仿真会话「{opened or '未知'}」")
            return True

        # On real Windows, NEVER move user's mouse in dry_run mode
        if cfg.safety.dry_run:
            self._log(
                "info",
                "unread",
                f"检测到左侧会话列表有 {len(dots)} 个未读红点（当前为演练模式，不自动移动鼠标点击）",
            )
            return False

        if cfg.screen.user_idle_guard_sec > 0 and get_user_idle_seconds() < cfg.screen.user_idle_guard_sec:
            self._set_state("发现未读红点，等你停止操作键鼠后自动切入...")
            return False

        self._set_state(f"发现未读红点，自动点击切入会话 ({chosen.click_x}, {chosen.click_y})...")
        await asyncio.to_thread(
            click_window_point,
            frame.bbox,
            chosen.click_x,
            chosen.click_y,
            hwnd=frame.hwnd,
            focus_before_click=cfg.screen.focus_window_before_send,
            corner_failsafe=cfg.screen.corner_failsafe,
        )
        self._log("info", "unread", f"检测到左侧未读红点，已点击坐标 ({chosen.click_x}, {chosen.click_y}) 切换会话")
        await asyncio.sleep(0.22)
        return True

    async def _process_uia_snapshot(
        self, win: Any, snap: ChatScreenSnapshot, cfg: AppConfig
    ) -> None:
        """Process a UIA-extracted chat snapshot using fast text LLM (0 screenshots, 0 vision tokens!)."""
        t_start = time.perf_counter()
        self.events.publish("snapshot", snap.to_dict())

        if not snap.chat_title:
            return
        if snap.last_bubble_side == "right":
            last_b = snap.last_non_center_bubble
            if last_b and self.safety.observe_self_bubble(snap.chat_title, last_b.text, cfg.safety):
                self._log(
                    "info",
                    "takeover",
                    f"检测到你在「{snap.chat_title}」亲自回复了消息，已自动暂停托管 {cfg.safety.human_takeover_pause_min} 分钟",
                    snap.chat_title,
                )
            return

        if snap.last_bubble_side != "left":
            return
        # Filter out any earlier bot-sent echo bubble that a small VLM may have mislabeled as 'left'
        non_echo = [
            b for b in snap.trailing_incoming_bubbles if not self.safety.is_bot_echo(snap.chat_title, b.text)
        ]
        if not non_echo:
            return
        incoming = (
            "\n".join(f"{b.sender}: {b.text}" for b in non_echo)
            if snap.is_group and len({b.sender for b in non_echo}) > 1
            else "\n".join(b.text for b in non_echo)
        )
        sender = non_echo[-1].sender or snap.chat_title

        contact = self.db.get_contact(snap.chat_title)
        guard = self.safety.check_incoming(
            snap.chat_title, sender, incoming, snap.is_group, cfg.safety, cfg.ai, contact
        )
        if not guard.allowed:
            self._log("info", "guard", f"跳过回复「{snap.chat_title}」：{guard.reason}", snap.chat_title)
            self.safety.mark_processed(snap.chat_title, sender, incoming)
            return

        in_rec = self.db.add_message(
            snap.chat_title, sender, "user", incoming, source="wechat_uia", is_group=snap.is_group
        )
        self.events.publish("message", in_rec)
        self.safety.mark_processed(snap.chat_title, sender, incoming)

        self._set_state(f"⚡ UIA 直读：正在为「{snap.chat_title}」极速生成回复...")
        reply_res = await self.chat_engine.generate_reply(
            chat_name=snap.chat_title,
            sender=sender,
            incoming_text=incoming,
            is_group=snap.is_group,
            cfg=cfg,
            allow_demo_fallback=False,
        )
        out_guard = self.safety.check_outgoing_reply(reply_res.reply, cfg.safety)
        if not out_guard.allowed:
            self._log("warn", "guard", f"拦截发送给「{snap.chat_title}」：{out_guard.reason}", snap.chat_title)
            return

        if cfg.safety.dry_run:
            self._last_reply_latency_ms = int((time.perf_counter() - t_start) * 1000)
            dry_rec = self.db.add_message(
                snap.chat_title,
                "我(演练草稿)",
                "assistant",
                reply_res.reply,
                source="wechat_uia",
                reply_source=f"dry_run:{reply_res.source}",
                is_group=snap.is_group,
                dry_run=True,
            )
            self.events.publish("message", dry_rec)
            self._log(
                "info",
                "dry_run",
                f"[UIA演练 {self._last_reply_latency_ms}ms] 「{snap.chat_title}」建议回复：{reply_res.reply}",
                snap.chat_title,
            )
            return

        delay = random.uniform(
            min(cfg.safety.min_delay_sec, cfg.safety.max_delay_sec),
            max(cfg.safety.min_delay_sec, cfg.safety.max_delay_sec),
        )
        if delay > 0.05:
            await asyncio.sleep(delay)

        if cfg.screen.user_idle_guard_sec > 0:
            idle = get_user_idle_seconds()
            waited = 0.0
            while idle < cfg.screen.user_idle_guard_sec and waited < 8.0:
                await asyncio.sleep(0.35)
                waited += 0.35
                idle = get_user_idle_seconds()
            if idle < cfg.screen.user_idle_guard_sec:
                self._log("warn", "idle_guard", f"你正在操作电脑，已暂缓向「{snap.chat_title}」自动发送", snap.chat_title)
                return

        for idx, bubble in enumerate(reply_res.bubbles):
            if idx > 0:
                await asyncio.sleep(cfg.safety.split_pause_sec)
            await asyncio.to_thread(
                send_text_via_uia,
                bubble,
                win,
                cfg.screen.roi,
                send_hotkey=cfg.screen.send_hotkey,
                focus_before_send=cfg.screen.focus_window_before_send,
                corner_failsafe=cfg.screen.corner_failsafe,
            )
            self.safety.record_bot_reply(snap.chat_title, bubble)

        self._last_reply_latency_ms = int((time.perf_counter() - t_start) * 1000)
        out_rec = self.db.add_message(
            snap.chat_title,
            "我",
            "assistant",
            reply_res.reply,
            source="wechat_uia",
            reply_source=reply_res.source,
            is_group=snap.is_group,
        )
        self.events.publish("message", out_rec)
        self._log(
            "info",
            "reply",
            f"⚡ UIA 已秒回「{snap.chat_title}」({reply_res.source}, {self._last_reply_latency_ms}ms): {reply_res.reply[:90]}",
            snap.chat_title,
        )

    async def _monitor_uia_tick(self, cfg: AppConfig) -> None:
        t0 = time.perf_counter()
        win, snap, unread, health = await asyncio.to_thread(
            read_wechat_via_uia, cfg.screen.target_processes
        )
        self._last_capture_ms = int((time.perf_counter() - t0) * 1000)
        with self._frame_lock:
            self._latest_snapshot = snap
            self._latest_uia_health = health
            self._latest_uia_unread = unread
            self._frames_captured += 1
            self._last_error = ""

        sig = f"{snap.chat_title}|{snap.last_bubble_side}|{snap.merged_incoming_text}"
        now = time.time()

        if not self._last_uia_sig:
            self._last_uia_sig = sig
            self._set_state("⚡ UIA 无障碍监听中（演练模式）" if cfg.safety.dry_run else "⚡ UIA 无障碍极速托管中")
            return

        if sig != self._last_uia_sig:
            self._last_uia_sig = sig
            if snap.last_bubble_side == "left" and snap.merged_incoming_text:
                self._pending_change = True
                self._last_change_ts = now
                self._set_state(f"⚡ UIA 捕获新消息，合并防抖 {cfg.safety.debounce_sec:.1f}s...")
            elif snap.last_bubble_side == "right":
                await self._process_uia_snapshot(win, snap, cfg)
            return

        if self._pending_change and (now - self._last_change_ts) >= cfg.safety.debounce_sec:
            self._pending_change = False
            await self._process_uia_snapshot(win, snap, cfg)
            self._set_state("⚡ UIA 无障碍监听中（演练模式）" if cfg.safety.dry_run else "⚡ UIA 无障碍极速托管中")
            return

        # Click unread session from UIA session list if live mode
        if unread and cfg.screen.auto_click_unread and not self._pending_change:
            if cfg.safety.dry_run:
                self._set_state(f"⚡ UIA 发现 {len(unread)} 个未读会话（演练模式不自动点击切换）")
                return
            if cfg.screen.user_idle_guard_sec > 0 and get_user_idle_seconds() < cfg.screen.user_idle_guard_sec:
                return
            for u in unread:
                bucket = u.click_y // 48
                if now - self._dot_click_cooldown.get(bucket, 0.0) < 25.0:
                    continue
                self._dot_click_cooldown[bucket] = now
                from app.screen.win32_input import click_absolute, focus_window

                if cfg.screen.focus_window_before_send:
                    await asyncio.to_thread(focus_window, win.hwnd)
                await asyncio.to_thread(
                    click_absolute, u.click_x, u.click_y, corner_failsafe=cfg.screen.corner_failsafe
                )
                self._log("info", "unread", f"UIA 检测到未读会话「{u.name}」({u.unread_count}条)，已自动切入")
                await asyncio.sleep(0.22)
                win2, snap2, _, _ = await asyncio.to_thread(read_wechat_via_uia, cfg.screen.target_processes)
                self._last_uia_sig = f"{snap2.chat_title}|{snap2.last_bubble_side}|{snap2.merged_incoming_text}"
                await self._process_uia_snapshot(win2, snap2, cfg)
                break
        elif not self._pending_change:
            mode_tag = "演练模式-只看不发" if cfg.safety.dry_run else "极速托管中"
            self._set_state(f"⚡ UIA 无障碍直读中（{mode_tag}，0截屏/0视觉Token）")

    async def _maybe_send_proactive_chat(self, frame: CapturedFrame, cfg: AppConfig) -> bool:
        """
        When proactive_enabled is True, periodically drop a natural, non-repetitive line in the
        configured target chat (e.g. '文件传输助手' or a group name) up to proactive_max_consecutive unanswered turns.
        """
        safety = cfg.safety
        if not safety.proactive_enabled or not safety.proactive_target_chat.strip():
            return False
        if self.safety.is_in_quiet_hours(safety):
            return False
        if self._proactive_streak >= safety.proactive_max_consecutive:
            self._set_state(
                f"主动暖场已连发 {self._proactive_streak} 条，等待群友回复后继续..."
            )
            return False

        now = time.time()
        if self._last_proactive_ts == 0.0:
            # Fire first proactive message promptly (after 3s) once enabled!
            self._last_proactive_ts = now - max(0.0, safety.proactive_interval_sec - 3.0)
            return False
        if (now - self._last_proactive_ts) < safety.proactive_interval_sec:
            remain = int(safety.proactive_interval_sec - (now - self._last_proactive_ts))
            self._set_state(
                f"🔥 持续暖场运行中（目标「{safety.proactive_target_chat}」，{remain}s 后主动发言，已连发 {self._proactive_streak}/{safety.proactive_max_consecutive}）"
            )
            return False

        # Respect user's mouse/keyboard activity
        if cfg.screen.source_mode != "simulator" and cfg.screen.user_idle_guard_sec > 0:
            if get_user_idle_seconds() < cfg.screen.user_idle_guard_sec:
                return False

        target = safety.proactive_target_chat.strip()
        self._last_proactive_ts = now

        # Verify current window is indeed the target chat (fast check if not verified recently)
        cur_title = self._last_verified_chat_title
        if not cur_title or not match_chat_entry(cur_title, target):
            try:
                snap = await self.vision_parser.parse_screenshot(
                    frame.image, cfg, mock_screen=self.mock_screen, single_pass_reply=False
                )
                self._vision_calls += 1
                cur_title = snap.chat_title
                self._last_verified_chat_title = cur_title
            except Exception as e:
                self._log("warn", "proactive", f"主动发言前确认窗口标题失败: {e}")
                return False

        if not match_chat_entry(cur_title, target):
            self._log(
                "info",
                "proactive",
                f"当前微信窗口为「{cur_title or '未知'}」，并非目标群「{target}」，已安全跳过主动发言",
            )
            return False

        t_start = time.perf_counter()
        self._set_state(f"🔥 正在为「{cur_title}」生成一句新的主动发言...")
        angle = random.choice(PROACTIVE_TOPIC_ANGLES)
        recent_self = [
            m["content"]
            for m in self.db.get_chat_history(cur_title, limit=8)
            if m.get("role") == "assistant"
        ][-5:]
        avoid_block = (
            "\n绝对禁止重复或雷同以下刚才已经发过的句子：" + " / ".join(recent_self)
            if recent_self
            else ""
        )
        dynamic_prompt = (
            f"{safety.proactive_prompt}\n"
            f"本次请换个新方向：{angle}。只输出1句简短自然的中文口语微信（10~28字），绝不重复之前的词。{avoid_block}"
        )
        try:
            # Boost creativity slightly for varied proactive chatter
            proactive_cfg = cfg.model_copy(deep=True)
            proactive_cfg.ai.vision.temperature = max(0.88, proactive_cfg.ai.vision.temperature)
            proactive_cfg.ai.chat.temperature = max(0.88, proactive_cfg.ai.chat.temperature)
            reply_res = await self.chat_engine.generate_reply(
                chat_name=cur_title,
                sender="系统暖场提示",
                incoming_text=dynamic_prompt,
                is_group=True,
                cfg=proactive_cfg,
                allow_demo_fallback=(cfg.screen.source_mode == "simulator"),
            )
        except Exception as e:
            self._log("error", "proactive", f"生成主动发言失败: {e}", cur_title)
            return False

        text = (reply_res.reply or "").strip()
        out_guard = self.safety.check_outgoing_reply(text, safety)
        if not out_guard.allowed or self.safety.is_bot_echo(cur_title, text):
            self._log("info", "proactive", f"跳过重复或受限的主动发言: {text[:40]}", cur_title)
            return False

        if safety.dry_run:
            self._proactive_streak += 1
            rec = self.db.add_message(
                cur_title, "我(暖场演练)", "assistant", text, source="proactive", reply_source="dry_run", dry_run=True
            )
            self.events.publish("message", rec)
            self._log("info", "dry_run", f"[暖场演练未发] 「{cur_title}」: {text}", cur_title)
            return True

        await self._deliver_bubbles(frame, cur_title, [text], cfg)
        self._proactive_streak += 1
        self._last_reply_latency_ms = int((time.perf_counter() - t_start) * 1000)
        rec = self.db.add_message(
            cur_title, "我", "assistant", text, source="proactive", reply_source=reply_res.source, is_group=True
        )
        self.events.publish("message", rec)
        self._log(
            "info",
            "proactive",
            f"🔥 主动在「{cur_title}」发言 ({self._proactive_streak}/{safety.proactive_max_consecutive}, {self._last_reply_latency_ms}ms): {text}",
            cur_title,
        )
        return True

    async def _monitor_loop(self) -> None:
        while not self._stop_event.is_set():
            cfg = self.config_mgr.get()
            interval = max(0.15, cfg.screen.poll_interval_sec)

            if not cfg.safety.enabled:
                self._pending_change = False
                self._set_state("待机中（总开关未开启）")
                try:
                    await asyncio.wait_for(self._stop_event.wait(), timeout=0.6)
                except asyncio.TimeoutError:
                    pass
                continue

            try:
                async with self._action_lock:
                    if cfg.screen.source_mode == "wechat_uia":
                        await self._monitor_uia_tick(cfg)
                    else:
                        t_cap = time.perf_counter()
                        frame = await asyncio.to_thread(capture_wechat_screen, cfg.screen, self.mock_screen)
                        self._last_capture_ms = int((time.perf_counter() - t_cap) * 1000)
                        chat_crop = crop_normalized_roi(frame.image, cfg.screen.roi.chat_messages)
                        diff = await asyncio.to_thread(compute_image_diff, self._baseline_chat_crop, chat_crop)
                        dots = await asyncio.to_thread(
                            detect_unread_red_dots,
                            frame.image,
                            cfg.screen.roi.session_list,
                            cfg.screen.red_dot_min_pixels,
                        )
                        hint = await asyncio.to_thread(
                            detect_bottom_bubble_side_hint, frame.image, cfg.screen.roi.chat_messages
                        )

                        with self._frame_lock:
                            self._latest_frame = frame
                            self._latest_diff = diff
                            self._latest_unread_dots = dots
                            self._latest_bottom_hint = hint
                            self._frames_captured += 1
                            self._last_error = ""

                        now = time.time()
                        max_wait = cfg.safety.debounce_sec + 1.5
                        in_anim_cooldown = now < self._anim_cooldown_until

                        if self._baseline_chat_crop is None:
                            self._baseline_chat_crop = chat_crop
                            self._set_state(
                                "监听中（演练模式-只看不发）" if cfg.safety.dry_run else "监听中（自动托管运行中）"
                            )
                        elif diff >= cfg.screen.diff_threshold and not in_anim_cooldown:
                            self._baseline_chat_crop = chat_crop
                            if not self._pending_change:
                                self._first_change_ts = now
                            self._pending_change = True
                            self._last_change_ts = now
                            # If an animated sticker keeps changing pixels continuously, fire once max_wait is reached!
                            if (now - self._first_change_ts) >= max_wait:
                                self._pending_change = False
                                self._anim_cooldown_until = now + 4.0
                                if hint == "right_green" and not cfg.safety.reply_to_self_messages:
                                    self._set_state("检测到动图或我方消息（已防抖冷却）")
                                else:
                                    await self._process_active_chat(frame, cfg)
                            else:
                                self._set_state(
                                    f"检测到聊天画面变化 (Δ={diff:.1f})，等待 {cfg.safety.debounce_sec:.1f}s 合并连发消息..."
                                )
                        elif self._pending_change and (
                            (now - self._last_change_ts) >= cfg.safety.debounce_sec
                            or (now - self._first_change_ts) >= max_wait
                        ):
                            self._pending_change = False
                            if hint == "right_green" and not cfg.safety.reply_to_self_messages:
                                self._set_state("检测到我方新消息（0 Token 跳过自回复）")
                            else:
                                await self._process_active_chat(frame, cfg)
                                self._set_state(
                                    "监听中（演练模式-只看不发）" if cfg.safety.dry_run else "监听中（自动托管运行中）"
                                )
                        elif dots and cfg.screen.auto_click_unread and not self._pending_change:
                            clicked = await self._try_click_unread_dot(frame, dots, cfg)
                            if clicked:
                                fresh = await asyncio.to_thread(capture_wechat_screen, cfg.screen, self.mock_screen)
                                self._baseline_chat_crop = crop_normalized_roi(
                                    fresh.image, cfg.screen.roi.chat_messages
                                )
                                with self._frame_lock:
                                    self._latest_frame = fresh
                                await self._process_active_chat(fresh, cfg)
                        else:
                            if not self._pending_change:
                                if in_anim_cooldown:
                                    self._baseline_chat_crop = chat_crop
                                sent_proactive = await self._maybe_send_proactive_chat(frame, cfg)
                                if not sent_proactive and not cfg.safety.proactive_enabled:
                                    mode_tag = "演练模式-只看不发" if cfg.safety.dry_run else "自动托管运行中"
                                    self._set_state(f"实时截屏监听中（{mode_tag}，当前画面静止 0 Token 消耗）")

            except FailsafeTriggeredError as fs_err:
                self.config_mgr.update({"safety": {"enabled": False}})
                self._set_state("紧急熔断已触发！自动托管已关闭", str(fs_err))
                self._log("error", "failsafe", str(fs_err))
                self.events.publish("failsafe", {"error": str(fs_err)})
            except asyncio.CancelledError:
                raise
            except Exception as e:
                self._set_state("截屏/识别异常，正在自动重试...", str(e))
                self._log("error", "runner", str(e))

            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=interval)
            except asyncio.TimeoutError:
                pass

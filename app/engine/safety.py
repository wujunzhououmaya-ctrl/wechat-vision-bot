"""Safety guards: access control, echo suppression, deduplication, rate limits, quiet hours, human takeover."""

from __future__ import annotations

import hashlib
import re
import threading
import time
from collections import defaultdict, deque
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from app.config import AIConfig, SafetyConfig


def normalize_text(text: str) -> str:
    """Normalize text for reliable echo & deduplication matching."""
    return re.sub(r"\s+", " ", (text or "").strip()).lower()


def strip_group_count(title: str) -> str:
    """Normalize WeChat group titles like '好友群 (5)' or '好友群（5）' -> '好友群'."""
    t = re.sub(r"\s+", " ", (title or "").strip())
    return re.sub(r"\s*[(\（]\s*\d+\s*[)\）]\s*$", "", t).strip()


def match_chat_entry(chat_name: str, entry: str) -> bool:
    """Match a WeChat chat title against a whitelist/blacklist entry (ignores trailing '(N)' & supports '*' wildcard)."""
    cand = (chat_name or "").strip()
    pat = (entry or "").strip()
    if not cand or not pat:
        return False
    cand_base = strip_group_count(cand)
    pat_base = strip_group_count(pat)
    if cand == pat or cand_base == pat_base:
        return True
    if "*" in pat:
        regex = "^" + re.escape(pat).replace(r"\*", ".*") + "$"
        return bool(re.match(regex, cand, re.IGNORECASE) or re.match(regex, cand_base, re.IGNORECASE))
    return False


def match_any_chat_entry(chat_name: str, entries: list[str]) -> bool:
    return any(match_chat_entry(chat_name, e) for e in entries)


@dataclass
class GuardDecision:
    allowed: bool
    reason: str


class SafetyGuard:
    """Thread-safe runtime guardrails protecting the user's personal WeChat account."""

    def __init__(self) -> None:
        self._lock = threading.RLock()
        # chat_name -> deque of timestamps (replies in last 60s)
        self._per_chat_minute: dict[str, deque[float]] = defaultdict(deque)
        # (day_key, count)
        self._daily_day: str = datetime.now().strftime("%Y-%m-%d")
        self._daily_count: int = 0
        # Recent messages sent by the bot: chat_name -> deque[(norm_text, ts)]
        self._sent_echoes: dict[str, deque[tuple[str, float]]] = defaultdict(deque)
        # Processed incoming message fingerprints: chat_name -> deque[(fp, ts)]
        self._processed_fps: dict[str, deque[tuple[str, float]]] = defaultdict(deque)
        # Last known self-bubble text per chat to detect manual human intervention
        self._last_seen_self_bubble: dict[str, str] = {}
        # Human takeover pause expiry timestamp per chat
        self._paused_until: dict[str, float] = {}

    def _today_key(self) -> str:
        return datetime.now().strftime("%Y-%m-%d")

    def _prune_locked(self, now: float) -> None:
        today = self._today_key()
        if today != self._daily_day:
            self._daily_day = today
            self._daily_count = 0

        for dq in self._per_chat_minute.values():
            while dq and now - dq[0] > 60.0:
                dq.popleft()
        for dq in self._sent_echoes.values():
            while dq and now - dq[0][1] > 600.0:
                dq.popleft()
        for dq in self._processed_fps.values():
            while dq and now - dq[0][1] > 1800.0:
                dq.popleft()

    def record_bot_reply(self, chat_name: str, reply_text: str) -> None:
        now = time.time()
        norm = normalize_text(reply_text)
        with self._lock:
            self._prune_locked(now)
            self._per_chat_minute[chat_name].append(now)
            self._daily_count += 1
            if norm:
                self._sent_echoes[chat_name].append((norm, now))
                self._last_seen_self_bubble[chat_name] = norm

    def is_bot_echo(self, chat_name: str, text: str) -> bool:
        """Check whether a visible bubble matches a reply recently sent by this bot."""
        norm = normalize_text(text)
        if not norm:
            return False
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            for sent_norm, _ in self._sent_echoes.get(chat_name, ()):
                if norm == sent_norm or (len(norm) >= 6 and (norm in sent_norm or sent_norm in norm)):
                    return True
        return False

    def observe_self_bubble(
        self, chat_name: str, self_bubble_text: str, safety: SafetyConfig
    ) -> bool:
        """
        Called when Vision observes a right-side ('self') bubble as the latest message.
        If it is NEW and was NOT sent by our bot, trigger human-takeover pause.
        Returns True if a new manual human reply was detected.
        """
        norm = normalize_text(self_bubble_text)
        if not norm:
            return False
        with self._lock:
            prev = self._last_seen_self_bubble.get(chat_name, "")
            if norm == prev:
                return False
            self._last_seen_self_bubble[chat_name] = norm
            if self.is_bot_echo(chat_name, norm):
                return False
            if safety.human_takeover_pause_min > 0:
                self._paused_until[chat_name] = time.time() + safety.human_takeover_pause_min * 60.0
                return True
        return False

    def pause_chat(self, chat_name: str, minutes: int) -> float:
        until = time.time() + max(0, minutes) * 60.0
        with self._lock:
            if minutes <= 0:
                self._paused_until.pop(chat_name, None)
                return 0.0
            self._paused_until[chat_name] = until
        return until

    def resume_chat(self, chat_name: str) -> None:
        with self._lock:
            self._paused_until.pop(chat_name, None)

    def get_paused_chats(self) -> dict[str, int]:
        now = time.time()
        out: dict[str, int] = {}
        with self._lock:
            expired = [k for k, ts in self._paused_until.items() if ts <= now]
            for k in expired:
                self._paused_until.pop(k, None)
            for k, ts in self._paused_until.items():
                out[k] = max(1, int(ts - now))
        return out

    def make_fingerprint(self, chat_name: str, sender: str, content: str) -> str:
        raw = f"{normalize_text(chat_name)}|{normalize_text(sender)}|{normalize_text(content)}"
        return hashlib.sha1(raw.encode("utf-8")).hexdigest()

    def is_duplicate_incoming(self, chat_name: str, sender: str, content: str) -> bool:
        fp = self.make_fingerprint(chat_name, sender, content)
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            for existing_fp, _ in self._processed_fps.get(chat_name, ()):
                if existing_fp == fp:
                    return True
        return False

    def mark_processed(self, chat_name: str, sender: str, content: str) -> None:
        fp = self.make_fingerprint(chat_name, sender, content)
        now = time.time()
        with self._lock:
            self._prune_locked(now)
            self._processed_fps[chat_name].append((fp, now))

    def is_in_quiet_hours(self, safety: SafetyConfig, now_dt: datetime | None = None) -> bool:
        if not safety.quiet_hours_enabled:
            return False
        now_dt = now_dt or datetime.now()
        try:
            sh, sm = [int(x) for x in safety.quiet_start.split(":")]
            eh, em = [int(x) for x in safety.quiet_end.split(":")]
        except Exception:
            return False
        cur = now_dt.hour * 60 + now_dt.minute
        start = sh * 60 + sm
        end = eh * 60 + em
        if start == end:
            return False
        if start < end:
            return start <= cur < end
        # Wraps midnight (e.g. 23:30 - 07:30)
        return cur >= start or cur < end

    def check_incoming(
        self,
        chat_name: str,
        sender: str,
        content: str,
        is_group: bool,
        safety: SafetyConfig,
        ai_cfg: AIConfig,
        contact_row: dict[str, Any] | None = None,
        *,
        skip_dedup: bool = False,
    ) -> GuardDecision:
        name = (chat_name or "").strip()
        if not name:
            return GuardDecision(False, "未识别出当前会话标题")

        # 1. Contact-specific disable flag
        if contact_row is not None and not bool(contact_row.get("enabled", 1)):
            return GuardDecision(False, f"联系人「{name}」已单独关闭自动回复")

        # 2. Access control list (smart matching ignores trailing '(5)' group counts & supports '*关键词*')
        if safety.access_mode == "whitelist":
            if not match_any_chat_entry(name, safety.whitelist):
                return GuardDecision(False, f"「{name}」不在白名单中（安全模式已拦截）")
        elif safety.access_mode == "blacklist":
            if match_any_chat_entry(name, safety.blacklist):
                return GuardDecision(False, f"「{name}」在黑名单中（已跳过）")

        # 3. Quiet hours
        if self.is_in_quiet_hours(safety):
            return GuardDecision(False, f"当前处于免打扰时段（{safety.quiet_start}-{safety.quiet_end}）")

        # 4. Human takeover pause
        now = time.time()
        with self._lock:
            paused_until = self._paused_until.get(name, 0.0)
            if paused_until > now:
                remain_min = max(1, int((paused_until - now) / 60) + 1)
                return GuardDecision(False, f"人工接管暂停中（约剩余 {remain_min} 分钟）")

        # 5. Group trigger rule
        if is_group:
            req_mention = safety.group_require_mention
            if contact_row is not None and contact_row.get("group_require_mention") is not None:
                req_mention = bool(contact_row["group_require_mention"])
            if req_mention:
                triggered = False
                for nick in ai_cfg.my_nicknames:
                    nick = nick.strip()
                    if nick and (f"@{nick}" in content or f"＠{nick}" in content):
                        triggered = True
                        break
                if not triggered:
                    for kw in safety.group_trigger_keywords:
                        kw = kw.strip()
                        if kw and kw in content:
                            triggered = True
                            break
                if not triggered:
                    return GuardDecision(False, "群聊消息未 @我 且未命中触发关键词")

        # 6. Sensitive keyword filter on incoming message
        for bad in safety.blocked_keywords:
            bad = bad.strip()
            if bad and bad in content:
                return GuardDecision(False, f"消息包含敏感拦截词「{bad}」，已转人工处理")

        # 7. Echo & duplicate check
        if self.is_bot_echo(name, content):
            return GuardDecision(False, "检测到机器人自身历史回复回声，已忽略")
        if not skip_dedup and self.is_duplicate_incoming(name, sender, content):
            return GuardDecision(False, "相同消息已处理过，跳过重复回复")

        # 8. Rate limits
        with self._lock:
            self._prune_locked(now)
            if len(self._per_chat_minute[name]) >= safety.max_replies_per_minute_per_chat:
                return GuardDecision(
                    False,
                    f"「{name}」触发单聊限流（{safety.max_replies_per_minute_per_chat}条/分钟）",
                )
            if self._daily_count >= safety.max_replies_per_day_global:
                return GuardDecision(
                    False, f"已达全局每日安全回复上限（{safety.max_replies_per_day_global}条/天）"
                )

        return GuardDecision(True, "ok")

    def check_outgoing_reply(self, reply: str, safety: SafetyConfig) -> GuardDecision:
        if not (reply or "").strip():
            return GuardDecision(False, "回复内容为空")
        for bad in safety.blocked_keywords:
            bad = bad.strip()
            if bad and bad in reply:
                return GuardDecision(False, f"AI 生成内容包含敏感词「{bad}」，已拦截发送")
        return GuardDecision(True, "ok")

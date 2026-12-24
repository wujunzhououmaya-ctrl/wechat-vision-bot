"""Chat reply orchestrator: keyword rules -> local knowledge RAG -> persona + memory -> LLM."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from app.ai.knowledge import retrieve_knowledge
from app.ai.llm_client import LLMClient, endpoint_ready
from app.config import AppConfig
from app.database import Database


@dataclass
class ReplyResult:
    reply: str
    source: str  # "rule" | "llm" | "demo_fallback" | "fallback"
    bubbles: list[str] = field(default_factory=list)
    matched_rule: str = ""
    rag_hits: list[dict[str, Any]] = field(default_factory=list)
    model_used: str = ""


def match_keyword_rule(
    text: str,
    rules: list[dict[str, Any]],
    *,
    chat_name: str,
    sender: str,
) -> tuple[str, str] | None:
    """Match enabled keyword rules ordered by priority. Returns (reply, rule_name) or None."""
    msg = (text or "").strip()
    if not msg:
        return None
    for r in rules:
        if not r.get("enabled", 1):
            continue
        pattern = str(r.get("pattern", "")).strip()
        mtype = str(r.get("match_type", "contains"))
        if not pattern:
            continue
        matched = False
        if mtype == "exact":
            matched = msg.lower() == pattern.lower()
        elif mtype == "contains":
            matched = pattern.lower() in msg.lower()
        elif mtype == "regex":
            try:
                matched = re.search(pattern, msg, re.IGNORECASE) is not None
            except re.error:
                matched = False
        if matched:
            reply_tmpl = str(r.get("reply", ""))
            reply = (
                reply_tmpl.replace("{sender}", sender or chat_name)
                .replace("{chat_name}", chat_name)
                .strip()
            )
            if reply:
                return (reply, str(r.get("name", pattern)))
    return None


def split_into_bubbles(reply: str, *, enabled: bool, max_bubbles: int = 3) -> list[str]:
    """Optionally split a multi-sentence reply into short WeChat-like bubbles."""
    clean = (reply or "").strip()
    if not clean:
        return []
    if not enabled or max_bubbles <= 1 or len(clean) <= 18:
        return [clean]

    # Prefer splitting on blank lines / newlines first
    parts = [p.strip() for p in re.split(r"\n+", clean) if p.strip()]
    if len(parts) == 1:
        # Split gently on Chinese/English sentence endings
        raw_sents = re.split(r"(?<=[。！？!?])\s*", clean)
        parts = [s.strip() for s in raw_sents if s.strip()]

    if len(parts) <= 1:
        return [clean]

    # Merge tail into max_bubbles
    if len(parts) > max_bubbles:
        head = parts[: max_bubbles - 1]
        tail = " ".join(parts[max_bubbles - 1 :])
        parts = head + [tail]
    return parts


class ChatEngine:
    """Generates natural personal WeChat replies combining rules, RAG, persona, and memory."""

    def __init__(self, db: Database, llm: LLMClient) -> None:
        self.db = db
        self.llm = llm

    def _active_chat_endpoint(self, cfg: AppConfig):
        if cfg.ai.use_separate_chat_model:
            return cfg.ai.chat
        return cfg.ai.vision

    async def generate_reply(
        self,
        *,
        chat_name: str,
        sender: str,
        incoming_text: str,
        is_group: bool,
        cfg: AppConfig,
        allow_demo_fallback: bool = False,
    ) -> ReplyResult:
        # 1. Tier-1: Quick keyword rules (0 latency, 0 token cost)
        rules = self.db.list_rules()
        hit = match_keyword_rule(incoming_text, rules, chat_name=chat_name, sender=sender)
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

        # 2. Tier-2: Local Knowledge Base RAG
        rag_hits: list[dict[str, Any]] = []
        if cfg.ai.enable_knowledge_rag:
            docs = self.db.list_knowledge()
            rag_hits = retrieve_knowledge(incoming_text, docs, top_k=cfg.ai.rag_top_k)

        # 3. Assemble System Prompt (Global + Contact Persona + Notes + RAG + Time)
        contact = self.db.get_contact(chat_name)
        sys_parts: list[str] = [cfg.ai.system_prompt.strip()]
        if contact and (contact.get("persona") or "").strip():
            sys_parts.append(f"针对「{chat_name}」的专属人设与风格要求：\n{contact['persona'].strip()}")
        if contact and (contact.get("notes") or "").strip():
            sys_parts.append(f"关于此联系人的备注背景：\n{contact['notes'].strip()}")
        if is_group:
            sys_parts.append(
                f"当前正在微信群「{chat_name}」中对话，最新发言人是「{sender}」。请自然回应，不要冗长。"
            )
        else:
            sys_parts.append(f"当前正在与微信好友「{chat_name}」私聊。")

        now_str = datetime.now().strftime("%Y-%m-%d %H:%M (%A)")
        sys_parts.append(f"当前本地时间：{now_str}")

        if rag_hits:
            kb_lines = [
                f"- [{h['title']}] {h['content']}" for h in rag_hits
            ]
            sys_parts.append(
                "以下是本地知识库中检索到的相关参考资料，如果与对方问题相关，请自然融入回答中（不要生硬照搬格式）：\n"
                + "\n".join(kb_lines)
            )

        messages: list[dict[str, Any]] = [{"role": "system", "content": "\n\n".join(sys_parts)}]

        # 4. Multi-turn memory from SQLite
        history = self.db.get_chat_history(chat_name, limit=cfg.ai.history_turns)
        for row in history:
            role = "assistant" if row["role"] == "assistant" else "user"
            content = str(row["content"])
            if role == "user" and is_group and row.get("sender"):
                content = f"[{row['sender']}]: {content}"
            messages.append({"role": role, "content": content})

        user_line = f"[{sender}]: {incoming_text}" if is_group and sender else incoming_text
        messages.append({"role": "user", "content": user_line})

        # 5. Tier-3: LLM call
        endpoint = self._active_chat_endpoint(cfg)
        if not endpoint_ready(endpoint):
            if allow_demo_fallback:
                kb_hint = f"（参考了知识库《{rag_hits[0]['title']}》）" if rag_hits else ""
                demo = f"收到啦「{incoming_text[:28]}」{kb_hint}～目前还没填模型 API Key，这是本地演练自动回复，配置视觉/对话模型 Key 后就能智能聊天啦！"
                return ReplyResult(
                    reply=demo,
                    source="demo_fallback",
                    bubbles=[demo],
                    rag_hits=rag_hits,
                    model_used="local-demo",
                )
            if cfg.ai.fallback_reply.strip():
                fb = cfg.ai.fallback_reply.strip()
                return ReplyResult(reply=fb, source="fallback", bubbles=[fb], rag_hits=rag_hits)
            raise RuntimeError("尚未配置 AI 模型 API Key，请先在「模型配置」中填入 Key（或开启本地 Ollama）")

        reply_text = await self.llm.chat_completion(endpoint, messages)
        # Strip accidental wrapping quotes if an LLM outputs them
        reply_text = reply_text.strip()
        if len(reply_text) >= 2 and reply_text[0] == reply_text[-1] and reply_text[0] in ('"', "“", "'"):
            reply_text = reply_text[1:-1].strip()

        return ReplyResult(
            reply=reply_text,
            source="llm",
            bubbles=split_into_bubbles(
                reply_text,
                enabled=cfg.safety.split_long_reply,
                max_bubbles=cfg.safety.split_max_bubbles,
            ),
            rag_hits=rag_hits,
            model_used=endpoint.model,
        )

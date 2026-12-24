"""SQLite storage for chat history, contacts/personas, rules, knowledge base, and schedules."""

from __future__ import annotations

import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from app.config import DB_PATH


class Database:
    """Thread-safe SQLite store with simple helper methods."""

    def __init__(self, path: Path = DB_PATH) -> None:
        self.path = path
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.executescript(
                """
                PRAGMA journal_mode=WAL;

                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_name TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    role TEXT NOT NULL,            -- 'user' | 'assistant' | 'system'
                    content TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'screen', -- 'screen' | 'simulator' | 'schedule' | 'manual'
                    reply_source TEXT DEFAULT '',  -- 'llm' | 'rule' | 'dry_run' | ''
                    is_group INTEGER NOT NULL DEFAULT 0,
                    dry_run INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_messages_chat_time
                    ON messages(chat_name, created_at DESC);

                CREATE TABLE IF NOT EXISTS contacts (
                    chat_name TEXT PRIMARY KEY,
                    alias TEXT DEFAULT '',
                    is_group INTEGER NOT NULL DEFAULT 0,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    persona TEXT DEFAULT '',
                    notes TEXT DEFAULT '',
                    group_require_mention INTEGER DEFAULT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS rules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    pattern TEXT NOT NULL,
                    match_type TEXT NOT NULL DEFAULT 'contains', -- 'exact' | 'contains' | 'regex'
                    reply TEXT NOT NULL,
                    enabled INTEGER NOT NULL DEFAULT 1,
                    priority INTEGER NOT NULL DEFAULT 10,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS knowledge_docs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    title TEXT NOT NULL,
                    content TEXT NOT NULL,
                    tags TEXT DEFAULT '',
                    enabled INTEGER NOT NULL DEFAULT 1,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS schedules (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    name TEXT NOT NULL,
                    chat_name TEXT NOT NULL,
                    message TEXT NOT NULL,
                    use_ai_rewrite INTEGER NOT NULL DEFAULT 0,
                    send_time TEXT NOT NULL,       -- 'HH:MM' daily
                    enabled INTEGER NOT NULL DEFAULT 1,
                    last_sent_date TEXT DEFAULT '',
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    level TEXT NOT NULL,
                    category TEXT NOT NULL,
                    chat_name TEXT DEFAULT '',
                    detail TEXT NOT NULL,
                    created_at REAL NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_audit_time ON audit_logs(created_at DESC);
                """
            )
            self._conn.commit()
            self._seed_defaults()

    def _seed_defaults(self) -> None:
        # Seed a default contact entry for 文件传输助手 so users can test safely right away
        cur = self._conn.execute("SELECT COUNT(*) AS c FROM contacts")
        if cur.fetchone()["c"] == 0:
            self._conn.execute(
                """
                INSERT INTO contacts (chat_name, alias, is_group, enabled, persona, notes, updated_at)
                VALUES (?, ?, 0, 1, ?, ?, ?)
                """,
                (
                    "文件传输助手",
                    "安全测试专用窗口",
                    "你是一个友好、机智的个人微信测试助手。回复简洁自然，帮助主人测试实时截屏自动回复效果。",
                    "推荐先在文件传输助手里验证截屏识别与自动发送",
                    time.time(),
                ),
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    # ---------- Messages ----------
    def add_message(
        self,
        chat_name: str,
        sender: str,
        role: str,
        content: str,
        *,
        source: str = "screen",
        reply_source: str = "",
        is_group: bool = False,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO messages (chat_name, sender, role, content, source, reply_source, is_group, dry_run, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    chat_name,
                    sender,
                    role,
                    content,
                    source,
                    reply_source,
                    int(is_group),
                    int(dry_run),
                    now,
                ),
            )
            self._conn.commit()
            row_id = cur.lastrowid
        return {
            "id": row_id,
            "chat_name": chat_name,
            "sender": sender,
            "role": role,
            "content": content,
            "source": source,
            "reply_source": reply_source,
            "is_group": is_group,
            "dry_run": dry_run,
            "created_at": now,
        }

    def get_chat_history(self, chat_name: str, limit: int = 20) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                """
                SELECT * FROM messages
                WHERE chat_name = ? AND dry_run = 0
                ORDER BY id DESC LIMIT ?
                """,
                (chat_name, limit),
            ).fetchall()
        return [dict(r) for r in reversed(rows)]

    def get_recent_messages(
        self, limit: int = 100, chat_name: str | None = None
    ) -> list[dict[str, Any]]:
        with self._lock:
            if chat_name:
                rows = self._conn.execute(
                    "SELECT * FROM messages WHERE chat_name = ? ORDER BY id DESC LIMIT ?",
                    (chat_name, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM messages ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        return [dict(r) for r in rows]

    def clear_chat_history(self, chat_name: str) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM messages WHERE chat_name = ?", (chat_name,))
            self._conn.commit()
            return cur.rowcount

    def get_today_stats(self) -> dict[str, int]:
        today_start = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
        with self._lock:
            incoming = self._conn.execute(
                "SELECT COUNT(*) AS c FROM messages WHERE role = 'user' AND created_at >= ?",
                (today_start,),
            ).fetchone()["c"]
            replied = self._conn.execute(
                "SELECT COUNT(*) AS c FROM messages WHERE role = 'assistant' AND dry_run = 0 AND created_at >= ?",
                (today_start,),
            ).fetchone()["c"]
            dry_runs = self._conn.execute(
                "SELECT COUNT(*) AS c FROM messages WHERE role = 'assistant' AND dry_run = 1 AND created_at >= ?",
                (today_start,),
            ).fetchone()["c"]
            active_chats = self._conn.execute(
                "SELECT COUNT(DISTINCT chat_name) AS c FROM messages WHERE created_at >= ?",
                (today_start,),
            ).fetchone()["c"]
        return {
            "today_incoming": incoming,
            "today_replied": replied,
            "today_dry_runs": dry_runs,
            "today_active_chats": active_chats,
        }

    # ---------- Contacts & Personas ----------
    def list_contacts(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM contacts ORDER BY updated_at DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def get_contact(self, chat_name: str) -> dict[str, Any] | None:
        import re

        base_name = re.sub(r"\s*[(\（]\s*\d+\s*[)\）]\s*$", "", (chat_name or "").strip()).strip()
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM contacts WHERE chat_name = ? OR chat_name = ?",
                (chat_name, base_name),
            ).fetchone()
        return dict(row) if row else None

    def upsert_contact(self, data: dict[str, Any]) -> dict[str, Any]:
        chat_name = str(data["chat_name"]).strip()
        if not chat_name:
            raise ValueError("chat_name 不能为空")
        now = time.time()
        grm = data.get("group_require_mention")
        grm_val = None if grm is None else int(bool(grm))
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO contacts (chat_name, alias, is_group, enabled, persona, notes, group_require_mention, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(chat_name) DO UPDATE SET
                    alias=excluded.alias,
                    is_group=excluded.is_group,
                    enabled=excluded.enabled,
                    persona=excluded.persona,
                    notes=excluded.notes,
                    group_require_mention=excluded.group_require_mention,
                    updated_at=excluded.updated_at
                """,
                (
                    chat_name,
                    str(data.get("alias", "")),
                    int(bool(data.get("is_group", False))),
                    int(bool(data.get("enabled", True))),
                    str(data.get("persona", "")),
                    str(data.get("notes", "")),
                    grm_val,
                    now,
                ),
            )
            self._conn.commit()
        return self.get_contact(chat_name) or {}

    def delete_contact(self, chat_name: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM contacts WHERE chat_name = ?", (chat_name,))
            self._conn.commit()
            return cur.rowcount > 0

    # ---------- Rules ----------
    def list_rules(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM rules ORDER BY priority ASC, id ASC"
            ).fetchall()
        return [dict(r) for r in rows]

    def create_rule(self, data: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO rules (name, pattern, match_type, reply, enabled, priority, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    str(data.get("name", "自定义规则")).strip() or "自定义规则",
                    str(data["pattern"]).strip(),
                    str(data.get("match_type", "contains")),
                    str(data["reply"]),
                    int(bool(data.get("enabled", True))),
                    int(data.get("priority", 10)),
                    now,
                ),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM rules WHERE id = ?", (cur.lastrowid,)).fetchone()
        return dict(row)

    def update_rule(self, rule_id: int, data: dict[str, Any]) -> dict[str, Any] | None:
        with self._lock:
            existing = self._conn.execute("SELECT * FROM rules WHERE id = ?", (rule_id,)).fetchone()
            if not existing:
                return None
            ex = dict(existing)
            self._conn.execute(
                """
                UPDATE rules SET name=?, pattern=?, match_type=?, reply=?, enabled=?, priority=?
                WHERE id=?
                """,
                (
                    str(data.get("name", ex["name"])),
                    str(data.get("pattern", ex["pattern"])),
                    str(data.get("match_type", ex["match_type"])),
                    str(data.get("reply", ex["reply"])),
                    int(bool(data.get("enabled", ex["enabled"]))),
                    int(data.get("priority", ex["priority"])),
                    rule_id,
                ),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM rules WHERE id = ?", (rule_id,)).fetchone()
        return dict(row) if row else None

    def delete_rule(self, rule_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM rules WHERE id = ?", (rule_id,))
            self._conn.commit()
            return cur.rowcount > 0

    # ---------- Knowledge Base ----------
    def list_knowledge(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM knowledge_docs ORDER BY updated_at DESC"
            ).fetchall()
        return [dict(r) for r in rows]

    def create_knowledge(self, data: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO knowledge_docs (title, content, tags, enabled, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    str(data["title"]).strip(),
                    str(data["content"]).strip(),
                    str(data.get("tags", "")).strip(),
                    int(bool(data.get("enabled", True))),
                    now,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM knowledge_docs WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
        return dict(row)

    def update_knowledge(self, doc_id: int, data: dict[str, Any]) -> dict[str, Any] | None:
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM knowledge_docs WHERE id = ?", (doc_id,)
            ).fetchone()
            if not existing:
                return None
            ex = dict(existing)
            self._conn.execute(
                """
                UPDATE knowledge_docs SET title=?, content=?, tags=?, enabled=?, updated_at=?
                WHERE id=?
                """,
                (
                    str(data.get("title", ex["title"])),
                    str(data.get("content", ex["content"])),
                    str(data.get("tags", ex["tags"])),
                    int(bool(data.get("enabled", ex["enabled"]))),
                    time.time(),
                    doc_id,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM knowledge_docs WHERE id = ?", (doc_id,)
            ).fetchone()
        return dict(row) if row else None

    def delete_knowledge(self, doc_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM knowledge_docs WHERE id = ?", (doc_id,))
            self._conn.commit()
            return cur.rowcount > 0

    # ---------- Schedules ----------
    def list_schedules(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM schedules ORDER BY send_time ASC").fetchall()
        return [dict(r) for r in rows]

    def create_schedule(self, data: dict[str, Any]) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO schedules (name, chat_name, message, use_ai_rewrite, send_time, enabled, last_sent_date, created_at)
                VALUES (?, ?, ?, ?, ?, ?, '', ?)
                """,
                (
                    str(data.get("name", "定时消息")).strip() or "定时消息",
                    str(data["chat_name"]).strip(),
                    str(data["message"]).strip(),
                    int(bool(data.get("use_ai_rewrite", False))),
                    str(data["send_time"]).strip(),
                    int(bool(data.get("enabled", True))),
                    now,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM schedules WHERE id = ?", (cur.lastrowid,)
            ).fetchone()
        return dict(row)

    def update_schedule(self, sched_id: int, data: dict[str, Any]) -> dict[str, Any] | None:
        with self._lock:
            existing = self._conn.execute(
                "SELECT * FROM schedules WHERE id = ?", (sched_id,)
            ).fetchone()
            if not existing:
                return None
            ex = dict(existing)
            self._conn.execute(
                """
                UPDATE schedules SET name=?, chat_name=?, message=?, use_ai_rewrite=?, send_time=?, enabled=?, last_sent_date=?
                WHERE id=?
                """,
                (
                    str(data.get("name", ex["name"])),
                    str(data.get("chat_name", ex["chat_name"])),
                    str(data.get("message", ex["message"])),
                    int(bool(data.get("use_ai_rewrite", ex["use_ai_rewrite"]))),
                    str(data.get("send_time", ex["send_time"])),
                    int(bool(data.get("enabled", ex["enabled"]))),
                    str(data.get("last_sent_date", ex["last_sent_date"])),
                    sched_id,
                ),
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM schedules WHERE id = ?", (sched_id,)
            ).fetchone()
        return dict(row) if row else None

    def delete_schedule(self, sched_id: int) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM schedules WHERE id = ?", (sched_id,))
            self._conn.commit()
            return cur.rowcount > 0

    # ---------- Audit Logs ----------
    def add_log(self, level: str, category: str, detail: str, chat_name: str = "") -> dict[str, Any]:
        now = time.time()
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO audit_logs (level, category, chat_name, detail, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (level, category, chat_name, detail, now),
            )
            self._conn.commit()
            row_id = cur.lastrowid
        return {
            "id": row_id,
            "level": level,
            "category": category,
            "chat_name": chat_name,
            "detail": detail,
            "created_at": now,
        }

    def list_logs(self, limit: int = 80) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM audit_logs ORDER BY id DESC LIMIT ?", (limit,)
            ).fetchall()
        return [dict(r) for r in rows]

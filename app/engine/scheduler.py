"""Background scheduler for daily proactive WeChat messages."""

from __future__ import annotations

import asyncio
from datetime import datetime

from app.ai.llm_client import LLMClient, endpoint_ready
from app.config import ConfigManager
from app.database import Database
from app.engine.runner import ScreenBotRunner


class ScheduleRunner:
    """Checks daily HH:MM scheduled tasks every 20 seconds and sends via ScreenBotRunner."""

    def __init__(
        self,
        config_mgr: ConfigManager,
        db: Database,
        llm: LLMClient,
        bot_runner: ScreenBotRunner,
    ) -> None:
        self.config_mgr = config_mgr
        self.db = db
        self.llm = llm
        self.bot_runner = bot_runner
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._stop_event.clear()
            self._task = asyncio.create_task(self._loop(), name="wechat-scheduler")

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    async def run_schedule_now(self, sched_id: int) -> dict:
        items = self.db.list_schedules()
        target = next((s for s in items if s["id"] == sched_id), None)
        if not target:
            raise ValueError("未找到指定定时任务")
        return await self._execute_item(target, mark_today=False)

    async def _execute_item(self, item: dict, *, mark_today: bool = True) -> dict:
        cfg = self.config_mgr.get()
        text = str(item["message"]).strip()
        if item.get("use_ai_rewrite"):
            ep = cfg.ai.chat if cfg.ai.use_separate_chat_model else cfg.ai.vision
            if endpoint_ready(ep):
                try:
                    text = await self.llm.chat_completion(
                        ep,
                        messages=[
                            {
                                "role": "system",
                                "content": "请把下面这条定时微信消息稍微自然润色一下，使其像真人随手发的口语微信，保持原意、1~2句话即可。",
                            },
                            {"role": "user", "content": text},
                        ],
                        max_tokens=160,
                    )
                except Exception:
                    pass

        res = await self.bot_runner.send_manual_or_scheduled(
            item["chat_name"], text, source="schedule", use_search_if_needed=True
        )
        if mark_today:
            today = datetime.now().strftime("%Y-%m-%d")
            self.db.update_schedule(item["id"], {"last_sent_date": today})
        return res

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                cfg = self.config_mgr.get()
                if cfg.safety.enabled:
                    now = datetime.now()
                    today = now.strftime("%Y-%m-%d")
                    hhmm = now.strftime("%H:%M")
                    for item in self.db.list_schedules():
                        if not item.get("enabled"):
                            continue
                        if item.get("send_time") == hhmm and item.get("last_sent_date") != today:
                            try:
                                await self._execute_item(item, mark_today=True)
                            except Exception as e:
                                self.db.add_log("error", "schedule", f"定时任务「{item['name']}」执行失败: {e}", item["chat_name"])
            except asyncio.CancelledError:
                raise
            except Exception:
                pass
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=20.0)
            except asyncio.TimeoutError:
                pass

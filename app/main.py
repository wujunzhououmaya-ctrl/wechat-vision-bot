"""Starlette + Uvicorn web server providing REST APIs, SSE stream, live annotated WeChat preview, and Web UI."""

from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from sse_starlette.sse import EventSourceResponse
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Mount, Route
from starlette.staticfiles import StaticFiles

from app.ai.chat_engine import ChatEngine
from app.ai.knowledge import retrieve_knowledge
from app.ai.llm_client import LLMClient
from app.ai.vision_parser import VisionScreenParser
from app.config import (
    CHAT_PROVIDER_PRESETS,
    ROI_PRESETS,
    SPEED_PROFILES,
    VISION_PROVIDER_PRESETS,
    ConfigManager,
    ProviderEndpointConfig,
)
from app.database import Database
from app.engine.runner import EventBus, ScreenBotRunner
from app.engine.safety import SafetyGuard
from app.engine.scheduler import ScheduleRunner
from app.screen.mock_screen import MockWeChatScreen
from app.screen.uia_driver import inspect_uia_health
from app.screen.win32_capture import detect_wechat_environment, enable_dpi_awareness

STATIC_DIR = Path(__file__).resolve().parent / "static"


class AppContext:
    def __init__(
        self,
        config_path: Path | None = None,
        db_path: Path | None = None,
    ) -> None:
        enable_dpi_awareness()
        self.config_mgr = ConfigManager(config_path) if config_path else ConfigManager()
        self.db = Database(db_path) if db_path else Database()
        self.safety = SafetyGuard()
        self.llm = LLMClient()
        self.vision_parser = VisionScreenParser(self.llm)
        self.chat_engine = ChatEngine(self.db, self.llm)
        self.mock_screen = MockWeChatScreen()
        self.events = EventBus()
        self.runner = ScreenBotRunner(
            config_mgr=self.config_mgr,
            db=self.db,
            safety=self.safety,
            vision_parser=self.vision_parser,
            chat_engine=self.chat_engine,
            mock_screen=self.mock_screen,
            events=self.events,
        )
        self.scheduler = ScheduleRunner(
            config_mgr=self.config_mgr,
            db=self.db,
            llm=self.llm,
            bot_runner=self.runner,
        )


def create_app(
    *,
    config_path: Path | None = None,
    db_path: Path | None = None,
    start_background_loops: bool = True,
) -> Starlette:
    ctx = AppContext(config_path=config_path, db_path=db_path)

    @asynccontextmanager
    async def lifespan(_app: Starlette):
        if start_background_loops:
            ctx.runner.start()
            ctx.scheduler.start()
        try:
            yield
        finally:
            await ctx.scheduler.stop()
            await ctx.runner.stop()
            await ctx.llm.aclose()
            ctx.db.close()

    # ---------- Static Index ----------
    async def index(_request: Request) -> Response:
        return FileResponse(STATIC_DIR / "index.html")

    # ---------- Status & Env ----------
    async def api_status(_request: Request) -> JSONResponse:
        return JSONResponse(ctx.runner.get_status())

    async def api_env(_request: Request) -> JSONResponse:
        cfg = ctx.config_mgr.get()
        env_info = await asyncio.to_thread(detect_wechat_environment, cfg.screen.target_processes)
        uia_info = await asyncio.to_thread(inspect_uia_health, cfg.screen.target_processes)
        env_info["uia"] = uia_info.to_dict()
        return JSONResponse(env_info)

    async def api_presets(_request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "vision_providers": VISION_PROVIDER_PRESETS,
                "chat_providers": CHAT_PROVIDER_PRESETS,
                "roi_presets": ROI_PRESETS,
                "speed_profiles": SPEED_PROFILES,
            }
        )

    # ---------- Config ----------
    async def api_get_config(_request: Request) -> JSONResponse:
        return JSONResponse(ctx.config_mgr.to_public_dict())

    async def api_update_config(request: Request) -> JSONResponse:
        try:
            patch = await request.json()
            ctx.config_mgr.update(patch)
            ctx.events.publish("config_updated", {"ok": True})
            return JSONResponse({"ok": True, "config": ctx.config_mgr.to_public_dict()})
        except Exception as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)

    async def api_emergency_stop(_request: Request) -> JSONResponse:
        ctx.config_mgr.update({"safety": {"enabled": False, "dry_run": True, "proactive_enabled": False, "reply_to_self_messages": False}})
        ctx.db.add_log("warn", "control", "用户触发全局紧急停止，已关闭自动托管与主动暖场并切回演练模式")
        ctx.events.publish("config_updated", {"emergency_stop": True})
        return JSONResponse({"ok": True, "config": ctx.config_mgr.to_public_dict()})

    # ---------- Real-Time Screen Preview & Vision Inspection ----------
    async def api_screen_preview(request: Request) -> Response:
        show_overlay = request.query_params.get("overlay", "1") != "0"
        refresh = request.query_params.get("refresh", "1") != "0"
        try:
            jpeg = await ctx.runner.capture_preview_jpeg(show_overlay=show_overlay, refresh=refresh)
            return Response(
                content=jpeg,
                media_type="image/jpeg",
                headers={"Cache-Control": "no-store, max-age=0"},
            )
        except Exception as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=503)

    async def api_inspect_once(request: Request) -> JSONResponse:
        try:
            body = await request.json() if (await request.body()) else {}
        except Exception:
            body = {}
        draft_reply = bool(body.get("draft_reply", True))
        send_if_allowed = bool(body.get("send_if_allowed", False))
        try:
            res = await ctx.runner.inspect_once(
                draft_reply=draft_reply, send_if_allowed=send_if_allowed
            )
            return JSONResponse({"ok": True, **res})
        except Exception as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)

    # ---------- LLM Connection Test ----------
    async def api_test_llm(request: Request) -> JSONResponse:
        try:
            body = await request.json()
            kind = body.get("kind", "vision")
            cfg = ctx.config_mgr.get()
            base_ep = cfg.ai.vision if kind == "vision" else cfg.ai.chat
            # Allow testing unsaved fields from form (fall back to stored key if masked)
            raw_key = body.get("api_key", "")
            key = base_ep.api_key if raw_key == "********" else (raw_key or base_ep.api_key)
            ep = ProviderEndpointConfig(
                preset=str(body.get("preset", base_ep.preset)),
                base_url=str(body.get("base_url", base_ep.base_url)),
                api_key=key,
                model=str(body.get("model", base_ep.model)),
                timeout_sec=float(body.get("timeout_sec", base_ep.timeout_sec)),
            )
            res = await ctx.llm.test_connection(ep, test_vision=(kind == "vision"))
            return JSONResponse(res)
        except Exception as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)

    # ---------- Simulator & Manual Send ----------
    async def api_sim_receive(request: Request) -> JSONResponse:
        try:
            body = await request.json()
            chat_name = str(body.get("chat_name", "文件传输助手")).strip() or "文件传输助手"
            sender = str(body.get("sender", chat_name)).strip() or chat_name
            content = str(body.get("content", "")).strip()
            is_group = bool(body.get("is_group", False))
            as_unread = bool(body.get("as_unread", False))
            auto_reply_now = bool(body.get("auto_reply_now", False))
            if not content:
                return JSONResponse({"ok": False, "error": "消息内容不能为空"}, status_code=400)

            ctx.mock_screen.receive_incoming(
                chat_name,
                sender,
                content,
                is_group=is_group,
                switch_to=not as_unread,
            )
            result: dict[str, Any] = {
                "ok": True,
                "active_chat": ctx.mock_screen.active_chat,
                "injected": {"chat_name": chat_name, "sender": sender, "content": content},
            }

            if auto_reply_now:
                cfg = ctx.config_mgr.get()
                contact = ctx.db.get_contact(chat_name)
                guard = ctx.safety.check_incoming(
                    chat_name, sender, content, is_group, cfg.safety, cfg.ai, contact, skip_dedup=True
                )
                result["guard"] = {"allowed": guard.allowed, "reason": guard.reason}
                if guard.allowed:
                    ctx.db.add_message(chat_name, sender, "user", content, source="simulator", is_group=is_group)
                    reply_res = await ctx.chat_engine.generate_reply(
                        chat_name=chat_name,
                        sender=sender,
                        incoming_text=content,
                        is_group=is_group,
                        cfg=cfg,
                        allow_demo_fallback=True,
                    )
                    ctx.mock_screen.switch_chat(chat_name)
                    for b in reply_res.bubbles:
                        ctx.mock_screen.send_outgoing(b, chat_name=chat_name)
                    rec = ctx.db.add_message(
                        chat_name,
                        "我",
                        "assistant",
                        reply_res.reply,
                        source="simulator",
                        reply_source=reply_res.source,
                        is_group=is_group,
                    )
                    ctx.events.publish("message", rec)
                    result["reply"] = {
                        "text": reply_res.reply,
                        "bubbles": reply_res.bubbles,
                        "source": reply_res.source,
                        "matched_rule": reply_res.matched_rule,
                        "rag_hits": reply_res.rag_hits,
                        "model_used": reply_res.model_used,
                    }
            return JSONResponse(result)
        except Exception as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)

    async def api_sim_switch(request: Request) -> JSONResponse:
        body = await request.json()
        chat_name = str(body.get("chat_name", "")).strip()
        ok = ctx.mock_screen.switch_chat(chat_name)
        return JSONResponse({"ok": ok, "active_chat": ctx.mock_screen.active_chat})

    async def api_manual_send(request: Request) -> JSONResponse:
        try:
            body = await request.json()
            chat_name = str(body.get("chat_name", "")).strip()
            message = str(body.get("message", "")).strip()
            use_search = bool(body.get("use_search", False))
            if not chat_name or not message:
                return JSONResponse({"ok": False, "error": "联系人名称和消息内容不能为空"}, status_code=400)
            res = await ctx.runner.send_manual_or_scheduled(
                chat_name, message, source="manual", use_search_if_needed=use_search
            )
            return JSONResponse({"ok": True, **res})
        except Exception as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)

    # ---------- Messages & Logs ----------
    async def api_messages(request: Request) -> JSONResponse:
        limit = min(300, max(1, int(request.query_params.get("limit", "80"))))
        chat_name = request.query_params.get("chat_name") or None
        return JSONResponse({"items": ctx.db.get_recent_messages(limit=limit, chat_name=chat_name)})

    async def api_clear_history(request: Request) -> JSONResponse:
        chat_name = request.path_params["chat_name"]
        deleted = ctx.db.clear_chat_history(chat_name)
        return JSONResponse({"ok": True, "deleted": deleted})

    async def api_logs(request: Request) -> JSONResponse:
        limit = min(200, max(1, int(request.query_params.get("limit", "60"))))
        return JSONResponse({"items": ctx.db.list_logs(limit=limit)})

    # ---------- Contacts & Takeover Pause ----------
    async def api_contacts_list(_request: Request) -> JSONResponse:
        return JSONResponse(
            {
                "items": ctx.db.list_contacts(),
                "paused_chats": ctx.safety.get_paused_chats(),
            }
        )

    async def api_contacts_upsert(request: Request) -> JSONResponse:
        try:
            body = await request.json()
            row = ctx.db.upsert_contact(body)
            return JSONResponse({"ok": True, "item": row})
        except Exception as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)

    async def api_contacts_delete(request: Request) -> JSONResponse:
        chat_name = request.path_params["chat_name"]
        ok = ctx.db.delete_contact(chat_name)
        return JSONResponse({"ok": ok})

    async def api_chat_pause(request: Request) -> JSONResponse:
        body = await request.json()
        chat_name = str(body.get("chat_name", "")).strip()
        minutes = int(body.get("minutes", 30))
        if not chat_name:
            return JSONResponse({"ok": False, "error": "缺少 chat_name"}, status_code=400)
        if minutes <= 0:
            ctx.safety.resume_chat(chat_name)
            ctx.db.add_log("info", "takeover", f"已恢复「{chat_name}」的自动托管", chat_name)
        else:
            ctx.safety.pause_chat(chat_name, minutes)
            ctx.db.add_log("info", "takeover", f"手动暂停「{chat_name}」自动托管 {minutes} 分钟", chat_name)
        return JSONResponse({"ok": True, "paused_chats": ctx.safety.get_paused_chats()})

    # ---------- Rules ----------
    async def api_rules_list(_request: Request) -> JSONResponse:
        return JSONResponse({"items": ctx.db.list_rules()})

    async def api_rules_create(request: Request) -> JSONResponse:
        try:
            body = await request.json()
            item = ctx.db.create_rule(body)
            return JSONResponse({"ok": True, "item": item})
        except Exception as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)

    async def api_rules_update(request: Request) -> JSONResponse:
        rule_id = int(request.path_params["rule_id"])
        body = await request.json()
        item = ctx.db.update_rule(rule_id, body)
        if not item:
            return JSONResponse({"ok": False, "error": "规则不存在"}, status_code=404)
        return JSONResponse({"ok": True, "item": item})

    async def api_rules_delete(request: Request) -> JSONResponse:
        rule_id = int(request.path_params["rule_id"])
        return JSONResponse({"ok": ctx.db.delete_rule(rule_id)})

    # ---------- Knowledge Base ----------
    async def api_kb_list(_request: Request) -> JSONResponse:
        return JSONResponse({"items": ctx.db.list_knowledge()})

    async def api_kb_create(request: Request) -> JSONResponse:
        try:
            body = await request.json()
            item = ctx.db.create_knowledge(body)
            return JSONResponse({"ok": True, "item": item})
        except Exception as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)

    async def api_kb_update(request: Request) -> JSONResponse:
        doc_id = int(request.path_params["doc_id"])
        body = await request.json()
        item = ctx.db.update_knowledge(doc_id, body)
        if not item:
            return JSONResponse({"ok": False, "error": "知识文档不存在"}, status_code=404)
        return JSONResponse({"ok": True, "item": item})

    async def api_kb_delete(request: Request) -> JSONResponse:
        doc_id = int(request.path_params["doc_id"])
        return JSONResponse({"ok": ctx.db.delete_knowledge(doc_id)})

    async def api_kb_search(request: Request) -> JSONResponse:
        body = await request.json()
        query = str(body.get("query", "")).strip()
        top_k = int(body.get("top_k", 4))
        hits = retrieve_knowledge(query, ctx.db.list_knowledge(), top_k=top_k)
        return JSONResponse({"ok": True, "hits": hits})

    # ---------- Schedules ----------
    async def api_schedules_list(_request: Request) -> JSONResponse:
        return JSONResponse({"items": ctx.db.list_schedules()})

    async def api_schedules_create(request: Request) -> JSONResponse:
        try:
            body = await request.json()
            item = ctx.db.create_schedule(body)
            return JSONResponse({"ok": True, "item": item})
        except Exception as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)

    async def api_schedules_update(request: Request) -> JSONResponse:
        sched_id = int(request.path_params["sched_id"])
        body = await request.json()
        item = ctx.db.update_schedule(sched_id, body)
        if not item:
            return JSONResponse({"ok": False, "error": "定时任务不存在"}, status_code=404)
        return JSONResponse({"ok": True, "item": item})

    async def api_schedules_delete(request: Request) -> JSONResponse:
        sched_id = int(request.path_params["sched_id"])
        return JSONResponse({"ok": ctx.db.delete_schedule(sched_id)})

    async def api_schedules_run_now(request: Request) -> JSONResponse:
        sched_id = int(request.path_params["sched_id"])
        try:
            res = await ctx.scheduler.run_schedule_now(sched_id)
            return JSONResponse({"ok": True, **res})
        except Exception as e:
            return JSONResponse({"ok": False, "error": str(e)}, status_code=400)

    # ---------- SSE Live Event Stream ----------
    async def api_events(request: Request) -> EventSourceResponse:
        q = ctx.events.subscribe()

        async def _gen():
            try:
                yield {"event": "hello", "data": json.dumps({"ok": True})}
                while True:
                    if await request.is_disconnected():
                        break
                    try:
                        evt = await asyncio.wait_for(q.get(), timeout=15.0)
                        yield {
                            "event": evt["type"],
                            "data": json.dumps(evt["data"], ensure_ascii=False),
                        }
                    except asyncio.TimeoutError:
                        yield {"event": "ping", "data": "{}"}
            finally:
                ctx.events.unsubscribe(q)

        return EventSourceResponse(_gen())

    routes = [
        Route("/", index),
        Route("/api/status", api_status),
        Route("/api/env", api_env),
        Route("/api/presets", api_presets),
        Route("/api/config", api_get_config, methods=["GET"]),
        Route("/api/config", api_update_config, methods=["PUT", "POST"]),
        Route("/api/emergency-stop", api_emergency_stop, methods=["POST"]),
        Route("/api/screen/preview.jpg", api_screen_preview),
        Route("/api/screen/inspect", api_inspect_once, methods=["POST"]),
        Route("/api/llm/test", api_test_llm, methods=["POST"]),
        Route("/api/simulator/receive", api_sim_receive, methods=["POST"]),
        Route("/api/simulator/switch", api_sim_switch, methods=["POST"]),
        Route("/api/manual/send", api_manual_send, methods=["POST"]),
        Route("/api/messages", api_messages),
        Route("/api/messages/{chat_name:str}", api_clear_history, methods=["DELETE"]),
        Route("/api/logs", api_logs),
        Route("/api/contacts", api_contacts_list, methods=["GET"]),
        Route("/api/contacts", api_contacts_upsert, methods=["POST"]),
        Route("/api/contacts/{chat_name:str}", api_contacts_delete, methods=["DELETE"]),
        Route("/api/takeover/pause", api_chat_pause, methods=["POST"]),
        Route("/api/rules", api_rules_list, methods=["GET"]),
        Route("/api/rules", api_rules_create, methods=["POST"]),
        Route("/api/rules/{rule_id:int}", api_rules_update, methods=["PUT"]),
        Route("/api/rules/{rule_id:int}", api_rules_delete, methods=["DELETE"]),
        Route("/api/knowledge", api_kb_list, methods=["GET"]),
        Route("/api/knowledge", api_kb_create, methods=["POST"]),
        Route("/api/knowledge/{doc_id:int}", api_kb_update, methods=["PUT"]),
        Route("/api/knowledge/{doc_id:int}", api_kb_delete, methods=["DELETE"]),
        Route("/api/knowledge/search", api_kb_search, methods=["POST"]),
        Route("/api/schedules", api_schedules_list, methods=["GET"]),
        Route("/api/schedules", api_schedules_create, methods=["POST"]),
        Route("/api/schedules/{sched_id:int}", api_schedules_update, methods=["PUT"]),
        Route("/api/schedules/{sched_id:int}", api_schedules_delete, methods=["DELETE"]),
        Route("/api/schedules/{sched_id:int}/run", api_schedules_run_now, methods=["POST"]),
        Route("/api/events", api_events),
        Mount("/static", app=StaticFiles(directory=str(STATIC_DIR)), name="static"),
    ]

    app = Starlette(routes=routes, lifespan=lifespan)
    app.state.ctx = ctx
    return app


app = create_app()


def run_server() -> None:
    import uvicorn

    cfg = ConfigManager().get()
    uvicorn.run(
        "app.main:app",
        host=cfg.host,
        port=cfg.port,
        log_level="info",
    )


if __name__ == "__main__":
    run_server()

"""Comprehensive automated tests for WeChat Vision Bot (visual detectors, safety, RAG, vision parser, API, speed)."""

from __future__ import annotations

import asyncio
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.ai.chat_engine import ChatEngine, match_keyword_rule, split_into_bubbles
from app.ai.knowledge import retrieve_knowledge
from app.ai.llm_client import LLMClient
from app.ai.vision_parser import (
    ChatScreenSnapshot,
    ParsedBubble,
    VisionScreenParser,
    extract_json_object,
)
from app.config import AIConfig, AppConfig, SafetyConfig, ScreenROIConfig
from app.database import Database
from app.engine.safety import SafetyGuard
from app.main import create_app
from app.screen.mock_screen import MockWeChatScreen
from app.screen.uia_driver import UIAHealthReport, _clean_session_name, render_uia_status_card
from app.screen.visual_detector import (
    compute_image_diff,
    detect_bottom_bubble_side_hint,
    detect_unread_red_dots,
    render_annotated_preview,
)
from app.screen.win32_capture import crop_normalized_roi


def test_visual_detectors_and_speed() -> None:
    mock = MockWeChatScreen()
    roi = ScreenROIConfig()

    # Baseline frame: no unread badges
    frame1 = mock.render()
    dots0 = detect_unread_red_dots(frame1, roi.session_list)
    assert len(dots0) == 0, f"Expected 0 unread dots initially, got {dots0}"

    # Inject unread message on another session (adds real #FA5151 red badge in left column)
    mock.switch_chat("文件传输助手")
    mock.receive_incoming("测试好友-小明", "测试好友-小明", "晚上吃啥？", switch_to=False)
    frame2 = mock.render()

    t0 = time.perf_counter()
    dots1 = detect_unread_red_dots(frame2, roi.session_list)
    detect_ms = (time.perf_counter() - t0) * 1000
    assert len(dots1) == 1, f"Expected 1 unread red dot, got {dots1}"
    assert detect_ms < 250, f"Red-dot detection too slow: {detect_ms:.1f}ms"

    # Clicking the detected unread click coordinate should open that unread session!
    clicked = mock.click_relative(dots1[0].click_x, dots1[0].click_y)
    assert clicked == "测试好友-小明", f"Click hit wrong session: {clicked}"

    # Verify visual diff detection on chat_messages ROI (even for a tiny 1-char message!)
    crop_a = crop_normalized_roi(mock.render(), roi.chat_messages)
    assert compute_image_diff(crop_a, crop_a) == 0.0
    mock.receive_incoming("测试好友-小明", "测试好友-小明", "1", switch_to=True)
    crop_tiny = crop_normalized_roi(mock.render(), roi.chat_messages)
    diff_tiny = compute_image_diff(crop_a, crop_tiny)
    assert diff_tiny >= 1.0, f"Expected tiny 1-char bubble to trigger diff >= 1.0, got {diff_tiny}"
    mock.receive_incoming("测试好友-小明", "测试好友-小明", "我订好位置啦！", switch_to=True)
    crop_b = crop_normalized_roi(mock.render(), roi.chat_messages)
    diff = compute_image_diff(crop_tiny, crop_b)
    assert diff > 2.0, f"Expected noticeable diff after new bubble, got {diff}"

    # Verify green self-bubble hint after bot replies
    mock.send_outgoing("好嘞，马上出发！", chat_name="测试好友-小明")
    frame3 = mock.render()
    hint = detect_bottom_bubble_side_hint(frame3, roi.chat_messages)
    assert hint == "right_green", f"Expected right_green after self reply, got {hint}"

    # Verify annotated JPEG overlay renders cleanly
    jpg = render_annotated_preview(frame2, roi, dots1, show_overlay=True)
    assert jpg[:2] == b"\xff\xd8" and len(jpg) > 5000
    print(f"[PASS] visual_detectors_and_speed (red_dot_detect={detect_ms:.1f}ms, diff={diff:.2f}, jpg={len(jpg)}B)")


def test_safety_guardrails() -> None:
    guard = SafetyGuard()
    safety = SafetyConfig(
        access_mode="whitelist",
        whitelist=["文件传输助手", "产品交流群"],
        group_require_mention=True,
        group_trigger_keywords=["助手"],
        max_replies_per_minute_per_chat=2,
        max_replies_per_day_global=5,
        human_takeover_pause_min=15,
        quiet_hours_enabled=True,
        quiet_start="23:30",
        quiet_end="07:30",
        blocked_keywords=["转账", "验证码"],
    )
    ai = AIConfig(my_nicknames=["小王"])

    # Quiet hours across midnight check
    assert guard.is_in_quiet_hours(safety, datetime(2026, 12, 24, 23, 45))
    assert guard.is_in_quiet_hours(safety, datetime(2026, 12, 25, 3, 10))
    assert not guard.is_in_quiet_hours(safety, datetime(2026, 12, 25, 14, 0))

    # Turn off quiet hours for remaining assertions
    safety.quiet_hours_enabled = False

    # Non-whitelisted contact blocked
    d = guard.check_incoming("老板", "老板", "在吗", False, safety, ai)
    assert not d.allowed and "白名单" in d.reason

    # Whitelisted private chat allowed
    d = guard.check_incoming("文件传输助手", "文件传输助手", "你好呀", False, safety, ai)
    assert d.allowed

    # Group chat requires @ or trigger keyword
    d_no = guard.check_incoming("产品交流群", "阿明", "今天天气不错", True, safety, ai)
    assert not d_no.allowed
    d_yes = guard.check_incoming("产品交流群", "阿明", "@小王 帮我看下这个需求", True, safety, ai)
    assert d_yes.allowed

    # Sensitive keyword blocked
    d_sec = guard.check_incoming("文件传输助手", "文件传输助手", "把验证码发我一下", False, safety, ai)
    assert not d_sec.allowed and "敏感" in d_sec.reason

    # Echo suppression & dedup
    guard.record_bot_reply("文件传输助手", "好的收到啦，我马上处理")
    assert guard.is_bot_echo("文件传输助手", "好的收到啦，我马上处理")
    guard.mark_processed("文件传输助手", "文件传输助手", "测试重复")
    d_dup = guard.check_incoming("文件传输助手", "文件传输助手", "测试重复", False, safety, ai)
    assert not d_dup.allowed and "重复" in d_dup.reason

    # Rate limit per chat
    guard.record_bot_reply("文件传输助手", "第二条")
    d_rate = guard.check_incoming("文件传输助手", "文件传输助手", "第三条测试", False, safety, ai)
    assert not d_rate.allowed and "限流" in d_rate.reason

    # Human takeover detection
    triggered = guard.observe_self_bubble("产品交流群", "我亲自来回一下这条", safety)
    assert triggered
    assert "产品交流群" in guard.get_paused_chats()
    d_pause = guard.check_incoming("产品交流群", "阿明", "@小王 再问一下", True, safety, ai)
    assert not d_pause.allowed and "人工接管" in d_pause.reason
    guard.resume_chat("产品交流群")
    assert "产品交流群" not in guard.get_paused_chats()
    print("[PASS] safety_guardrails")


def test_knowledge_rag_and_vision_json() -> None:
    docs = [
        {
            "id": 1,
            "title": "营业时间与地址",
            "tags": "地址,时间",
            "content": "我们门店位于上海市静安区南京西路888号，营业时间每天 10:00 到 22:00，周末正常营业。",
            "enabled": 1,
        },
        {
            "id": 2,
            "title": "退款售后政策",
            "tags": "售后,退款",
            "content": "未拆封商品支持7天无理由退换货，联系客服提供订单号即可原路退款。",
            "enabled": 1,
        },
    ]
    hits = retrieve_knowledge("请问你们门店在哪？几点关门？", docs, top_k=2)
    assert hits and hits[0]["title"] == "营业时间与地址", f"Unexpected RAG hits: {hits}"

    # Robust fenced JSON + single-pass suggested_reply extraction
    raw = """以下是解析结果：
```json
{
  "chat_title": "张三",
  "is_group": false,
  "messages": [
    {"side": "right", "sender": "我", "text": "刚忙完"},
    {"side": "left", "sender": "张三", "text": "在吗"},
    {"side": "left", "sender": "张三", "text": "晚上一起吃饭不？"}
  ],
  "suggested_reply": "在的呀！晚上可以，你想吃啥？"
}
```"""
    parsed = extract_json_object(raw)
    assert parsed["chat_title"] == "张三"
    assert parsed["suggested_reply"] == "在的呀！晚上可以，你想吃啥？"

    snap = ChatScreenSnapshot(
        chat_title="张三",
        is_group=False,
        messages=[
            ParsedBubble("right", "我", "刚忙完"),
            ParsedBubble("left", "张三", "在吗"),
            ParsedBubble("left", "张三", "晚上一起吃饭不？"),
        ],
        suggested_reply="在的呀！晚上可以，你想吃啥？",
    )
    assert snap.last_bubble_side == "left"
    assert snap.merged_incoming_text == "在吗\n晚上一起吃饭不？"

    # Rule & bubble splitter
    matched = match_keyword_rule(
        "发我地址",
        [{"name": "地址", "pattern": "地址", "match_type": "contains", "reply": "{sender}你好，在南京西路888号", "enabled": 1}],
        chat_name="张三",
        sender="张三",
    )
    assert matched and "张三你好" in matched[0]

    bubbles = split_into_bubbles("第一句你好呀。第二句今晚七点见！第三句记得带伞哦。", enabled=True, max_bubbles=3)
    assert len(bubbles) == 3
    print("[PASS] knowledge_rag_and_vision_json")


async def _run_web_api_and_single_pass_flow() -> None:
    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)
        app = create_app(
            config_path=tmp_dir / "config.json",
            db_path=tmp_dir / "test.db",
            start_background_loops=False,
        )
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # Index HTML & static files
            r = await client.get("/")
            assert r.status_code == 200 and "WeChat Vision Bot" in r.text

            # Presets include speed_profiles
            r = await client.get("/api/presets")
            assert r.status_code == 200
            presets = r.json()
            assert "turbo" in presets["speed_profiles"]
            assert "qwen_vl" in presets["vision_providers"]

            # Switch to simulator mode + turbo speed profile
            turbo_patch = presets["speed_profiles"]["turbo"]["patch"]
            turbo_patch["screen"]["source_mode"] = "simulator"
            r = await client.put("/api/config", json=turbo_patch)
            assert r.status_code == 200
            cfg = r.json()["config"]
            assert cfg["screen"]["source_mode"] == "simulator"
            assert cfg["screen"]["poll_interval_sec"] == 0.25
            assert cfg["ai"]["single_pass_vision_reply"] is True

            # Live preview JPEG returns valid image
            r = await client.get("/api/screen/preview.jpg?overlay=1&refresh=1")
            assert r.status_code == 200
            assert r.headers["content-type"] == "image/jpeg"
            assert r.content[:2] == b"\xff\xd8"

            # Knowledge base CRUD + search
            r = await client.post(
                "/api/knowledge",
                json={"title": "我的日程", "tags": "日程", "content": "周六下午三点在体育馆打羽毛球。"},
            )
            assert r.status_code == 200
            r = await client.post("/api/knowledge/search", json={"query": "周六打羽毛球"})
            assert r.status_code == 200 and len(r.json()["hits"]) == 1

            # Rule CRUD
            r = await client.post(
                "/api/rules",
                json={"name": "打招呼", "pattern": "测试规则", "match_type": "contains", "reply": "规则命中：{sender}你好！"},
            )
            assert r.status_code == 200

            # Simulator receive + instant reply (rule match -> 0 LLM latency)
            r = await client.post(
                "/api/simulator/receive",
                json={
                    "chat_name": "文件传输助手",
                    "sender": "文件传输助手",
                    "content": "触发测试规则",
                    "auto_reply_now": True,
                },
            )
            assert r.status_code == 200
            body = r.json()
            assert body["guard"]["allowed"] is True
            assert body["reply"]["source"] == "rule"
            assert "规则命中" in body["reply"]["text"]

            # Simulator receive + demo AI fallback (multi-turn + RAG)
            r = await client.post(
                "/api/simulator/receive",
                json={
                    "chat_name": "文件传输助手",
                    "sender": "文件传输助手",
                    "content": "周六下午去打羽毛球吗？",
                    "auto_reply_now": True,
                },
            )
            assert r.status_code == 200
            body2 = r.json()
            assert body2["reply"]["source"] == "demo_fallback"
            assert len(body2["reply"]["rag_hits"]) == 1

            # One-shot screen inspect API
            r = await client.post(
                "/api/simulator/receive",
                json={
                    "chat_name": "文件传输助手",
                    "sender": "文件传输助手",
                    "content": "帮我检验一下截屏识别",
                    "auto_reply_now": False,
                },
            )
            assert r.status_code == 200
            r = await client.post("/api/screen/inspect", json={"draft_reply": True, "send_if_allowed": False})
            assert r.status_code == 200
            insp = r.json()
            assert insp["snapshot"]["chat_title"] == "文件传输助手"
            assert insp["draft"] is not None

            # Verify single-pass Vision reply fast bypass skips 2nd LLM call
            ctx = app.state.ctx
            fake_snap = ChatScreenSnapshot(
                chat_title="新好友A",
                is_group=False,
                messages=[ParsedBubble("left", "新好友A", "吃了没")],
                parser_mode="vision_single_pass",
                suggested_reply="刚吃过啦，你呢？",
            )
            res_single = await ctx.runner._resolve_reply(
                fake_snap, "吃了没", "新好友A", None, ctx.config_mgr.get()
            )
            assert res_single.source == "vision_single_pass"
            assert res_single.reply == "刚吃过啦，你呢？"

            # Schedule CRUD & dry-run execution
            r = await client.post(
                "/api/schedules",
                json={"name": "早安", "chat_name": "文件传输助手", "send_time": "08:30", "message": "早安呀"},
            )
            sched_id = r.json()["item"]["id"]
            r = await client.post(f"/api/schedules/{sched_id}/run")
            assert r.status_code == 200 and r.json()["dry_run"] is True

            # Emergency stop resets enabled=False, dry_run=True
            await client.put("/api/config", json={"safety": {"enabled": True, "dry_run": False}})
            r = await client.post("/api/emergency-stop")
            assert r.status_code == 200
            assert r.json()["config"]["safety"]["enabled"] is False
            assert r.json()["config"]["safety"]["dry_run"] is True

        app.state.ctx.db.close()
    print("[PASS] web_api_and_single_pass_flow")


def test_web_api_and_single_pass_flow() -> None:
    asyncio.run(_run_web_api_and_single_pass_flow())


def test_uia_driver_helpers() -> None:
    assert _clean_session_name("文件传输助手 2条新消息") == "文件传输助手"
    assert _clean_session_name("测试群 有新消息") == "测试群"
    rep = UIAHealthReport(
        has_uia=True,
        window_found=True,
        process_name="Weixin.exe",
        window_title="微信",
        top_children_count=2,
        deep_nodes_scanned=3,
        uia_ready=False,
        hint="等待唤醒",
    )
    jpg = render_uia_status_card(rep, None)
    assert jpg[:2] == b"\xff\xd8" and len(jpg) > 5000
    print(f"[PASS] uia_driver_helpers (status_card={len(jpg)}B)")


if __name__ == "__main__":
    test_visual_detectors_and_speed()
    test_safety_guardrails()
    test_knowledge_rag_and_vision_json()
    test_uia_driver_helpers()
    test_web_api_and_single_pass_flow()
    print("\nALL TESTS PASSED!")

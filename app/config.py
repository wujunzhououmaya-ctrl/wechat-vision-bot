"""Application configuration models, presets, and JSON persistence."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

BASE_DIR = Path(__file__).resolve().parent.parent
DATA_DIR = BASE_DIR / "data"
CONFIG_PATH = DATA_DIR / "config.json"
DB_PATH = DATA_DIR / "chat_history.db"
SCREENSHOT_DIR = DATA_DIR / "snapshots"


class NormalizedBox(BaseModel):
    """Normalized rectangle relative to the captured WeChat window (0.0 - 1.0)."""

    x: float = Field(ge=0.0, le=1.0)
    y: float = Field(ge=0.0, le=1.0)
    w: float = Field(gt=0.0, le=1.0)
    h: float = Field(gt=0.0, le=1.0)

    def to_pixels(self, width: int, height: int) -> tuple[int, int, int, int]:
        x1 = max(0, min(width - 1, int(round(self.x * width))))
        y1 = max(0, min(height - 1, int(round(self.y * height))))
        x2 = max(x1 + 1, min(width, int(round((self.x + self.w) * width))))
        y2 = max(y1 + 1, min(height, int(round((self.y + self.h) * height))))
        return (x1, y1, x2, y2)


class NormalizedPoint(BaseModel):
    """Normalized point relative to the captured WeChat window (0.0 - 1.0)."""

    x: float = Field(ge=0.0, le=1.0)
    y: float = Field(ge=0.0, le=1.0)

    def to_pixels(self, width: int, height: int) -> tuple[int, int]:
        px = max(0, min(width - 1, int(round(self.x * width))))
        py = max(0, min(height - 1, int(round(self.y * height))))
        return (px, py)


class ScreenROIConfig(BaseModel):
    """Relative ROIs inside the WeChat desktop window (calibrated on real WeChat 4.2.1.57)."""

    # Left session list column (excluding leftmost sidebar icon bar and top search bar)
    session_list: NormalizedBox = Field(
        default_factory=lambda: NormalizedBox(x=0.068, y=0.118, w=0.270, h=0.870)
    )
    # Right chat header bar (contact nickname or group title e.g. '好友群 (5)')
    chat_header: NormalizedBox = Field(
        default_factory=lambda: NormalizedBox(x=0.340, y=0.042, w=0.500, h=0.075)
    )
    # Right chat message bubble viewport
    chat_messages: NormalizedBox = Field(
        default_factory=lambda: NormalizedBox(x=0.342, y=0.118, w=0.648, h=0.635)
    )
    # Bottom text input area click target
    input_box: NormalizedPoint = Field(
        default_factory=lambda: NormalizedPoint(x=0.580, y=0.860)
    )
    # Search box at top-left
    search_box: NormalizedPoint = Field(
        default_factory=lambda: NormalizedPoint(x=0.175, y=0.080)
    )


class ScreenCaptureConfig(BaseModel):
    """Controls real-time screen capture, UIA native direct mode, change detection, and input execution."""

    source_mode: Literal["wechat_uia", "wechat_window", "custom_region", "simulator"] = "wechat_uia"
    # Preferred window process names (WeChat 4.x = Weixin.exe, WeChat 3.9 = WeChat.exe)
    target_processes: list[str] = Field(default_factory=lambda: ["Weixin.exe", "WeChat.exe"])
    # Optional custom absolute screen region [left, top, right, bottom] when source_mode == "custom_region"
    custom_region: list[int] = Field(default_factory=lambda: [100, 80, 1180, 820])
    # Polling interval in seconds for local pixel check (zero API cost while idle)
    poll_interval_sec: float = Field(default=0.35, ge=0.15, le=15.0)
    # Perceptual pixel change score threshold (0-100) to consider chat area visually changed
    diff_threshold: float = Field(default=1.0, ge=0.2, le=40.0)
    # Whether to automatically click unread red-dot sessions in the left session list
    auto_click_unread: bool = True
    # Minimum red pixels required to treat a blob as an unread notification badge
    red_dot_min_pixels: int = Field(default=18, ge=4, le=500)
    # Send hotkey inside WeChat: "enter" or "ctrl_enter"
    send_hotkey: Literal["enter", "ctrl_enter"] = "enter"
    # Pause automated mouse/keyboard actions if user interacted within the last N seconds
    user_idle_guard_sec: float = Field(default=1.2, ge=0.0, le=60.0)
    # Stop automation immediately if mouse cursor is moved into top-left corner (0..8, 0..8)
    corner_failsafe: bool = True
    # Bring WeChat window to foreground before clicking/sending
    focus_window_before_send: bool = True
    # Save recent annotated debug frames to disk
    save_debug_frames: bool = False
    # Max image width sent to Vision LLM (480px keeps WeChat text crisp while fitting in 1 fast GPU vision batch!)
    vision_max_width: int = Field(default=512, ge=320, le=2048)
    roi: ScreenROIConfig = Field(default_factory=ScreenROIConfig)


class ProviderEndpointConfig(BaseModel):
    """OpenAI-compatible endpoint settings."""

    preset: str = "qwen_vl"
    base_url: str = "https://dashscope.aliyuncs.com/compatible-mode/v1"
    api_key: str = ""
    model: str = "qwen-vl-plus"
    timeout_sec: float = Field(default=25.0, ge=5.0, le=180.0)
    temperature: float = Field(default=0.65, ge=0.0, le=2.0)
    max_tokens: int = Field(default=420, ge=64, le=4096)


class AIConfig(BaseModel):
    """Vision reader + chat reply model configuration."""

    # Vision model that reads real-time WeChat screenshots
    vision: ProviderEndpointConfig = Field(default_factory=ProviderEndpointConfig)
    # Single-pass fast mode: Vision model reads screenshot AND drafts the WeChat reply in ONE API call (cuts latency ~50%)
    single_pass_vision_reply: bool = True
    # If True, use a separate text LLM (e.g. DeepSeek) to craft the final reply after Vision reads the screen.
    # If False, use the Vision model endpoint (single-pass when enabled).
    use_separate_chat_model: bool = False
    chat: ProviderEndpointConfig = Field(
        default_factory=lambda: ProviderEndpointConfig(
            preset="deepseek",
            base_url="https://api.deepseek.com/v1",
            api_key="",
            model="deepseek-chat",
            temperature=0.75,
            max_tokens=400,
        )
    )
    # Global persona / system prompt
    system_prompt: str = (
        "你正在以微信个人号好友的身份进行日常自然聊天。"
        "回复要口语化、简洁真诚、像真人在微信上打字一样，避免长篇大论、避免使用 Markdown 标题或列表符号。"
        "每次回复尽量控制在 1~3 句自然短句内，结合上下文记忆连贯作答。"
    )
    # My own WeChat nickname(s) used for detecting @mentions in group chats
    my_nicknames: list[str] = Field(default_factory=lambda: ["我"])
    # Number of historical message turns kept in LLM context per chat
    history_turns: int = Field(default=16, ge=2, le=60)
    # Enable local knowledge base retrieval injection
    enable_knowledge_rag: bool = True
    rag_top_k: int = Field(default=3, ge=1, le=8)
    # Fallback text when API key is missing or LLM fails (empty string = do not send fallback)
    fallback_reply: str = ""


class SafetyConfig(BaseModel):
    """Anti-risk, access control, debounce, and human-like pacing guards."""

    # Master automation switch (monitor loop active)
    enabled: bool = False
    # Safe default: observe-only dry-run mode reads screen and drafts replies WITHOUT clicking/sending!
    dry_run: bool = True
    # Access control: whitelist (safest default), blacklist, or all
    access_mode: Literal["whitelist", "blacklist", "all"] = "whitelist"
    whitelist: list[str] = Field(default_factory=lambda: ["文件传输助手"])
    blacklist: list[str] = Field(default_factory=lambda: ["微信团队", "微信支付", "服务通知", "订阅号消息"])
    # Group chat behavior: require @my_nickname or trigger keyword by default
    group_require_mention: bool = True
    group_trigger_keywords: list[str] = Field(default_factory=lambda: ["助手", "帮忙"])
    # Debounce window: wait N seconds after last visual change so consecutive short bubbles merge into one reply
    debounce_sec: float = Field(default=0.8, ge=0.0, le=20.0)
    # Human-like reply delay range before sending (fast by default)
    min_delay_sec: float = Field(default=0.0, ge=0.0, le=30.0)
    max_delay_sec: float = Field(default=0.35, ge=0.0, le=60.0)
    # Optional natural multi-bubble splitting (splits long replies into short WeChat bubbles)
    split_long_reply: bool = False
    split_max_bubbles: int = Field(default=3, ge=1, le=5)
    split_pause_sec: float = Field(default=1.0, ge=0.2, le=5.0)
    # Rate limits
    max_replies_per_minute_per_chat: int = Field(default=4, ge=1, le=30)
    max_replies_per_day_global: int = Field(default=200, ge=1, le=5000)
    # Pause bot for a chat when human manually sends a message (right-side green bubble not sent by bot)
    human_takeover_pause_min: int = Field(default=20, ge=0, le=240)
    # Optional quiet hours (24h format, e.g., 23:30 - 07:30)
    quiet_hours_enabled: bool = False
    quiet_start: str = "23:30"
    quiet_end: str = "07:30"
    # Sensitive words: skip auto-reply if incoming message or drafted reply hits these words
    blocked_keywords: list[str] = Field(
        default_factory=lambda: ["转账", "验证码", "密码", "银行卡", "身份证号", "打钱"]
    )
    # Proactive active-chat mode (keeps conversing naturally in a specific target chat when quiet)
    proactive_enabled: bool = False
    proactive_target_chat: str = "文件传输助手"
    proactive_interval_sec: float = Field(default=25.0, ge=10.0, le=3600.0)
    proactive_max_consecutive: int = Field(default=12, ge=1, le=50)
    # Allow replying to the user's OWN manually typed messages (great for testing / self-banter in a group!)
    # Bot-sent replies are still strictly filtered by echo cache + baseline refresh so it never self-loops.
    reply_to_self_messages: bool = False
    proactive_prompt: str = (
        "现在群里有点安静，请结合刚才的聊天内容，自然幽默地主动发一句新话暖场或接梗"
        "（比如聊宵夜、问大家在干嘛、抛个有趣小话题），只发1句简短口语，绝对不要重复前面说过的话。"
    )


class AppConfig(BaseModel):
    """Root application configuration."""

    host: str = "127.0.0.1"
    port: int = 8765
    screen: ScreenCaptureConfig = Field(default_factory=ScreenCaptureConfig)
    ai: AIConfig = Field(default_factory=AIConfig)
    safety: SafetyConfig = Field(default_factory=SafetyConfig)


VISION_PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "qwen_vl": {
        "name": "通义千问视觉极速版 (Qwen-VL-Plus)",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-vl-plus",
        "supports_vision": True,
        "notes": "中文微信截图极快且准确（需要极致精度可改为 qwen-vl-max）",
    },
    "doubao_vision": {
        "name": "豆包视觉 (火山方舟 Ark)",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "model": "doubao-1-5-vision-pro-32k-250115",
        "supports_vision": True,
        "notes": "请填入火山方舟的推理接入点 ID 或支持的视觉模型名",
    },
    "glm_4v": {
        "name": "智谱视觉 (GLM-4V)",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4v-flash",
        "supports_vision": True,
        "notes": "glm-4v-flash 速度极快且成本极低，适合高频实时看屏",
    },
    "gemini_vision": {
        "name": "Google Gemini (OpenAI 兼容)",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "model": "gemini-2.5-flash",
        "supports_vision": True,
        "notes": "多模态画面理解极强，响应迅速",
    },
    "openai_vision": {
        "name": "OpenAI (GPT-4o / 4o-mini)",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "supports_vision": True,
        "notes": "结构化 JSON 输出极稳",
    },
    "ollama_vision": {
        "name": "本地 Ollama 视觉模型 (零费用)",
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen2.5vl:7b",
        "supports_vision": True,
        "notes": "完全本地运行不上传截图，需先执行 ollama pull qwen2.5vl:7b，API Key 可留空",
    },
    "custom": {
        "name": "自定义 OpenAI 兼容视觉接口",
        "base_url": "https://api.openai.com/v1",
        "model": "",
        "supports_vision": True,
        "notes": "兼容任意 OpenAI Chat Completions 视觉格式的中转站或自建服务",
    },
}

CHAT_PROVIDER_PRESETS: dict[str, dict[str, Any]] = {
    "deepseek": {
        "name": "DeepSeek (深度求索)",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
        "notes": "中文日常聊天极度自然，价格低廉",
    },
    "qwen": {
        "name": "通义千问 (Qwen)",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-plus",
        "notes": "稳定快速，人设跟随好",
    },
    "doubao": {
        "name": "豆包 (火山方舟 Ark)",
        "base_url": "https://ark.cn-beijing.volces.com/api/v3",
        "model": "doubao-1-5-pro-32k-250115",
        "notes": "口语化表达自然，拟人度高",
    },
    "kimi": {
        "name": "Kimi (月之暗面)",
        "base_url": "https://api.moonshot.cn/v1",
        "model": "moonshot-v1-8k",
        "notes": "长上下文记忆表现优秀",
    },
    "glm": {
        "name": "智谱清言 (GLM)",
        "base_url": "https://open.bigmodel.cn/api/paas/v4",
        "model": "glm-4-flash",
        "notes": "高性价比，响应极快",
    },
    "openai": {
        "name": "OpenAI (GPT-4o-mini)",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
        "notes": "综合能力均衡",
    },
    "gemini": {
        "name": "Google Gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "model": "gemini-2.5-flash",
        "notes": "低延迟高质量",
    },
    "ollama": {
        "name": "本地 Ollama (零费用)",
        "base_url": "http://127.0.0.1:11434/v1",
        "model": "qwen2.5:7b",
        "notes": "纯本地离线运行，API Key 可留空",
    },
    "custom": {
        "name": "自定义 OpenAI 兼容接口",
        "base_url": "https://api.openai.com/v1",
        "model": "",
        "notes": "任意支持 /chat/completions 的服务",
    },
}

ROI_PRESETS: dict[str, dict[str, Any]] = {
    "wechat_4x": {
        "name": "微信 PC 4.0 / 4.2+ 默认布局",
        "roi": ScreenROIConfig().model_dump(),
    },
    "wechat_39": {
        "name": "微信 PC 3.9.x 经典布局",
        "roi": ScreenROIConfig(
            session_list=NormalizedBox(x=0.060, y=0.080, w=0.260, h=0.905),
            chat_header=NormalizedBox(x=0.325, y=0.005, w=0.615, h=0.085),
            chat_messages=NormalizedBox(x=0.325, y=0.090, w=0.665, h=0.635),
            input_box=NormalizedPoint(x=0.580, y=0.835),
            search_box=NormalizedPoint(x=0.175, y=0.042),
        ).model_dump(),
    },
}

SPEED_PROFILES: dict[str, dict[str, Any]] = {
    "turbo": {
        "name": "⚡ 极速秒回模式",
        "desc": "0.25s 高频检测 + 0.5s 防抖 + 0 人工延迟 + 单次视觉直出（实测最快 ~1.2~2.2s）",
        "patch": {
            "screen": {"poll_interval_sec": 0.25, "vision_max_width": 720, "user_idle_guard_sec": 0.8},
            "ai": {"single_pass_vision_reply": True, "use_separate_chat_model": False},
            "safety": {"debounce_sec": 0.5, "min_delay_sec": 0.0, "max_delay_sec": 0.2},
        },
    },
    "balanced": {
        "name": "⚖️ 均衡快速模式（默认）",
        "desc": "0.35s 检测 + 0.8s 合并连发 + 轻微随机延迟 + 单次视觉直出",
        "patch": {
            "screen": {"poll_interval_sec": 0.35, "vision_max_width": 768, "user_idle_guard_sec": 1.2},
            "ai": {"single_pass_vision_reply": True},
            "safety": {"debounce_sec": 0.8, "min_delay_sec": 0.0, "max_delay_sec": 0.35},
        },
    },
    "cautious": {
        "name": "🐢 谨慎拟人防风控",
        "desc": "1.0s 检测 + 2.5s 合并连发 + 1.5~3.5s 模拟打字停顿，适合高频大号防风控",
        "patch": {
            "screen": {"poll_interval_sec": 1.0, "vision_max_width": 960, "user_idle_guard_sec": 3.0},
            "safety": {"debounce_sec": 2.5, "min_delay_sec": 1.5, "max_delay_sec": 3.5},
        },
    },
}


class ConfigManager:
    """Thread-safe configuration loader and saver."""

    def __init__(self, path: Path = CONFIG_PATH) -> None:
        self.path = path
        self._lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._config = self._load()

    def _load(self) -> AppConfig:
        if self.path.exists():
            try:
                raw = json.loads(self.path.read_text(encoding="utf-8"))
                return AppConfig.model_validate(raw)
            except Exception:
                # Preserve corrupt file as backup and start clean
                backup = self.path.with_suffix(".bak.json")
                try:
                    backup.write_text(self.path.read_text(encoding="utf-8"), encoding="utf-8")
                except Exception:
                    pass
        cfg = AppConfig()
        self._save_unlocked(cfg)
        return cfg

    def _save_unlocked(self, cfg: AppConfig) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp.json")
        tmp.write_text(
            json.dumps(cfg.model_dump(mode="json"), ensure_ascii=False, indent=2),
            encoding="utf-8",
        )
        tmp.replace(self.path)

    def get(self) -> AppConfig:
        with self._lock:
            return self._config.model_copy(deep=True)

    def update(self, patch: dict[str, Any]) -> AppConfig:
        with self._lock:
            current = self._config.model_dump(mode="json")
            merged = _deep_merge(current, patch)
            # Keep existing API keys when UI sends masked placeholder
            for section in ("vision", "chat"):
                incoming_key = (
                    patch.get("ai", {}).get(section, {}).get("api_key")
                    if isinstance(patch.get("ai"), dict)
                    and isinstance(patch.get("ai", {}).get(section), dict)
                    else None
                )
                if incoming_key == "********":
                    merged["ai"][section]["api_key"] = current["ai"][section]["api_key"]
            validated = AppConfig.model_validate(merged)
            self._config = validated
            self._save_unlocked(validated)
            return self._config.model_copy(deep=True)

    def to_public_dict(self) -> dict[str, Any]:
        """Return config dict with API keys masked for safe display in browser."""
        data = self.get().model_dump(mode="json")
        for section in ("vision", "chat"):
            key = data["ai"][section].get("api_key", "")
            data["ai"][section]["has_api_key"] = bool(key.strip())
            data["ai"][section]["api_key"] = "********" if key.strip() else ""
        return data


def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in patch.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out

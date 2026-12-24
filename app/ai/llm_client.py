"""Universal OpenAI-compatible async HTTP client supporting both Vision (multimodal) and Text models."""

from __future__ import annotations

import base64
import io
import time
from typing import Any

import httpx
from PIL import Image

from app.config import ProviderEndpointConfig


def is_local_endpoint(base_url: str) -> bool:
    low = (base_url or "").lower()
    return "127.0.0.1" in low or "localhost" in low or "0.0.0.0" in low


def endpoint_ready(cfg: ProviderEndpointConfig) -> bool:
    if not (cfg.base_url or "").strip() or not (cfg.model or "").strip():
        return False
    if is_local_endpoint(cfg.base_url):
        return True
    return bool((cfg.api_key or "").strip())


def image_to_data_url(image: Image.Image, *, jpeg_quality: int = 76) -> str:
    buf = io.BytesIO()
    image.convert("RGB").save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
    b64 = base64.b64encode(buf.getvalue()).decode("ascii")
    return f"data:image/jpeg;base64,{b64}"


def _build_url(base_url: str) -> str:
    clean = base_url.strip().rstrip("/")
    if clean.endswith("/chat/completions"):
        return clean
    return f"{clean}/chat/completions"


def _build_headers(cfg: ProviderEndpointConfig) -> dict[str, str]:
    headers = {"Content-Type": "application/json"}
    key = (cfg.api_key or "").strip()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    elif is_local_endpoint(cfg.base_url):
        headers["Authorization"] = "Bearer ollama"
    return headers


def _extract_error(resp: httpx.Response) -> str:
    try:
        data = resp.json()
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                return str(err.get("message") or err)
            if err:
                return str(err)
            if "message" in data:
                return str(data["message"])
    except Exception:
        pass
    return resp.text[:300] or f"HTTP {resp.status_code}"


def _extract_content(payload: dict[str, Any]) -> str:
    choices = payload.get("choices") or []
    if not choices:
        raise RuntimeError(f"模型返回为空: {str(payload)[:240]}")
    msg = choices[0].get("message") or {}
    content = msg.get("content")
    if isinstance(content, str):
        return content.strip()
    if isinstance(content, list):
        parts = []
        for item in content:
            if isinstance(item, dict) and item.get("type") == "text":
                parts.append(str(item.get("text", "")))
        return "\n".join(parts).strip()
    return str(content or "").strip()


class LLMClient:
    """Thin, persistent keep-alive OpenAI Chat Completions client via httpx (saves 200-500ms TLS handshake per call)."""

    def __init__(self) -> None:
        self._client: httpx.AsyncClient | None = None
        self._local_client: httpx.AsyncClient | None = None

    def _get_client(self, *, local: bool = False) -> httpx.AsyncClient:
        limits = httpx.Limits(max_keepalive_connections=10, max_connections=20, keepalive_expiry=60.0)
        if local:
            if self._local_client is None or self._local_client.is_closed:
                # Bypass system HTTP proxy for 127.0.0.1 / localhost (e.g. Ollama) for lowest latency
                self._local_client = httpx.AsyncClient(limits=limits, http2=False, trust_env=False)
            return self._local_client
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(limits=limits, http2=False, trust_env=True)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None and not self._client.is_closed:
            await self._client.aclose()
            self._client = None
        if self._local_client is not None and not self._local_client.is_closed:
            await self._local_client.aclose()
            self._local_client = None

    async def chat_completion(
        self,
        cfg: ProviderEndpointConfig,
        messages: list[dict[str, Any]],
        *,
        temperature: float | None = None,
        max_tokens: int | None = None,
    ) -> str:
        if not endpoint_ready(cfg):
            raise RuntimeError("尚未配置有效的模型 API Key / Base URL / Model")

        url = _build_url(cfg.base_url)
        body: dict[str, Any] = {
            "model": cfg.model.strip(),
            "messages": messages,
            "temperature": cfg.temperature if temperature is None else temperature,
            "max_tokens": cfg.max_tokens if max_tokens is None else max_tokens,
        }
        client = self._get_client(local=is_local_endpoint(cfg.base_url))
        resp = await client.post(url, headers=_build_headers(cfg), json=body, timeout=cfg.timeout_sec)
        if resp.status_code >= 400:
            raise RuntimeError(f"模型接口报错 ({resp.status_code}): {_extract_error(resp)}")
        return _extract_content(resp.json())

    async def vision_completion(
        self,
        cfg: ProviderEndpointConfig,
        system_prompt: str,
        user_prompt: str,
        images: list[Image.Image],
        *,
        temperature: float = 0.1,
        max_tokens: int = 900,
    ) -> str:
        if not endpoint_ready(cfg):
            raise RuntimeError("尚未配置视觉大模型 API Key（或本地 Ollama 视觉模型）")

        content_parts: list[dict[str, Any]] = [{"type": "text", "text": user_prompt}]
        for img in images:
            content_parts.append(
                {
                    "type": "image_url",
                    "image_url": {"url": image_to_data_url(img), "detail": "high"},
                }
            )

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": content_parts},
        ]
        return await self.chat_completion(
            cfg,
            messages,
            temperature=temperature,
            max_tokens=max_tokens,
        )

    async def test_connection(
        self,
        cfg: ProviderEndpointConfig,
        *,
        test_vision: bool = False,
    ) -> dict[str, Any]:
        t0 = time.perf_counter()
        try:
            if test_vision:
                sample = Image.new("RGB", (96, 48), (245, 245, 245))
                reply = await self.vision_completion(
                    cfg,
                    system_prompt="你是视觉接口连通性检测助手。",
                    user_prompt="这是一张纯灰色测试图，请只回复 OK 两个字母。",
                    images=[sample],
                    temperature=0.0,
                    max_tokens=16,
                )
            else:
                reply = await self.chat_completion(
                    cfg,
                    messages=[{"role": "user", "content": "请只回复 OK 两个字母"}],
                    temperature=0.0,
                    max_tokens=16,
                )
            latency_ms = int((time.perf_counter() - t0) * 1000)
            return {"ok": True, "latency_ms": latency_ms, "reply": reply[:120], "model": cfg.model}
        except Exception as e:
            latency_ms = int((time.perf_counter() - t0) * 1000)
            return {"ok": False, "latency_ms": latency_ms, "error": str(e), "model": cfg.model}

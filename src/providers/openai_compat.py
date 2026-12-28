# -*- coding: utf-8 -*-
"""Generic OpenAI-compatible Chat Completions provider (OpenAI/DeepSeek/Ollama/SiliconFlow/OpenRouter/vLLM/LMStudio)."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import time
from typing import Any, Dict, List, Optional, Tuple

import aiohttp
from pydantic import BaseModel, Field

from antigravity_errors import is_valid_model_name
from providers.base import (
    BaseSession,
    SessionStore,
    close_http_session_safe,
    normalize_timeout,
)

logger = logging.getLogger("OpenAICompatClient")

ProviderSession = BaseSession


class OpenAICompatConfig(BaseModel):
    """Configuration for any OpenAI-compatible /v1/chat/completions endpoint."""

    base_url: str = Field(
        default="https://api.openai.com/v1",
        min_length=1,
        description="OpenAI-compatible API base URL (e.g. http://127.0.0.1:11434/v1 for Ollama)",
    )
    api_key_env: str = Field(
        default="OPENAI_API_KEY",
        pattern=r"^[A-Za-z_][A-Za-z0-9_]*$",
        description="Environment variable holding the API key (never stored in config.yaml)",
    )
    model: str = Field(default="gpt-4o-mini", min_length=1, max_length=200)
    timeout_seconds: float = Field(default=60.0, ge=5.0, le=600.0)
    max_history_messages: int = Field(default=24, ge=2, le=200)
    temperature: float = Field(default=0.7, ge=0.0, le=2.0)
    max_tokens: int = Field(default=0, ge=0, le=131072, description="0 leaves provider default")
    model_aliases: Dict[str, str] = Field(default_factory=dict)


class OpenAICompatClient:
    """Async OpenAI-compatible client implementing QQBot's shared AIProvider contract."""

    local_only = False
    supports_console_tools = False

    def __init__(
        self,
        config: OpenAICompatConfig,
        *,
        system_prompt: str = "",
        sessions_file: str = "data/sessions_openai.json",
        account_key: str = "",
    ):
        self.config = config
        self.system_prompt = system_prompt or ""
        self.account_key = account_key
        self._store: SessionStore[BaseSession] = SessionStore(
            sessions_file,
            default_model_factory=lambda: self.config.model,
            max_history_messages=self.config.max_history_messages,
            include_messages=True,
        )
        self._discovered_models: set[str] = set()
        self._http: Optional[aiohttp.ClientSession] = None
        self._http_loop: Optional[asyncio.AbstractEventLoop] = None
        self._store.load()

    @property
    def sessions_file(self) -> Path:
        return self._store.sessions_file

    @sessions_file.setter
    def sessions_file(self, value: str | Path) -> None:
        self._store.sessions_file = Path(value)

    @property
    def _sessions(self) -> Dict[str, BaseSession]:
        return self._store.sessions

    @property
    def _lock(self):
        return self._store.lock

    def _api_key(self) -> str:
        return os.environ.get(self.config.api_key_env, "").strip()

    def _headers(self) -> Dict[str, str]:
        headers = {"Content-Type": "application/json"}
        key = self._api_key()
        if key:
            headers["Authorization"] = f"Bearer {key}"
        return headers

    def _endpoint(self, suffix: str) -> str:
        return self.config.base_url.rstrip("/") + "/" + suffix.lstrip("/")

    def _resolve_model(self, model_name: str) -> str:
        raw = str(model_name or "").strip()
        if not raw:
            return self.config.model
        key = raw.lower()
        if key in self.config.model_aliases:
            return self.config.model_aliases[key]
        if key in ("flash", "pro", "flash_lite", "flash-lite"):
            return self.config.model
        return raw

    def _load_sessions(self) -> None:
        self._store.load()

    def _save_sessions(self) -> None:
        self._store.save()

    def get_or_create_session(self, session_key: str) -> BaseSession:
        return self._store.get_or_create(session_key)

    def set_session_model(self, session_key: str, model_name: str) -> bool:
        raw = str(model_name or "").strip()
        if not raw or len(raw) > 200 or any(ch.isspace() for ch in raw):
            return False
        low = raw.lower()
        allowed_custom = {
            self.config.model.lower(),
            *(k.lower() for k in self.config.model_aliases),
            *(m.lower() for m in self._discovered_models),
        }
        if low not in allowed_custom:
            if not is_valid_model_name(raw, discovered=self._discovered_models):
                return False
        resolved = self._resolve_model(raw)
        with self._store.lock:
            sess = self._store.get_or_create(session_key)
            sess.model = resolved
            sess.updated_at = time.time()
            self._store.save()
        return True

    def reset_session(self, session_key: str) -> None:
        self._store.reset(session_key)

    def reset_all_sessions(self) -> None:
        self._store.reset_all()

    async def _client(self) -> aiohttp.ClientSession:
        loop = asyncio.get_running_loop()
        if self._http is None or self._http.closed or self._http_loop is not loop:
            await close_http_session_safe(self._http, self._http_loop)
            self._http = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=normalize_timeout(self.config.timeout_seconds))
            )
            self._http_loop = loop
        return self._http

    async def probe(self, timeout: float = 15.0) -> Tuple[bool, str]:
        try:
            client = await self._client()
            async with client.get(
                self._endpoint("models"),
                headers=self._headers(),
                timeout=aiohttp.ClientTimeout(total=normalize_timeout(timeout, default=15.0)),
            ) as resp:
                if resp.status == 200:
                    data = await resp.json(content_type=None)
                    raw_items = data.get("data") if isinstance(data, dict) else (data if isinstance(data, list) else [])
                    models = [m.get("id") for m in (raw_items or []) if isinstance(m, dict) and m.get("id")]
                    if models:
                        self._discovered_models.update(str(m) for m in models)
                    sample = ", ".join(models[:5]) if models else self.config.model
                    return True, f"OpenAI-compatible 服务可用 ({self.config.base_url})，模型示例: {sample}"
                body = (await resp.text())[:200]
                return False, f"OpenAI-compatible /models 返回 HTTP {resp.status}: {body}"
        except (aiohttp.ClientError, asyncio.TimeoutError, OSError, ValueError) as exc:
            return False, f"OpenAI-compatible 连接失败 ({self.config.base_url}): {exc}"

    async def chat(
        self,
        session_key: str,
        prompt: str,
        *,
        system_prompt: Optional[str] = None,
        model: Optional[str] = None,
        timeout: Optional[float] = None,
        **_: Any,
    ) -> str:
        sess = self.get_or_create_session(session_key)
        total_timeout = normalize_timeout(self.config.timeout_seconds) if timeout is None else normalize_timeout(timeout)
        req_timeout = aiohttp.ClientTimeout(total=total_timeout)
        async with sess.lock:
            gen_before = sess.generation
            sys_text = self.system_prompt if system_prompt is None else system_prompt
            target_model = self._resolve_model(model or sess.model)

            messages: List[Dict[str, str]] = []
            if sys_text:
                messages.append({"role": "system", "content": sys_text})
            with self._store.lock:
                messages.extend(sess.messages[-self.config.max_history_messages :])
            messages.append({"role": "user", "content": str(prompt)})

            payload: Dict[str, Any] = {
                "model": target_model,
                "messages": messages,
                "temperature": self.config.temperature,
            }
            if self.config.max_tokens > 0:
                payload["max_tokens"] = self.config.max_tokens

            client = await self._client()
            async with client.post(
                self._endpoint("chat/completions"),
                headers=self._headers(),
                json=payload,
                timeout=req_timeout,
            ) as resp:
                raw_text = await resp.text()
                if resp.status >= 400:
                    raise RuntimeError(f"OpenAI-compatible API error HTTP {resp.status}: {raw_text[:300]}")
                try:
                    data = json.loads(raw_text)
                except ValueError as exc:
                    raise RuntimeError(f"OpenAI-compatible API returned invalid JSON: {raw_text[:200]}") from exc

            choices = data.get("choices") if isinstance(data, dict) else None
            if not choices or not isinstance(choices, list):
                raise RuntimeError("OpenAI-compatible API returned empty choices")
            raw_content = (choices[0].get("message") or {}).get("content")
            if isinstance(raw_content, list):
                content = "".join(
                    str(part.get("text") or "") if isinstance(part, dict) else str(part)
                    for part in raw_content
                )
            else:
                content = str(raw_content or "")

            with self._store.lock:
                if sess.generation == gen_before:
                    sess.messages.append({"role": "user", "content": str(prompt)})
                    sess.messages.append({"role": "assistant", "content": content})
                    sess.messages = sess.messages[-self.config.max_history_messages :]
                    sess.updated_at = time.time()
                    sess.last_active = sess.updated_at
            await asyncio.to_thread(self._store.save)
            return content

    async def aclose(self) -> None:
        await close_http_session_safe(self._http, self._http_loop)
        self._http = None
        self._http_loop = None

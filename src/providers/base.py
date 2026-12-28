# -*- coding: utf-8 -*-
"""Unified AIProvider Protocol, timeout normalization, and safe HTTP session cleanup."""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Optional, Protocol, Tuple, runtime_checkable

import aiohttp

from providers.session_store import BaseSession, SessionStore, invalidate_session_event

logger = logging.getLogger("AIProviderBase")

__all__ = [
    "AIProvider",
    "BaseSession",
    "SessionStore",
    "close_http_session_safe",
    "invalidate_session_event",
    "normalize_timeout",
]


def normalize_timeout(timeout: Optional[float], default: float = 0.0) -> Optional[float]:
    """Unified timeout contract across all providers: <=0 (or None when default<=0) means no total timeout."""
    value = default if timeout is None else float(timeout)
    return None if value <= 0 else value


async def close_http_session_safe(
    http: Optional[aiohttp.ClientSession],
    http_loop: Optional[asyncio.AbstractEventLoop],
) -> None:
    """Close an aiohttp.ClientSession safely even after an event-loop switch."""
    if http is None or http.closed:
        return
    try:
        running = asyncio.get_running_loop()
    except RuntimeError:
        running = None
    if http_loop is None or http_loop is running:
        await http.close()
    elif not http_loop.is_closed() and http_loop.is_running():
        asyncio.run_coroutine_threadsafe(http.close(), http_loop)
    else:
        connector = getattr(http, "connector", None)
        if connector is not None and not connector.closed:
            try:
                connector._close()  # noqa: SLF001
            except Exception as exc:
                logger.debug("Closing orphaned aiohttp connector failed: %s", exc)


@runtime_checkable
class AIProvider(Protocol):
    local_only: bool
    supports_console_tools: bool

    async def chat(
        self,
        session_key: str,
        user_text: str,
        *,
        system_prompt: Optional[str] = None,
        model: Optional[str] = None,
        timeout: float = 0.0,
        **kwargs: Any,
    ) -> str:
        ...

    async def probe(self, timeout: float = 15.0) -> Tuple[bool, str]:
        ...

    def reset_session(self, session_key: str) -> Any:
        ...

    def set_session_model(self, session_key: str, model_name: str) -> bool:
        ...

    async def aclose(self) -> None:
        ...

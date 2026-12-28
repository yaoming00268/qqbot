# -*- coding: utf-8 -*-
"""Shared thread-safe session dataclass and durable JSON persistence for AI providers."""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import json
import logging
from pathlib import Path
import threading
import time
from typing import Any, Callable, Dict, Generic, List, Optional, TypeVar
import uuid

from infra_io import atomic_json

logger = logging.getLogger("AIProviderSessionStore")


@dataclass
class BaseSession:
    key: str
    model: str
    conversation_id: str = field(default_factory=lambda: uuid.uuid4().hex)
    conv_id: str = ""
    effort: Optional[str] = None
    messages: List[Dict[str, str]] = field(default_factory=list)
    generation: int = 0
    updated_at: float = field(default_factory=time.time)
    last_active: float = field(default_factory=time.time)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    invalidated: asyncio.Event = field(default_factory=asyncio.Event)
    memory_context: Dict[str, Any] = field(default_factory=dict)
    chat_state: Dict[str, Any] = field(default_factory=dict)

    @property
    def session_key(self) -> str:
        return self.key

    def is_expired(self, timeout_seconds: float) -> bool:
        return timeout_seconds > 0 and (time.time() - self.last_active) > timeout_seconds

    def to_record(
        self,
        *,
        max_history_messages: int = 0,
        include_messages: bool = False,
        include_conv_id: bool = False,
        include_effort: bool = False,
        include_chat_state: bool = False,
    ) -> Dict[str, Any]:
        record: Dict[str, Any] = {
            "model": self.model,
            "conversation_id": self.conversation_id,
            "generation": self.generation,
            "updated_at": self.updated_at,
            "last_active": self.last_active,
        }
        if include_conv_id:
            record["conv_id"] = self.conv_id
        if include_effort:
            record["effort"] = self.effort
        if include_chat_state:
            record["chat_state"] = dict(self.chat_state)
        if include_messages and max_history_messages > 0:
            record["messages"] = self.messages[-max_history_messages:]
        return record


S = TypeVar("S", bound=BaseSession)


def invalidate_session_event(sess: BaseSession) -> None:
    """Thread-safe invalidation signal compatible with cross-loop calls."""
    ev = sess.invalidated
    try:
        running = asyncio.get_running_loop()
        running.call_soon_threadsafe(ev.set)
    except RuntimeError:
        ev_loop = getattr(ev, "_loop", None)
        if ev_loop is not None and not ev_loop.is_closed() and ev_loop.is_running():
            try:
                ev_loop.call_soon_threadsafe(ev.set)
            except RuntimeError as exc:
                logger.debug("Session invalidation event loop closed during signal: %s", exc)
        else:
            ev.set()
    sess.invalidated = asyncio.Event()


class SessionStore(Generic[S]):
    """Thread-safe durable session registry shared across AI providers."""

    def __init__(
        self,
        sessions_file: str | Path,
        *,
        default_model_factory: Callable[[], str],
        session_factory: Callable[..., S] = BaseSession,  # type: ignore[assignment]
        max_history_messages: int = 0,
        allow_empty_conversation_id: bool = False,
        include_messages: bool = False,
        include_conv_id: bool = False,
        include_effort: bool = False,
        include_chat_state: bool = False,
        session_filter: Optional[Callable[[str], bool]] = None,
        item_loader: Optional[Callable[[str, Dict[str, Any]], S]] = None,
    ):
        self.sessions_file = Path(sessions_file)
        self._default_model_factory = default_model_factory
        self._session_factory = session_factory
        self.max_history_messages = max_history_messages
        self.allow_empty_conversation_id = allow_empty_conversation_id
        self.include_messages = include_messages
        self.include_conv_id = include_conv_id
        self.include_effort = include_effort
        self.include_chat_state = include_chat_state
        self._session_filter = session_filter
        self._item_loader = item_loader
        self._lock = threading.RLock()
        self._sessions: Dict[str, S] = {}

    @property
    def lock(self) -> threading.RLock:
        return self._lock

    @property
    def sessions(self) -> Dict[str, S]:
        return self._sessions

    def _default_cid(self) -> str:
        return "" if self.allow_empty_conversation_id else uuid.uuid4().hex

    def load(self) -> None:
        with self._lock:
            if not self.sessions_file.is_file():
                return
            try:
                raw = json.loads(self.sessions_file.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                logger.warning("Failed to load sessions from %s: %s", self.sessions_file, exc)
                return
            if not isinstance(raw, dict):
                return
            for key, item in raw.items():
                if not isinstance(item, dict):
                    continue
                if self._item_loader is not None:
                    self._sessions[key] = self._item_loader(key, item)
                    continue
                messages = list(item.get("messages") or [])
                if self.max_history_messages > 0:
                    messages = messages[-self.max_history_messages :]
                raw_cid = str(item.get("conversation_id") or "").strip()
                cid = raw_cid if raw_cid else self._default_cid()
                now = time.time()
                self._sessions[key] = self._session_factory(
                    key=key,
                    model=str(item.get("model") or self._default_model_factory()),
                    conversation_id=cid,
                    conv_id=str(item.get("conv_id") or ""),
                    effort=item.get("effort"),
                    messages=messages,
                    generation=int(item.get("generation") or 0),
                    updated_at=float(item.get("updated_at") or now),
                    last_active=float(item.get("last_active") or item.get("updated_at") or now),
                    chat_state=dict(item.get("chat_state") or {}),
                )

    def snapshot_payload(self) -> Dict[str, Any]:
        with self._lock:
            return {
                key: sess.to_record(
                    max_history_messages=self.max_history_messages,
                    include_messages=self.include_messages,
                    include_conv_id=self.include_conv_id,
                    include_effort=self.include_effort,
                    include_chat_state=self.include_chat_state,
                )
                for key, sess in self._sessions.items()
                if self._session_filter is None or self._session_filter(key)
            }

    def save(self) -> None:
        """Snapshot under lock so calls from worker threads (to_thread) are safe."""
        with self._lock:
            payload = self.snapshot_payload()
            path = self.sessions_file
        try:
            atomic_json(path, payload)
        except OSError as exc:
            logger.warning("Failed to persist sessions to %s: %s", path, exc)

    def get(self, session_key: str) -> Optional[S]:
        with self._lock:
            return self._sessions.get(session_key)

    def get_or_create(self, session_key: str) -> S:
        with self._lock:
            sess = self._sessions.get(session_key)
            if sess is None:
                sess = self._session_factory(
                    key=session_key,
                    model=self._default_model_factory(),
                    conversation_id=self._default_cid(),
                )
                self._sessions[session_key] = sess
            return sess

    def invalidate(
        self,
        sess: S,
        *,
        clear_messages: bool = True,
        clear_conv_id: bool = True,
        regenerate_conversation_id: Optional[bool] = None,
    ) -> str:
        with self._lock:
            old_cid = sess.conv_id or sess.conversation_id
            if clear_messages:
                sess.messages.clear()
            if clear_conv_id:
                sess.conv_id = ""
            sess.chat_state.clear()
            sess.memory_context.clear()
            regen = (not self.allow_empty_conversation_id) if regenerate_conversation_id is None else regenerate_conversation_id
            sess.conversation_id = uuid.uuid4().hex if regen else ""
            sess.generation += 1
            invalidate_session_event(sess)
            sess.updated_at = time.time()
            sess.last_active = sess.updated_at
            return old_cid

    def reset(self, session_key: str) -> Optional[str]:
        with self._lock:
            sess = self._sessions.get(session_key)
            if sess is None:
                return None
            old_cid = self.invalidate(sess)
            self.save()
            return old_cid

    def reset_all(self) -> List[str]:
        with self._lock:
            old_ids = [self.invalidate(sess) for sess in self._sessions.values()]
            self.save()
            return [cid for cid in old_ids if cid]

    def rebind(self, new_sessions_file: str | Path) -> None:
        with self._lock:
            self.save()
            self.sessions_file = Path(new_sessions_file)
            self._sessions.clear()
            self.load()

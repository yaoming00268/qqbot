"""A local persisted control generation, polled by both bot processes and GUI."""
from __future__ import annotations

import asyncio
import contextlib
import json
from contextlib import contextmanager
import hashlib
import logging
import os
from pathlib import Path
import threading
import time
import uuid

from infra_io import atomic_json

logger = logging.getLogger("RuntimeControl")

_CONTROL_DEFAULTS_LOCK = threading.Lock()
_CONTROL_DEFAULTS = {"created_at": None, "unlink_stale": True}


@contextmanager
def control_defaults(*, created_at=None, unlink_stale=None):
    """Temporarily set RuntimeControl defaults across client initialization (including spawned threads)."""
    with _CONTROL_DEFAULTS_LOCK:
        previous = dict(_CONTROL_DEFAULTS)
        if created_at is not None:
            _CONTROL_DEFAULTS["created_at"] = float(created_at)
        if unlink_stale is not None:
            _CONTROL_DEFAULTS["unlink_stale"] = bool(unlink_stale)
    try:
        yield
    finally:
        with _CONTROL_DEFAULTS_LOCK:
            _CONTROL_DEFAULTS.clear()
            _CONTROL_DEFAULTS.update(previous)


def get_control_defaults() -> dict:
    with _CONTROL_DEFAULTS_LOCK:
        return dict(_CONTROL_DEFAULTS)


async def finish_thread(function, *args, **kwargs):
    """Join an already started IO operation before releasing its resources."""
    task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        with contextlib.suppress(Exception):
            await task
        raise


_DEFAULT_CONTROL_REL = Path("data/runtime_control.json")
CONTROL_PATH = _DEFAULT_CONTROL_REL


def control_path(home: str | Path | None = None) -> Path:
    """Resolve runtime_control.json anchored to home / QQBOT_HOME unless CONTROL_PATH was overridden."""
    if home is not None:
        return Path(home).expanduser().resolve() / _DEFAULT_CONTROL_REL
    configured = Path(CONTROL_PATH)
    if configured != _DEFAULT_CONTROL_REL or configured.is_absolute():
        return configured
    env_home = os.environ.get("QQBOT_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser().resolve() / _DEFAULT_CONTROL_REL
    return configured


def request_clear_all(*, home: str | Path | None = None) -> str:
    target = control_path(home)
    request_id = uuid.uuid4().hex
    atomic_json(target, {"id": request_id, "action": "clear_all_memory", "time": time.time()})
    return request_id


def request_stop(*, home: str | Path | None = None) -> str:
    target = control_path(home)
    request_id = uuid.uuid4().hex
    atomic_json(target, {"id": request_id, "action": "stop", "time": time.time()})
    return request_id


def session_generation(ai, key) -> int:
    generation = getattr(ai.get_or_create_session(key), "generation", 0)
    return generation if isinstance(generation, int) else 0


def generation_is_current(ai, key, generation) -> bool:
    sessions = getattr(ai, "_sessions", None)
    if isinstance(sessions, dict):
        session = sessions.get(key)
        return session is not None and session.generation == generation
    return session_generation(ai, key) == generation


class RuntimeControl:
    def __init__(self, namespace="default", *, created_at=None, unlink_stale=None, on_stop=None, home: str | Path | None = None):
        defaults = get_control_defaults()
        self.namespace = namespace
        if created_at is not None:
            self.created_at = float(created_at)
        elif defaults["created_at"] is not None:
            self.created_at = float(defaults["created_at"])
        else:
            self.created_at = time.time()
        self.unlink_stale = bool(defaults["unlink_stale"] if unlink_stale is None else unlink_stale)
        self.on_stop = on_stop
        self.control_file = control_path(home)
        digest = hashlib.sha256(namespace.encode("utf-8")).hexdigest()[:20]
        self.ack_path = self.control_file.parent / ("control_applied_" + digest + ".json")
        try:
            self.seen = json.loads(self.ack_path.read_text(encoding="utf-8")).get("id", "")
        except (OSError, ValueError):
            self.seen = ""
        current_msg = self._read()
        if current_msg.get("action") == "stop" and current_msg.get("id"):
            msg_time = current_msg.get("time", 0)
            if msg_time <= self.created_at:
                self.seen = current_msg.get("id")
                if self.unlink_stale:
                    with contextlib.suppress(OSError):
                        self.control_file.unlink(missing_ok=True)

    def _read(self):
        try:
            return json.loads(self.control_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    def poll(self, client):
        message = self._read()
        request_id = message.get("id", "")
        if not request_id or request_id == self.seen:
            return
        if message.get("action") == "clear_all_memory":
            coordinator = getattr(client, "_main_coordinator", None)
            if coordinator and coordinator.webchat:
                coordinator.webchat.runtime.invalidate()
            client.ai.reset_all_sessions()
            client.context_buffer.clear()
            client.memory_mgr.clear_all_memories()
            client._recent_messages_cache.clear()
            client._last_chat_replies.clear()
            clear_images = getattr(client, "_clear_image_context", None)
            if clear_images:
                clear_images()
            clear_emotion = getattr(client, "_get_emotion_history", None)
            if clear_emotion:
                clear_emotion().clear(self.namespace)
            client._cancel_all_media()
            atomic_json(self.ack_path, {"id": request_id})
            self.seen = request_id
            print("[CONTROL_ACK] " + json.dumps({"id": request_id, "action": message["action"], "status": "applied"}), flush=True)
        elif message.get("action") == "stop":
            msg_time = message.get("time", 0)
            if msg_time < self.created_at:
                self.seen = request_id
                if self.unlink_stale:
                    with contextlib.suppress(OSError):
                        self.control_file.unlink(missing_ok=True)
                return
            atomic_json(self.ack_path, {"id": request_id})
            self.seen = request_id
            print("[CONTROL_ACK] " + json.dumps({"id": request_id, "action": message["action"], "status": "stopping"}), flush=True)
            if callable(self.on_stop):
                try:
                    self.on_stop()
                except Exception as exc:
                    logger.warning("RuntimeControl on_stop callback failed: %s", exc)
            if hasattr(client, "graceful_stop"):
                try:
                    loop = asyncio.get_running_loop()
                    stop_task = loop.create_task(client.graceful_stop())
                    client._graceful_stop_task = stop_task
                except RuntimeError:
                    asyncio.run(client.graceful_stop())

    async def watch(self, client):
        while True:
            self.poll(client)
            # Detect persona edits while a generation is in progress as well.
            client.sync_system_prompt()
            if hasattr(client, "_tick_memory_archive"):
                client._tick_memory_archive()
            retry_archives = getattr(client.ai, "tick_archives", None)
            if retry_archives is not None:
                retry_archives()
            if hasattr(client, "_proactive_chat"):
                client._proactive_chat.tick()
            await asyncio.sleep(0.5)

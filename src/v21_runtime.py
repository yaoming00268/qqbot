# -*- coding: utf-8 -*-
"""QQBot v2.1 Live Runtime Bridge (v21_runtime.py).

Connects InnerStateStore, UnifiedMemoryEngine, reply_policy rhythm/delays,
and PluginManager into the live QQ message, proactive chat, webchat, and
MainChat orchestration loops with strict fault isolation.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

logger = logging.getLogger("V21Runtime")


def resolve_data_dir(app_config: Any, home_dir: Optional[str | Path] = None) -> Path:
    raw = str(getattr(getattr(app_config, "bot", None), "runtime_database_path", "") or "data/runtime.sqlite3")
    p = Path(raw)
    if not p.is_absolute() and home_dir is not None:
        p = Path(home_dir) / p
    return p.resolve().parent


def resolve_identity_db_path(app_config: Any, home_dir: Optional[str | Path] = None) -> Path:
    return resolve_data_dir(app_config, home_dir=home_dir) / "main_chat" / "identity.sqlite3"


def client_namespace(client: Any, fallback: str = "default") -> str:
    try:
        if hasattr(client, "_image_scope"):
            return str(client._image_scope("placeholder").rsplit(":", 2)[0] or fallback)
    except Exception:
        logger.debug("client_namespace fallback to %s", fallback, exc_info=True)
    return fallback


def client_scope(client: Any, conversation_id: str, is_group: bool = True) -> str:
    try:
        if hasattr(client, "_image_scope"):
            return str(client._image_scope(str(conversation_id), is_group=is_group))
    except Exception:
        logger.debug("client_scope fallback for %s", conversation_id, exc_info=True)
    prefix = "group" if is_group else "private"
    return f"default:{prefix}:{conversation_id}"


class V21Runtime:
    """Lazy, fault-isolated coordinator for QQBot v2.1 runtime capabilities."""

    def __init__(self, app_config: Any, *, data_dir: Optional[Path] = None, db_path: Optional[Path] = None) -> None:
        self.app_config = app_config
        self.data_dir = Path(data_dir) if data_dir is not None else resolve_data_dir(app_config)
        self.db_path = Path(db_path) if db_path is not None else (self.data_dir / "main_chat" / "identity.sqlite3")
        self._inner_state = None
        self._memory_v2 = None
        self._plugin_manager = None
        self._delivery_dlq = None
        self._group_ops = None
        self._anti_feedback = None

    @property
    def humanization_cfg(self):
        return getattr(self.app_config, "humanization", None)

    @property
    def memory_v2_cfg(self):
        return getattr(self.app_config, "memory_v2", None)

    @property
    def group_ops_cfg(self):
        return getattr(self.app_config, "group_ops", None)

    @property
    def plugins_cfg(self):
        return getattr(self.app_config, "plugins", None)

    def _humanization_enabled(self) -> bool:
        cfg = self.humanization_cfg
        return bool(getattr(cfg, "enabled", True)) if cfg is not None else True

    def _memory_v2_enabled(self) -> bool:
        cfg = self.memory_v2_cfg
        return bool(getattr(cfg, "enabled", True)) if cfg is not None else True

    def _plugins_enabled(self) -> bool:
        cfg = self.plugins_cfg
        return bool(getattr(cfg, "enabled", True)) if cfg is not None else True

    @property
    def inner_state(self):
        if self._inner_state is None:
            from inner_state import InnerStateStore
            self._inner_state = InnerStateStore(self.db_path)
        return self._inner_state

    @property
    def memory_v2(self):
        if self._memory_v2 is None:
            from memory_v2 import UnifiedMemoryEngine
            self._memory_v2 = UnifiedMemoryEngine(self.db_path)
        return self._memory_v2

    @property
    def delivery_dlq(self):
        if self._delivery_dlq is None:
            from delivery_guard import DeliveryDLQStore
            self._delivery_dlq = DeliveryDLQStore(self.db_path)
        return self._delivery_dlq

    @property
    def group_ops(self):
        if self._group_ops is None:
            from group_ops import GroupOpsStore
            self._group_ops = GroupOpsStore(self.db_path)
        return self._group_ops

    @property
    def anti_feedback(self):
        if self._anti_feedback is None:
            from memory_guard import AntiFeedbackTracker
            self._anti_feedback = AntiFeedbackTracker()
        return self._anti_feedback

    @property
    def plugin_manager(self):
        if self._plugin_manager is None:
            from plugin_system import PluginManager
            pcfg = self.plugins_cfg
            ext_raw = str(getattr(pcfg, "external_plugins_dir", "plugins") or "plugins")
            ext_dir = Path(ext_raw)
            if not ext_dir.is_absolute():
                ext_dir = self.data_dir.parent / ext_raw
            try:
                from skills.manager import default_skill_manager
                sm = default_skill_manager
            except Exception:
                sm = None
            mgr = PluginManager(
                self.data_dir,
                db_path=self.db_path,
                external_plugins_dir=ext_dir,
                skill_manager=sm,
            )
            if pcfg is None or getattr(pcfg, "load_builtin", True):
                mgr.load_builtin_plugins()
            mgr.discover_external_plugins()
            for disabled_id in (getattr(pcfg, "disabled_plugins", None) or ()):
                if mgr.get_plugin(disabled_id):
                    try:
                        mgr.set_enabled(disabled_id, False)
                    except Exception:
                        logger.debug("Skipping disabled plugin %s failed", disabled_id, exc_info=True)
            self._plugin_manager = mgr
        return self._plugin_manager

    def has_plugin_command(self, cmd: str) -> bool:
        """Return True when ``cmd`` belongs to an enabled v2.1/v2.2 plugin."""
        if not self._plugins_enabled():
            return False
        try:
            return bool(self.plugin_manager.has_command(cmd))
        except Exception:
            logger.debug("PluginManager has_command failed", exc_info=True)
            return False

    def on_inbound_message(
        self,
        namespace: str,
        scope: str,
        user_id: str,
        sender_name: str,
        text: str,
        *,
        is_group: bool = True,
        is_master: bool = False,
        message_id: str = "",
        sender_role: str = "",
        allow_command: bool = True,
    ):
        """Update mood inertia and run PluginManager command/observer hooks."""
        clean = str(text or "").strip()
        if self._humanization_enabled() and clean:
            try:
                self.inner_state.observe_message_sentiment(namespace, scope, clean)
            except Exception:
                logger.debug("InnerState observe_message_sentiment failed", exc_info=True)

        if not self._plugins_enabled():
            return None
        try:
            from plugin_system import PluginEvent
            ev = PluginEvent(
                scope=scope,
                user_id=str(user_id or ""),
                sender_name=str(sender_name or ""),
                text=clean,
                is_group=bool(is_group),
                is_master=bool(is_master),
                namespace=str(namespace or "default"),
                message_id=str(message_id or ""),
                sender_role=str(sender_role or ""),
            )
            if not allow_command and clean.startswith(("/", "!", "！", "／")):
                return None
            return self.plugin_manager.dispatch_message(ev)
        except Exception:
            logger.debug("PluginManager dispatch_message failed", exc_info=True)
            return None

    def prompt_enhancements(
        self,
        namespace: str,
        scope: str,
        user_text: str = "",
        *,
        user_id: str = "",
        is_master: bool = False,
        is_command: bool = False,
        consume_thought: bool = True,
        include_memory: bool = True,
    ) -> Dict[str, Any]:
        """Collect bounded v2.1 prompt context blocks (InnerState, Rhythm, 4D Memory, Plugins)."""
        out: Dict[str, Any] = {
            "inner_state_snapshot": "",
            "rhythm_hint": "",
            "memory_v2_block": "",
            "plugin_prompt_docs": "",
            "enable_inner_thought": False,
        }
        hcfg = self.humanization_cfg
        if self._humanization_enabled():
            try:
                hl_min = float(getattr(hcfg, "mood_half_life_minutes", 45.0) or 45.0)
                mood = self.inner_state.get_mood(namespace, scope, half_life_seconds=hl_min * 60.0)
                out["inner_state_snapshot"] = self.inner_state.build_prompt_snapshot(
                    namespace, scope, user_text, consume_thought=consume_thought, max_chars=120
                )
                out["enable_inner_thought"] = bool(getattr(hcfg, "enable_inner_thought", True))
                from reply_policy import plan_reply_rhythm
                plan = plan_reply_rhythm(
                    user_text,
                    mood=mood,
                    is_master=is_master,
                    is_command=is_command,
                )
                out["rhythm_hint"] = plan.prompt_hint
            except Exception:
                logger.debug("V21 prompt_enhancements humanization failed", exc_info=True)

        if include_memory and self._memory_v2_enabled() and str(user_text or "").strip():
            try:
                mcfg = self.memory_v2_cfg
                max_chars = int(getattr(mcfg, "max_prompt_chars", 900) or 900)
                dedup_enabled = bool(getattr(mcfg, "session_recall_dedup", True)) if mcfg is not None else True
                wiki_enabled = bool(getattr(mcfg, "wiki_enabled", True)) if mcfg is not None else True
                recalled = self.memory_v2.recall_unified(
                    namespace,
                    scope,
                    str(user_text or ""),
                    user_id=str(user_id or ""),
                    max_chars=max_chars,
                    session_id=str(scope or "") if dedup_enabled else "",
                    include_wiki=wiki_enabled,
                )
                out["memory_v2_block"] = str(recalled.get("prompt_block") or "")
            except Exception:
                logger.debug("V21 prompt_enhancements memory_v2 failed", exc_info=True)

        if self._plugins_enabled():
            try:
                out["plugin_prompt_docs"] = self.plugin_manager.format_prompt_docs()
            except Exception:
                logger.debug("V21 prompt_enhancements plugins failed", exc_info=True)

        return out

    def format_compact_context(self, enhancements: Dict[str, Any], max_chars: int = 1600) -> str:
        """Render v2.1 prompt enhancements as a compact text block for WebChat/User prompts."""
        parts: List[str] = []
        if enhancements.get("inner_state_snapshot"):
            parts.append(f"【内部状态】{enhancements['inner_state_snapshot']}")
        if enhancements.get("rhythm_hint"):
            parts.append(f"【回复节奏】{enhancements['rhythm_hint']}")
        if enhancements.get("enable_inner_thought"):
            parts.append("【潜台词协议】开口前可先在 <thought>15~30字直觉判断</thought> 中想好怎么接，发送前系统会剥离，绝不输出客服套话。")
        if enhancements.get("memory_v2_block"):
            parts.append(str(enhancements["memory_v2_block"]))
        if enhancements.get("plugin_prompt_docs"):
            parts.append(str(enhancements["plugin_prompt_docs"]))
        joined = "\n".join(parts)
        return joined[:max_chars]

    def run_before_reply(
        self,
        draft_text: str,
        scope: str,
        *,
        user_id: str = "",
        sender_name: str = "",
        is_group: bool = True,
        is_master: bool = False,
        namespace: str = "default",
    ) -> str:
        if not self._plugins_enabled():
            return draft_text
        try:
            from plugin_system import PluginEvent
            ev = PluginEvent(
                scope=scope, user_id=user_id, sender_name=sender_name,
                text="", is_group=is_group, is_master=is_master, namespace=namespace,
            )
            return self.plugin_manager.run_before_reply(draft_text, ev)
        except Exception:
            return draft_text

    def run_after_reply(
        self,
        sent_text: str,
        scope: str,
        *,
        user_id: str = "",
        sender_name: str = "",
        is_group: bool = True,
        is_master: bool = False,
        namespace: str = "default",
    ) -> None:
        if not self._plugins_enabled():
            return
        try:
            from plugin_system import PluginEvent
            ev = PluginEvent(
                scope=scope, user_id=user_id, sender_name=sender_name,
                text="", is_group=is_group, is_master=is_master, namespace=namespace,
            )
            self.plugin_manager.run_after_reply(sent_text, ev)
        except Exception:
            logger.debug("PluginManager run_after_reply failed", exc_info=True)

    def tick_idle(self, now: Optional[float] = None) -> List[Dict[str, Any]]:
        if not self._plugins_enabled():
            return []
        try:
            return self.plugin_manager.tick_idle(now=now)
        except Exception:
            return []

    def pop_proactive_hint(self, namespace: str, scope: str) -> str:
        if not self._humanization_enabled():
            return ""
        try:
            from proactive_chat import pop_proactive_thought_hint
            hcfg = self.humanization_cfg
            cap = int(getattr(hcfg, "proactive_daily_cap", 2) or 2)
            qs = int(getattr(hcfg, "quiet_hour_start", 0) or 0)
            qe = int(getattr(hcfg, "quiet_hour_end", 7) or 7)
            return pop_proactive_thought_hint(self.db_path, namespace, scope, daily_cap=cap, quiet_hours=(qs, qe))
        except Exception:
            return ""

    def bubble_delays(self, bubbles: Sequence[str], namespace: str = "default", scope: str = "global") -> List[float]:
        hcfg = self.humanization_cfg
        if not self._humanization_enabled() or (hcfg is not None and not getattr(hcfg, "enable_bubble_delays", True)):
            return [0.0 for _ in bubbles]
        try:
            from reply_policy import compute_bubble_delays
            mood = self.inner_state.get_mood(namespace, scope)
            return compute_bubble_delays(bubbles, energy=mood.energy)
        except Exception:
            return [0.0 for _ in bubbles]

    def guard_outbound_reply(self, text: str, *, allow_silent: bool = True, preserve_edges: bool = False) -> Dict[str, Any]:
        try:
            from delivery_guard import sanitize_outbound_reply
            return sanitize_outbound_reply(text, allow_silent=allow_silent, preserve_edges=preserve_edges)
        except Exception:
            return {
                "text": str(text or ""),
                "changed": False,
                "is_silent": False,
                "is_upstream_error": False,
                "error_reason": "",
            }

    def record_bot_output(self, scope: str, text: str) -> None:
        try:
            self.anti_feedback.record_bot_reply(scope, text)
        except Exception as exc:
            logger.debug("record_bot_output failed (scope=%s): %s", scope, exc)

    def enqueue_delivery_dlq(
        self,
        namespace: str,
        scope: str,
        target_type: str,
        target_id: str,
        content: str,
        *,
        user_id: str = "",
        source: str = "",
        error_code: str = "",
        error_message: str = "",
    ) -> Optional[Dict[str, Any]]:
        gcfg = self.group_ops_cfg
        if gcfg is not None and not getattr(gcfg, "dlq_enabled", True):
            return None
        try:
            max_retries = int(getattr(gcfg, "dlq_max_retries", 3) or 3)
            return self.delivery_dlq.enqueue(
                namespace,
                scope,
                target_type,
                target_id,
                content,
                user_id=user_id,
                source=source,
                error_code=error_code,
                error_message=error_message,
                max_retries=max_retries,
            )
        except Exception:
            logger.debug("enqueue_delivery_dlq failed", exc_info=True)
            return None

    def pop_unread_dlq(self, namespace: str, scope: str, *, user_id: str = "", limit: int = 3) -> List[Dict[str, Any]]:
        gcfg = self.group_ops_cfg
        if gcfg is not None and (not getattr(gcfg, "dlq_enabled", True) or not getattr(gcfg, "unread_flush_on_speech", True)):
            return []
        try:
            return self.delivery_dlq.pop_pending_unread(namespace, scope, user_id=user_id, limit=limit)
        except Exception:
            return []

    def on_group_join(
        self,
        namespace: str,
        scope: str,
        user_id: str,
        user_name: str,
        *,
        is_group: bool = True,
    ):
        if not self._plugins_enabled():
            return None
        gcfg = self.group_ops_cfg
        if gcfg is not None and (not getattr(gcfg, "enabled", True) or not getattr(gcfg, "welcome_enabled", True)):
            return None
        try:
            from plugin_system import PluginEvent
            ev = PluginEvent(
                scope=scope,
                user_id=str(user_id or ""),
                sender_name=str(user_name or ""),
                text="",
                is_group=bool(is_group),
                is_master=False,
                namespace=str(namespace or "default"),
            )
            return self.plugin_manager.dispatch_group_join(ev)
        except Exception:
            logger.debug("on_group_join dispatch failed", exc_info=True)
            return None

    def run_sleep_maintenance(self, namespace: str, scope: str) -> Dict[str, Any]:
        mcfg = self.memory_v2_cfg
        if mcfg is not None and not getattr(mcfg, "sleep_maintenance_enabled", True):
            return {"skipped": True, "summary": "sleep_maintenance_enabled=false"}
        return self.memory_v2.sleep_consolidate(namespace, scope)

    def close(self) -> None:
        """Release cached plugin executors and persistent SQLite handles cleanly."""
        pm = getattr(self, "_plugin_manager", None)
        if pm is not None and hasattr(pm, "shutdown"):
            try:
                pm.shutdown()
            except Exception:
                logger.debug("PluginManager shutdown failed", exc_info=True)
        for attr in ("_inner_state", "_memory_v2", "_delivery_dlq", "_group_ops"):
            store = getattr(self, attr, None)
            if store is not None and hasattr(store, "close"):
                try:
                    store.close()
                except Exception:
                    logger.debug("Store %s close failed", attr, exc_info=True)


def for_client(client: Any) -> Optional[V21Runtime]:
    """Return or lazily create a V21Runtime bound to a client instance."""
    if client is None or getattr(client, "app_config", None) is None:
        return None
    db_path = resolve_identity_db_path(client.app_config)
    cached = getattr(client, "_v21_runtime", None)
    if not isinstance(cached, V21Runtime) or cached.db_path != db_path:
        if isinstance(cached, V21Runtime):
            cached.close()
        cached = client._v21_runtime = V21Runtime(client.app_config, db_path=db_path)
    return cached

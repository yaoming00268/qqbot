# -*- coding: utf-8 -*-
"""Shared lifecycle, prompt sync, DLQ/plugin dispatch, and feed emission for bot transports."""
from __future__ import annotations

import asyncio
from collections import deque
import logging
from pathlib import Path
import time
from typing import Any, Awaitable, Callable, Dict, List, Optional

from chat_transport import (
    FeedCallback,
    FeedEvent,
    TransportCapabilities,
    stdout_feed_sink,
)
from media_integration import MediaClientMixin
from prompt_builder import compose_system_prompt


def split_message(
    text: str,
    max_length: int = 1200,
    first_chunk_prefix: str = "",
) -> List[str]:
    """Split long text into QQ-safe chunks without breaking on max_length <= 0."""
    text = text.strip()
    if not text:
        return []

    safe_max = int(max_length) if (max_length is not None and max_length > 0) else 1200

    prefix = first_chunk_prefix.strip()
    prefix_str = f"{prefix} " if prefix else ""
    if len(prefix_str) >= safe_max:
        prefix_str = ""
    first_max = safe_max - len(prefix_str)

    if len(prefix_str + text) <= safe_max:
        return [f"{prefix_str}{text}"]

    chunks: List[str] = []
    paragraphs = text.split("\n")
    current_chunk = ""
    is_first = True

    for para in paragraphs:
        target_limit = first_max if is_first else safe_max
        if len(current_chunk) + len(para) + (1 if current_chunk else 0) <= target_limit:
            current_chunk = f"{current_chunk}\n{para}" if current_chunk else para
        else:
            if current_chunk.strip():
                if is_first:
                    chunks.append(f"{prefix_str}{current_chunk.strip()}")
                    is_first = False
                else:
                    chunks.append(current_chunk.strip())
                current_chunk = ""

            while len(para) > (first_max if is_first else safe_max):
                lim = first_max if is_first else safe_max
                part = para[:lim].strip()
                if part:
                    if is_first:
                        chunks.append(f"{prefix_str}{part}")
                        is_first = False
                    else:
                        chunks.append(part)
                para = para[lim:]
            current_chunk = para

    if current_chunk.strip():
        if is_first:
            chunks.append(f"{prefix_str}{current_chunk.strip()}")
        else:
            chunks.append(current_chunk.strip())

    return [c for c in chunks if c.strip()]


class BaseBotClient(MediaClientMixin):
    """Shared base for Official QQ (`GeminiQQBot`) and OneBot (`OneBotClient`)."""

    _group_session_prefix: str = "group_"
    _log_tag: str = "Bot"

    def _init_base_state(
        self,
        *,
        config: Any,
        antigravity_client: Any,
        persona_manager: Any,
        memory_manager: Any,
        feed_callback: Optional[FeedCallback] = None,
        dedup_maxlen: int = 400,
    ) -> None:
        self.app_config = config
        self.ai = antigravity_client
        self.personas = persona_manager
        self.memory_mgr = memory_manager
        self.start_time = time.time()
        self._feed_callback: FeedCallback = feed_callback or stdout_feed_sink
        self._last_prompt_sync_at: float = 0.0
        self._last_prompt_sig: Optional[tuple[str, int, bool]] = None
        self._group_persona_fingerprints: Dict[str, tuple[str, str, str, str]] = {}
        self._graceful_stopped: bool = False
        self._graceful_stop_task: Optional[asyncio.Task[Any]] = None
        self._processed_msg_ids: deque[Any] = deque(maxlen=dedup_maxlen)
        self._queued_msg_ids: deque[Any] = deque(maxlen=dedup_maxlen)

    @property
    def capabilities(self) -> TransportCapabilities:
        return TransportCapabilities()

    async def send_text(
        self,
        target: str,
        message: Any,
        *,
        is_group: bool = True,
        reply_to: str = "",
        msg_seq: int = 1,
        **kwargs: Any,
    ) -> Dict[str, Any]:
        raise NotImplementedError(f"{type(self).__name__} must implement send_text")

    async def send_media(
        self,
        target: str,
        media: Any,
        *,
        is_group: bool = True,
        reply_to: str = "",
        **kwargs: Any,
    ) -> Dict[str, Any]:
        raise NotImplementedError(f"{type(self).__name__} must implement send_media")

    async def send_action(
        self,
        action: str,
        params: Dict[str, Any],
        timeout: Optional[float] = None,
        *,
        terminal_status: str = "",
    ) -> Dict[str, Any]:
        raise NotImplementedError(f"{type(self).__name__} does not support send_action")

    def _claim_processed_msg_id(self, msg_id: Any) -> bool:
        """Atomically check-and-record a processed message identifier."""
        if not msg_id:
            return True
        if msg_id in self._processed_msg_ids:
            return False
        self._processed_msg_ids.append(msg_id)
        return True

    def _claim_queued_msg_id(self, msg_id: Any) -> bool:
        """Atomically check-and-record an inbound message identifier at queue time."""
        if not msg_id:
            return True
        if msg_id in self._processed_msg_ids or msg_id in self._queued_msg_ids:
            return False
        self._queued_msg_ids.append(msg_id)
        return True

    def _emit_feed(self, event: FeedEvent) -> None:
        try:
            self._feed_callback(event)
        except Exception:
            logging.getLogger(self._log_tag).debug("feed callback failed", exc_info=True)

    def _emit_feed_action(
        self,
        group_id: str,
        action: str,
        reason: str = "",
        reply: str = "",
        *,
        target: str = "",
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._emit_feed(
            FeedEvent(
                kind="action",
                time=time.strftime("%H:%M:%S"),
                group_id=str(group_id),
                action=action,
                reason=reason,
                reply=reply,
                target=str(target),
                extra=dict(extra or {}),
            )
        )

    def _emit_feed_msg(
        self,
        group_id: str,
        user_id: str,
        sender: str,
        message_id: str,
        content: str,
        *,
        is_at_bot: bool = False,
        extra: Optional[Dict[str, Any]] = None,
    ) -> None:
        self._emit_feed(
            FeedEvent(
                kind="message",
                time=time.strftime("%H:%M:%S"),
                group_id=str(group_id),
                sender=sender,
                user_id=str(user_id),
                message_id=str(message_id),
                content=content,
                is_at_bot=is_at_bot,
                extra=dict(extra or {}),
            )
        )

    def _group_session_key(self, gid: str) -> str:
        return self._chat_session_key(f"{self._group_session_prefix}{gid}")

    def sync_system_prompt(self, force_reload: bool = False, *, force: Optional[bool] = None) -> None:
        """Unified prompt sync with effective 1.5s config-reload throttle and forwarded force flag."""
        should_force = force_reload if force is None else bool(force or force_reload)
        now_mono = time.monotonic()
        last_sync = getattr(self, "_last_prompt_sync_at", 0.0)
        throttled = (
            not should_force
            and last_sync > 0.0
            and (now_mono - last_sync) < 1.5
        )
        cfg_file = Path(getattr(self, "config_path", None) or "config.yaml")
        cfg_mtime: Optional[float] = None
        try:
            if cfg_file.is_file():
                cfg_mtime = cfg_file.stat().st_mtime
        except OSError:
            cfg_mtime = None
        if throttled and cfg_mtime is not None and cfg_mtime != getattr(self, "_config_mtime", None):
            throttled = False
        log = logging.getLogger(self._log_tag)

        cfg_changed = False
        if not throttled:
            try:
                from voice_live import reload_config
                cfg_changed = bool(reload_config(self, force=should_force))
                if cfg_changed:
                    log.info("[%s] 已应用保存的行为与语音配置，当前声音：%s", self._log_tag, self.app_config.voice.character)
            except Exception as e:
                log.debug("热重载配置异常: %s", e)
            if cfg_mtime is not None:
                self._config_mtime = cfg_mtime
            self._last_prompt_sync_at = now_mono

        group_fp_changed = self._sync_group_fingerprints(log)
        personas_changed = self._personas_changed()
        if throttled and not personas_changed and not cfg_changed and not group_fp_changed:
            return
        self._last_prompt_sync_at = now_mono

        if personas_changed:
            log.info("人设配置已更新，当前生效人设: 【%s】", self.personas.active_persona_name)

        active_persona = self.personas.get_active_persona()
        bot_cfg = self.app_config.bot
        protocol_mode = "console" if getattr(self.ai, "supports_console_tools", True) else "json_decision"
        prompt_sig = (
            active_persona.prompt,
            bot_cfg.max_reply_length,
            bot_cfg.enable_action_descriptions,
            bot_cfg.bot_name,
            bot_cfg.reply_char_limit,
            bot_cfg.get_master_name(""),
            protocol_mode,
        )
        if (
            not should_force
            and not cfg_changed
            and not personas_changed
            and not group_fp_changed
            and getattr(self, "_last_prompt_sig", None) == prompt_sig
        ):
            return
        self._last_prompt_sig = prompt_sig
        self.ai.system_prompt = compose_system_prompt(
            base_prompt=active_persona.prompt,
            max_reply_length=bot_cfg.max_reply_length,
            enable_action_descriptions=bot_cfg.enable_action_descriptions,
            bot_names=[active_persona.name],
            master_name=bot_cfg.get_master_name(""),
            bot_name=bot_cfg.bot_name,
            reply_char_limit=bot_cfg.reply_char_limit,
            protocol_mode=protocol_mode,
            include_skills=not getattr(self.ai, "supports_console_tools", True),
        )

    def _sync_group_fingerprints(self, log: logging.Logger) -> bool:
        current_settings = getattr(self.app_config.bot, "group_settings", {}) or {}
        current_fps = {
            str(gid): (
                getattr(grp, "persona", "") or "",
                getattr(grp, "master_name", "") or "",
                getattr(grp, "master_title", "") or "",
                getattr(grp, "master_id", "") or "",
            )
            for gid, grp in current_settings.items()
        }
        changed = False
        existing = getattr(self, "_group_persona_fingerprints", {})
        if existing:
            for gid in set(existing) | set(current_fps):
                old_fp = existing.get(gid, ("", "", "", ""))
                new_fp = current_fps.get(gid, ("", "", "", ""))
                if old_fp[1:] != new_fp[1:]:
                    changed = True
                    skey = self._group_session_key(gid)
                    self.ai.reset_session(skey)
                    self.ai.reset_session(f"__work__:{skey}")
                    self._cancel_media(self._make_media_context(
                        session_key=skey, user_id="", conversation_id=gid, is_group=True,
                    ))
                    log.info(
                        "🔄 [%s] 群 %s 独立人设/主人配置变更(%s -> %s)，已失效并重置该群会话。",
                        self._log_tag, gid, old_fp[0], new_fp[0],
                    )
        self._group_persona_fingerprints = dict(current_fps)
        return changed

    async def _run_v21_inbound(
        self,
        *,
        conv_id: str,
        user_id: str,
        display_name: str,
        text: str,
        send_text: Callable[[str], Awaitable[Any]],
        is_group: bool,
        is_master: bool,
        message_id: str = "",
        sender_role: str = "",
        dlq_user_id: str = "",
    ) -> bool:
        """Pop DLQ once and run v21.on_inbound_message() once. Returns True if handled."""
        log = logging.getLogger(self._log_tag)
        try:
            import v21_runtime
            v21 = v21_runtime.for_client(self)
            if v21 is None:
                return False
            ns = v21_runtime.client_namespace(self)
            sc = self._image_scope(conv_id, is_group=is_group)
            for dlq_item in v21.pop_unread_dlq(ns, sc, user_id=dlq_user_id, limit=2):
                try:
                    await send_text(dlq_item["plain_fallback"] or dlq_item["content"])
                    v21.delivery_dlq.mark_delivered(dlq_item["dlq_id"])
                except Exception as dlq_err:
                    v21.delivery_dlq.mark_failed(dlq_item["dlq_id"], str(dlq_err))
            v21_resp = v21.on_inbound_message(
                ns,
                sc,
                user_id,
                display_name,
                text,
                is_group=is_group,
                is_master=is_master,
                message_id=message_id,
                sender_role=sender_role,
            )
            if v21_resp and v21_resp.handled:
                if v21_resp.reply_text:
                    await send_text(v21_resp.reply_text)
                return True
        except Exception as err:
            log.warning("[%s] %s v2.1 插件/DLQ 分发异常: %s", self._log_tag, conv_id, err)
        return False

    def _build_v21_prompt_kwargs(
        self,
        *,
        group_id: str,
        user_id: str,
        text: str,
        is_master: bool,
        is_group: bool = True,
    ) -> Dict[str, Any]:
        try:
            import v21_runtime
            v21 = v21_runtime.for_client(self)
            if v21 is not None:
                conv_id = group_id if is_group else user_id
                return v21.prompt_enhancements(
                    v21_runtime.client_namespace(self),
                    self._image_scope(conv_id, is_group=is_group),
                    text,
                    user_id=user_id,
                    is_master=is_master,
                    is_command=False,
                    consume_thought=True,
                    include_memory=True,
                )
        except Exception as err:
            logging.getLogger(self._log_tag).debug("v21 prompt enhancements skipped: %s", err)
        return {}

    def _compose_turn_system_prompt(
        self,
        *,
        persona: Any,
        group_id: str = "",
        user_id: str = "",
        text: str = "",
        is_master: bool = False,
        is_group: bool = True,
        bot_names: Optional[List[str]] = None,
    ) -> str:
        """Single unified system-prompt builder for both group and private turns."""
        bot_cfg = self.app_config.bot
        protocol_mode = "console" if getattr(self.ai, "supports_console_tools", True) else "json_decision"
        v21_kwargs = self._build_v21_prompt_kwargs(
            group_id=group_id,
            user_id=user_id,
            text=text,
            is_master=is_master,
            is_group=is_group,
        )
        names = bot_names if bot_names is not None else [getattr(persona, "name", "")]
        return compose_system_prompt(
            base_prompt=getattr(persona, "prompt", ""),
            max_reply_length=bot_cfg.max_reply_length,
            enable_action_descriptions=bot_cfg.enable_action_descriptions,
            bot_names=names,
            master_name=bot_cfg.get_master_name(group_id if is_group else ""),
            bot_name=bot_cfg.bot_name,
            reply_char_limit=bot_cfg.reply_char_limit,
            protocol_mode=protocol_mode,
            include_skills=not getattr(self.ai, "supports_console_tools", True),
            **v21_kwargs,
        )

    async def _before_graceful_stop(self) -> None:
        """Subclass hook executed at the start of graceful_stop()."""

    async def _close_transport(self) -> None:
        """Subclass hook executed after runtime close to tear down transport connections."""

    async def graceful_stop(self) -> None:
        log = logging.getLogger(self._log_tag)
        task = getattr(self, "_graceful_stop_task", None)
        if task is None or task.done():
            try:
                self._graceful_stop_task = asyncio.current_task()
            except RuntimeError:
                pass
        if getattr(self, "_graceful_stopped", False):
            if task and not task.done():
                try:
                    current = asyncio.current_task()
                except RuntimeError:
                    current = None
                if task is not current:
                    await task
            return
        self._graceful_stopped = True
        await self._before_graceful_stop()
        self._cancel_all_media()

        mem_enabled = self.app_config.bot.memory_enabled and hasattr(self, "memory_mgr") and hasattr(self, "ai")
        if mem_enabled and self._ai_is_local_only() and self._can_archive_memory_on_shutdown():
            try:
                log.info("🛑 [%s] 正在通过网页端临时对话归档 Skill 整理本次会话记忆（用完即删）...", self._log_tag)
                await self.memory_mgr.summarize_and_save_session(self.ai)
            except Exception as me:
                log.warning("网页端临时对话整理群记忆异常: %s", me)

        await self._close_runtime()
        await self._close_transport()

        if mem_enabled:
            try:
                if self._ai_is_local_only():
                    self.memory_mgr.close_run()
                else:
                    log.info("🛑 [%s] 正在关闭，大模型开始整理本次会话群记忆与群人物刻写...", self._log_tag)
                    await self.memory_mgr.summarize_and_save_session(self.ai)
                    self.memory_mgr.close_run()
            except Exception as me:
                log.warning("关闭整理群记忆异常: %s", me)

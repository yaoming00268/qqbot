# -*- coding: utf-8 -*-
"""
OneBot v11 Client for Local QQNT Account (NapCatQQ / LiteLoaderQQNT / LLOneBot).
Enables operating the user's personal QQ account (小号) as the AI Bot,
sharing the exact same Gemini 3.8 engine, character personas, memory compression,
and autonomous group chatting logic.
"""

from __future__ import annotations

from persona_isolation import persona_bound, persona_for
import asyncio
import contextlib
import json
import logging
import os
import random
import re
import time
from collections import deque
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import websockets
from websockets.exceptions import ConnectionClosed

from antigravity_client import AntigravityClient, AgentServiceError, SessionInvalidatedError
from base_bot_client import BaseBotClient
from chat_transport import ONEBOT_CAPABILITIES, TransportCapabilities
from config import AppConfig
from group_memory import GroupMemoryManager, GroupContextBuffer
from onebot_helpers import (
    build_onebot_quoted_annotation,
    clean_cq_mentions,  # noqa: F401
    describe_poke_action,
    extract_reply_id,
    validate_outbox_guard,
)
from onebot_handlers import OneBotHandlersMixin
from onebot_media import OneBotMediaMixin
from onebot_transport import OneBotTransportMixin
from persona_manager import PersonaManager
from prompt_builder import (
    compose_system_prompt,
    compose_user_prompt,
    compose_autonomous_decision_prompt,
    parse_ai_decision_and_reply,
    check_safety_policy_risk,
    strip_action_descriptions,
    deflect_preaching,
    _extract_json_candidate,
    AIDecisionResult
)
from image_handler import has_qq_images, image_source_label, process_multimodal_message, strip_multimodal_tags
from messaging import (OutboundText, SendError, SendUnknown, split_text, is_master_user,
                       MESSAGE_ACTIONS, check_onebot_response)
from runtime_control import generation_is_current, session_generation

logger = logging.getLogger("OneBotClient")
logger.setLevel(logging.INFO)


class OneBotClient(OneBotTransportMixin, OneBotMediaMixin, OneBotHandlersMixin, BaseBotClient):
    """
    基于 OneBot v11 正向 WebSocket 的客户端。
    支持连接到本地 QQNT 客户端扩展 (NapCat / LLOneBot / Lagrange / GoCQ)。
    """

    _group_session_prefix: str = "onebot_group_"
    _log_tag: str = "OneBot"

    def __init__(
        self,
        config: AppConfig,
        antigravity_client: AntigravityClient,
        persona_manager: Optional[PersonaManager] = None,
        memory_manager: Optional[GroupMemoryManager] = None
    ):
        memory_mgr = memory_manager or GroupMemoryManager(
            storage_dir="data/memories",
            max_entries=config.bot.memory_max_entries
        )
        self._init_base_state(
            config=config,
            antigravity_client=antigravity_client,
            persona_manager=persona_manager or PersonaManager(),
            memory_manager=memory_mgr,
            dedup_maxlen=2000,
        )
        self.context_buffer = GroupContextBuffer(max_buffer_size=50)

        # 群成员昵称缓存
        self._group_members_cache: Dict[str, Dict[str, str]] = {}

        # 账号配置
        self.account_key = self.app_config.onebot.active_account
        self.account_config = self.app_config.onebot.get_active_account()
        if self.ai and hasattr(self.ai, "bind_account"):
            self.ai.bind_account(self.account_key)

        # 运行状态
        self.self_id: str = ""
        self.ws: Optional[websockets.WebSocketClientProtocol] = None
        self._is_running: bool = False
        self._echo_counter: int = 1
        self._pending_echoes: Dict[str, asyncio.Future] = {}
        self._echo_terminal_status: Dict[str, str] = {}

        # 冷却、去重与交互轮次计数
        self._last_autonomous_reply_time: Dict[str, float] = {}
        self._interaction_turn_counts: Dict[str, int] = {}
        self._recent_messages_cache: Dict[str, dict] = {}
        self._event_tasks = set()
        self._main_task: Optional[asyncio.Task] = None
        self._stop_event = asyncio.Event()
        self._identity_confirmed: bool = False
        self._handshake_event_buffer: list = []
        self._init_media_runtime()

        self.sync_system_prompt()

    @property
    def capabilities(self) -> TransportCapabilities:
        return ONEBOT_CAPABILITIES



















    def _bot_names(self, group_id="", *, key=""):
        persona = persona_for(self, str(group_id), key)
        return list(dict.fromkeys(name for name in
            [self.app_config.bot.bot_name, self.account_config.name, persona.name, *persona.aliases] if name))

    def _validate_outbox_guard(self, guard_meta, row, metadata) -> bool:
        return validate_outbox_guard(self, guard_meta, row, metadata)

    def _queue_event(self, data, *, _reference_resolved=False, _received_at=None):
        """Keep the websocket reader free to process receipts and new messages."""
        from conversation_runtime import EventContext
        if data.get("self_id") and not self.self_id:
            incoming_sid = str(data["self_id"]).strip()
            configured_uid = str(getattr(self.account_config, "account_id", "") or "").strip()
            if configured_uid and incoming_sid != configured_uid:
                logger.warning("忽略与配置不匹配的事件 self_id: %s (预期: %s)", incoming_sid, configured_uid)
            elif not configured_uid:
                self.self_id = incoming_sid
        data = self._prepare_file_event(data)
        if data.get("post_type") not in ("message", "notice"):
            return
        if data.get("post_type") == "notice":
            ntype = str(data.get("notice_type", "")).lower()
            stype = str(data.get("sub_type", "")).lower()
            if ntype in ("group_decrease", "group_recall", "friend_recall"):
                n_group = str(data.get("group_id", "") or "")
                n_user = str(data.get("user_id", "") or "")
                n_scope = f"onebot:{self.account_key}:{'group' if n_group else 'private'}:{n_group or n_user or 'notice'}"
                n_id = f"{ntype}_{data.get('message_id') or n_user}_{int(time.time()*1000)}"
                event = EventContext(n_scope, n_id, _received_at or time.time(),
                                     owner=n_scope + ":" + n_user, text="", sender_name="")
                self._get_runtime().submit_chat(event, lambda: self._handle_notice_event(data), batchable=False)
                return
        is_group = bool(data.get("group_id"))
        target = str(data.get("group_id") if is_group else (data.get("user_id") or data.get("sender_id") or ""))
        if not target or str(data.get("user_id", "") or data.get("sender_id", "")) == self.self_id:
            return
        if data.get("message_id") and self._event_identity(data) in self._processed_msg_ids:
            return
        if data.get("post_type") == "notice":
            ntype = str(data.get("notice_type", "")).lower()
            stype = str(data.get("sub_type", "")).lower()
            if ntype == "group_increase":
                target_uid = str(data.get("user_id", "") or "")
                if not target_uid or (self.self_id and target_uid == self.self_id):
                    return
                scope = f"onebot:{self.account_key}:group:{target}"
                event = EventContext(scope, f"join_{target_uid}_{int(time.time()*1000)}", _received_at or time.time(),
                                     owner=scope + ":" + target_uid, text="", sender_name="")
                from persona_isolation import effective_persona
                event.persona = effective_persona(self, str(target), key=f"onebot_group_{target}").model_copy(deep=True)
                self._get_runtime().submit_chat(event, lambda: self._handle_notice_event(data), batchable=False)
                return
            if not (ntype in ("poke", "group_poke", "friend_poke") or (ntype == "notify" and stype == "poke")):
                return
            if not self.self_id or str(data.get("target_id", "")) != self.self_id:
                return
        segments = data.get("message") if isinstance(data.get("message"), list) else None
        raw = data.get("raw_message") or data.get("message") or ""
        clean, at_bot, _ = clean_cq_mentions(raw if isinstance(raw, str) else "", self.self_id,
            segments=segments, bot_names=self._bot_names(target if is_group else "",
                key=f"onebot_{'group' if is_group else 'private'}_{target}"))
        clean_cmd = strip_multimodal_tags(clean)
        sender = data.get("sender") or {}
        name = sender.get("card") or sender.get("nickname") or ""
        directed = (not is_group or at_bot or data.get("post_type") == "notice" or
                    clean_cmd.startswith(("/", "／")) or
                    self.app_config.bot.is_master(target, str(data.get("user_id", "")), name))
        scope = f"onebot:{self.account_key}:{'group' if is_group else 'private'}:{target}"
        event = EventContext(scope, str(data.get("message_id", "")), _received_at or time.time(),
                             owner=scope + ":" + str(data.get("user_id", "")), text=clean, sender_name=name)
        if data.get("post_type") == "message":
            self._observe_chat(scope, event.message_id, data.get("user_id", ""), clean, event.received_at)
        if is_group and data.get("post_type") == "message":
            self._proactive_chat.observe(target, event.message_id, received_at=event.received_at)
        from persona_isolation import effective_persona
        from conversation_routing import source_base
        event.persona = effective_persona(self, str(target) if is_group else "",
            key=source_base(self, target, is_group)).model_copy(deep=True)
        runtime = self._get_runtime()
        from media_router import parse_media_intent, is_work_request, is_priority_control
        intent = parse_media_intent(clean, self.app_config.media.default_image_count) if directed else None
        has_images = has_qq_images(raw, segments)
        if is_group and has_images:
            self._emit_group_feed(target, data.get("user_id", ""), name or "群友", event.message_id,
                                  clean, at_bot, pending=True)
        reply_id = extract_reply_id(raw, segments)
        has_reference = bool(reply_id) or any(seg.get("type") == "reply" for seg in (segments or []) if isinstance(seg, dict)) or "[CQ:reply," in str(raw)
        cached_quoted = self._recent_messages_cache.get(reply_id) if reply_id else None
        has_quoted_images = bool(
            cached_quoted
            and (
                cached_quoted.get("image_analyses")
                or has_qq_images(cached_quoted.get("raw_message"), (cached_quoted.get("image_message") or {}).get("message"))
            )
        )
        is_image_inquiry = bool(
            has_reference and re.search(r"(?:(?<!意|企|蓝|试)图(?:片|像|文)?|照片|相片|插画|壁纸|截图|表情包?|image|pic|picture|photo|sticker)", clean, re.I)
        )
        if (directed and reply_id and not cached_quoted and not _reference_resolved
                and not has_images and not is_image_inquiry and not is_priority_control(clean)):
            self._track_task(asyncio.create_task(self._resolve_and_queue_reference(data, reply_id, event.received_at)))
            return
        unknown_reference = has_reference and not cached_quoted and not _reference_resolved
        if directed and is_priority_control(clean):
            async def run_priority():
                event.lane = "chat"
                from conversation_runtime import current_event
                token = current_event.set(event)
                try:
                    await self._dispatch_event(data)
                finally:
                    current_event.reset(token)
            self._track_task(asyncio.create_task(run_priority()))
            return
        if (is_group and runtime.buffer_seconds > 0 and not is_priority_control(clean)
                and not (directed and is_work_request(clean))):
            async def record_fragment():
                if has_images or has_quoted_images or is_image_inquiry or unknown_reference:
                    await self._handle_group_message(data, _batch_record_only=True)
                else:
                    self._record_passive_event(data, clean, name)
            runtime.submit_chat(event, lambda: self._dispatch_event(data), directed=directed,
                                record_only=record_fragment, coalesce=True,
                                batchable=not clean_cmd.startswith(("/", "／")))
        elif ((directed or has_images and self._passive_group_autonomous_enabled()) and not is_priority_control(clean)
                and (has_images or unknown_reference or has_quoted_images or is_image_inquiry)):
            try:
                job_id = runtime.submit_work(event, clean or "查看 QQ 图片", lambda: self._dispatch_event(data))
                logger.info("消息 %s 已进入后台任务队列 %s", event.message_id, job_id)
            except SendError as se:
                logger.warning("消息 %s 进入后台任务队列失败: %s", event.message_id, se)
        else:
            runtime.submit_chat(event, lambda: self._dispatch_event(data), directed=directed,
                record_only=(lambda: self._record_passive_event(data, clean, name)) if is_group else None,
                batchable=data.get("post_type") == "message" and not clean_cmd.startswith(("/", "／")) and not is_work_request(clean),
                coalesce=is_group and data.get("post_type") == "message" and not is_priority_control(clean)
                         and not (directed and is_work_request(clean)))

    async def _resolve_and_queue_reference(self, data, reference, received_at):
        """Fetch metadata independently, then queue only actual image work."""
        group = str(data.get("group_id") or "")
        peer = str(data.get("user_id") or "")
        session_key = self._chat_session_key(f"onebot_group_{group}" if group else f"onebot_private_{peer}")
        generation = session_generation(self.ai, session_key)
        info = {"message_id": reference, "group_id": group or None,
                "private_user_id": None if group else peer, "image_analyses": [], "clean_text": ""}
        stored = await self._stored_image_reference(group or peer, reference, is_group=bool(group))
        if stored:
            self._cache_recent_message(reference, stored)
            self._queue_event(data, _reference_resolved=True, _received_at=received_at)
            return
        try:
            response = await self.send_action("get_msg", {"message_id": int(reference) if reference.lstrip("-").isdigit() else reference}, timeout=3)
            source = dict(response.get("data") or {})
            if group:
                if source.get("message_type") == "private" or source.get("group_id") is not None and str(source["group_id"]) != group:
                    raise ValueError("Referenced message belongs to another conversation")
                source["group_id"] = group
            elif (source.get("group_id") or source.get("message_type") == "group"
                  or str(source.get("user_id") or "") != peer):
                raise ValueError("Referenced private message belongs to another peer")
            source["message_id"] = reference
            raw = source.get("raw_message") or ""
            segments = source.get("message") if isinstance(source.get("message"), list) else None
            clean, _, _ = clean_cq_mentions(raw, self.self_id, segments=segments)
            sender = source.get("sender") or {}
            info.update(user_id=str(source.get("user_id") or ""), nickname=sender.get("card") or sender.get("nickname") or "群友",
                        clean_text=clean, raw_message=raw, image_message=source, time=source.get("time") or received_at)
            if has_qq_images(raw, segments):
                info["image_analyses"] = [{"summary": "引用图片待识别"}]
        except Exception as error:
            logger.debug("引用消息元数据暂不可用: %s", error)
        if not generation_is_current(self.ai, session_key, generation):
            return
        self._recent_messages_cache[reference] = info
        if len(self._recent_messages_cache) > 120:
            self._recent_messages_cache.pop(next(iter(self._recent_messages_cache)))
        self._queue_event(data, _reference_resolved=True, _received_at=received_at)

    def _event_identity(self, data):
        is_group = data.get("message_type") != "private" and bool(data.get("group_id"))
        target = data.get("group_id") if is_group else data.get("user_id", "")
        return (self._image_scope(str(target), is_group), str(data.get("message_id", "")))

    def _record_passive_event(self, data, clean, name):
        """Coalescing reply opportunities must not erase the group transcript."""
        group_id, user_id = str(data.get("group_id", "")), str(data.get("user_id", ""))
        message_id = str(data.get("message_id", ""))
        if message_id and self._event_identity(data) in self._processed_msg_ids:
            return
        if message_id:
            self._processed_msg_ids.append(self._event_identity(data))
        self._cache_member_name(group_id, user_id, name)
        from persona_isolation import persona_scope
        from conversation_runtime import current_event
        event = current_event.get()
        with persona_scope(self, group_id, persona=getattr(event, "persona", None)):
            self.context_buffer.add_message(group_id, user_id, name, clean, is_bot=False)
            if self.app_config.bot.memory_enabled:
                self.memory_mgr.record_session_message(group_id, user_id, name, clean, is_bot=False,
                                                       timestamp=data.get("time"))

        self._emit_feed_msg(group_id, user_id, name, message_id, clean, is_at_bot=False)

    def _track_task(self, task):
        self._event_tasks.add(task)
        task.add_done_callback(self._event_done)

    def _event_done(self, task):
        self._event_tasks.discard(task)
        if not task.cancelled() and task.exception():
            logger.error("OneBot 事件处理失败", exc_info=task.exception())

    def _fail_pending(self):
        for future in self._pending_echoes.values():
            if not future.done():
                future.set_exception(SendUnknown("连接已断开，未确认的发送状态未知。"))

    async def start(self) -> None:
        """启动 OneBot 客户端连接并维持长连接"""
        self._is_running = True
        if self.app_config.model_backend.backend == "web_gemini_manual":
            self._get_main_coordinator().start()
        self._main_task = asyncio.current_task()
        self._stop_event.clear()
        watcher = asyncio.create_task(self._control.watch(self))
        self._track_task(watcher)
        active_acc = self.app_config.onebot.get_active_account()
        ws_url = active_acc.ws_url or self.app_config.onebot.ws_url or "ws://127.0.0.1:3001"
        headers = {}
        token = active_acc.access_token or self.app_config.onebot.access_token
        if token:
            headers["Authorization"] = f"Bearer {token}"

        logger.info(f"🚀 [OneBot] 正在连接本地 QQNT 账号【{active_acc.name}】(NapCat / OneBot v11) 网关: {ws_url} ...")

        try:
            while self._is_running:
                try:
                    connect_kwargs = {
                        "ping_interval": 20,
                        "ping_timeout": 10,
                        "max_size": 10 * 1024 * 1024
                    }
                    if headers:
                        # 兼容 websockets 新旧版本 headers 参数
                        import inspect
                        sig = inspect.signature(websockets.connect)
                        if "additional_headers" in sig.parameters:
                            connect_kwargs["additional_headers"] = headers
                        else:
                            connect_kwargs["extra_headers"] = headers

                    async with websockets.connect(ws_url, **connect_kwargs) as ws:
                        self.ws = ws
                        self._identity_confirmed = False
                        self._handshake_event_buffer = []
                        logger.info("🎉 [OneBot] 成功连接至本地 QQNT WebSocket 服务，正在验证账号身份握手...")

                        # 异步获取当前登录账号信息（在消息循环启动后执行，由 echo 接收回执，避免死锁等待）
                        self._track_task(asyncio.create_task(self._fetch_login_info()))

                        async for raw_msg in ws:
                            if not self._is_running:
                                break
                            try:
                                data = json.loads(raw_msg)
                                if data.get("echo"):
                                    await self._dispatch_event(data)
                                elif not self._identity_confirmed:
                                    if len(self._handshake_event_buffer) >= 200:
                                        self._handshake_event_buffer.pop(0)
                                    self._handshake_event_buffer.append(data)
                                else:
                                    self._queue_event(data)
                            except Exception as e:
                                logger.error(f"[OneBot] 解析事件异常: {e}")

                except (ConnectionClosed, ConnectionRefusedError, OSError) as ce:
                    self._fail_pending()
                    if not self._is_running:
                        break
                    logger.warning(f"⚠️ [OneBot] 连接断开或无法连接 ({ce})，{self.app_config.onebot.reconnect_interval} 秒后重试...")
                    with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError):
                        await asyncio.wait_for(self._stop_event.wait(), timeout=self.app_config.onebot.reconnect_interval)
                except asyncio.CancelledError:
                    break
                except Exception as e:
                    self._fail_pending()
                    if not self._is_running:
                        break
                    logger.error(f"❌ [OneBot] 发生未预期网络异常: {e}，5 秒后重试...", exc_info=True)
                    with contextlib.suppress(asyncio.TimeoutError, asyncio.CancelledError):
                        await asyncio.wait_for(self._stop_event.wait(), timeout=5)
        except asyncio.CancelledError:
            logger.debug("OneBot start loop cancelled")
        finally:
            self._is_running = False
            self.ws = None
            watcher.cancel()
            if self.media:
                self.media.cancel_all()
            try:
                await self.graceful_stop()
            except Exception as me:
                logger.warning(f"OneBot 关闭清理异常: {me}")

    def stop(self) -> None:
        """停止客户端运行（支持跨线程安全调用）"""
        self._is_running = False
        self._fail_pending()
        main_task = getattr(self, "_main_task", None)
        loop = main_task.get_loop() if (main_task and hasattr(main_task, "get_loop")) else None
        try:
            curr_loop = asyncio.get_running_loop()
        except RuntimeError:
            curr_loop = None

        if hasattr(self, "_stop_event") and self._stop_event:
            if loop and loop.is_running() and curr_loop != loop:
                loop.call_soon_threadsafe(self._stop_event.set)
            else:
                self._stop_event.set()

        if main_task and not main_task.done():
            if curr_loop == loop:
                try:
                    if asyncio.current_task() != main_task:
                        main_task.cancel()
                except RuntimeError:
                    main_task.cancel()
            elif loop and loop.is_running():
                loop.call_soon_threadsafe(main_task.cancel)
            else:
                main_task.cancel()

    async def _before_graceful_stop(self) -> None:
        self.stop()

    async def _close_transport(self) -> None:
        for task_item in list(self._event_tasks):
            try:
                current = asyncio.current_task()
            except RuntimeError:
                current = None
            if task_item is not current:
                task_item.cancel()
        if self._is_ws_connected():
            try:
                await self.ws.close()
            except Exception:
                logger.debug("OneBot websocket close failed during shutdown", exc_info=True)

    async def _fetch_login_info(self) -> None:
        """异步拉取当前登录 QQ 账号的昵称与号段信息并严格校验身份绑定"""
        try:
            await asyncio.sleep(0.2)
            info_resp = await self.send_action("get_login_info", {})
            data = info_resp.get("data", {}) if isinstance(info_resp, dict) else {}
            if "user_id" in data:
                gateway_uid = str(data["user_id"]).strip()
                configured_uid = str(getattr(self.account_config, "account_id", "") or "").strip()
                if configured_uid and gateway_uid != configured_uid:
                    logger.critical(
                        f"❌ [OneBot] 网关账号不匹配！配置要求 QQ: 【{configured_uid}】，实际网关返回: 【{gateway_uid}】。"
                        "为防止误发消息与状态串用，已拒绝绑定并中断连接！"
                    )
                    self._identity_confirmed = False
                    if self.ws:
                        await self.ws.close()
                    return
                self.self_id = gateway_uid
                if not configured_uid:
                    logger.info(f"ℹ️ [OneBot] 首次绑定网关账号 QQ: {self.self_id}")
                    self.account_config.account_id = self.self_id
            else:
                logger.error("❌ [OneBot] 获取登录信息失败，未返回有效 user_id！")
                self._identity_confirmed = False
                if self.ws:
                    await self.ws.close()
                return

            self._identity_confirmed = True
            # The account-key namespace is stable across gateway reconnects.
            # Initialization is idempotent: live coordinators and jobs survive.
            self._init_media_runtime()
            self._get_runtime()
            self._text_outbox.wake()
            self._get_main_coordinator().prepare_startup()

            # 释放握手期间缓存的事件
            for buffered in self._handshake_event_buffer:
                self._queue_event(buffered)
            self._handshake_event_buffer.clear()

            nickname = data.get("nickname", "个人小号")
            active_persona = self.personas.get_active_persona()
            logger.info("=" * 60)
            logger.info("🎉 [OneBot] 成功连接并登录本地 QQNT (NapCat) 服务！")
            logger.info(f"👤 当前登录账号: 【{nickname}】 (QQ: {self.self_id})")
            logger.info(f"🎭 当前激活人设: 【{active_persona.name}】")
            logger.info("🤖 运行模式: 本地 QQNT 个人小号 (OneBot v11) 全量消息监听")
            if self._is_web_gemini_mode():
                logger.info("⚡ 自主回复: 网页端模式已停用（仅响应@、私聊与主人，空闲话题由 proactive_chat_enabled 控制）")
            else:
                logger.info("⚡ 自主回复: " + ("已开启 (AI智能决策)" if self.app_config.bot.autonomous_enabled else "仅响应@与主人"))
            sessions = getattr(self.ai, "_sessions", {})
            if isinstance(sessions, dict):
                resumed = sum(bool(session.conversation_id) for key, session in sessions.items()
                              if key.startswith(("onebot_group_", "onebot_private_")))
                logger.info("已恢复 %s 个主聊天会话；停止归档不会清除这些会话 ID。", resumed)
            if self._passive_group_autonomous_enabled():
                logger.info("群聊新消息自动唤醒分析，无需 @；由 AI 结合上下文决定接话，连续聊天不受概率和冷却截断。")
            logger.info(f"💬 机器人「{active_persona.name}」已就绪，正在后台实时监听 QQ 消息中...")
            logger.info("👉 提示: 请在 QQ 中向该账号发送私聊，或在群聊中发消息进行互动！")
            logger.info("=" * 60)
        except Exception as e:
            logger.debug(f"异步获取登录信息略过: {e}")

    async def _dispatch_event(self, data: dict) -> None:
        """事件分发中心"""
        # 从任意事件中提取自身账号 self_id（仅在未配置或已确认匹配时）
        if "self_id" in data and not self.self_id:
            incoming_sid = str(data["self_id"]).strip()
            configured_uid = str(getattr(self.account_config, "account_id", "") or "").strip()
            if not configured_uid:
                self.self_id = incoming_sid
                logger.info(f"✅ [OneBot] 检测到当前登录账号 QQ: {self.self_id}")
            elif incoming_sid == configured_uid:
                self.self_id = incoming_sid
                logger.info(f"✅ [OneBot] 检测到当前登录账号 QQ: {self.self_id}")

        # 1. 响应 RPC Echo
        echo = data.get("echo")
        if echo and echo in self._pending_echoes:
            fut = self._pending_echoes[echo]
            terminal = self._echo_terminal_status.get(echo)
            if terminal and data.get("status") == "ok" and (data.get("data") or {}).get("status") != terminal:
                return  # Streaming progress does not confirm completion.
            if not fut.done():
                fut.set_result(data)
            return

        data = self._prepare_file_event(data)
        post_type = data.get("post_type")
        if post_type == "message":
            msg_type = data.get("message_type")
            if msg_type == "group":
                await self._handle_group_message(data)
            elif msg_type == "private":
                await self._handle_private_message(data)
        elif post_type == "notice":
            await self._handle_notice_event(data)
        elif post_type == "meta_event" and str(data.get("meta_event_type", "")).lower() == "heartbeat":
            self._last_heartbeat_at = time.time()
            self._last_heartbeat_status = dict(data.get("status") or {})






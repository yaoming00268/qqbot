# -*- coding: utf-8 -*-
"""OneBot v11 notice, poke, group-message, private-message, and command handlers."""
from __future__ import annotations

import importlib
import json
import logging
import sys
import time

from antigravity_client import AgentServiceError, SessionInvalidatedError
from image_handler import strip_multimodal_tags
from messaging import OutboundText, SendUnknown, is_master_user
from onebot_helpers import (
    build_onebot_quoted_annotation,
    clean_cq_mentions,
    describe_poke_action,
    extract_reply_id,
)
from persona_isolation import persona_bound, persona_for
from prompt_builder import (
    check_safety_policy_risk,
    compose_user_prompt,
    parse_ai_decision_and_reply,
)
from runtime_control import generation_is_current, session_generation

logger = logging.getLogger("OneBotClient")


def _ob():
    return sys.modules.get("onebot_client") or importlib.import_module("onebot_client")


class OneBotHandlersMixin:
    """Message and notice handlers for OneBotClient."""

    async def _handle_notice_event(self, data: dict) -> None:
        """处理 OneBot v11 通知类事件 (群戳一戳/拍一拍/新人入群等)"""
        notice_type = str(data.get("notice_type", "")).lower()
        sub_type = str(data.get("sub_type", "")).lower()

        if notice_type in ("poke", "group_poke", "friend_poke") or (notice_type == "notify" and sub_type == "poke"):
            await self._handle_poke_event(data)
        elif notice_type == "group_increase":
            await self._handle_group_increase_event(data)
        elif notice_type == "group_decrease":
            logger.info("[OneBot] 群成员退群/被移出: group=%s user=%s operator=%s sub_type=%s",
                        data.get("group_id"), data.get("user_id"), data.get("operator_id"), sub_type)
        elif notice_type == "group_recall":
            logger.info("[OneBot] 群消息撤回: group=%s msg_id=%s user=%s operator=%s",
                        data.get("group_id"), data.get("message_id"), data.get("user_id"), data.get("operator_id"))
        elif notice_type == "friend_recall":
            logger.info("[OneBot] 私聊消息撤回: user=%s msg_id=%s",
                        data.get("user_id"), data.get("message_id"))

    async def _handle_group_increase_event(self, data: dict) -> None:
        """处理群成员入群通知（新人欢迎与群运营记录）"""
        group_id = str(data.get("group_id", "") or "")
        user_id = str(data.get("user_id", "") or "")
        if not group_id or not user_id or (self.self_id and user_id == self.self_id):
            return
        uname = self.get_cached_member_name(group_id, user_id)
        if not uname or uname.startswith("群友_"):
            try:
                info = await self.get_group_member_info(group_id, user_id)
                if info:
                    uname = info.get("card") or info.get("nickname") or uname
                    self._cache_member_name(group_id, user_id, uname)
            except Exception:
                logger.debug("get_group_member_info lookup failed for group %s user %s", group_id, user_id, exc_info=True)
        uname = uname or user_id
        try:
            import v21_runtime
            v21 = v21_runtime.for_client(self)
            if v21 is not None:
                resp = v21.on_group_join(
                    v21_runtime.client_namespace(self),
                    self._image_scope(group_id, is_group=True),
                    user_id,
                    uname,
                    is_group=True,
                )
                if resp and resp.handled and resp.reply_text:
                    await self.send_group_message(group_id, OutboundText(resp.reply_text))
        except Exception:
            logger.debug("group_increase welcome failed", exc_info=True)

    async def _handle_poke_event(self, data: dict) -> None:
        """处理戳一戳 / 拍一拍 / 捏一捏互动事件"""
        self._control.poll(self)
        self.sync_system_prompt()
        group_id = str(data.get("group_id", "") or "")
        user_id = str(data.get("user_id", "") or data.get("operator_id", "") or data.get("sender_id", "") or "")
        target_id = str(data.get("target_id", "") or "")
        raw_info = str(data.get("raw_info", "") or "")
        action = str(data.get("action", "") or "戳了戳")
        suffix = str(data.get("suffix", "") or "")

        # 仅响应针对机器人自身的互动事件（若 target_id 存在且不是机器人自身，忽略）
        if not self.self_id or not target_id or target_id != str(self.self_id):
            return

        # 过滤自身发出的事件
        if self.self_id and user_id == str(self.self_id):
            return

        if group_id:
            poker_name = self.get_cached_member_name(group_id, user_id)
            if not poker_name or poker_name.startswith("群友_"):
                # 异步尝试通过 API 获取最新名片
                info = await self.get_group_member_info(group_id, user_id)
                if isinstance(info, dict):
                    poker_name = info.get("card") or info.get("nickname") or poker_name
                    self._cache_member_name(group_id, user_id, poker_name)
        else:
            sender_info = data.get("sender") if isinstance(data.get("sender"), dict) else {}
            poker_name = str(sender_info.get("card") or sender_info.get("nickname") or data.get("nickname") or user_id)

        action_desc = describe_poke_action(action, suffix, raw_info)

        logger.info(f"👉 [OneBot] 收到互动事件: [群 {group_id or '私聊'}] [{poker_name}({user_id})] {action_desc}！")

        # 向上层/GUI 广播互动事件
        self._emit_feed_msg(
            group_id,
            user_id,
            poker_name,
            f"poke_{int(time.time()*1000)}",
            f"[{action_desc}]",
            is_at_bot=True,
        )

        active_persona = self.personas.get_active_persona()
        session_key = self._chat_session_key(f"onebot_group_{group_id}" if group_id else f"onebot_private_{user_id}")
        generation = session_generation(self.ai, session_key)

        # Notices have no QQ message ID. Keep reactions on the same main
        # conversation and require the same explicit CLI send as ordinary chat.
        ctx = self._make_media_context(session_key=session_key, user_id=user_id,
            conversation_id=group_id or user_id, text=f"[{action_desc}]", is_group=bool(group_id))
        ctx.reply_supersedable = False
        poke_prompt = json.dumps({"type": "interaction", "sender_id": user_id,
            "sender_name": poker_name, "action": action_desc,
            "instruction": "结合角色与聊天作简短反应，需要说话直接执行本轮 reply_command；无须回应则 wait。这个通知没有可引用的消息 ID。"}, ensure_ascii=False)
        try:
            async with self._reply_turn(session_key, ctx):
                raw_reply = await self._main_chat(session_key, poke_prompt, media_context=ctx)
                decision = parse_ai_decision_and_reply(raw_reply)
                if not decision.should_reply or not generation_is_current(self.ai, session_key, generation):
                    if decision.action == "webchat_queued":
                        logger.info("[OneBot] 互动事件 [%s] 已转交网页端 Gemini 异步处理", action_desc)
                    return
                reply_text = await self._send_decision_messages(decision, ctx, active_persona.name)
                if not reply_text:
                    return
                self._record_console_text(ctx, active_persona.name, reply_text)
        except SessionInvalidatedError:
            return
        except Exception as error:
            logger.debug("互动事件未发送回复：%s", error)
            return

        logger.info(f"🤖 [OneBot] 响应互动事件 [{action_desc}]: {reply_text}")

        # 记录记忆
        if not generation_is_current(self.ai, session_key, generation):
            return
        if self.app_config.bot.memory_enabled and group_id:
            self.memory_mgr.record_interaction(
                group_openid=group_id,
                user_openid=user_id,
                user_msg=f"[{action_desc}]",
                bot_reply=reply_text,
                author_name=poker_name
            )

        self._emit_feed_action(
            group_id,
            "poke_reply",
            f"响应互动: {action_desc}",
            reply_text,
            target=user_id,
        )

    @persona_bound("group")
    async def _handle_group_message(self, data: dict, _batch_record_only=False) -> None:
        """处理群聊消息"""
        data = self._prepare_file_event(data)
        self._control.poll(self)
        self.sync_system_prompt()
        group_id = str(data.get("group_id", ""))
        user_id = str(data.get("user_id", ""))
        message_id = str(data.get("message_id", ""))
        raw_message = data.get("raw_message", "") or data.get("message", "")
        message_segments = data.get("message") if isinstance(data.get("message"), list) else None

        # 过滤自身发出的消息
        if self.self_id and user_id == self.self_id:
            return

        if self._defer_direct_image_event(data):
            return

        # 去重
        if message_id and self._event_identity(data) in self._processed_msg_ids:
            return
        if message_id:
            self._processed_msg_ids.append(self._event_identity(data))

        from conversation_runtime import current_event
        if current_event.get() is None:
            self._proactive_chat.observe(group_id, message_id)

        # 记录说话人名片与昵称缓存
        sender = data.get("sender", {})
        nickname = sender.get("card") or sender.get("nickname") or f"群友_{user_id[-4:] if len(user_id) >= 4 else user_id}"
        self._cache_member_name(group_id, user_id, nickname)
        raw_clean, raw_at_bot, _ = clean_cq_mentions(raw_message if isinstance(raw_message, str) else "", self.self_id,
            segments=message_segments, bot_names=self._bot_names(group_id))
        active_turn = current_event.get()
        self._observe_chat(self._image_scope(group_id), message_id, user_id, raw_clean,
                           active_turn.received_at if active_turn else time.time())
        if active_turn and active_turn.lane == "chat" and active_turn.merged and active_turn.directed and not active_turn.batch:
            raw_at_bot = True
        raw_cmd = strip_multimodal_tags(raw_clean)
        image_directed = (raw_at_bot or raw_cmd.startswith(("/", "／")) or
            self.app_config.bot.is_master(group_id, user_id, nickname) or self._passive_group_autonomous_enabled())
        from media_router import is_priority_control
        image_directed = image_directed and not is_priority_control(raw_cmd)

        # 解析回复引用：若用户引用了历史消息（如包含图片/成绩/文字），精准提取被引用消息详情
        reply_msg_id = extract_reply_id(raw_message, message_segments) or None

        quoted_msg_info = None
        quoted_was_cached = False
        if reply_msg_id:
            if reply_msg_id not in self._recent_messages_cache:
                stored = await self._stored_image_reference(group_id, reply_msg_id)
                if stored:
                    self._cache_recent_message(reply_msg_id, stored)
            # 优先从本地近期消息缓存查找
            if reply_msg_id in self._recent_messages_cache:
                quoted_msg_info = self._recent_messages_cache[reply_msg_id]
                quoted_was_cached = True
                if quoted_msg_info.get("private_user_id") or quoted_msg_info.get("group_id") not in (None, group_id):
                    quoted_msg_info = None
            else:
                try:
                    msg_param = int(reply_msg_id) if reply_msg_id.lstrip("-").isdigit() else reply_msg_id
                    res = await self.send_action("get_msg", {"message_id": msg_param})
                    if res and res.get("status") == "ok" and res.get("data"):
                        msg_d = dict(res["data"])
                        if msg_d.get("message_type") == "private":
                            raise ValueError("Referenced message is private")
                        if msg_d.get("group_id") is not None and str(msg_d["group_id"]) != group_id:
                            raise ValueError("Referenced message belongs to a different group")
                        msg_d.update(group_id=group_id, message_id=reply_msg_id)
                        q_raw = msg_d.get("raw_message") or msg_d.get("message") or ""
                        q_sender_dict = msg_d.get("sender", {})
                        q_sender = (
                            q_sender_dict.get("card")
                            or q_sender_dict.get("nickname")
                            or self.get_cached_member_name(group_id, str(msg_d.get("user_id", "")))
                            or f"群友_{str(msg_d.get('user_id', ''))[-4:] if len(str(msg_d.get('user_id', ''))) >= 4 else str(msg_d.get('user_id', ''))}"
                        )
                        q_segments = msg_d.get("message") if isinstance(msg_d.get("message"), list) else None
                        q_enriched, q_img_analyses = await self._process_qq_images(msg_d,
                            content=q_raw if isinstance(q_raw, str) else "",
                            segments=q_segments, directed=image_directed,
                        )
                        quoted_msg_info = {
                            "message_id": reply_msg_id,
                            "group_id": group_id,
                            "user_id": str(msg_d.get("user_id", "")),
                            "nickname": q_sender,
                            "raw_message": q_raw,
                            "clean_text": q_enriched,
                            "image_analyses": q_img_analyses,
                            "image_message": msg_d,
                            "time": msg_d.get("time", time.time()),
                        }
                except Exception as q_err:
                    logger.debug(f"通过 get_msg 获取引用原消息 {reply_msg_id} 异常: {q_err}")

        # 多模态感知解析：将表情包与图片转为富文本描述
        enriched_content, image_analyses = await self._process_qq_images(data,
            content=raw_message,
            segments=message_segments, directed=image_directed,
        )

        # 群聊人设隔离：获取当前群独立配置的人设预设
        group_persona = persona_for(self, group_id)

        bot_names = self._bot_names(group_id)
        clean_text, is_at_bot, mentioned_users = clean_cq_mentions(
            text=enriched_content,
            self_id=self.self_id,
            segments=message_segments,
            member_name_getter=lambda q: self.get_cached_member_name(group_id, q),
            bot_names=bot_names
        )
        if active_turn and active_turn.lane == "chat" and active_turn.merged and active_turn.directed and not active_turn.batch:
            is_at_bot = True
        user_command_text = clean_text
        # Do not route injected visual descriptions or quoted messages as commands.
        user_command_text = strip_multimodal_tags(user_command_text)

        # 融合被引用消息的视觉数据与文字上下文
        if quoted_msg_info:
            from media_router import parse_media_intent
            quote_intent = parse_media_intent(user_command_text, self.app_config.media.default_image_count)
            forwarding_quote = bool(quote_intent and quote_intent.operation == "quote")
            if image_directed and not forwarding_quote and quoted_was_cached and quoted_msg_info.get("image_analyses"):
                source = {"group_id": group_id, "message_id": reply_msg_id,
                          "user_id": quoted_msg_info.get("user_id", ""),
                          "sender": {"nickname": quoted_msg_info.get("nickname", "")},
                          "time": quoted_msg_info.get("time", time.time())}
                await self._quoted_qq_images(quoted_msg_info, source, group_id=group_id)
            for q_img in quoted_msg_info.get("image_analyses", []):
                if not any(
                    (it.get("local_path") and it.get("local_path") == q_img.get("local_path"))
                    or (it.get("url") and it.get("url") == q_img.get("url"))
                    for it in image_analyses
                ):
                    image_analyses.append(q_img)

            quote_annotation = build_onebot_quoted_annotation(quoted_msg_info)

            if clean_text:
                clean_text = f"{clean_text}\n{quote_annotation}"
            else:
                clean_text = quote_annotation

        # 记录到最近消息缓存中供后续引用溯源
        if message_id:
            self._recent_messages_cache[str(message_id)] = {
                "message_id": str(message_id),
                "group_id": group_id,
                "user_id": user_id,
                "nickname": nickname,
                "raw_message": raw_message,
                "clean_text": clean_text,
                "image_analyses": list(image_analyses),
                "image_message": {key: data[key] for key in ("message_id", "group_id", "user_id", "sender", "time", "message", "raw_message") if key in data},
                "time": data.get("time") or time.time()
            }
            if len(self._recent_messages_cache) > 120:
                oldest = next(iter(self._recent_messages_cache))
                del self._recent_messages_cache[oldest]

        # Publish recognized content before any command path can return early.
        self._emit_group_feed(group_id, user_id, nickname, message_id, clean_text or raw_message, is_at_bot)

        # 检查是否为主人的 QQ 号或本群专属主人名称（群聊主人名称隔离）
        is_master = self.app_config.bot.is_master(group_id, user_id, nickname)

        # 记录本次打开bot到关闭bot的群聊全量消息（供关闭时大模型整理与刻写）
        if self.app_config.bot.memory_enabled:
            self.memory_mgr.record_session_message(
                group_openid=group_id,
                author_id=user_id,
                author_name=nickname,
                content=clean_text or raw_message,
                is_bot=False
            )

        # 前置意图思考：群聊每一句话在 @bot 时先直接经过大模型解析命令和消息判断
        if active_turn and active_turn.batch:
            for row in active_turn.batch:
                if row.get("id") == message_id:
                    row["text"] = clean_text
        if _batch_record_only:
            if active_turn:
                active_turn.text = clean_text
            self.context_buffer.add_message(group_id, user_id, nickname, clean_text, is_bot=False)
            return
        from command_deliberation import default_command_deliberator
        deliberation = await default_command_deliberator.deliberate_async(
            user_command_text,
            is_group=True,
            is_at_bot=is_at_bot,
            is_master=is_master,
            ai_client=self.ai
        )

        media_ctx = self._make_media_context(session_key=f"onebot_group_{group_id}", user_id=user_id,
            conversation_id=group_id, message_id=message_id, text=user_command_text, is_group=True,
            quoted_images=image_analyses)
        media_ctx.sender_role = str((data.get("sender") or {}).get("role") or "")
        media_ctx.quoted_message_id = reply_msg_id or ""
        if quoted_msg_info:
            if quoted_msg_info.get("image_message"):
                self._prepare_file_event(quoted_msg_info["image_message"])
        media_ctx.mentioned_user_ids = [str(item["user_id"]) for item in mentioned_users
            if str(item["user_id"]) not in (self.self_id, "all")]

        from request_routing import route_explicit_work
        if await route_explicit_work(self, media_ctx, user_command_text, directed=is_at_bot or is_master,
                                     is_master=is_master, sender_name=nickname):
            return

        # 只有 @ 机器人时且明确判定为媒体命令，才驱动反重力自带搜索与下载引擎执行
        if is_at_bot and user_command_text.startswith(("/", "／")) and deliberation.is_command and deliberation.command_type == "media":
            logger.info(f"🧠 [OneBot] 群 {group_id} 意图思考判定为媒体命令: {deliberation.rationale}")
            if await self._route_media(media_ctx, intent=deliberation.media_intent):
                return
        elif is_at_bot and user_command_text.startswith(("/", "／")):
            slash_cmd = user_command_text.lstrip("/／").split()[0].lower() if user_command_text.lstrip("/／") else ""
            if slash_cmd in ("image", "video", "file", "media", "pick", "cancel"):
                if await self._route_media(media_ctx):
                    return

        if await self._run_v21_inbound(
            conv_id=group_id,
            user_id=user_id,
            display_name=nickname,
            text=user_command_text or clean_text,
            send_text=lambda msg: self.send_group_message(group_id, OutboundText(msg)),
            is_group=True,
            is_master=is_master,
            message_id=message_id,
            sender_role=media_ctx.sender_role,
        ):
            return

        if clean_text:
            self.context_buffer.add_message(
                group_openid=group_id,
                author_openid=user_id,
                author_name=nickname,
                content=clean_text,
                is_bot=False
            )
            if self.app_config.bot.memory_enabled and nickname and not nickname.startswith("群友_"):
                self.memory_mgr.set_participant_nickname(group_id, user_id, nickname)

        # 实时向上层/控制台广播群聊消息（供 GUI 侧边栏实时监控展示）
        at_flag = " [@我]" if is_at_bot else ""
        master_flag = " [主人👑]" if is_master else ""
        logger.info(f"📩 [OneBot] 收到群 {group_id} 消息 [{nickname}({user_id})]{at_flag}{master_flag}: {clean_text or raw_message}")

        # 指令检测（只有 @ 机器人时才触发命令，如果不 @ 则不视为对 bot 的命令，防止过度回复）
        if is_at_bot and deliberation.is_command and deliberation.command_type != "media":
            logger.info(f"🧠 [OneBot] 群 {group_id} 意图思考执行命令: {deliberation.as_command_str()} ({deliberation.rationale})")
            handled = await self._handle_command(deliberation.as_command_str(), group_id=group_id, user_id=user_id, is_group=True)
            if handled:
                return
        elif is_at_bot and (user_command_text.startswith("/") or user_command_text.startswith("／")):
            cmd_text = user_command_text.lstrip("/／").strip()
            handled = await self._handle_command(cmd_text, group_id=group_id, user_id=user_id, is_group=True)
            if handled:
                return

        # 只有明确对 bot 的安静请求才暂停空闲话题；下一条新消息仍重新分析。
        self._proactive_chat.note_quiet(group_id, user_command_text, directed=is_at_bot)

        # 安全政策风险优先前置预检（坚决不回复可能触发安全政策违规的内容）
        is_risk, risk_reason = check_safety_policy_risk(clean_text)
        if is_risk:
            logger.warning(f"🛡️ [OneBot] 群 {group_id} 消息触发安全政策风险预警 ({risk_reason})，放弃参与回复。")
            self._emit_feed_action(group_id, "pass", f"安全政策风险规避: {risk_reason}")
            return

        must_reply = is_master or is_at_bot or bool(active_turn and active_turn.batch and active_turn.directed)
        if must_reply and image_analyses and not any(img.get("vision_verified") for img in image_analyses) and not getattr(self.ai, "local_only", False):
            await self._send_text("send_group_msg", "group_id", group_id,
                                  "这条图片的截图和原图获取或识别均未完成，暂时无法确认画面内容。")
            return

        # 检查是否包含图片或表情包，评估语义意图并进行过滤（意义不明则不随意回复）
        from image_handler import evaluate_multimodal_intent
        img_intent = evaluate_multimodal_intent(clean_text, image_analyses)
        if getattr(self.app_config.bot, "image_filter_enabled", True):
            if img_intent.get("should_avoid_reply") and not must_reply:
                logger.info(f"💤 [OneBot] 群 {group_id} 收到意义不明的图片/表情包且无实质提问，按规范不随意回复。")
                self._emit_feed_action(
                    group_id,
                    "pass",
                    "多模态过滤: 表情包/图片分析后意义不明，避免随意回复",
                )
                return

        if not must_reply:
            if not self._passive_group_autonomous_enabled():
                return
            if not self._participation.should_evaluate(group_id, user_command_text or clean_text,
                    enabled=self._passive_group_autonomous_enabled()):
                return

        # 联网解析网络梗或生僻不明言语（辅助大模型理解并更加合理地用梗回复）
        from request_routing import prepare_slang_context
        search_info = await prepare_slang_context(self, media_ctx, clean_text)

        # 分析群聊近期发言节奏与大部分消息长度
        chat_rhythm = self.context_buffer.analyze_chat_rhythm(group_id)

        # 记录交互轮次，每10次交互提醒一次预设与长期记忆库，节约Token
        if self.app_config.bot.memory_enabled:
            grp_mem = self.memory_mgr.get_group_memory(group_id)
            turn = grp_mem.total_dialog_turns + 1
        else:
            turn = self._interaction_turn_counts.get(group_id, 0) + 1
        self._interaction_turn_counts[group_id] = turn
        from stability_guard import prune_dict_fifo
        prune_dict_fifo(self._interaction_turn_counts, 512)
        reminder_interval = getattr(self.app_config.bot, "preset_reminder_interval", 10)
        include_preset = (turn == 1) or (turn % reminder_interval == 0)

        # 组装增强型 Prompt（结合群专属记忆、永久记忆预设、近期滑动上下文与节奏统计）
        session_key = self._chat_session_key(f"onebot_group_{group_id}")
        generation = session_generation(self.ai, session_key)
        memory_manifest = (
            await _ob().asyncio.to_thread(self.memory_mgr.get_memory_file_manifest, group_id,
                                    history_count=self.app_config.bot.memory_history_count)
            if self.app_config.bot.memory_enabled else None
        )
        recent_ctx = self.context_buffer.format_for_prompt(group_id, count=self.app_config.bot.context_message_count, exclude_last=True)
        image_context, image_delivery = await self._image_context_for_chat(session_key, group_id,
            user_command_text, message_id=reply_msg_id or "", current_message_id=message_id if image_analyses else "")

        group_master_name = self.app_config.bot.get_master_name(group_id)
        user_prompt = _ob().compose_autonomous_decision_prompt(
            user_text=clean_text or "你好",
            author_name=nickname,
            user_id=user_id,
            message_id=message_id,
            group_context=recent_ctx,
            chat_rhythm=chat_rhythm,
            max_reply_length=self.app_config.bot.max_reply_length,
            enable_action_descriptions=self.app_config.bot.enable_action_descriptions,
            is_master=is_master,
            is_at_bot=is_at_bot,
            must_reply=must_reply,
            mentioned_users=mentioned_users,
            search_info=search_info,
            include_preset=include_preset,
            interaction_turn=turn,
            preset_reminder_interval=reminder_interval,
            incremental=True,
            master_name=group_master_name
        )

        # 群聊人设隔离：通过统一提示词管线生成当前群独立人设的 system_prompt
        group_system_prompt = self._compose_turn_system_prompt(
            persona=group_persona,
            group_id=group_id,
            user_id=user_id,
            text=clean_text,
            is_master=is_master,
            is_group=True,
            bot_names=bot_names,
        )

        try:
            async with self._reply_turn(session_key, media_ctx):
                if image_context:
                    user_prompt += "\n" + image_context
                raw_reply = await self._main_chat(session_key, user_prompt, system_prompt=group_system_prompt,
                                               media_context=media_ctx,
                                               image_delivery=image_delivery,
                                               memory_manifest=memory_manifest, **self._chat_options())
                if not generation_is_current(self.ai, session_key, generation):
                    return
                self._ack_image_context(session_key, image_delivery)
                decision = parse_ai_decision_and_reply(
                    raw_response=raw_reply,
                    default_should_reply=must_reply,
                    is_at_bot=is_at_bot,
                    is_master=is_master,
                    default_user_id=user_id,
                    default_msg_id=message_id
                )

                # 网页端异步队列已接管：不误报“暂不发言/wait”，待网页端实际回复时再推送控制台事件
                if not decision.should_reply and not media_ctx.cli_sent_texts:
                    if decision.action == "webchat_queued":
                        logger.info(f"[OneBot] 群 {group_id} 已转交网页端 Gemini 异步处理")
                        return
                    logger.info(f"[OneBot] 群 {group_id} 本轮分析完成，暂不发言；新消息将重新分析 (原因: {decision.reason})")
                    self._emit_feed_action(group_id, "pass", decision.reason)
                    return

                final_reply = await self._send_decision_messages(decision, media_ctx, group_persona.name)
                if not final_reply or not generation_is_current(self.ai, session_key, generation):
                    return
                self._record_console_text(media_ctx, group_persona.name, final_reply)
                self._last_autonomous_reply_time[group_id] = time.time()
                self._proactive_chat.note_reply(group_id)
                if self.app_config.bot.memory_enabled:
                    self.memory_mgr.record_interaction(group_openid=group_id, user_openid=user_id,
                        user_msg=clean_text, bot_reply=final_reply, author_name=nickname)
                logger.info("🤖 [OneBot] 群 %s CLI 发送回复: %s", group_id, final_reply)

        except SessionInvalidatedError:
            return
        except SendUnknown as error:
            logger.warning("[OneBot] 群 %s 发送回执未知，未自动重发: %s", group_id, error)
        except AgentServiceError as error:
            logger.warning("[OneBot] 群 %s 本轮 AI 服务不可用，未记录机器人回复。", group_id)
            if must_reply and generation_is_current(self.ai, session_key, generation):
                await self.send_group_message(group_id, OutboundText(error.user_message))
        except Exception as e:
            logger.error(f"[OneBot] 群 {group_id} 生成回复异常: {e}", exc_info=True)


    @persona_bound("private")
    async def _handle_private_message(self, data: dict) -> None:
        """处理私聊消息"""
        data = self._prepare_file_event(data)
        self._control.poll(self)
        self.sync_system_prompt()
        user_id = str(data.get("user_id", ""))
        if self.self_id and user_id == self.self_id:
            return
        if self._defer_direct_image_event(data):
            return
        message_id = str(data.get("message_id", "") or "")
        if message_id:
            if self._event_identity(data) in self._processed_msg_ids:
                return
            self._processed_msg_ids.append(self._event_identity(data))
        raw_message = data.get("raw_message", "") or data.get("message", "")
        message_segments = data.get("message") if isinstance(data.get("message"), list) else None

        from conversation_runtime import current_event
        event = current_event.get()
        original, _, _ = clean_cq_mentions(raw_message if isinstance(raw_message, str) else "", self.self_id,
            segments=message_segments, bot_names=self._bot_names("", key=f"onebot_private_{user_id}"))
        self._observe_chat(self._image_scope(user_id, False), message_id, user_id, original,
                           event.received_at if event else time.time())

        sender = data.get("sender", {})
        nickname = sender.get("nickname") or user_id
        is_master = is_master_user(self.app_config.bot.master_id, user_id)

        enriched_content, image_analyses = await self._process_qq_images(data,
            content=raw_message,
            segments=message_segments
        )
        clean_text, _, _ = clean_cq_mentions(enriched_content, self.self_id)
        user_command_text = strip_multimodal_tags(clean_text)
        quoted_images = await self._private_quoted_images(data, user_id)
        image_analyses.extend(quoted_images)
        if message_id:
            self._recent_messages_cache[message_id] = {"private_user_id": user_id,
                "message_id": message_id, "user_id": user_id, "nickname": nickname,
                "image_analyses": list(image_analyses), "clean_text": clean_text,
                "time": data.get("time") or time.time(),
                "image_message": {key: data[key] for key in ("message_id", "user_id", "sender", "time", "message", "raw_message") if key in data}}
            if len(self._recent_messages_cache) > 120:
                self._recent_messages_cache.pop(next(iter(self._recent_messages_cache)))

        if not clean_text:
            return

        master_flag = " [主人👑]" if is_master else ""
        logger.info(f"📩 [OneBot] 收到私聊消息 [{nickname}({user_id})]{master_flag}: {clean_text}")

        # 前置意图思考：判断私聊发言是属于命令还是日常闲聊
        from command_deliberation import default_command_deliberator
        deliberation = await default_command_deliberator.deliberate_async(
            user_command_text,
            is_group=False,
            is_at_bot=True,
            is_master=is_master,
            ai_client=self.ai
        )

        session_key = self._chat_session_key(f"onebot_private_{user_id}")
        media_ctx = self._make_media_context(session_key=session_key, user_id=user_id,
            conversation_id=user_id, message_id=message_id, text=user_command_text,
            quoted_images=image_analyses)
        media_ctx.quoted_message_id = extract_reply_id(raw_message, message_segments)

        from request_routing import route_explicit_work
        if await route_explicit_work(self, media_ctx, user_command_text, is_master=is_master, sender_name=nickname):
            return

        if await self._run_v21_inbound(
            conv_id=user_id,
            user_id=user_id,
            display_name=nickname,
            text=user_command_text or clean_text,
            send_text=lambda msg: self.send_private_message(user_id, OutboundText(msg)),
            is_group=False,
            is_master=is_master,
            message_id=message_id,
            dlq_user_id=user_id,
        ):
            return

        if deliberation.is_command:
            logger.info(f"🧠 [OneBot] 私聊意图思考判定为命令 [{deliberation.command_type}]: {deliberation.rationale}")
            if deliberation.command_type == "media" and user_command_text.startswith(("/", "／")):
                if await self._route_media(media_ctx, intent=deliberation.media_intent):
                    return
            elif deliberation.command_type != "media":
                cmd_str = deliberation.as_command_str()
                handled = await self._handle_command(cmd_str, user_id=user_id, is_group=False)
                if handled:
                    return

        if clean_text.startswith("/") or clean_text.startswith("／"):
            cmd_text = clean_text.lstrip("/／").strip()
            slash_cmd = cmd_text.split()[0].lower() if cmd_text else ""
            if slash_cmd in ("image", "video", "file", "media", "pick", "cancel"):
                if await self._route_media(media_ctx):
                    return
            handled = await self._handle_command(cmd_text, user_id=user_id, is_group=False)
            if handled:
                return

        generation = session_generation(self.ai, session_key)
        if image_analyses and not any(img.get("vision_verified") for img in image_analyses) and not getattr(self.ai, "local_only", False):
            await self._send_text("send_private_msg", "user_id", user_id,
                                  "这条图片的截图和原图获取或识别均未完成，暂时无法确认画面内容。")
            return
        if quoted_images:
            from request_routing import image_reply_text
            clean_text += "\n[用户引用的图片，分支识别结果: " + image_reply_text(quoted_images) + "]"

        # 记录私聊交互轮次与每10次预设提醒
        priv_key = f"private_{user_id}"
        turn = self._interaction_turn_counts.get(priv_key, 0) + 1
        self._interaction_turn_counts[priv_key] = turn
        from stability_guard import prune_dict_fifo
        prune_dict_fifo(self._interaction_turn_counts, 512)
        reminder_interval = getattr(self.app_config.bot, "preset_reminder_interval", 10)
        include_preset = (turn == 1) or (turn % reminder_interval == 0)

        # 联网解析梗或生僻不明言语
        from request_routing import prepare_slang_context
        search_info = await prepare_slang_context(self, media_ctx, clean_text)

        user_prompt = compose_user_prompt(
            user_text=clean_text,
            author_name=nickname,
            is_master=is_master,
            max_reply_length=self.app_config.bot.max_reply_length,
            enable_action_descriptions=self.app_config.bot.enable_action_descriptions,
            is_autonomous=False,
            search_info=search_info,
            include_preset=include_preset,
            interaction_turn=turn,
            preset_reminder_interval=reminder_interval
            , incremental=True
        )

        image_context, image_delivery = await self._image_context_for_chat(session_key, user_id,
            user_command_text, is_group=False, message_id=media_ctx.quoted_message_id,
            current_message_id=message_id if image_analyses else "")
        if image_context:
            user_prompt = image_context + "\n\n" + user_prompt

        active_persona = persona_for(self, "", session_key)
        private_system_prompt = self._compose_turn_system_prompt(
            persona=active_persona,
            group_id="",
            user_id=user_id,
            text=clean_text,
            is_master=is_master,
            is_group=False,
            bot_names=self._bot_names("", key=session_key),
        )

        try:
            async with self._reply_turn(session_key, media_ctx):
                raw_reply = await self._main_chat(session_key, user_prompt, system_prompt=private_system_prompt,
                                                 media_context=media_ctx,
                                                 image_delivery=image_delivery, **self._chat_options())
                if not generation_is_current(self.ai, session_key, generation):
                    return
                self._ack_image_context(session_key, image_delivery)

                decision = parse_ai_decision_and_reply(
                    raw_response=raw_reply,
                    default_should_reply=True,
                    is_at_bot=True,
                    is_master=is_master,
                    default_user_id=user_id,
                    default_msg_id=message_id
                )
                if not decision.should_reply and not media_ctx.cli_sent_texts:
                    if decision.action == "webchat_queued":
                        logger.info(f"[OneBot] 私聊 {user_id} 已转交网页端 Gemini 异步处理")
                    return

                final_reply = await self._send_decision_messages(decision, media_ctx, active_persona.name)
                if not final_reply or not generation_is_current(self.ai, session_key, generation):
                    return
                self._remember_chat_reply(media_ctx, final_reply)
                logger.info("🤖 [OneBot] 私聊 %s CLI 发送回复: %s", user_id, final_reply)
        except SessionInvalidatedError:
            return
        except SendUnknown as error:
            logger.warning("[OneBot] 私聊 %s 发送回执未知，未自动重发: %s", user_id, error)
        except AgentServiceError as error:
            logger.warning("[OneBot] 私聊 %s 本轮 AI 服务不可用，未记录机器人回复。", user_id)
            if generation_is_current(self.ai, session_key, generation):
                await self.send_private_message(user_id, error.user_message)
        except Exception as e:
            logger.error(f"[OneBot] 私聊 {user_id} 回复异常: {e}", exc_info=True)

    async def _handle_command(self, cmd_text: str, group_id: str = "", user_id: str = "", is_group: bool = True) -> bool:
        """Compatibility entry; execution and delivery belong to the console."""
        from conversation_runtime import current_event
        event = current_event.get()
        from console_tools.chat_commands import parse_command
        text = cmd_text.strip()
        if not text.startswith(("/", "／")):
            try:
                command = parse_command(text, natural=True, is_group=is_group)
            except ValueError:
                command = None
            text = command.canonical if command else "/" + text
        ctx = self._make_media_context(session_key=f"onebot_group_{group_id}" if is_group else f"onebot_private_{user_id}",
            user_id=user_id, conversation_id=group_id if is_group else user_id,
            message_id=event.message_id if event else "", text=text, is_group=is_group)
        await self._get_main_coordinator().submit_chat_command(ctx, text)
        return True

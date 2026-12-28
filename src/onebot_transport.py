# -*- coding: utf-8 -*-
"""OneBot v11 transport & outbound action mixin extracted from onebot_client.py."""
from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any, Dict, Optional

from websockets.exceptions import ConnectionClosed

from messaging import (
    MESSAGE_ACTIONS,
    OutboundText,
    SendUnknown,
    check_onebot_response,
    split_text,
)
from runtime_control import generation_is_current, session_generation

logger = logging.getLogger("OneBotClient")


class OneBotTransportMixin:
    """WebSocket RPC transport, account switching, and outbound send methods for OneBotClient."""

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
        outbound = (
            message
            if isinstance(message, OutboundText)
            else OutboundText(
                str(message),
                mention=str(kwargs.get("mention", "") or ""),
                quote=str(reply_to or ""),
            )
        )
        if is_group:
            return await self.send_group_message(target, outbound)
        return await self.send_private_message(target, outbound)

    async def send_media(
        self,
        target: str,
        media: Any,
        *,
        is_group: bool = True,
        reply_to: str = "",
        **kwargs: Any,
    ) -> Dict[str, Any]:
        from dataclasses import asdict
        from media_models import MediaAsset
        from media_sender import MediaSender

        if isinstance(media, MediaAsset):
            asset = media
        elif isinstance(media, dict):
            asset = MediaAsset.model_validate(media)
        else:
            raw = str(media)
            is_url = raw.startswith(("http://", "https://"))
            asset = MediaAsset(
                kind=kwargs.pop("kind", "image"),
                url=raw if is_url else "",
                local_path="" if is_url else raw,
            )
        ctx = self._make_media_context(
            session_key=f"onebot_{'group' if is_group else 'private'}_{target}",
            user_id=str(kwargs.pop("user_id", "") or ("" if is_group else target)),
            conversation_id=str(target),
            message_id=str(reply_to or kwargs.pop("message_id", "") or ""),
            is_group=is_group,
        )
        receipt = await MediaSender(self.app_config.media).send(
            ctx,
            asset,
            as_file=bool(kwargs.pop("as_file", False)),
            reply_to=str(reply_to or ""),
            mention=str(kwargs.pop("mention", "") or ""),
        )
        return asdict(receipt)

    def switch_account(self, account_key: str) -> bool:
        """切换激活的 QQ 小号"""
        if account_key == self.account_key:
            return True
        if self._runtime is not None or (self._main_coordinator is not None and not self._main_coordinator.closed):
            raise RuntimeError("请先停止机器人，再切换账号。")
        if self.app_config.onebot.switch_account(account_key):
            self.account_key = account_key
            self.account_config = self.app_config.onebot.get_active_account()
            if self.ai and hasattr(self.ai, "bind_account"):
                self.ai.bind_account(account_key)
            self._init_media_runtime()
            logger.info(f"🔄 [OneBot] 已切换当前账号为: {self.account_config.name} ({self.account_config.ws_url})")
            return True
        return False

    def _is_ws_connected(self) -> bool:
        """安全判断 WebSocket 是否处于连接状态，兼容 websockets v10~v14+"""
        if not self.ws:
            return False
        if hasattr(self.ws, "closed"):
            return not bool(self.ws.closed)
        if hasattr(self.ws, "state"):
            return getattr(self.ws.state, "name", "") == "OPEN"
        return True

    async def send_action(
        self,
        action: str,
        params: dict,
        timeout: Optional[float] = None,
        *,
        terminal_status: str = "",
    ) -> dict:
        """向 OneBot WebSocket 发送 JSON-RPC 指令并等待响应"""
        if not self._is_ws_connected():
            from messaging import SendUnavailable
            raise SendUnavailable("OneBot WebSocket 尚未连接")

        echo = f"ob_{self._echo_counter}_{int(time.time() * 1000)}"
        self._echo_counter += 1

        if timeout is None:
            timeout = self.app_config.onebot.message_send_timeout_seconds + 5 if action in MESSAGE_ACTIONS else 10
        if action in MESSAGE_ACTIONS:
            budget = max(0.001, timeout - 5 if timeout > 5 else timeout * 0.8)
            params = {**params, "timeout": min(float(params.get("timeout") or budget * 1000), budget * 1000)}
        payload = {"action": action, "params": params, "echo": echo}

        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._pending_echoes[echo] = fut
        if terminal_status:
            self._echo_terminal_status[echo] = terminal_status

        try:
            try:
                async with asyncio.timeout(timeout):
                    await self.ws.send(json.dumps(payload, ensure_ascii=False))
                    resp = await fut
            except TimeoutError:
                raise SendUnknown("接口响应超时，发送状态未知，请核对聊天记录后再试。") from None
            except (ConnectionClosed, OSError):
                raise SendUnknown("连接已断开，未确认的发送状态未知，请核对聊天记录。") from None
            return check_onebot_response(action, resp)
        finally:
            self._pending_echoes.pop(echo, None)
            self._echo_terminal_status.pop(echo, None)

    async def send_group_message(self, group_id: int | str, message: str) -> dict:
        """发送群聊消息"""
        return await self._send_text("send_group_msg", "group_id", group_id, message)

    async def send_private_message(self, user_id: int | str, message: str) -> dict:
        """发送私聊消息"""
        return await self._send_text("send_private_msg", "user_id", user_id, message)

    async def set_group_ban(self, group_id: int | str, user_id: int | str, duration: int = 600) -> dict:
        """禁言群成员（duration=0 表示解除禁言）"""
        return await self.send_action("set_group_ban", {
            "group_id": int(group_id),
            "user_id": int(user_id),
            "duration": max(0, int(duration)),
        })

    async def set_group_kick(self, group_id: int | str, user_id: int | str, reject_add_request: bool = False) -> dict:
        """移出群成员"""
        return await self.send_action("set_group_kick", {
            "group_id": int(group_id),
            "user_id": int(user_id),
            "reject_add_request": bool(reject_add_request),
        })

    async def delete_msg(self, message_id: int | str) -> dict:
        """撤回消息"""
        return await self.send_action(
            "delete_msg",
            {"message_id": int(message_id) if str(message_id).isdigit() else message_id},
        )

    async def send_group_forward_msg(self, group_id: int | str, messages: list[dict]) -> dict:
        """发送群合并转发消息（避免长输出刷屏）"""
        return await self.send_action("send_group_forward_msg", {
            "group_id": int(group_id),
            "messages": list(messages),
        })

    async def set_msg_emoji_like(self, message_id: int | str, emoji_id: int | str) -> dict:
        """给消息贴表情回应"""
        return await self.send_action("set_msg_emoji_like", {
            "message_id": int(message_id) if str(message_id).isdigit() else message_id,
            "emoji_id": str(emoji_id),
        })

    async def _send_text(self, action, id_key, target, message):
        source_key = f"onebot_{'group' if id_key == 'group_id' else 'private'}_{target}"
        key = self._chat_session_key(source_key)
        async with self._reply_turn(key):
            if self._chat_session_key(source_key) != key:
                return {"status": "cancelled", "data": {"reason": "排队期间对话关联已变更"}}
            return await self._send_text_parts(action, id_key, target, message)

    async def _send_text_parts(self, action, id_key, target, message):
        text = message if isinstance(message, OutboundText) else OutboundText(str(message))
        from conversation_runtime import current_event
        event = current_event.get()
        response = None
        receipts, outbox_ids, submitted_chunks = [], [], []
        from persona_isolation import session_is_active, identity, effective_persona
        account_key = self.account_key
        scope = f"onebot:{account_key}:{'group' if id_key == 'group_id' else 'private'}:{target}"
        source_key = f"onebot_{'group' if id_key == 'group_id' else 'private'}_{target}"
        key = self._chat_session_key(source_key)
        generation = session_generation(self.ai, key)
        persona = effective_persona(
            self,
            str(target) if id_key == "group_id" else "",
            key=f"onebot_{'group' if id_key == 'group_id' else 'private'}_{target}",
        )
        persona_id = identity(self, persona)
        account_id = str(getattr(self, "self_id", "") or (self.account_config.account_id if self.account_config else ""))
        has_source = id_key == "group_id" and bool(text.reply_to)

        def current_reply():
            return (
                self.account_key == account_key
                and generation_is_current(self.ai, key, generation)
                and session_is_active(self, key)
                and self._chat_session_key(source_key) == key
                and (
                    not has_source
                    or not text.reply_supersedable
                    or not self._chat_turns.superseded(scope, text.reply_to, text.reply_sender)
                )
            )

        chunk_limit = getattr(text, "max_chunk_length", None) or self.app_config.bot.max_reply_length
        for index, chunk in enumerate(split_text(text.body, chunk_limit)):
            rebatch_check = getattr(text, "rebatch_check", None)
            if rebatch_check and rebatch_check():
                return {
                    "status": "queued" if outbox_ids else "ok" if receipts else "cancelled",
                    "parts": receipts,
                    "interrupted": True,
                    "sent_text": "".join(submitted_chunks),
                    "data": {"outbox_ids": outbox_ids},
                }
            if not current_reply():
                return {
                    "status": "cancelled",
                    "parts": receipts,
                    "data": {"reason": "原回复上下文已失效", "outbox_ids": outbox_ids},
                }
            params = {id_key: int(target), "message": text.segments(chunk, index == 0)}
            auto_quote = False
            if has_source and text.reply_supersedable and self._chat_turns.superseded(scope, text.reply_to, text.reply_sender):
                logger.info("来源 %s 已有同轮补充，取消尚未发送的正文。", text.reply_to)
                return {"status": "cancelled", "data": {"reason": "发言人已补充消息"}}
            reply_meta = None
            if has_source:
                source = self._chat_turns.source(scope, text.reply_to)
                reply_meta = {
                    "group_id": target,
                    "sender_id": text.reply_sender,
                    "source_message_id": text.reply_to,
                    "source_text": source.get("text", ""),
                    "reply": chunk,
                    "segment_index": getattr(text, "segment_index", 1),
                    "segment_count": getattr(text, "segment_count", 1),
                }
            if self._text_outbox:
                guard_meta = {
                    "account_id": account_id,
                    "session_key": key,
                    "source_key": source_key,
                    "generation": generation,
                    "persona_id": persona_id,
                    "scope": scope,
                    "source_message_id": text.reply_to or (event.message_id if event else ""),
                    "sender_id": str(text.reply_sender or ""),
                    "reply_supersedable": bool(has_source and text.reply_supersedable),
                }
                response = await self._text_outbox.enqueue(
                    scope,
                    action,
                    params,
                    source_message_id=text.reply_to or (event.message_id if event else ""),
                    received_at=event.received_at if event else 0,
                    quote_after=None,
                    quote_on_newer=auto_quote,
                    reply_meta=reply_meta,
                    explicit_quote=bool(text.quote) and index == 0,
                    guard=current_reply,
                    guard_meta=guard_meta,
                )
            else:
                quoted = bool(text.quote) and index == 0
                response = await self.send_action(action, params)
                if reply_meta:
                    self._chat_turns.mark_replied(scope, text.reply_to)
                    from chat_turns import emit_reply
                    emit_reply(**reply_meta, quoted=quoted)
                    response = {**response, "_reply_quoted": quoted}
            receipts.append(response)
            submitted_chunks.append(chunk)
            if isinstance(response, dict):
                data = response.get("data") or {}
                outbox_ids.extend(data.get("outbox_ids") or ([data["outbox_id"]] if data.get("outbox_id") else []))
                if response.get("status") in ("failed", "cancelled", "unknown") or response.get("retcode") not in (None, 0):
                    return {**response, "parts": receipts, "data": {**data, "outbox_ids": outbox_ids}}
        if outbox_ids:
            return {"status": "queued", "data": {"outbox_id": outbox_ids[0], "outbox_ids": outbox_ids}, "parts": receipts}
        if len(receipts) > 1 and isinstance(response, dict):
            return {**response, "parts": receipts}
        return response

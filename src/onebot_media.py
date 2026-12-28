# -*- coding: utf-8 -*-
"""OneBot v11 inbound media, reply-reference, and member-cache mixin extracted from onebot_client.py."""
from __future__ import annotations

import logging
import re
import time
from typing import Optional

from image_handler import (
    has_qq_images,
    process_multimodal_message,
    strip_multimodal_tags,
)
from onebot_helpers import clean_cq_mentions, extract_reply_id

logger = logging.getLogger("OneBotClient")


class OneBotMediaMixin:
    """Member/message caching and QQ multimodal/file preprocessing for OneBotClient."""

    def _cache_recent_message(self, key: str, value: dict, *, max_size: int = 120) -> None:
        if not key:
            return
        self._recent_messages_cache[str(key)] = value
        from stability_guard import prune_dict_fifo
        prune_dict_fifo(self._recent_messages_cache, max_size)

    def _cache_member_name(self, group_id: str, user_id: str, name: str) -> None:
        """记录群成员昵称缓存（带群数量与成员数量上界保护）"""
        if not group_id or not user_id or not name:
            return
        from stability_guard import prune_dict_fifo
        if group_id not in self._group_members_cache:
            self._group_members_cache[group_id] = {}
            prune_dict_fifo(self._group_members_cache, 200)
        members = self._group_members_cache[group_id]
        members[user_id] = name
        prune_dict_fifo(members, 500)

    def get_cached_member_name(self, group_id: str, user_id: str) -> str:
        """从内存缓存、群记忆库中获取群成员昵称，兜底返回默认昵称"""
        from bot_identity import store_for, scope_for
        from persona_isolation import identity, persona_for
        contact = store_for(self).get(identity(self, persona_for(self, group_id)), scope_for(self, group_id), str(user_id))
        if contact.get("preferred_name") and not contact.get("deleted"):
            return contact["preferred_name"]
        if group_id and group_id in self._group_members_cache:
            name = self._group_members_cache[group_id].get(user_id)
            if name:
                return name
        if group_id and self.app_config.bot.memory_enabled:
            mem = self.memory_mgr.get_group_memory(group_id)
            p = mem.participants.get(user_id)
            if p and p.nickname:
                return p.nickname
        if contact.get("platform_name") and not contact.get("deleted"):
            return contact["platform_name"]
        return f"群友_{user_id[-4:] if len(user_id) >= 4 else user_id}"

    async def get_group_member_info(self, group_id: int | str, user_id: int | str, no_cache: bool = False) -> Optional[dict]:
        """获取群成员名片与昵称信息"""
        try:
            resp = await self.send_action("get_group_member_info", {
                "group_id": int(group_id),
                "user_id": int(user_id),
                "no_cache": no_cache,
            })
            return resp.get("data")
        except Exception:
            return None

    def _prepare_file_event(self, data):
        """Persist upload notices and private file segments before chat routing."""
        if data.get("_console_files_recorded") or str(data.get("user_id") or "") == self.self_id:
            return data
        from console_tools.files import incoming_files, attachment_id
        files = incoming_files(data)
        if not files:
            return data
        group = str(data.get("group_id") or "")
        sender = str(data.get("user_id") or "")
        target = group or sender
        if not target or not sender:
            return data
        console = self._get_main_coordinator()
        scope = f"onebot:{self.account_key}:{'group' if group else 'private'}:{target}"
        message_id = str(data.get("message_id") or "file_" + attachment_id(console.namespace, scope, files[0]))
        ids = console.broker.record_files(console.namespace, scope, message_id, sender, files)
        text = data.get("raw_message") or data.get("message")
        if isinstance(text, list):
            text = "".join(
                str((s.get("data") or {}).get("text") or "")
                for s in text
                if isinstance(s, dict) and s.get("type") == "text"
            )
        text = re.sub(r"\[CQ:(?:file|video),[^\]]*\]", "", str(text or "")).strip()
        text = (text + "\n" if text else "") + "收到文件：" + "、".join(item["name"] for item in files)
        return {
            **data,
            "post_type": "message",
            "message_type": "group" if group else "private",
            "message_id": message_id,
            "raw_message": text,
            "_console_files_recorded": True,
            "_console_file_ids": ids,
        }

    def _defer_direct_image_event(self, data):
        """Direct handler callers must use the same background route as websocket events."""
        from conversation_runtime import current_event
        event = current_event.get()
        if event is not None and (event.lane == "work" or self.app_config.bot.chat_buffer_seconds > 0):
            return False
        group = str(data.get("group_id") or "")
        raw = data.get("raw_message") or ""
        segments = data.get("message") if isinstance(data.get("message"), list) else None
        clean, at_bot, _ = clean_cq_mentions(
            raw, self.self_id, segments=segments, bot_names=self._bot_names(group)
        )
        clean_cmd = strip_multimodal_tags(clean)
        sender = data.get("sender") or {}
        directed = not group or at_bot or self.app_config.bot.is_master(
            group, str(data.get("user_id") or ""), sender.get("card") or sender.get("nickname") or ""
        )
        from media_router import is_priority_control
        if not (directed or has_qq_images(raw, segments) and self._passive_group_autonomous_enabled()) or is_priority_control(clean_cmd):
            return False
        reference = extract_reply_id(raw, segments)
        cached = self._recent_messages_cache.get(reference) or {}
        if has_qq_images(raw, segments) or cached.get("image_analyses") or (reference and event is None):
            queued = dict(data)
            queued.setdefault("post_type", "message")
            queued.setdefault("message_type", "group" if group else "private")
            self._queue_event(queued)
            return True
        return False

    async def _process_qq_images(self, data, *, content, segments, directed=True):
        """QQBot prepares real files before any model is asked to identify them."""
        capture = None
        has_images = has_qq_images(content, segments)
        if directed and has_images and self.app_config.bot.qq_window_capture and not getattr(self.ai, "local_only", False):
            from qq_window_capture import QQCaptureService
            if not hasattr(self, "_qq_capture"):
                self._qq_capture = QQCaptureService(self.ai)
            group = str(data.get("group_id", "") or "")
            target = group or str(data.get("user_id", ""))
            name = ""
            if group:
                if not hasattr(self, "_group_names"):
                    self._group_names = {}
                if group not in self._group_names:
                    try:
                        response = await self.send_action("get_group_info", {"group_id": int(group)}, timeout=3)
                        self._group_names[group] = str((response.get("data") or {}).get("group_name", ""))
                        from stability_guard import prune_dict_fifo
                        prune_dict_fifo(self._group_names, 512)
                    except Exception:
                        logger.debug("get_group_info lookup failed for group %s", group, exc_info=True)
                name = self._group_names.get(group, "")
            sender = data.get("sender") or {}
            request = {
                "scope": f"onebot:{self.account_key}:{'group' if group else 'private'}:{target}",
                "account_id": str(self.self_id),
                "conversation_id": target,
                "conversation_name": name or (sender.get("nickname", "") if not group else ""),
                "message_id": str(data.get("message_id", "")),
                "sender_id": str(data.get("user_id", "")),
                "sender_name": sender.get("card") or sender.get("nickname") or "",
                "timestamp": data.get("time", time.time()),
                "time_display": time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(data.get("time") or time.time())),
                "text": re.sub(r"\[CQ:[^\]]*\]", "", str(content))[:200],
            }

            async def capture(item, index=0):
                return await self._qq_capture.capture_message(request, item, index=index)

        from qq_image_source import QQImageSourceResolver
        resolver = QQImageSourceResolver(self.send_action, data) if directed and has_images else None

        async def on_recognized(image, index):
            group = str(data.get("group_id") or "")
            sender = data.get("sender") or {}
            await self._save_image_context(
                group or str(data.get("user_id") or ""),
                data.get("message_id"),
                [image],
                is_group=bool(group),
                sender_id=str(data.get("user_id") or ""),
                sender_name=sender.get("card") or sender.get("nickname") or "",
                timestamp=data.get("time") or time.time(),
                query=strip_multimodal_tags(str(content)),
                strict=True,
            )

        import sys as _sys
        _ob_mod = _sys.modules.get("onebot_client")
        _proc_mm = getattr(_ob_mod, "process_multimodal_message", process_multimodal_message)
        enriched, images = await _proc_mm(
            content=content,
            segments=segments,
            capture=capture,
            require_capture=self.app_config.bot.qq_window_capture,
            fallback_download=directed,
            allow_download=directed,
            ai_client=self.ai if directed else None,
            resolve_original=resolver.resolve if resolver else None,
            on_recognized=on_recognized,
            vision_session_key=f"__work__:incoming:{self.account_key}:{data.get('group_id') or data.get('user_id')}:{data.get('message_id', '')}",
        )
        group = str(data.get("group_id") or "")
        sender = data.get("sender") or {}
        await self._save_image_context(
            group or str(data.get("user_id") or ""),
            data.get("message_id"),
            images,
            is_group=bool(group),
            sender_id=str(data.get("user_id") or ""),
            sender_name=sender.get("card") or sender.get("nickname") or "",
            timestamp=data.get("time") or time.time(),
            query=strip_multimodal_tags(str(content)),
        )
        return enriched, images

    async def _quoted_qq_images(self, info, data, *, group_id="", user_id=""):
        """Refresh previously cached originals through QQ before a quoted reply."""
        images = list(info.get("image_analyses", []))
        if not images:
            return images
        if all(image.get("vision_verified") and image.get("visual_description") for image in images):
            return images
        if not self.app_config.bot.qq_window_capture and all(image.get("vision_verified") for image in images):
            return images
        from pathlib import Path
        scope = f"onebot:{self.account_key}:{'group' if group_id else 'private'}:{group_id or user_id}"
        if all(
            image.get("capture_mode") in ("qq_chat_screenshot", "qq_image_viewer_screenshot")
            and image.get("capture_provenance", {}).get("scope") == scope
            and Path(image.get("local_path") or "").is_file()
            for image in images
        ):
            return images
        original = dict(info.get("image_message") or data)
        original["message_id"] = info.get("message_id") or original.get("message_id", "")
        if group_id:
            original["group_id"] = group_id
        else:
            original.pop("group_id", None)
            original["user_id"] = user_id
        original.setdefault("user_id", info.get("user_id", ""))
        original.setdefault("sender", {"nickname": info.get("nickname", "")})
        original.setdefault("time", info.get("time", time.time()))
        segments = original.get("message") if isinstance(original.get("message"), list) else None
        content = original.get("raw_message") or info.get("raw_message") or ""
        if not has_qq_images(content, segments):
            segments = [
                {
                    "type": "mface" if image.get("is_sticker") else "image",
                    "data": {
                        "subType": "1" if image.get("is_sticker") else "0",
                        "file": image.get("source_file") or image.get("local_path") or "",
                        "url": image.get("source_url") or image.get("url") or "",
                    },
                }
                for image in images
            ]
        _, captured = await self._process_qq_images(
            original,
            content=content if isinstance(content, str) else "",
            segments=segments,
        )
        info["image_analyses"] = captured
        return captured

    async def _private_quoted_images(self, data, user_id):
        segments = data.get("message") if isinstance(data.get("message"), list) else []
        reference = extract_reply_id(data.get("raw_message", ""), segments)
        if not reference:
            return []
        cached = self._recent_messages_cache.get(reference)
        if cached is None:
            cached = await self._stored_image_reference(user_id, reference, is_group=False)
            if cached:
                self._cache_recent_message(reference, cached)
        if cached is not None:
            if cached.get("private_user_id") != user_id:
                return []
            from media_router import parse_media_intent
            request = strip_multimodal_tags(str(data.get("raw_message") or ""))
            intent = parse_media_intent(request, self.app_config.media.default_image_count)
            if intent and intent.operation == "quote":
                return list(cached.get("image_analyses", []))
            return await self._quoted_qq_images(cached, {"message_id": reference, "user_id": user_id}, user_id=user_id)
        try:
            result = await self.send_action(
                "get_msg",
                {"message_id": int(reference) if reference.lstrip("-").isdigit() else reference},
            )
            quoted = dict(result.get("data") or {})
            if (
                quoted.get("group_id")
                or quoted.get("message_type") == "group"
                or str(quoted.get("user_id", "")) != user_id
            ):
                return []
            quoted["message_id"] = reference
            self._prepare_file_event(quoted)
            content = quoted.get("raw_message", "")
            _, images = await self._process_qq_images(
                quoted,
                content=content if isinstance(content, str) else "",
                segments=quoted.get("message") if isinstance(quoted.get("message"), list) else None,
            )
            return images
        except Exception:
            logger.debug("Private referenced image is unavailable")
            return []

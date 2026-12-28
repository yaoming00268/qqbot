# -*- coding: utf-8 -*-
"""Helper functions extracted from onebot_client.py for CQ parsing, quoting, and outbox validation."""
from __future__ import annotations

import logging
import re
from typing import Any, Callable, Dict, List, Optional, Tuple

from image_handler import image_source_label, strip_multimodal_tags
from request_routing import image_reply_text
from runtime_control import generation_is_current

logger = logging.getLogger("OneBotClient")

_CQ_REPLY_RE = re.compile(r"\[CQ:reply,id=([^,\]]+)\]")


def extract_reply_id(raw_message: Any, segments: Any = None) -> str:
    """Extract quoted reply message ID from OneBot segments or raw CQ string."""
    if isinstance(segments, list):
        for seg in segments:
            if isinstance(seg, dict) and seg.get("type") == "reply":
                reply_id = str((seg.get("data") or {}).get("id", "")).strip()
                if reply_id:
                    return reply_id
    if isinstance(raw_message, str) and "[CQ:reply," in raw_message:
        match = _CQ_REPLY_RE.search(raw_message)
        if match:
            return match.group(1).strip()
    return ""


def clean_cq_mentions(
    text: str,
    self_id: str = "",
    segments: Optional[list] = None,
    member_name_getter: Optional[Callable[[str], str]] = None,
    bot_names: Optional[List[str]] = None,
) -> Tuple[str, bool, List[Dict[str, str]]]:
    """Parse and clean CQ @ / reply tags while preserving readable @member names."""
    is_at_bot = False
    mentioned_users: List[Dict[str, str]] = []
    text = text or ""

    if segments and isinstance(segments, list):
        reconstructed: List[str] = []
        build_text = not text
        for seg in segments:
            if not isinstance(seg, dict):
                continue
            seg_type = seg.get("type")
            seg_data = seg.get("data") or {}
            if seg_type == "at":
                target_qq = str(seg_data.get("qq", "")).strip()
                name = str(seg_data.get("name", "")).strip()
                if self_id and target_qq == str(self_id):
                    is_at_bot = True
                elif target_qq == "all":
                    if not any(u["user_id"] == "all" for u in mentioned_users):
                        mentioned_users.append({"user_id": "all", "nickname": "全体成员"})
                    if build_text:
                        reconstructed.append("@全体成员 ")
                elif target_qq:
                    if not name and member_name_getter:
                        name = member_name_getter(target_qq)
                    if not name:
                        name = f"群友_{target_qq[-4:] if len(target_qq) >= 4 else target_qq}"
                    if not any(u["user_id"] == target_qq for u in mentioned_users):
                        mentioned_users.append({"user_id": target_qq, "nickname": name})
                    if build_text:
                        reconstructed.append(f"@{name} ")
            elif build_text:
                if seg_type == "text":
                    reconstructed.append(str(seg_data.get("text", "")))
                elif seg_type != "reply" and reconstructed and not reconstructed[-1].endswith((" ", "\n", "\t")):
                    reconstructed.append(" ")
        if build_text and reconstructed:
            text = re.sub(r"[ \t]{2,}", " ", "".join(reconstructed)).strip()

    def _replace_at(match):
        nonlocal is_at_bot
        body = match.group(1)
        qq_m = re.search(r"\bqq=([^,\]]+)", body)
        name_m = re.search(r"\bname=([^,\]]+)", body)
        if not qq_m:
            return ""
        target_qq = qq_m.group(1).strip()
        name = name_m.group(1).strip() if name_m else ""

        if self_id and target_qq == str(self_id):
            is_at_bot = True
            return ""

        if target_qq == "all":
            if not any(u["user_id"] == "all" for u in mentioned_users):
                mentioned_users.append({"user_id": "all", "nickname": "全体成员"})
            return "@全体成员 "

        if not name and member_name_getter:
            name = member_name_getter(target_qq)
        if not name:
            name = f"群友_{target_qq[-4:] if len(target_qq) >= 4 else target_qq}"

        if not any(u["user_id"] == target_qq for u in mentioned_users):
            mentioned_users.append({"user_id": target_qq, "nickname": name})

        return f"@{name} "

    cleaned = re.sub(r"\[CQ:at,([^\]]+)\]", _replace_at, text)
    cleaned = re.sub(r"\[CQ:reply,id=[^\]]+\]", "", cleaned).strip()

    if bot_names:
        for bname in bot_names:
            if not bname:
                continue
            bname_esc = re.escape(bname)
            if re.search(rf"^\s*@{bname_esc}\b", cleaned):
                is_at_bot = True
                cleaned = re.sub(rf"^\s*@{bname_esc}\s*", "", cleaned)
            elif f"@{bname}" in cleaned:
                is_at_bot = True

    return cleaned.strip(), is_at_bot, mentioned_users


def describe_poke_action(action: str, suffix: str, raw_info: str) -> str:
    combined_text = f"{action} {suffix} {raw_info}"
    if "头" in combined_text or "摸" in combined_text or "拍" in combined_text:
        return "拍了拍你的头"
    if "捏" in combined_text or "脸" in combined_text:
        return "捏了捏你的脸"
    if "尾巴" in combined_text:
        return "碰了碰你的尾巴"
    if "揉" in combined_text:
        return "揉了揉你"
    if "抱" in combined_text:
        return "抱了抱你"
    if action:
        return f"{action}你" if "了" in action else f"{action}了你"
    return "戳了戳你"


def build_onebot_quoted_annotation(quoted_msg_info: dict) -> str:
    q_author = quoted_msg_info.get("nickname") or "群友"
    q_clean = strip_multimodal_tags(quoted_msg_info.get("clean_text") or "")
    q_parts: List[str] = []
    if q_clean:
        q_sub = q_clean if len(q_clean) <= 120 else q_clean[:117] + "..."
        q_parts.append(f'"{q_sub}"')
    if quoted_msg_info.get("image_analyses"):
        for q_img in quoted_msg_info["image_analyses"]:
            q_parts.append(f'[{image_source_label(q_img)}: {image_reply_text([q_img])}]')

    annotation = f"[引用回复 @{q_author} 发送的消息: {' '.join(q_parts)}]"
    if quoted_msg_info.get("image_analyses"):
        annotation += (
            "\n【引用图片识别结果】: 优先根据已完成的分支识别描述结合问题回答。"
            "普通聊天不要重复打开图片或下载文件；缺少有效识别描述时如实说明。"
        )
    return annotation


def validate_outbox_guard(client: Any, guard_meta: Any, row: Any, metadata: Any) -> bool:
    if not guard_meta or not isinstance(guard_meta, dict):
        return False
    target_account = str(guard_meta.get("account_id") or "").strip()
    current_account = str(
        getattr(client, "self_id", "")
        or (client.account_config.account_id if client.account_config else "")
    ).strip()
    if target_account and target_account != current_account:
        logger.info("出站消息绑定的账号 %s 与当前账号 %s 不一致，已取消发送。", target_account, current_account)
        return False
    session_key = guard_meta.get("session_key", "")
    generation = guard_meta.get("generation")
    if session_key and generation is not None:
        if not generation_is_current(client.ai, session_key, generation):
            logger.info("出站消息会话代际已失效 (%s gen=%s)，已取消发送。", session_key, generation)
            return False
    from persona_isolation import effective_persona, identity, session_is_active
    if session_key and not session_is_active(client, session_key):
        logger.info("出站消息会话人设已不再活跃 (%s)，已取消发送。", session_key)
        return False
    scope = guard_meta.get("scope", "")
    target = scope.rsplit(":", 1)[-1]
    source_key = guard_meta.get("source_key") or (
        f"onebot_{'group' if ':group:' in scope else 'private'}_{target}" if scope else ""
    )
    if source_key and session_key and client._chat_session_key(source_key) != session_key:
        logger.info("出站消息来源已改为其他对话上下文，已取消发送。")
        return False
    persona_id = guard_meta.get("persona_id")
    if persona_id:
        target_group = target if ":group:" in scope else ""
        current_p = effective_persona(client, target_group, key=source_key)
        if identity(client, current_p) != persona_id:
            logger.info("出站消息人设身份已变更 (%s)，已取消发送。", persona_id)
            return False
    if guard_meta.get("reply_supersedable"):
        source_id = guard_meta.get("source_message_id")
        sender_id = guard_meta.get("sender_id")
        scope = guard_meta.get("scope", "")
        if source_id and client._chat_turns.superseded(scope, source_id, sender_id):
            logger.info("出站消息来源 %s 已被后续发言取代，已取消发送。", source_id)
            return False
    return True

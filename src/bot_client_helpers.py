# -*- coding: utf-8 -*-
"""Helper functions extracted from bot_client.py for official QQ Bot formatting & parsing."""
from __future__ import annotations

import re
import time
from typing import Any, List, Optional

from botpy.message import GroupMessage
from image_handler import strip_multimodal_tags
from request_routing import image_reply_text


def patch_botpy_group_message_parser() -> None:
    """Dynamically patch botpy so group_message_create events are parsed."""
    import botpy.connection
    if not hasattr(botpy.connection.ConnectionState, "parse_group_message_create"):
        def parse_group_message_create(self, payload):
            _message = GroupMessage(self.api, payload.get("id", None), payload.get("d", {}))
            self._dispatch("group_message_create", _message)
        botpy.connection.ConnectionState.parse_group_message_create = parse_group_message_create


def clean_mention_text(
    content: str,
    bot_id: Optional[str] = None,
    bot_name: Optional[str] = None,
) -> str:
    """清理 QQ 消息中开头的全部 @ 标签与前后空白"""
    if not content:
        return ""
    cleaned = content.strip()
    while True:
        prev = cleaned
        if bot_id:
            cleaned = re.sub(rf"^\s*<@!?{re.escape(str(bot_id))}>\s*", "", cleaned)
        if bot_name:
            cleaned = re.sub(rf"^\s*@{re.escape(str(bot_name))}\s*", "", cleaned)

        # 兜底过滤开头的任意 QQ @ 标签
        cleaned = re.sub(r"^\s*<@!?[0-9a-zA-Z_\-]+>\s*", "", cleaned)
        cleaned = re.sub(r"^@\S+\s*", "", cleaned)
        if cleaned == prev:
            break
    return cleaned.strip()


def format_official_help_message(
    *,
    active_persona_name: str,
    model_name: str,
    start_time: float,
    max_reply_length: int,
    enable_action_descriptions: bool,
    autonomous_enabled: bool,
    is_web_gemini_mode: bool,
    memory_enabled: bool,
    memory_max_entries: int,
) -> str:
    uptime = int(time.time() - start_time)
    hours, remainder = divmod(uptime, 3600)
    minutes, seconds = divmod(remainder, 60)

    action_mode = "开启" if enable_action_descriptions else "纯台词对话模式(已禁用括号动作)"
    if is_web_gemini_mode:
        auto_mode = "网页端模式已停用（仅保留空闲主动话题）"
    else:
        auto_mode = "已开启 (AI 根据上下文自然接话)" if autonomous_enabled else "未启用"
    mem_mode = f"已启用 (阈值 {memory_max_entries}条)" if memory_enabled else "未启用"

    return (
        "✨ 【QQ 智能助手 - Gemini 3.8 驱动】 ✨\n\n"
        f"🎭 当前人设: {active_persona_name}\n"
        f"🤖 当前模型: {str(model_name).upper()}\n"
        f"📏 单条分段阈值: {max_reply_length} 字（整轮可多条）\n"
        f"🎭 动作描写: {action_mode}\n"
        f"💬 群聊自主插话: {auto_mode}\n"
        f"🧠 群记忆库: {mem_mode}\n"
        f"⏱️ 运行时间: {hours}小时{minutes}分{seconds}秒\n\n"
        "📌 【常用指令】\n"
        "• 直接发送文字 / @我提问：开始与 Gemini 畅聊\n"
        "• /clear 或 重置：清空上下文记忆，开启新对话\n"
        "• /persona 或 人设：查看可用人设列表\n"
        "• /persona <名称>：切换当前人设预设\n"
        "• /model [flash|pro|flash_lite]：切换 AI 模型\n"
        "• /memory 或 群记忆：查看本群专属记忆摘要\n"
        "• /clearmemory 或 清空群记忆：清空本群记忆库\n"
        "• /status：查看机器人当前运行状态与会话信息\n"
        "• /help 或 帮助：查看本帮助菜单\n\n"
        "• /media：图片、视频与文件功能帮助\n\n"
        "💡 本机器人直接基于 Google Antigravity 本地账号配额运行，免 API Key 无限制畅享！"
    )


def collect_official_bot_ids(robot: Any, appid: str) -> set[str]:
    bot_ids: set[str] = set()
    if robot:
        if getattr(robot, "id", None):
            bot_ids.add(str(robot.id))
        if getattr(robot, "member_openid", None):
            bot_ids.add(str(robot.member_openid))
    if appid:
        bot_ids.add(str(appid).strip())
    return bot_ids


def build_official_quoted_annotation(quoted_msg_info: dict) -> str:
    q_author = quoted_msg_info.get("nickname") or "群友"
    q_clean = strip_multimodal_tags(quoted_msg_info.get("clean_text") or "")
    q_parts: List[str] = []
    if q_clean:
        q_sub = q_clean if len(q_clean) <= 120 else q_clean[:117] + "..."
        q_parts.append(f'"{q_sub}"')
    if quoted_msg_info.get("image_analyses"):
        q_parts.append("[引用图片识别结果: " + image_reply_text(quoted_msg_info["image_analyses"]) + "]")
    annotation = f"[引用回复 @{q_author} 发送的消息: {' '.join(q_parts)}]"
    if quoted_msg_info.get("image_analyses"):
        annotation += "\n【引用图片识别结果】: 根据分支识别描述回答，普通聊天不重复打开图片或下载文件。"
    return annotation

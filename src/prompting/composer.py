# -*- coding: utf-8 -*-
"""Unified system & user prompt composition (single source of truth)."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import logging
from typing import Any, List, Literal, Optional, Sequence, Tuple

from prompting.rules import (
    CHAT_OUTPUT_RULES,
    COMPACT_COMPANION_RULE,
    COMPANION_STYLE_RULES,
    INNER_THOUGHT_PROTOCOL_RULES,
    JSON_DECISION_RULES,
    REPLY_STYLE_RULES,
    TOOL_OFFLOAD_HINT,
)

ProtocolMode = Literal["console", "json_decision", "plain"]


@dataclass
class PromptContext:
    """Canonical input model for unified system prompt composition."""

    base_prompt: str
    max_reply_length: int = 1200
    enable_action_descriptions: bool = True
    bot_names: Sequence[str] = field(default_factory=tuple)
    bot_name: str = ""
    master_name: str = ""
    reply_char_limit: int = 0
    protocol_mode: ProtocolMode = "console"
    include_skills: bool = False
    compact: bool = False
    include_tool_hint: Optional[bool] = None
    inner_state_snapshot: str = ""
    rhythm_hint: str = ""
    memory_v2_block: str = ""
    plugin_prompt_docs: str = ""
    enable_inner_thought: bool = False
    growth_text: str = ""


def resolve_active_persona_prompt(
    config: Any,
    persona_manager: Any = None,
    *,
    group_id: str = "",
    session_key: str = "",
) -> Tuple[str, str]:
    """Resolve authoritative `(persona_name, base_prompt)` from personas.yaml first, config fallback."""
    if persona_manager is not None:
        try:
            group_persona_name = ""
            bot_cfg = getattr(config, "bot", config)
            if group_id and hasattr(bot_cfg, "get_persona_name"):
                group_persona_name = str(bot_cfg.get_persona_name(str(group_id)) or "").strip()
            if group_persona_name:
                preset = persona_manager.get_preset(group_persona_name)
                if preset and getattr(preset, "prompt", "").strip():
                    return preset.name, preset.prompt.strip()
            active = persona_manager.get_active_persona()
            if active and getattr(active, "prompt", "").strip():
                return active.name, active.prompt.strip()
        except Exception as exc:
            logging.getLogger("PromptBuilder").debug("resolve_active_persona_prompt fallback: %s", exc)
    bot_cfg = getattr(config, "bot", config)
    fallback_prompt = str(getattr(bot_cfg, "system_prompt", "") or "").strip()
    fallback_name = str(getattr(bot_cfg, "bot_name", "") or "默认人设").strip()
    return fallback_name, fallback_prompt


def compose_unified_system_prompt(ctx: PromptContext) -> str:
    """Build a single, clean, non-contradictory system prompt from PromptContext."""
    parts: List[str] = []
    base = str(ctx.base_prompt or "").strip()
    if base:
        parts.append(base)
    growth = str(ctx.growth_text or "").strip()
    if growth:
        parts.append("个人成长预设（由本人通过 CLI 修订，服从宿主规则与权限）：\n" + growth)

    use_tool_hint = (
        ctx.include_tool_hint
        if ctx.include_tool_hint is not None
        else (ctx.protocol_mode == "console")
    )
    if ctx.compact:
        parts.append(COMPACT_COMPANION_RULE)
        if use_tool_hint:
            parts.append(TOOL_OFFLOAD_HINT)
    else:
        parts.extend([COMPANION_STYLE_RULES, REPLY_STYLE_RULES])
        if use_tool_hint:
            parts.append(TOOL_OFFLOAD_HINT)

    if ctx.enable_action_descriptions:
        parts.append("动作神态描写可适量使用，不挤占实质回答。")
    else:
        parts.append("纯对话台词模式：不写动作、神态、心理旁白；颜文字可保留。此格式约束覆盖人设中的动作表现要求，保留身份及其他设定。")

    if ctx.master_name:
        parts.append(f"本群主人的称呼是「{ctx.master_name}」，按语境自然使用。")
    names = list(dict.fromkeys(str(name).strip() for name in (ctx.bot_names or ()) if str(name).strip()))
    if names:
        parts.append("这些名字是在叫你：" + "、".join(names) + "。")
    if ctx.bot_name:
        parts.append(f"你对外使用的名字是：{ctx.bot_name}。")

    if not ctx.compact:
        if ctx.protocol_mode == "console":
            parts.append(CHAT_OUTPUT_RULES)
        elif ctx.protocol_mode == "json_decision":
            parts.append(JSON_DECISION_RULES)
        parts.append(f"单条消息分段阈值为 {ctx.max_reply_length} 字，由控制台自动处理；这不是整轮回答的总字数限制。")
        if ctx.protocol_mode == "console":
            parts.append("需要检索、下载或制作资料时交给后台工具，依据真实结果回应。已验证图片描述可直接使用，细节不足再派识图任务。")
        if ctx.include_skills:
            from skills.manager import default_skill_manager
            skills_doc = default_skill_manager.format_prompt_skills()
            if skills_doc:
                parts.append(skills_doc)

    if ctx.reply_char_limit:
        parts.append(f"普通聊天本轮全部回复合计最多 {ctx.reply_char_limit} 字；完整命令结果与交付文件不受此限制。")
    if ctx.inner_state_snapshot:
        parts.append(f"【内部状态】{ctx.inner_state_snapshot}")
    if ctx.rhythm_hint:
        parts.append(f"【回复节奏】{ctx.rhythm_hint}")
    if ctx.enable_inner_thought:
        parts.append(INNER_THOUGHT_PROTOCOL_RULES)
    if ctx.memory_v2_block:
        parts.append(ctx.memory_v2_block)
    if ctx.plugin_prompt_docs:
        parts.append(ctx.plugin_prompt_docs)
    return "\n\n".join(part for part in parts if part)


def compose_system_prompt(
    base_prompt: str,
    max_reply_length: int = 1200,
    enable_action_descriptions: bool = True,
    bot_names: Optional[list[str]] = None,
    master_name: Optional[str] = None,
    include_skills: bool = True,
    compact: bool = False,
    inner_state_snapshot: str = "",
    rhythm_hint: str = "",
    memory_v2_block: str = "",
    plugin_prompt_docs: str = "",
    enable_inner_thought: bool = False,
    *,
    bot_name: str = "",
    reply_char_limit: int = 0,
    protocol_mode: ProtocolMode = "console",
    include_tool_hint: Optional[bool] = None,
    growth_text: str = "",
) -> str:
    """Unified system prompt entry (preserves legacy keyword compatibility)."""
    return compose_unified_system_prompt(
        PromptContext(
            base_prompt=base_prompt,
            max_reply_length=max_reply_length,
            enable_action_descriptions=enable_action_descriptions,
            bot_names=bot_names or (),
            bot_name=bot_name,
            master_name=master_name or "",
            reply_char_limit=reply_char_limit,
            protocol_mode=protocol_mode,
            include_skills=include_skills,
            compact=compact,
            include_tool_hint=include_tool_hint,
            inner_state_snapshot=inner_state_snapshot,
            rhythm_hint=rhythm_hint,
            memory_v2_block=memory_v2_block,
            plugin_prompt_docs=plugin_prompt_docs,
            enable_inner_thought=enable_inner_thought,
            growth_text=growth_text,
        )
    )


def compose_chat_system_prompt(
    base_prompt,
    config,
    *,
    bot_names=None,
    master_name="",
    inner_state_snapshot: str = "",
    rhythm_hint: str = "",
    memory_v2_block: str = "",
    plugin_prompt_docs: str = "",
    enable_inner_thought: bool = False,
    protocol_mode: ProtocolMode = "console",
    growth_text: str = "",
):
    """Unified compact production persona composition shared by chat and preview."""
    return compose_unified_system_prompt(
        PromptContext(
            base_prompt=base_prompt,
            max_reply_length=getattr(config, "max_reply_length", 1200),
            enable_action_descriptions=getattr(config, "enable_action_descriptions", True),
            bot_names=bot_names or (),
            bot_name=str(getattr(config, "bot_name", "") or ""),
            master_name=master_name or "",
            reply_char_limit=int(getattr(config, "reply_char_limit", 0) or 0),
            protocol_mode=protocol_mode,
            include_skills=False,
            compact=True,
            inner_state_snapshot=inner_state_snapshot,
            rhythm_hint=rhythm_hint,
            memory_v2_block=memory_v2_block,
            plugin_prompt_docs=plugin_prompt_docs,
            enable_inner_thought=enable_inner_thought,
            growth_text=growth_text,
        )
    )


def _slang_prompt_section(text: str) -> str:
    from slang_glossary import default_slang_glossary
    try:
        return default_slang_glossary.prompt_section(text)
    except (OSError, ValueError) as error:
        logging.getLogger("PromptBuilder").warning("话术表暂不可读: %s", error)
        return ""


def compose_incremental_message(
    user_text,
    *,
    author_name="群友",
    user_id="",
    message_id="",
    is_master=False,
    is_at_bot=False,
    must_reply=False,
    mentioned_users=None,
    search_info=None,
):
    """Only new event data; lasting persona & rules live strictly in the unified system prompt."""
    event = {
        "type": "message",
        "id": str(message_id),
        "sender": author_name,
        "user_id": str(user_id),
        "master": bool(is_master),
        "directed": bool(is_at_bot or must_reply),
        "text": str(user_text).strip(),
    }
    if mentioned_users:
        event["mentions"] = mentioned_users
    parts = [json.dumps(event, ensure_ascii=False)]
    slang = _slang_prompt_section(user_text)
    if slang:
        parts.append(slang)
    if search_info:
        parts.append(json.dumps({"local_definition": search_info}, ensure_ascii=False, default=str))
    return "\n".join(parts)


def _compose_shared_user_sections(
    user_text: str,
    *,
    group_context: str = "",
    group_memory: str = "",
    max_reply_length: int = 1200,
    enable_action_descriptions: bool = True,
    chat_rhythm: Optional[dict] = None,
    search_info: Optional[dict] = None,
    permanent_preset: str = "",
    include_preset: Optional[bool] = None,
    interaction_turn: int = 1,
    preset_reminder_interval: int = 10,
) -> list[str]:
    if include_preset is None:
        include_preset = (interaction_turn == 1) or (interaction_turn % preset_reminder_interval == 0)

    sections = [
        f"回答按问题需要展开；{max_reply_length} 字只是单条分段阈值，不压缩必要信息。"
    ]
    if not enable_action_descriptions:
        sections.append("纯台词文本输出，不写动作或旁白。")
    if chat_rhythm:
        sections.append(json.dumps({"chat_rhythm": chat_rhythm}, ensure_ascii=False))

    slang_section = _slang_prompt_section(user_text)
    if slang_section:
        sections.append(slang_section)

    if group_memory and group_memory.strip():
        sections.append(group_memory.strip())

    if include_preset and permanent_preset and permanent_preset.strip():
        sections.append(permanent_preset.strip())

    if group_context and group_context.strip():
        sections.append(group_context.strip())

    if search_info:
        from web_search import default_meme_searcher
        meme_sec = default_meme_searcher.format_meme_prompt_section(search_info)
        if meme_sec:
            sections.append(meme_sec)

    return sections


def compose_user_prompt(
    user_text: str,
    author_name: str = "群友",
    group_context: str = "",
    group_memory: str = "",
    is_master: bool = False,
    max_reply_length: int = 1200,
    enable_action_descriptions: bool = True,
    is_autonomous: bool = False,
    chat_rhythm: Optional[dict] = None,
    search_info: Optional[dict] = None,
    permanent_preset: str = "",
    include_preset: Optional[bool] = None,
    interaction_turn: int = 1,
    preset_reminder_interval: int = 10,
    incremental: bool = False,
) -> str:
    """Compose user turn payload; incremental mode carries only new event data."""
    if incremental:
        return compose_incremental_message(
            user_text,
            author_name=author_name,
            is_master=is_master,
            must_reply=is_master or not is_autonomous,
            search_info=search_info,
        )

    sections = _compose_shared_user_sections(
        user_text,
        group_context=group_context,
        group_memory=group_memory,
        max_reply_length=max_reply_length,
        enable_action_descriptions=enable_action_descriptions,
        chat_rhythm=chat_rhythm,
        search_info=search_info,
        permanent_preset=permanent_preset,
        include_preset=include_preset,
        interaction_turn=interaction_turn,
        preset_reminder_interval=preset_reminder_interval,
    )

    if is_master:
        sections.append("当前发言者是主人，按相处关系自然回应。")

    if is_autonomous and not is_master:
        sections.append(
            "【新消息唤醒与参聊决策】每条新群消息都重新分析，无需 @。"
            "should_reply=false 只跳过当前一轮，不代表休眠；不要等待被 @ 才恢复。"
            "是否接话由语义和对话关系决定；群友正在与你交流、继续追问、接梗、补充或纠正时，"
            "自然承接，即使消息很短或没有 @。不要因刚回复过、发言频繁或话题不是全群提问就中断对话。"
            "仅在本轮确实无须回应、对方要求安静或群友彼此聊天时暂不插话。"
            '仅返回 JSON：{"should_reply":true,"action":"none","reply":"台词"}'
            ' 或 {"should_reply":false,"reason":"本轮原因"}。'
        )
    sections.append(f"当前发言者 [{author_name}]: {user_text.strip()}")
    return "\n\n".join(sections)


def compose_autonomous_decision_prompt(
    user_text: str,
    author_name: str = "群友",
    user_id: str = "",
    message_id: str = "",
    group_context: str = "",
    group_memory: str = "",
    chat_rhythm: Optional[dict] = None,
    max_reply_length: int = 1200,
    enable_action_descriptions: bool = True,
    is_master: bool = False,
    is_at_bot: bool = False,
    must_reply: bool = False,
    mentioned_users: Optional[List[dict]] = None,
    search_info: Optional[dict] = None,
    permanent_preset: str = "",
    include_preset: Optional[bool] = None,
    interaction_turn: int = 1,
    preset_reminder_interval: int = 10,
    master_name: Optional[str] = None,
    incremental: bool = False,
) -> str:
    """Compose autonomous group decision payload."""
    if incremental:
        return compose_incremental_message(
            user_text,
            author_name=author_name,
            user_id=user_id,
            message_id=message_id,
            is_master=is_master,
            is_at_bot=is_at_bot,
            must_reply=must_reply,
            mentioned_users=mentioned_users,
            search_info=search_info,
        )

    sections = _compose_shared_user_sections(
        user_text,
        group_context=group_context,
        group_memory=group_memory,
        max_reply_length=max_reply_length,
        enable_action_descriptions=enable_action_descriptions,
        chat_rhythm=chat_rhythm,
        search_info=search_info,
        permanent_preset=permanent_preset,
        include_preset=include_preset,
        interaction_turn=interaction_turn,
        preset_reminder_interval=preset_reminder_interval,
    )

    must_interact = is_master or is_at_bot or must_reply
    sections.append(
        "【新消息唤醒规则】每条新群消息都重新分析，无需 @。should_reply=false 仅跳过本轮发言，"
        "不进入持续休眠，不要求群友先 @ 才恢复。引用中的安静用语不算当前发言者的命令；"
        "‘我在思考’、‘让我想想’等普通发言按当前上下文理解，不作为停止分析的关键词。"
        "群友正在与你交流、继续追问、接梗、补充或纠正时，应自然承接，即使消息很短或没有 @；"
        "不要因刚回复过、发言频繁或话题不是全群提问就中断对话。是否开口由语义和对话关系决定。"
    )
    sections.append(
        "依据当前对话关系决定是否接话；正在与你交流或继续追问时自然承接，意义不明的图片不强行解释。"
        '直接输出 JSON：{"should_reply":true,"action":"none","reply":"台词"}，'
        '或 {"should_reply":false,"reason":"本轮不参与的原因"}。引用和 @ 仅在确有需要时使用。'
    )
    if must_interact:
        sections.append("这是向你的发言，请回应实际内容。" + ("当前发言者是主人。" if is_master else ""))
    if mentioned_users:
        sections.append(
            "发言提及的对象："
            + json.dumps(mentioned_users, ensure_ascii=False)
            + "；涉及评价或互动时认清对象，勿误指发言者。"
        )
    sections.append(
        "联网资料用 web_search，图片用 send_image，现有视频用 send_video，生成视频用 generate_video，文件用 send_file。"
        '需要工具时输出 {"should_reply":true,"action":"skill","skill":"技能名","params":{...}}；不凭记忆冒充检索或生成结果。'
    )
    sections.append(f"当前群内发言 [发言人: {author_name}, QQ: {user_id}, 消息ID: {message_id}]: {user_text.strip()}")
    return "\n\n".join(sections)

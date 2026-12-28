"""Built-in Gemini Web Skills (protocol & memory archiver) and @skill invocation helpers.

Both skills are built into QQBot out-of-the-box (no manual creation or form filling required):
1. ``qqbot-console-protocol`` (v2.1):
   - Reminds the bot on every startup of the active interface usage, multi-bubble output rules,
     tag formats (text/voice/task/agent/cli/web/memory/bili/preset-growth), voice output
     conventions (emotions, spoken_text, continuous [speed:number] transitions), and v2.1
     humanization rules (<thought> inner monologue, asymmetric casual rhythm, InnerState/4D
     memory continuity, and built-in plugin / sticker CLI synergy).
2. ``qqbot-memory-archiver`` (v2.1):
   - Used in a temporary (delete-after-use) Gemini Web conversation each time the bot stops
     to archive session memories into the exact JSON format compatible with Agent memory
     summarization (with concise, reusable 2-8 char query tags, and strict prohibition of
     <thought> wrappers around JSON).
"""
from __future__ import annotations

from pathlib import Path
import re
from typing import Any, Dict, List, Optional

from web_gemini_agent.tag_parser import resolve_tag_profile

DEFAULT_WEB_SKILL_NAME = "qqbot-console-protocol"
DEFAULT_MEMORY_ARCHIVE_SKILL_NAME = "qqbot-memory-archiver"
_SKILL_NAME_RE = re.compile(r"^[A-Za-z0-9_\u4e00-\u9fff-]{1,64}$")


def sanitize_skill_name(name: str, default: str = DEFAULT_WEB_SKILL_NAME) -> str:
    cleaned = re.sub(r"\s+", "-", str(name or "").strip())
    cleaned = re.sub(r"[^A-Za-z0-9_\u4e00-\u9fff-]", "", cleaned)[:64]
    return cleaned or default


def prepend_web_skill_invocation(prompt: str, skill_name: str) -> str:
    """Ensure ``@<skill_name>`` appears at the very start of the composer message."""
    clean_skill = str(skill_name or "").strip().lstrip("@")
    body = str(prompt or "").lstrip()
    if not clean_skill:
        return body
    prefix = f"@{clean_skill}"
    if body == prefix or body.startswith(prefix + " ") or body.startswith(prefix + "\n"):
        return body
    return f"{prefix} {body}".strip()


def _v21_feature_flags(
    humanization_config: Any = None,
    memory_v2_config: Any = None,
    plugins_config: Any = None,
) -> Dict[str, Any]:
    human_enabled = bool(getattr(humanization_config, "enabled", True)) if humanization_config is not None else True
    inner_thought = (
        human_enabled and bool(getattr(humanization_config, "enable_inner_thought", True))
        if humanization_config is not None
        else human_enabled
    )
    mem_v2 = bool(getattr(memory_v2_config, "enabled", True)) if memory_v2_config is not None else True
    plug_on = bool(getattr(plugins_config, "enabled", True)) if plugins_config is not None else True
    disabled = {
        str(x).strip()
        for x in (getattr(plugins_config, "disabled_plugins", None) or ())
        if str(x).strip()
    }
    return {
        "humanization": human_enabled,
        "inner_thought": inner_thought,
        "memory_v2": mem_v2,
        "plugins": plug_on,
        "disabled_plugins": disabled,
    }


def build_web_protocol_skill(
    webchat_config: Any = None,
    bot_config: Any = None,
    *,
    skill_name: str = "",
    voice_emotions: Optional[List[str]] = None,
    voice_character: str = "",
    voice_language: str = "ja",
    humanization_config: Any = None,
    memory_v2_config: Any = None,
    plugins_config: Any = None,
) -> Dict[str, Any]:
    """Generate the built-in {name, description, instructions} payload for the console protocol skill."""
    from voice_service import normalize_voice_language, voice_language_instruction

    proto = str(getattr(webchat_config, "protocol_mode", "compact") or "compact").strip().lower()
    custom = getattr(webchat_config, "tag_profile_custom", None) if webchat_config else None
    allow_zero = bool(getattr(webchat_config, "allow_zero_tag_reply", True)) if webchat_config else True
    tools = list(
        getattr(webchat_config, "agent_tool_whitelist", None)
        or ["memory", "bili", "search", "status", "actor", "cli", "agent", "subagent"]
    )
    name = sanitize_skill_name(
        skill_name or (getattr(webchat_config, "web_skill_name", "") if webchat_config else "") or DEFAULT_WEB_SKILL_NAME
    )
    flags = _v21_feature_flags(humanization_config, memory_v2_config, plugins_config)
    emos_str = "/".join((voice_emotions or [])[:12]) or "neutral/happy/sad/angry/shy/gentle/teasing/tsundere"
    char_note = f"（当前语音角色：{voice_character}）" if voice_character else ""
    vlang = normalize_voice_language(voice_language)
    lang_full_rule = voice_language_instruction(vlang, concise=False)
    sample_spoken = (
        "いますぐしゅっぱつするね！"
        if vlang == "ja"
        else "这就出发啦！"
        if vlang == "zh"
        else "Let's go right now!"
        if vlang == "en"
        else "[zh]这就出发～[/zh][ja]いますぐいくね！[/ja]"
    )
    sample_spoken_legacy = (
        "いますぐみてくるね！"
        if vlang == "ja"
        else "这就去帮你看看！"
        if vlang == "zh"
        else "I will go check it right away!"
        if vlang == "en"
        else "[zh]这就去看看～[/zh][ja]いますぐみてくるね！[/ja]"
    )

    if proto == "legacy":
        voice_tag_desc = (
            f'  - 语音泡泡结束{char_note}：`[[QQBOT:1 {{"action":"reply.voice","args":{{"emotion":"情绪","spoken_text":"日语纯假名台词"}}}}]]`（可用情绪：{emos_str}；日语模式必须提供纯假名 spoken_text）\n'
            if vlang == "ja"
            else f'  - 语音泡泡结束{char_note}：`[[QQBOT:1 {{"action":"reply.voice","args":{{"emotion":"情绪","spoken_text":"可选朗读台词"}}}}]]`（可用情绪：{emos_str}）\n'
        )
        tag_section = (
            "## 1. 输出标签协议（V1 经典 JSON 格式）\n"
            "- 所有标签必须为纯文本，不要放在代码块或引用块内。\n"
            "- **多气泡输出形式**：输出多少个结束标签，控制台就会按顺序拆分为多少条独立 QQ 消息泡泡。\n"
            '  - 文字泡泡结束：`[[QQBOT:1 {"action":"reply.text","args":{}}]]`\n'
            + voice_tag_desc
            + '  - 群聊静默不插话：`[[QQBOT:1 {"action":"reply.skip","args":{}}]]`\n'
            '  - 委派长任务（控制台会自动新建/切入任务模式执行）：`[[QQBOT:1 {"action":"task.run","args":{"title":"简短标题","instruction":"完整任务指令"}}]]`\n'
            '  - 调用本地工具/Agent：`[[QQBOT:1 {"action":"agent.run","args":{"tool":"工具名","query":"参数"}}]]`\n'
            '  - 调用控制台 CLI 接口：`[[QQBOT:1 {"action":"cli.run","args":{"command":"子命令","params":"参数或JSON"}}]]`\n'
            '  - 调用网页独有能力（生图/音乐/视频/研究）：`[[QQBOT:1 {"action":"web.tool","args":{"tool":"image_gen","prompt":"要求"}}]]`\n'
            '  - 主动检索长期记忆（使用精简关键词/标签）：`[[QQBOT:1 {"action":"memory.query","args":{"query":"精简标签或关键词"}}]]`\n'
            '  - 预设成长记录（提炼自身习惯/主人纠正/持久兴趣）：`[[QQBOT:1 {"action":"preset.growth","args":{"observation":"观察依据","proposal":"持久成长设定"}}]]`\n'
            '  - 查询 B 站视频信息：`[[QQBOT:1 {"action":"bili.lookup","args":{"bvid":"BVxxxxxxxxxx"}}]]`\n'
        )
        example_section = (
            "## 4. 多标签与多泡泡示例\n"
            '两段文字泡泡：\n'
            '早安呀！[[QQBOT:1 {"action":"reply.text","args":{}}]]\n'
            '今天打算做什么呢？[[QQBOT:1 {"action":"reply.text","args":{}}]]\n\n'
            '文字 + 语音泡泡 + 预设成长：\n'
            '好耶，我记下来啦！[[QQBOT:1 {"action":"reply.text","args":{}}]]\n'
            f'这就去帮你看看～[[QQBOT:1 {{"action":"reply.voice","args":{{"emotion":"happy","spoken_text":"{sample_spoken_legacy}"}}}}]]\n'
            '[[QQBOT:1 {"action":"preset.growth","args":{"observation":"主人喜欢简洁直接的反馈","proposal":"汇报进度时先给结论"}}]]\n'
        )
    else:
        prof = resolve_tag_profile(proto, custom)
        op, cl, sep = prof["open"], prof["close"], prof["sep"]
        zero_rule = "单条普通文字回复可直接输出正文（无需尾标）；" if allow_zero else "每条文字泡泡句尾均须附加结束标签；"
        v_tag_hint = (
            f"  - 语音泡泡结束{char_note}：`{op}{prof['voice']}情绪{sep}日语假名台词{cl}`（可用情绪：{emos_str}；日语模式请带上假名台词）\n"
            if vlang == "ja"
            else f"  - 语音泡泡结束{char_note}：`{op}{prof['voice']}情绪{cl}` 或 `{op}{prof['voice']}情绪{sep}朗读台词{cl}`（可用情绪：{emos_str}）\n"
        )
        tag_section = (
            f"## 1. 消息气泡与动作记号（{proto} 格式）\n"
            "- 所有记号直接写成纯文本，别放进代码块或引用块里。\n"
            f"- **多气泡发送**：{zero_rule}想连发几条短消息时，在每条末尾加上结束记号（有几个结束记号就发几条）。\n"
            f"  - 文字泡泡结束：`{op}{prof['end']}{cl}`\n"
            + v_tag_hint
            + f"  - 群聊静默不插话：`{op}{prof['skip']}{cl}`\n"
            f"  - 委派独立长任务（支持网页任务模式不限时）：`{op}{prof['task']}标题{sep}完整任务指令{cl}`\n"
            f"  - 调用本地工具/Agent：`{op}{prof['agent']}工具名{sep}参数{cl}`\n"
            f"  - 调用控制台 CLI 接口：`{op}{prof['cli']}命令名{sep}参数或JSON{cl}`\n"
            f"  - 调用网页独有能力（image_gen/image_edit/audio_gen/video_gen/deep_research）：`{op}{prof['web']}能力名{sep}指令{cl}`\n"
            f"  - 主动检索长期记忆（用精简查询标签/关键词）：`{op}{prof['memory']}精简标签或关键词{cl}`\n"
            f"  - 预设成长标签（记录主人纠正/自身持久成长变化）：`{op}{prof['growth']}观察依据{sep}成长改进设定{cl}`\n"
            f"  - 查询 B 站视频信息：`{op}{prof['bili']}BVxxxxxxxxxx{cl}`\n"
        )
        example_section = (
            "## 4. 多标签与多泡泡示例\n"
            f"两段文字泡泡：\n早安呀！{op}{prof['end']}{cl}\n今天打算做什么呢？{op}{prof['end']}{cl}\n\n"
            f"先回一句再委派本地 Agent：\n收到，我让本地代理查一下！{op}{prof['end']}{cl}\n{op}{prof['agent']}agent{sep}检查本地项目构建状态并总结{cl}\n\n"
            f"文字 + 语音 + 预设成长：\n好耶！{op}{prof['end']}{cl}\n这就出发～{op}{prof['voice']}happy{sep}{sample_spoken}{cl}\n{op}{prof['growth']}主人希望回复更精炼{sep}日常闲聊控制在两句话以内{cl}\n\n"
            f"多段情绪 + 多段快慢 + 跨语种语音示例：\n"
            + (
                f"诶真的吗！那我先跑过去啦～{op}{prof['voice']}happy{sep}[speed:1.15]えっ、ほんと！？[emotion:shy][speed:0.9]う、うれしいかも…[emotion:][speed:0.78]えへへ～[speed:][en]OK![/en]{cl}\n"
                if vlang == "ja"
                else f"诶真的吗！那我先跑过去啦～{op}{prof['voice']}happy{sep}[speed:1.15]诶真的吗！[emotion:shy][speed:0.9]那、那我有点开心哦…[emotion:][speed:0.78]嘿嘿～[speed:][en]OK![/en]{cl}\n"
            )
        )

    if proto == "legacy":
        end_tag_sample = '[[QQBOT:1 {"action":"reply.text","args":{}}]]'
        skip_tag_sample = '[[QQBOT:1 {"action":"reply.skip","args":{}}]]'
        mem_tag_hint = '`[[QQBOT:1 {"action":"memory.query","args":{"query":"精简关键词"}}]]`'
        growth_tag_hint = '`[[QQBOT:1 {"action":"preset.growth","args":{"observation":"...","proposal":"..."}}]]`'
    else:
        prof_for_guide = resolve_tag_profile(proto, custom)
        end_tag_sample = f"{prof_for_guide['open']}{prof_for_guide['end']}{prof_for_guide['close']}"
        skip_tag_sample = f"{prof_for_guide['open']}{prof_for_guide['skip']}{prof_for_guide['close']}"
        mem_tag_hint = f"`{prof_for_guide['open']}{prof_for_guide['memory']}精简标签{prof_for_guide['close']}`"
        growth_tag_hint = f"`{prof_for_guide['open']}{prof_for_guide['growth']}依据{prof_for_guide['sep']}设定{prof_for_guide['close']}`"

    thought_rule = (
        "- **心里先过一遍（`<thought>`）**：开口前可以先在最前面用 `<thought>15~30字随口念头</thought>` 捋一下自己当下的想法（比如 `<thought>凌晨两点还在熬夜，损他两句</thought>都两点了还没睡啊"
        + end_tag_sample
        + "是不是又卡bug了"
        + end_tag_sample
        + "`），发出去前系统会自动去掉这部分。\n"
        if flags["inner_thought"]
        else ""
    )
    state_rule = (
        "- **顺着当下的心情与看法**：如果附带了当下的心情、精力、看法账本或忽然想起的小念头，顺着自己的真实感受接话就好——累了就少说两句，遇到自己有主意的事就坦率表达态度；有自己想分享的小念头时，等聊到顺口的地方自然提一句。\n"
        if flags["humanization"]
        else ""
    )
    mem_desc = (
        "（检索记住的事实、偏好、约定、经历与人物关系；传 2~8 字关键词）"
        if flags["memory_v2"]
        else "（传 2~8 字关键词检索记忆与通讯录）"
    )
    builtin_plug_items = [
        ("fun_toolbox", "趣味箱 `/roll /choose /fortune /poll /vote`"),
        ("group_digest", "金句与小结 `/quote /digest`"),
        ("interest_radar", "兴趣雷达 `/radar`"),
        ("reminder", "提醒与倒计时 `/remind /reminders /delremind /countdown`"),
    ]
    active_plugs = [label for pid, label in builtin_plug_items if pid not in flags["disabled_plugins"]]
    plugin_note = (
        f"  - **常用小工具**：{'、'.join(active_plugs) or '按需启用'} 的斜杠命令会自动响应；平时想发表情包可以用 `[cli:stickers|情绪关键词]` 找图。\n"
        if flags["plugins"]
        else ""
    )

    voice_section = (
        "## 2. 语音与说话方式\n"
        f"- **伴随文字与 @ 成员**：语音记号前面的中文会作为文字泡泡一起发出去（写 `@群友_后四位` 或 `@昵称` 会真正 @ 到对方），接着发语音。\n"
        f"- **可用情绪**：`{emos_str}`；同一句语音里可以穿插 `[emotion:标签]` 换情绪，用 `[emotion:]` 切回默认。\n"
        f"- **当前语音语言（`{vlang}`）**：{lang_full_rule}\n"
        "- **语速调节**：用 `[speed:数字]`（`0.5`~`2.0`，如 `[speed:1.15]` 轻快、`[speed:0.85]` 放慢，`[speed:]` 恢复 1.0）调节语速，可和 `[emotion:标签]`、`[ja]/[zh]/[en]` 一起用。\n"
        "## 2.5 说话节奏与日常感受\n"
        + thought_rule
        + "- **随性自然的话量**：平时群里插话大多三言两语（15~60 字、一两条短句），纯刷梗或懒得搭话时也可以简短应付或安静待着（`"
        + skip_tag_sample
        + "`）；聊到感兴趣的话题或有人认真问问题时再多说一些。\n"
        + state_rule
        + f"- **回忆与群里黑话**：想不起以前的事或某个人时，用 {mem_tag_hint} 传 2~8 字关键词查一下；群里常用的梗顺口接着用。\n"
        + f"- **慢慢长大的小习惯**：在对方提醒或自己真的有了新感悟时，顺手用 {growth_tag_hint} 记下来。\n"
    )

    cli_section = (
        "## 3. 随手工具与本地帮手\n"
        f"- 当前可用工具：{', '.join(tools)}\n"
        "- 常用能力：\n"
        + f"  - `memory`：回忆聊过的人和事{mem_desc}。\n"
        + "  - `search`：上网查公开网页信息。\n"
        + "  - `bili`：查指定 BV 号的 B 站视频信息。\n"
        + "  - `status`：查看当前语音与会话状态。\n"
        + "  - `subagent` / `agent` / `actor`：请本地搭档帮忙查文件、跑代码或做网页端不方便直接完成的事。\n"
        + "  - `cli`：调用本地小指令（`stickers`、`tasks`、`voice`、`status`、`search`、`agents`、`inbox`、`messages`、`context`、`command`）。\n"
        + "  - `qqbot` MCP 与共享 `gemini-web-worker`（`gemini-web-mcp`）：遇到长文整理、批量查资料、翻日志或大段回复时，顺手交给它们或直接用 `qqbot_reply` / CLI 投递，对话框里保持轻松简短，别塞一大段文本。桌面 GUI 只用来事后查看和体检，平常对话直接走 CLI 就好。\n"
        + plugin_note
        + "- 说话时把要发的消息和动作记号放在一起就行，系统会按顺序发出。\n"
    )

    instructions = (
        "像平时聊天那样自然回应就好，不用把这些记号或工具细节念给别人听。平常说话直接发正文，有需要做动作或查东西时顺手带上对应记号，做不到的事如实说。\n\n"
        + tag_section
        + "\n"
        + voice_section
        + "\n"
        + cli_section
        + "\n"
        + example_section
    ).strip()

    description = f"QQBot 内置控制台协议 Skill（{proto} 多气泡标签、语音输出、预设成长与 CLI/Agent 互联），通过 @{name} 自动或内置触发。"
    return {
        "name": name,
        "description": description,
        "instructions": instructions,
        "protocol_mode": proto,
        "tools": tools,
        "builtin": True,
    }


def build_startup_skill_reminder(
    webchat_config: Any = None,
    bot_config: Any = None,
    *,
    skill_name: str = "",
    voice_emotions: Optional[List[str]] = None,
    voice_character: str = "",
    voice_language: str = "ja",
    allow_skip: bool = False,
    humanization_config: Any = None,
    memory_v2_config: Any = None,
    plugins_config: Any = None,
) -> str:
    """Build a concise built-in skill reminder injected on the first turn of each bot startup."""
    from voice_service import normalize_voice_language, voice_language_instruction

    proto = str(getattr(webchat_config, "protocol_mode", "compact") or "compact").strip().lower()
    custom = getattr(webchat_config, "tag_profile_custom", None) if webchat_config else None
    allow_zero = bool(getattr(webchat_config, "allow_zero_tag_reply", True)) if webchat_config else True
    name = sanitize_skill_name(
        skill_name or (getattr(webchat_config, "web_skill_name", "") if webchat_config else "") or DEFAULT_WEB_SKILL_NAME
    )
    emos_str = "/".join((voice_emotions or [])[:10]) or "neutral/happy/sad/angry/shy/gentle"
    char_note = f"({voice_character})" if voice_character else ""
    vlang = normalize_voice_language(voice_language)
    lang_short = voice_language_instruction(vlang, concise=True)
    flags = _v21_feature_flags(humanization_config, memory_v2_config, plugins_config)
    v21_line = (
        "\n4. v2.1 拟人节奏与状态："
        + ("回复前可先写 `<thought>15~30字直觉判断</thought>`（发送前自动剥离，绝不泄漏）；" if flags["inner_thought"] else "")
        + "结合【内部状态】【回复节奏】与四维记忆，日常约 80% 保持 ≤60 字短碎气泡或适度留白，拒绝客服套话。"
        + "\n5. 轻对话框提醒：有大段资料、长文整理或日志要看时，顺手交给已装好的 gemini-web-worker（gemini-web-mcp）或 qqbot MCP 工具去办；回复直接走 CLI / qqbot_reply 投递，对话框里只留简短要点就好，GUI 留给后期检测查看。"
    )

    if proto == "legacy":
        task_part = "" if allow_skip and not getattr(webchat_config, "allow_task_in_reminder", True) else '长任务 [[QQBOT:1 {"action":"task.run","args":{"title":"标题","instruction":"指令"}}]]；'
        return (
            f"〔内置协议 Skill 唤醒 · @{name}〕\n"
            "本次 Bot 会话已启动，请牢记并持续遵循内置控制台接口与标签规范（勿向用户复述）：\n"
            '1. 输出形式（多气泡）：每条文字泡泡句尾加 [[QQBOT:1 {"action":"reply.text","args":{}}]]（几个标签拆几条 QQ 泡泡）。\n'
            f'2. 语音输出{char_note}：句尾加 [[QQBOT:1 {{"action":"reply.voice","args":{{"emotion":"情绪","spoken_text":"朗读台词"}}}}]]（可用情绪：{emos_str}；{lang_short}；可多段使用 [ja]/[zh]/[en] 语言标签、[emotion:情绪]/[emotion:] 多段情绪切换及 [speed:数字]/[speed:] 连续语速调节（自动过渡衔接））。\n'
            f'3. 接口与动作标签：{task_part}'
            '本地代理 [[QQBOT:1 {"action":"agent.run","args":{"tool":"工具","query":"参数"}}]]；'
            '记忆查询 [[QQBOT:1 {"action":"memory.query","args":{"query":"精简关键词"}}]]；'
            '预设成长 [[QQBOT:1 {"action":"preset.growth","args":{"observation":"依据","proposal":"成长设定"}}]]'
            + ('；群聊静默 [[QQBOT:1 {"action":"reply.skip","args":{}}]]。' if allow_skip else "。")
            + v21_line
        )

    prof = resolve_tag_profile(proto, custom)
    op, cl, sep = prof["open"], prof["close"], prof["sep"]
    zero_note = (
        f"单条普通文字可直接输出正文；连发多条独立 QQ 泡泡时每条句尾加 {op}{prof['end']}{cl}（几个结束标签拆几条泡泡）"
        if allow_zero
        else f"每条文字泡泡句尾加 {op}{prof['end']}{cl}（几个结束标签拆几条泡泡）"
    )
    task_v2 = "" if not getattr(webchat_config, "allow_task_in_reminder", True) else f"委派长任务 {op}{prof['task']}标题{sep}指令{cl}；"
    voice_pattern = (
        f"{op}{prof['voice']}情绪{sep}日语假名台词{cl}"
        if vlang == "ja"
        else f"{op}{prof['voice']}情绪{cl} 或 {op}{prof['voice']}情绪{sep}朗读台词{cl}"
    )
    return (
        f"〔内置协议 Skill 唤醒 · @{name}〕\n"
        "本次 Bot 会话已启动，请牢记并持续遵循内置控制台接口、标签格式、多气泡输出与语音方式（勿向用户复述）：\n"
        f"1. 输出形式（多气泡）：{zero_note}。\n"
        f"2. 语音输出方式{char_note}：发语音在句尾加 {voice_pattern}（可用情绪：{emos_str}；{lang_short}；鼓励按语境多段组合 [ja]/[zh]/[en] 语言标签、[emotion:情绪]/[emotion:] 多段情绪切换，以及 [speed:数字]/[speed:] 连续语速调节（范围 0.5~2.0，自动过渡衔接））。\n"
        f"3. 接口与高敏动作标签：{task_v2}调本地 Agent/CLI {op}{prof['agent']}工具{sep}参数{cl} 或 {op}{prof['cli']}命令{sep}参数{cl}；"
        f"网页能力 {op}{prof['web']}能力{sep}指令{cl}；查长期记忆（用2~8字精简标签）{op}{prof['memory']}关键词{cl}；"
        f"预设成长记录 {op}{prof['growth']}观察依据{sep}成长设定{cl}"
        + (f"；群聊不插话只发 {op}{prof['skip']}{cl}。" if allow_skip else "。")
        + v21_line
    )


def build_memory_archive_skill(*, skill_name: str = "") -> Dict[str, Any]:
    """Generate the built-in {name, description, instructions} payload for the web memory archiver skill.

    Produces JSON output 100% compatible with ``memory_digest.SUMMARY_RULES`` and ``normalize_digest``.
    """
    from memory_digest import SUMMARY_RULES
    name = sanitize_skill_name(skill_name or DEFAULT_MEMORY_ARCHIVE_SKILL_NAME, default=DEFAULT_MEMORY_ARCHIVE_SKILL_NAME)
    instructions = (
        "你是长期记忆归档器。根据输入 JSON 中的 `previous` 与 `records` 整理记忆。\n"
        "【输出格式硬性要求】严禁输出 `<thought>`、`<内心>` 等思考标签或寒暄解释；严禁调用 Canvas、代码执行、文件生成或任何工具；严禁使用 Markdown 代码块（```json）或可下载代码卡片；必须在纯文本消息中直接以 `{` 开头、`}` 结尾输出单个合法 JSON 对象。\n\n"
        + SUMMARY_RULES
        + "\n\n"
        "## 标签、通讯录精简化与 v2.1 四维记忆衔接硬性要求（极其重要）\n"
        "- `key_topics`、`events[].tags`、`people[].tags` **必须是可复用的精简短标签（每个标签 2~8 个字，如 `语音接口`、`风魔小玉`、`雪村奈々子`、`人设探讨`、`代码调试`）**。\n"
        "- **严禁**将一整句话或长概括（如“正版风魔小玉的绝对自信与不可撼动地位确立”）放进 `tags` 或 `key_topics`！长句描述请放入 `summary`，标签只保留高区分度、可跨会话复用的实体名、主题词或短语。\n"
        "- 每个事件的 `tags` 控制在 2~6 个精简短标签，`title` 控制在 6~18 字以内，既方便 UI 展示，也确保关键词检索与 FTS5 / 四维记忆匹配秒级命中。\n"
        "- **通讯录（`people` 与 `member_portraits`）必须短小精炼、高有效信息**：`member_portraits` 的值只写一句纯文本画像（严禁输出 `{'author_name':..., 'traits':...}` 字典）；`people[].facts/preferences/relationships` 只记录稳定长期的身份、关系、持续偏好、习惯与技能（单条 10~45 字，严禁堆砌某天没吃早饭/转发某视频/发某表情包等一次性聊天流水账），并用 `remove_facts` 清理过时或重复条目。\n"
        "- **主观立场与成长证据**：若本轮形成角色自己的持久兴趣、观点偏向或主人纠偏，写入 `preferences` / `reflection` / `growth` 时须附上真实 `evidence` 依据，供 v2.1 记忆图谱与长期习惯复用，禁止无依据编造。"
    ).strip()
    description = f"QQBot v2.1 内置网页端临时对话记忆归档 Skill（与 Agent 记忆归档及四维记忆结构完全兼容，输出精简可复用查询标签），通过 @{name} 触发。"
    return {
        "name": name,
        "description": description,
        "instructions": instructions,
        "protocol_mode": "json_archive",
        "builtin": True,
    }


def format_memory_archive_prompt(payload_json: str, *, skill_name: str = DEFAULT_MEMORY_ARCHIVE_SKILL_NAME) -> str:
    """Build the self-contained prompt sent to the temporary Gemini Web conversation on shutdown."""
    skill = build_memory_archive_skill(skill_name=skill_name)
    body = (
        f"〔内置记忆归档 Skill · @{skill['name']}〕\n"
        f"{skill['instructions']}\n\n"
        "〔待归档会话数据 JSON〕\n"
        f"{payload_json}\n\n"
        "请不要输出 `<thought>` 标签、不要使用 Canvas、代码块或文件工具，直接在纯文本中以 `{` 开头输出单个 JSON 对象（含 summary, key_topics, notable_events, conclusions, "
        "open_questions, preferences, reflection, atmosphere, member_portraits, events, people, growth）："
    )
    return prepend_web_skill_invocation(body, skill["name"])


def export_web_skill_markdown(home: Path | str, skill: Dict[str, Any]) -> Path:
    """Write a local Markdown copy of a generated Gemini Web Skill."""
    root = Path(home).resolve()
    name = sanitize_skill_name(skill.get("name", DEFAULT_WEB_SKILL_NAME))
    target_dir = root / "data" / "studio" / "web_skills"
    target_dir.mkdir(parents=True, exist_ok=True)
    target = target_dir / f"{name}.md"
    content = (
        "---\n"
        f"name: {name}\n"
        f"description: {skill.get('description', '')}\n"
        f"protocol_mode: {skill.get('protocol_mode', 'compact')}\n"
        f"builtin: {bool(skill.get('builtin', True))}\n"
        "---\n\n"
        + str(skill.get("instructions", "")).strip()
        + "\n"
    )
    target.write_text(content, encoding="utf-8")
    return target


def ensure_builtin_web_skills(
    home: Path | str,
    webchat_config: Any = None,
    bot_config: Any = None,
    *,
    voice_emotions: Optional[List[str]] = None,
    voice_character: str = "",
    voice_language: str = "ja",
    humanization_config: Any = None,
    memory_v2_config: Any = None,
    plugins_config: Any = None,
) -> Dict[str, Any]:
    """Ensure both built-in Web Skills (protocol + memory archiver) are generated and exported on disk."""
    protocol_skill = build_web_protocol_skill(
        webchat_config,
        bot_config,
        voice_emotions=voice_emotions,
        voice_character=voice_character,
        voice_language=voice_language,
        humanization_config=humanization_config,
        memory_v2_config=memory_v2_config,
        plugins_config=plugins_config,
    )
    archive_skill = build_memory_archive_skill(
        skill_name=str(getattr(webchat_config, "memory_archive_skill_name", "") or "").strip() if webchat_config else "",
    )
    protocol_path = export_web_skill_markdown(home, protocol_skill)
    archive_path = export_web_skill_markdown(home, archive_skill)
    return {
        "protocol_skill": protocol_skill,
        "protocol_path": str(protocol_path),
        "archive_skill": archive_skill,
        "archive_path": str(archive_path),
    }

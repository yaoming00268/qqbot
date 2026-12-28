"""One anchored command grammar for QQ ingress and the public CLI."""
from __future__ import annotations

from dataclasses import dataclass
import json
import re

from console_tools.files import ConsoleFileError


ALIASES = {
    "help": "help|start|帮助", "status": "status|状态", "skills": "skills|技能",
    "clear": "clear|reset|重置|清空|新对话", "persona": "persona|personality|性格|人设|角色",
    "model": "model|模型", "memory": "memory|群记忆", "clearmemory": "clearmemory|清空群记忆|重置记忆",
    "name": "name|setname|改名", "boost": "boost|增强", "media": "media|媒体",
    "search": "search|web|搜索|查询", "generate-image": "generate-image|generate_image|imagegen|draw|图片|生成|生成图片|生图|画图",
    "generate-video": "generate-video|generate_video|videogen|生成视频|生视频|文生视频|图生视频",
    "image": "image|搜图", "video": "video|视频", "file": "file|搜文件|找文件",
    "task": "task|任务", "command": "command|exec|执行", "tasks": "tasks|任务进度",
    "cancel": "cancel|取消任务|取消下载", "library": "library|资料库", "groupfile": "groupfile|群文件",
    "pick": "pick|选择", "next": "next|下一页",
    "botname": "botname|bot-name|机器人名称", "nickname": "nickname|昵称",
    "length": "length|reply-length|字数", "files": "files|file-count|文件|文件数",
    "frequency": "frequency|interval|频次|频率", "file-size": "file-size|filesize|文件大小",
    "bug": "bug|report|提示|问题反馈", "sug": "sug|suggest|suggestion|建议",
    "code": "code|coding|编程|代码", "process": "process|处理",
    "analyze": "analyze|analyse|分析", "summarize": "summarize|summary|总结",
    "translate": "translate|翻译", "write": "write|写作",
    "emotion": "emotion|情绪|心情",
    "reset_web": "reset_web|reset-web|重置网页|重置网页会话",
    "web_mode": "web_mode|web-mode|网页模式",
    "tag_mode": "tag_mode|tag-mode|标签模式|标签协议",
    "gem": "gem|宝石|专属预设",
    "web_pause": "web_pause|web-pause|暂停网页",
    "web_resume": "web_resume|web-resume|恢复网页",
}
GRAMMAR = {
    name: re.compile(
        r"[/／](?:" + aliases + r")(?:(?:\s*[:：]\s*|\s+|(?<=[\x21-\x7e])(?=[^\x00-\x7f]))(?P<arg>[^\x00]*))?",
        re.I,
    )
    for name, aliases in ALIASES.items()
}
NO_ARGS = {"help", "status", "skills", "clear", "memory", "clearmemory", "boost", "media", "tasks", "next",
           "reset_web", "web_pause", "web_resume"}
MEDIA_CONTROLS = {"library", "groupfile", "pick", "next"}
WORK = {"search", "generate-image", "generate-video", "image", "video", "file", "task", "command", "code", "process",
        "analyze", "summarize", "translate", "write", *MEDIA_CONTROLS}
TASK_PREFIX = {"analyze": "分析以下内容：", "summarize": "总结以下内容：", "translate": "按要求翻译以下内容：",
               "write": "按要求完成写作："}
USAGE = {
    "help": "使用说明", "status": "查看模型、队列与设置", "skills": "查看可用技能",
    "clear": "重置当前对话", "persona": "[预设名]；切换仅主人可用", "model": "[flash/pro/flash_lite]",
    "memory": "查看群记忆", "clearmemory": "清空群记忆（仅主人）", "name": "新称呼；设置自己在本群的称呼（仅群聊）",
    "boost": "查看增强执行能力", "media": "媒体命令帮助", "search": "搜索要求；联网检索",
    "generate-image": "图片描述；生成图片", "generate-video": "视频描述；默认网页版生成，可附图", "image": "关键词；搜索现有图片", "video": "检索现有视频的要求",
    "file": "文件要求；查找文件", "task": "完整任务要求", "command": "完整执行要求",
    "tasks": "查看自己的任务进度", "cancel": "[任务ID]；取消自己的任务", "library": "[关键词]",
    "groupfile": "[关键词]", "pick": "编号 [结果ID]", "next": "候选列表下一页",
    "botname": "[名称]；修改机器人名称", "nickname": "@成员 新称呼",
    "length": "[总字数]；0 为不限，普通聊天生效", "files": "[数量]；超出直发数量自动打包",
    "frequency": "[秒数]；群聊归集与回复间隔", "file-size": "[大小MB/GB]；单个交付文件上限",
    "bug": "问题描述；记录到本地反馈库", "sug": "建议内容；记录到本地反馈库",
    "code": "编程要求；默认 boost，独立 pro 会话执行与验证",
    "process": "[处理要求]；处理当前附件、引用图片或自己最近的文件",
    "analyze": "分析内容", "summarize": "待总结内容", "translate": "目标语言及待翻译内容", "write": "写作要求",
    "emotion": "[文本/分析要求]；可附图片或文本文件，由主代理分析材料中的情感；无内容时分析自己今日心情",
    "reset_web": "清空当前会话的 Gemini 网页绑定，下次消息自动开启新对话",
    "web_mode": "[status|stealth|compact|natural|legacy|custom|split|single]；查看或切换网页端协议与分段模式（仅主人）",
    "tag_mode": "[status|auto|compact|natural|legacy|custom|off]；切换网页端与 Agent 共用的多气泡标签协议（仅主人）",
    "gem": "[view|list|normal|auto|gem|unbind|Gem地址]；查看或切换当前角色的 Gem/普通对话注入模式（修改仅主人）",
    "web_pause": "暂停当前 QQ 会话的网页自动回复（仅管理员或主人）",
    "web_resume": "恢复当前 QQ 会话的网页自动回复（仅管理员或主人）",
}


def format_help(*, embedded_gemini=False):
    from console_tools.control_commands import ADMIN_COMMANDS, MASTER_COMMANDS
    lines = ["支持命令（中英文同义；参数支持空格、: 或 ：）："]
    for title, names in (("所有成员", [name for name in ALIASES if name not in MASTER_COMMANDS | ADMIN_COMMANDS]),
                         ("仅主人", [name for name in ALIASES if name in MASTER_COMMANDS]),
                         ("管理员或主人", [name for name in ALIASES if name in ADMIN_COMMANDS])):
        lines.append("\n" + title + "：")
        for name in names:
            chinese = next(alias for alias in ALIASES[name].split("|") if re.search(r"[\u4e00-\u9fff]", alias))
            lines.append(f"/{name} /{chinese}：{USAGE[name]}")
    lines.append("\n例：/搜索 今日科技新闻；/code 写一个带测试的计算器；/图片 雪中的白猫。")
    lines.append("生图使用媒体页配置的后端和模型；生成视频默认网页版 Gemini。可用 /图片 --model pro 修改所附原图、/生成视频 --model pro 让所附图片动起来，或 /搜索 --provider gemini_web --model flash 检索要求。选项放在正文前。")
    if embedded_gemini:
        lines.append("搜索、写作、总结、翻译和文本附件处理通过内置 Gemini 执行。资料库与群文件沿用当前 QQ 权限。终端与编程子代理需要支持相应工具的后端。")
    else:
        lines.append("默认工作命令使用反重力独立子代理；可按上述选项使用网页端 Gemini。完成后进入结果队列，由主代理通过 CLI 批准发送。")
    lines.append("/emotion（/情绪、/心情）由当前主代理本人排队分析，不委派子代理。可附图片、文本文件或粘贴对话，分析他人、人物或材料中的情感；不带内容时分析自己在本会话北京时间今日的已保存发言。例：/emotion 分析截图中两人的感情变化（附图）。")
    return "\n".join(lines)


def format_skill_help(context):
    from console_tools.contracts import capabilities
    from console_tools.work_permissions import authorize_work
    lines = ["当前能力与权限（完整命令用 /help）：",
        "普通聊天由主代理通过 CLI reply 提交，全部行动完成后用 finish 结束本轮。",
        "/emotion [文本/要求]：可附图片、文本文件，主代理本人排队分析材料中的情感；无内容时分析自己今日心情。",
        "可发起的后台工作："]
    examples = []
    for kind, command, description in (
        ("search", "/search 今日科技新闻并附来源", "联网检索"),
        ("image", "/image 雪中的白猫", "检索现有图片"),
        ("video", "/video 猫咪短片", "检索现有视频"),
        ("file", "/file Python 入门资料", "检索文件"),
        ("generate_image", "/generate-image 雪中的白猫", "生成图片"),
        ("generate_video", "/generate-video 白猫缓缓向前走", "生成视频"),
        ("code", "/code 写一个带测试的计算器", "boost 编程分支"),
        ("process", "/process 总结所附文件", "处理本次附件"),
        ("task", "/task 分析下述方案并保存报告", "分析、总结、翻译与写作"),
        ("command", "/command 完整执行要求", "独立执行任务"),
    ):
        try:
            authorize_work(kind, context)
        except PermissionError:
            continue
        lines.append(f"• {description}：{command}")
        examples.append(command)
    if not examples:
        lines.append("当前成员没有后台工作权限，请联系主人调整工作权限。")
    allowed = capabilities(context)
    if "agents" in allowed:
        lines.append("持续子代理：CLI agents create/send/list/read/close；同一身份可继续联系，结果先回到主代理信箱。")
    lines.extend(["任务提交后以 CLI tasks/status 的实际状态和成果为准；/tasks 查看自己的普通任务与子代理信件，/cancel [任务ID] 取消自己的任务。自主子代理信件仅主人可管理。",
        "后台成果进入结果队列，主代理核对后通过 CLI deliver 批准交付；信箱报告通过主代理决定后续行动。最终发送状态以平台回执为准。",
        "CLI help <命令> [操作] 查询参数与示例，CLI context 查看本轮权限、目录和真实 ID；使用本轮 console_context_file。"])
    if examples:
        lines.append("MCP 调用示例：" + json.dumps({"action": "command", "context_file": "本轮 console_context_file",
            "params": {"text": examples[0]}}, ensure_ascii=False))
    return "\n".join(lines)


@dataclass(frozen=True)
class ChatCommand:
    name: str
    argument: str = ""

    @property
    def canonical(self):
        return "/" + self.name + (" " + self.argument if self.argument else "")


def parse_command(text, *, natural=False, is_group=False):
    raw = str(text or "").strip()
    if not raw.startswith(("/", "／")):
        if not natural:
            return None
        # Existing natural control expressions are anchored regular expressions;
        # normal questions and quoted commands continue to the main agent.
        from command_deliberation import default_command_deliberator
        result = default_command_deliberator.deliberate(raw, is_group=is_group, is_at_bot=True)
        if result.is_command and result.command_type not in ("media", "chat"):
            raw = result.as_command_str()
        elif result.media_intent and result.media_intent.operation in ("cancel", "status", "next", "pick", "help"):
            intent = result.media_intent
            raw = {"status": "/tasks", "cancel": "/cancel", "help": "/media",
                   "pick": "/pick", "next": "/next"}[intent.operation]
            if intent.operation == "pick":
                raw += " " + str(intent.index) + (" " + intent.result_id if intent.result_id else "")
            elif intent.job_id:
                raw += " " + intent.job_id
        elif re.fullmatch(r"(?:状态|status|任务进度)", raw, re.I):
            raw = "/tasks" if raw == "任务进度" else "/status"
        elif match := re.fullmatch(r"(?:叫我|我叫)\s*[:：]?\s*(.{1,20})", raw):
            raw = "/name " + match[1].strip()
        else:
            return None
    for name, pattern in GRAMMAR.items():
        match = pattern.fullmatch(raw)
        if match:
            argument = (match["arg"] or "").strip()
            if name == "model":
                argument = argument.lower().replace("-", "_")
            if name in NO_ARGS and argument:
                raise ConsoleFileError("COMMAND_ARGUMENT_INVALID", f"/{name} 不接受附加参数。")
            if name in WORK - {"next", "library", "groupfile", "process"} and not argument:
                raise ConsoleFileError("COMMAND_ARGUMENT_REQUIRED", f"/{name} 需要完整任务要求。")
            if name == "pick" and not re.fullmatch(r"(?:[1-9]|[1-9][0-9]|100)(?:\s+[a-f0-9]{12})?", argument):
                raise ConsoleFileError("COMMAND_ARGUMENT_INVALID", "/pick 需要 1–100 的编号，可附搜索结果 ID。")
            if name == "cancel" and argument and not re.fullmatch(r"[a-f0-9]{12,32}", argument):
                raise ConsoleFileError("COMMAND_ARGUMENT_INVALID", "/cancel 的参数必须是实际任务 ID；省略时取消自己的活动任务。")
            return ChatCommand(name, argument)
    raise ConsoleFileError("COMMAND_UNKNOWN", "未知命令。", "发送 /help 查看支持的命令；命令必须完整匹配，不能省略或拼接。")


def _resolve_builtin_plugin_command(text):
    raw = str(text or "").strip()
    m = re.match(r"^[/／]([A-Za-z0-9_\u4e00-\u9fff-]{1,32})(?:\s+([\s\S]*))?$", raw)
    if not m:
        return None
    cmd = m.group(1)
    arg = (m.group(2) or "").strip()
    cmd_low = cmd.lower()
    try:
        from plugins import BUILTIN_PLUGIN_CLASSES
        for cls in BUILTIN_PLUGIN_CLASSES:
            manifest = getattr(cls, "manifest", None)
            for name in (getattr(manifest, "commands", None) or ()):
                if str(name).lower() == cmd_low:
                    return cmd, arg
    except Exception:
        return None
    return None


def submit_command(broker, token, text, request_key=""):
    context = broker._chat_context(token)
    try:
        command = parse_command(text, natural=True, is_group=context.get("is_group", False))
    except ConsoleFileError as exc:
        if exc.code == "COMMAND_UNKNOWN":
            plug = _resolve_builtin_plugin_command(text)
            if plug is not None:
                p_cmd, p_arg = plug
                canonical = f"/{p_cmd}" + (f" {p_arg}" if p_arg else "")
                receipt = broker._enqueue(
                    token, context, "bot_command", canonical,
                    {"command": "plugin_command", "plugin_command": p_cmd, "argument": p_arg},
                    request_key,
                )
                return {**receipt, "command": canonical}
        raise
    if command is None:
        raise ConsoleFileError("COMMAND_UNKNOWN", "没有匹配到有效命令。", "使用 /help 查看命令。")
    name, argument = command.name, command.argument
    from console_tools.control_commands import authorize
    authorize(name, context)
    if name in MEDIA_CONTROLS:
        receipt = broker._enqueue(token, context, "media_command", command.canonical,
                                  {"command": name, "argument": argument}, request_key)
    elif name in WORK:
        kind = {"generate-image": "generate_image", "generate-video": "generate_video", **{name: "task" for name in TASK_PREFIX}}.get(name, name)
        from command_backends import GENERATION_TASKS, WEB_TASKS, parse_backend_options
        route = {}
        if argument and kind in WEB_TASKS | GENERATION_TASKS:
            try:
                argument, route = parse_backend_options(argument, kind)
            except ValueError as error:
                raise ConsoleFileError("COMMAND_ARGUMENT_INVALID", str(error)) from None
        task = TASK_PREFIX[name] + "\n" + argument if name in TASK_PREFIX else (
            argument if name in ("search", "generate-image", "generate-video", "task", "command", "code", "process") else command.canonical)
        inputs = broker.task_inputs(token, argument, kind)
        if name == "process" and not argument and not inputs["input_file_ids"] and not context.get("input_images"):
            raise ConsoleFileError("NO_FILES", "没有可处理的附件。", "附上文件/图片/视频，或引用图片后发送 /处理 具体要求。")
        if kind in GENERATION_TASKS and route:
            task = json.dumps({"prompt": task, **route}, ensure_ascii=False)
        receipt = broker._enqueue(token, context, kind,
            task or "检查所附文件并完成处理，未提供明确处理目标时说明内容与可执行操作。",
            {**inputs, "boost": name == "code", **{key: value for key, value in route.items() if key in ("provider", "model")}}, request_key)
    else:
        file_reference = "最近的文件" if re.search(r"(?:刚才|最近|刚上传).{0,10}(?:文件|附件)|(?:分析|看看|阅读).{0,4}(?:文件|附件)", argument) else ""
        inputs = broker.task_inputs(token, file_reference, "emotion") if name == "emotion" else {}
        if name == "emotion" and context.get("quoted_message_id"):
            quote = next((row for row in context.get("reply_sources", [])
                          if str(row.get("id")) == context["quoted_message_id"]), None)
            inputs["quoted_text"] = str(quote.get("text") or "") if quote else ""
            inputs["quoted_sender_id"] = str(quote.get("sender_id") or "") if quote else ""
        receipt = broker._enqueue(token, context, "bot_command", command.canonical,
                                  {"command": name, "argument": argument, **inputs}, request_key)
    return {**receipt, "command": command.canonical}


def execute_control(coordinator, request, ctx, metadata):
    """A deterministic command worker; never sends messages itself."""
    client = coordinator.client
    data = json.loads(request["result"])
    command, argument = data["command"], data.get("argument", "")
    cfg = client.app_config.bot
    embedded_gemini = getattr(getattr(client.app_config, "model_backend", None), "backend", "") == "web_gemini_manual"
    session_key = metadata["session_key"]
    from console_tools.control_commands import ADMIN_COMMANDS, MASTER_COMMANDS, execute_setting
    if command in MASTER_COMMANDS | ADMIN_COMMANDS | {"sug"}:
        return execute_setting(coordinator, command, argument, ctx, {**metadata, "command_token": request["token"]})
    if command in ("help", "media"):
        return format_help(embedded_gemini=embedded_gemini)
    if command == "plugin_command":
        import time as _time
        import v21_runtime
        from plugin_system import PluginEvent
        p_cmd = str(data.get("plugin_command") or "").strip()
        v21 = v21_runtime.for_client(client)
        if v21 is None or not hasattr(v21, "plugins"):
            return f"插件系统当前未启用，无法执行 /{p_cmd}。"
        ev = PluginEvent(
            scope=str(metadata.get("scope") or ""),
            user_id=str(metadata.get("sender_id") or ""),
            sender_name=str(metadata.get("sender_name") or ""),
            text=f"/{p_cmd}" + (f" {argument}" if argument else ""),
            is_group=bool(metadata.get("is_group", False)),
            is_master=bool(metadata.get("is_master", False)),
            namespace=str(metadata.get("namespace") or "default"),
            sender_role=str(metadata.get("sender_role") or ""),
            timestamp=_time.time(),
        )
        res = v21.plugins.dispatch_command(p_cmd, argument, ev)
        if res is not None and getattr(res, "handled", False):
            return str(getattr(res, "reply_text", "") or "已执行。")
        return f"未找到已启用的插件命令 /{p_cmd}。"
    if command == "status":
        session = client.ai.get_or_create_session(session_key)
        generation = client.app_config.media.image_generation_provider
        if generation == "gemini_web":
            generation += "；网页端模型：" + client.app_config.media.gemini_web.model
        model = "Gemini 网页（内置浏览器当前模型）" if embedded_gemini else session.model
        tasks = ("搜索与文本任务：内置 Gemini" if embedded_gemini
                 else "搜索：独立子代理\n/code：boost 编程子代理（pro）")
        return f"当前模型：{model}\n机器人名称：{cfg.bot_name or client.personas.get_active_persona().name}\n自动补充话术释义：{'开启' if cfg.search_enabled else '关闭'}\n{tasks}\n图片生成：{generation}\n普通回复总字数：{cfg.reply_char_limit or '不限'}\n文件直发数量：{client.app_config.media.delivery_batch_size}\n单文件上限：{client.app_config.media.delivery_max_file_mb} MB\n回复间隔：{cfg.chat_buffer_seconds:g} 秒\n主聊天与任务队列分别运行。"
    if command == "boost":
        return ("多模态与原生视觉识别引擎状态\n"
                "• 图片与表情识别：独立识别分支，复用已确认的画面与来源。\n"
                "• 意图思考与命令泛化引擎：命令完整正则匹配，控制台统一分发。\n"
                "• 自带搜索与多模态下载引擎：独立子代理执行，成果进入主代理结果队列。\n"
                f"• 图片生成：{'开启' if client.app_config.media.image_generation_enabled else '关闭'}，"
                f"后端 {client.app_config.media.image_generation_provider}。\n"
                "• 消息发送：CLI reply/deliver --finish；引用和 @ 由主代理显式指定真实 ID。")
    if command == "skills":
        from console_tools.work_permissions import current_work_context
        return format_skill_help(current_work_context(cfg, metadata))
    if command == "tasks":
        from console_tools.task_control import list_tasks
        return json.dumps(list_tasks(coordinator.broker, request["token"], limit=20, exclude=request["id"]), ensure_ascii=False)
    if command == "cancel":
        from console_tools.task_control import ACTIVE_STATES, list_tasks, cancel_task
        cancelled = []
        while True:
            ids = [argument] if argument else [row["id"] for row in list_tasks(coordinator.broker, request["token"], states=ACTIVE_STATES, limit=100, exclude=request["id"])]
            if not ids:
                break
            for identity in ids:
                if identity == request["id"]:
                    continue
                row = cancel_task(coordinator.broker, request["token"], identity)
                if row["state"] in ("cancel_requested", "cancelled"):
                    cancelled.append(identity)
            if argument:
                break
        return "已请求取消：" + (", ".join(cancelled) or "当前没有可取消的任务")
    if command == "name":
        if not ctx.is_group:
            raise ConsoleFileError("GROUP_ONLY", "/name 仅支持群聊称呼；私聊暂不支持设置称呼。")
        if not 1 <= len(argument) <= 20:
            raise ValueError("昵称需要 1–20 个字符，例如 /name 晓明。")
        client.memory_mgr.set_participant_nickname(ctx.conversation_id, ctx.sender_id, argument)
        from bot_identity import set_name
        set_name(client, metadata["session_key"], ctx.scope, ctx.sender_id, argument, ctx.message_id)
        if hasattr(client, "_cache_member_name"):
            client._cache_member_name(ctx.conversation_id, ctx.sender_id, argument)
        return "已记录称呼：" + argument
    if command == "memory":
        return client.memory_mgr.get_memory_prompt(ctx.conversation_id) or "本群记忆库为空。" if ctx.is_group else "群记忆仅在群聊中启用。"
    if command == "persona":
        if not argument:
            return "当前人设：" + client.personas.get_active_persona().name + "\n可用人设：" + "、".join(client.personas.list_personas())
        from messaging import is_master_user
        if not is_master_user(cfg.master_id, ctx.sender_id):
            if ctx.is_group and cfg.is_master(ctx.conversation_id, ctx.sender_id):
                if argument not in client.personas.list_personas():
                    raise ValueError("未找到指定人设。")
                from console_tools.control_commands import _save
                _save(client, cfg.get_group_config(ctx.conversation_id), "persona", argument)
                client.sync_system_prompt()
                return "已切换本群人设：" + argument
            raise PermissionError("切换人设仅限配置的主人账号。")
        if not client.personas.set_active(argument):
            raise ValueError("未找到指定人设。")
        client.sync_system_prompt()
        return "已切换人设：" + argument
    if command == "model":
        if client.app_config.model_backend.backend == "web_gemini_manual":
            return "当前聊天后端：Gemini 网页。请在 Gemini 页面选择可用模型。"
        if not argument:
            return "当前模型：" + client.ai.get_or_create_session(session_key).model + "；可选 4h (gemini-4-hydrogen)、4n (gemini-4-neon)、flash、pro、flash_lite。"
        if not client.ai.set_session_model(session_key, argument):
            raise ValueError("模型仅支持 4h、gemini-4-hydrogen、gemini-4-neon、flash、pro、flash_lite 或标准厂商模型 ID。")
        return "已切换模型：" + client.ai.get_or_create_session(session_key).model
    if command in ("clear", "clearmemory"):
        if command == "clearmemory":
            if not ctx.is_group:
                raise ValueError("群记忆仅在群聊中启用。")
            if not cfg.is_master(ctx.conversation_id, ctx.sender_id):
                raise PermissionError("清空群长期记忆库仅限配置的主人账号；普通成员无权清空群共享记忆。")
            client.memory_mgr.clear_memory(ctx.conversation_id)
            client._clear_image_context(ctx.conversation_id)
            client._get_emotion_history().clear(coordinator.namespace, session_key)
        if coordinator.webchat:
            coordinator.webchat.runtime.invalidate(ctx.scope)
        client.ai.reset_session(session_key)
        if ctx.is_group:
            client.context_buffer.clear_group(ctx.conversation_id)
        for row in coordinator.broker.active(coordinator.namespace):
            if row["scope"] == ctx.scope and row["id"] != request["id"]:
                coordinator.broker.update(row["id"], "cancel_requested")
        if client._text_outbox:
            client._text_outbox.cancel(ctx.scope)
        return "已清空本群记忆与对话。" if command == "clearmemory" else "已清空当前对话上下文。"
    if command == "reset_web":
        if ctx.is_group:
            is_priv = cfg.is_master(ctx.conversation_id, ctx.sender_id) or cfg.is_admin(
                ctx.conversation_id, ctx.sender_id, metadata.get("sender_role", "")
            )
            if not is_priv:
                raise PermissionError("群聊重置网页会话绑定仅限管理员或主人账号。")
        if coordinator.webchat is None:
            return "当前未启用 Gemini 网页对话后端。"
        coordinator.webchat.runtime.invalidate(ctx.scope)
        return "已清空当前 QQ 会话的 Gemini 网页绑定，下次发言将自动开启新对话。"
    if command in ("web_pause", "web_resume"):
        is_priv = cfg.is_master(ctx.conversation_id if ctx.is_group else "", ctx.sender_id) or cfg.is_admin(
            ctx.conversation_id if ctx.is_group else "", ctx.sender_id, metadata.get("sender_role", "")
        )
        if not is_priv:
            raise PermissionError("暂停或恢复网页回复仅限管理员或主人账号。")
        wcfg = client.app_config.webchat
        paused = list(getattr(wcfg, "paused_scopes", []) or [])
        if command == "web_pause":
            if ctx.scope not in paused:
                paused.append(ctx.scope)
            from console_tools.control_commands import _save
            _save(client, wcfg, "paused_scopes", paused)
            return "已暂停当前 QQ 会话的 Gemini 网页自动回复；发送 /web_resume 可随时恢复。"
        paused = [s for s in paused if s != ctx.scope]
        from console_tools.control_commands import _save
        _save(client, wcfg, "paused_scopes", paused)
        return "已恢复当前 QQ 会话的 Gemini 网页自动回复。"
    if command in ("web_mode", "tag_mode"):
        wcfg = client.app_config.webchat
        arg = argument.strip().lower()
        if not arg or arg == "status":
            return (
                f"标签与网页模式状态：网页协议={wcfg.protocol_mode}，Agent协议={getattr(cfg, 'reply_tag_protocol', 'auto')}，"
                f"零尾标={'开' if wcfg.allow_zero_tag_reply else '关'}，"
                f"网页Skill={'@' + wcfg.web_skill_name if (getattr(wcfg, 'web_skill_enabled', False) and getattr(wcfg, 'web_skill_name', '')) else '关'}，"
                f"静默浏览器={'开' if getattr(wcfg, 'silent_browser', True) else '关'}，"
                f"普通聊天分段={'开(' + str(wcfg.chat_max_chunks) + '段)' if wcfg.chat_auto_split else '关'}，"
                f"合批防抖={wcfg.debounce_window_ms}ms，最小冷却={wcfg.min_send_interval_seconds:g}s，"
                f"本地工具互联={'开' if wcfg.allow_agent_delegation else '关'}。"
            )
        if not cfg.is_master(ctx.conversation_id if ctx.is_group else "", ctx.sender_id):
            raise PermissionError("切换标签或网页模式仅限配置的主人账号。")
        from console_tools.control_commands import _save
        if arg in ("stealth", "compact"):
            _save(client, wcfg, "protocol_mode", "compact")
            _save(client, client.app_config.bot, "reply_tag_protocol", "compact")
            return "已切换为极简隐蔽多气泡标签协议（网页端与 Agent 同步生效：[end]/[v:情绪]/[t:...]/[a:...]/[cli:...]）。"
        if arg == "natural":
            _save(client, wcfg, "protocol_mode", "natural")
            _save(client, client.app_config.bot, "reply_tag_protocol", "natural")
            return "已切换为自然拟态多气泡标签协议（网页端与 Agent 同步生效：【完】/【语·情绪】/【略】/【查·...】）。"
        if arg == "legacy":
            _save(client, wcfg, "protocol_mode", "legacy")
            _save(client, client.app_config.bot, "reply_tag_protocol", "legacy")
            return "已切换为经典 V1 多气泡兼容协议（网页端与 Agent 同步生效）。"
        if arg == "custom":
            _save(client, wcfg, "protocol_mode", "custom")
            _save(client, client.app_config.bot, "reply_tag_protocol", "custom")
            return "已切换为自定义标签协议（网页端与 Agent 同步生效）。"
        if arg == "auto" and command == "tag_mode":
            _save(client, client.app_config.bot, "reply_tag_protocol", "auto")
            return "已将 Agent 标签协议设为自动兼容模式（auto）。"
        if arg == "off" and command == "tag_mode":
            _save(client, client.app_config.bot, "reply_tag_protocol", "off")
            return "已关闭 Agent 文本标签解析模式（仅按原始多段文本发送）。"
        if arg == "split":
            _save(client, wcfg, "chat_auto_split", True)
            return f"已开启普通聊天平滑分段（最多 {wcfg.chat_max_chunks} 段，软引导 {wcfg.soft_reply_chars} 字）。"
        if arg == "single":
            _save(client, wcfg, "chat_auto_split", False)
            return "已切换为普通聊天单条字数上限模式。"
        raise ConsoleFileError("COMMAND_ARGUMENT_INVALID", "可选参数：status、stealth/compact、natural、legacy、custom、auto、off、split、single。")
    if command == "gem":
        from persona_isolation import persona_for, session_group
        persona = persona_for(client, session_group(session_key), session_key)
        arg = argument.strip()
        mode_labels = {"auto": "自动（有 Gem 用 Gem）", "normal": "普通对话动态注入", "gem": "专属 Gem 托管"}
        if not arg or arg.lower() == "view":
            url = getattr(persona, "gemini_gem_url", "") or ""
            imode = getattr(persona, "webchat_injection_mode", "auto") or "auto"
            return (
                f"当前角色「{persona.name}」的网页预设模式：{mode_labels.get(imode, imode)}\n"
                f"Gem 绑定：{url or '未绑定（使用普通对话）'}"
            )
        if arg.lower() == "list":
            rows = []
            for name in client.personas.list_personas():
                p = client.personas.get_preset(name)
                if p:
                    imode = getattr(p, "webchat_injection_mode", "auto") or "auto"
                    rows.append(f"• {p.name}：[{imode}] {p.gemini_gem_url or '未绑定'}")
            return "各角色 Gem 与注入模式列表：\n" + ("\n".join(rows) if rows else "暂无角色预设。")
        if not cfg.is_master(ctx.conversation_id if ctx.is_group else "", ctx.sender_id):
            raise PermissionError("修改 Gem 绑定或预设注入模式仅限配置的主人账号。")
        from persona_manager import PersonaPreset
        low = arg.lower()
        if low in ("normal", "auto", "gem"):
            updated = PersonaPreset.model_validate({**persona.model_dump(), "webchat_injection_mode": low})
            client.personas.update_preset(persona.name, updated)
            if coordinator.webchat:
                coordinator.webchat.runtime.invalidate(ctx.scope)
            return f"已将角色「{persona.name}」切换为「{mode_labels[low]}」，下次发言将按新模式启动对话。"
        new_url = "" if low == "unbind" else arg
        payload_data = {**persona.model_dump(), "gemini_gem_url": new_url}
        if low == "unbind":
            payload_data["webchat_injection_mode"] = "normal"
        updated = PersonaPreset.model_validate(payload_data)
        client.personas.update_preset(persona.name, updated)
        if coordinator.webchat:
            coordinator.webchat.runtime.invalidate(ctx.scope)
        return (
            f"已解除角色「{persona.name}」的 Gem 绑定并切回普通对话动态注入模式。"
            if not updated.gemini_gem_url
            else f"已将角色「{persona.name}」绑定至 Gem：{updated.gemini_gem_url}"
        )
    raise ValueError("命令尚未实现。")

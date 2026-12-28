"""Persistent main conversations with incremental input and console handoffs."""
from __future__ import annotations

from runtime_control import finish_thread

import asyncio
import contextlib
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Optional
import uuid

from antigravity_client import AgentServiceError, ContentBlockedError, SessionInvalidatedError
from chat_transport import supports_send_action
from console_tools.broker import ConsoleBroker, TASK_TYPES
from console_tools.contracts import invocation
from infra_io import atomic_json, atomic_write_text, sha256_bytes
from main_chat_live import LiveUnavailable  # noqa: F401
import main_chat_live
import main_chat_tasks
from main_chat_tasks import (  # noqa: F401
    SELF_ACTIVITY_WAIT_LIMIT,
    web_task_notice as _web_task_notice,
    web_turn_context as _web_turn_context,
    web_work_route as _web_work_route,
)
from prompt_builder import compose_chat_system_prompt
from runtime_control import generation_is_current, session_generation
from chat_turns import plain_reply, reply_json
from runtime_paths import resource_path

from main_chat_delivery import MainChatDeliveryMixin
from main_chat_polling import MainChatPollingMixin
logger = logging.getLogger("MainChat")
TOOLS_DIR = resource_path("console_tools")

MAIN_RULES = "\n\n".join((TOOLS_DIR / name).read_text(encoding="utf-8") for name in ("MAIN.md", "API.md"))

AGY_CLI_BRIDGE_RULES = (
    "## Antigravity CLI (agy_cli) MCP 控制台调用约定\n"
    "当前主会话运行在 `agy_cli` 后端。你必须通过 MCP 工具与 QQBot 控制台交互（不要用自然文本代替发送，也不要绕过控制台自查）：\n"
    "1. 所有控制台命令统一调用 `call_mcp_tool(ServerName=\"qqbot\", ToolName=\"qqbot_cli_call\", "
    "Arguments={\"context_file\": \"<本轮 console_context_file>\", \"argv\": [...]})`（可选顶层 `\"finish\": true` 自动附加 `--finish`）：\n"
    "   - 普通回复并结束本轮：`argv=[\"reply\", \"--text\", \"回复正文\"]`, `finish=true`（或 `argv` 内带 `--finish`；多气泡可重复 `--text`）。\n"
    "   - 先告知再派后台任务：`argv=[\"reply\", \"--text\", \"收到，我这就去查~\"]`（不加 `--finish`），随后派任务，最后 `argv=[\"finish\"]`。\n"
    "   - 联网检索/查资料：`argv=[\"search\", \"--query\", \"检索词\"]` 或 `argv=[\"agents\", \"create\", \"--name\", \"检索搭档\", \"--type\", \"search\", \"--text\", \"任务说明\"]`。\n"
    "   - 批准交付任务成果：`argv=[\"deliver\", \"--request-id\", \"<id>\", \"--text\", \"完成台词\", \"--finish\"]`（若 `task_result` 含 `sources` 链接，请加 `--include-sources` 或在正文附关键来源链接）。\n"
    "   - 无需发言/等对方说完：`argv=[\"wait\"]` 或 `argv=[\"speech\", \"hold\"]`。\n"
    "   - 查记忆/历史消息：`argv=[\"read-memory\", \"--path\", \"<路径>\"]`、`argv=[\"messages\", \"--limit\", \"10\"]`。\n"
    "   - 注意：`qqbot` MCP 中的 `qqbot_reply` 是网页端专用工具，主控制台回复请始终使用 `qqbot_cli_call`！\n"
    "2. 你可以自由调用当前环境已安装的 MCP 服务完成各类任务（受信任的主人对话、私聊及自主活动轮次自动放行全部 MCP）：\n"
    "   - `gemini-web-mcp`：复杂研究、长文档、多步骤任务委派（也可用 `qqbot_worker_delegate`）。\n"
    "   - `bilibili-mcp`：内嵌 WebView2 真实浏览器运营 B 站（自由浏览、搜索、观看信息、评论/回复、弹幕、私信会话与回复、撰写/发布动态、视频投稿、删除视频/动态、分享/点赞/收藏等）。遇登录或人机验证会自动弹出浏览器窗口等待主人操作，不要重复提交。\n"
    "   - `gflow`、浏览器 MCP、其它已安装 MCP：按任务需要直接通过 `call_mcp_tool` 调用。\n"
    "3. 严禁在普通聊天轮次中用 `agy` 内置的 `search_web` 或 `read_url_content` 代替后台搜索/子代理/MCP；"
    "所有联网检索、B站运营与重任务必须通过 `qqbot_cli_call`、`gemini-web-mcp`、`bilibili-mcp` 等 MCP 派发！"
)


def _message_event(lines):
    # Private vision context may precede the structured message line.
    for index, line in enumerate(lines):
        try:
            event = json.loads(line)
        except (ValueError, TypeError):
            continue
        if isinstance(event, dict) and event.get("type") == "message":
            return index, event
    return None, None


def compose_main_rules(system):
    return ("# QQBot 主会话总预设\n\n" + system + "\n\n" + MAIN_RULES +
        "\n通过常驻 qqbot_cli 调用：action 为命令名，operation 为可选子操作，params 为参数对象。"
        f"\n用法文档：{(TOOLS_DIR / 'README.md').as_posix()}")


class MainChat(MainChatDeliveryMixin, MainChatPollingMixin):
    def __init__(self, client):
        self.client = client
        self.webchat = None
        import threading
        self._webchat_init_lock = threading.Lock()
        self.rpc_server = None
        self.root = Path(client.app_config.bot.runtime_database_path).resolve().parent / "main_chat"
        self.namespace = client._image_scope("placeholder").rsplit(":", 2)[0]
        self.broker = ConsoleBroker(self.root / "console.sqlite3")
        from companion_life import repair_pending_browse
        repair_pending_browse(self.broker, self.namespace)
        self.locks = {}
        from reply_queue import ReplyQueue
        self.replies = ReplyQueue()
        self.contexts = {}
        self.contexts_by_scope = {}
        self.requests = {}
        self.request_contexts = {}
        self.worker = None
        self.closed = False
        self.recalling = set()
        self.recall_tasks = {}
        self.startup_tasks = {}
        self.result_pending = set()
        self.delivery_tasks = {}
        self.retry_after = {}
        self.sandbox_schedule_after = 0
        self.activity_review_tasks = {}
        self.activity_review_due = {}
        self.self_activity_tasks = {}
        self.live_task = None
        self.live_schedule_task = None
        self.live_output_task = None
        self.live_audio = None
        self.live_idle_check_after = 0
        self.live_heartbeat_after = 0
        from live_events import recover as recover_live
        recover_live(self.broker, self.namespace)
        self.self_activity_was_enabled = False
        self.activity_review_scan_lock = asyncio.Lock()
        self._delivery_event: Optional[asyncio.Event] = None
        self._delivery_loop: Optional[asyncio.AbstractEventLoop] = None
        self.identity_tasks = {}
        self.identity_attempted = {}
        self.identity_scan_after = 0
        from bot_identity import store_for
        self.identity = store_for(client)
        with self.broker.connect() as db:
            db.execute("UPDATE outgoing SET state='unknown' WHERE state='sending' AND token IN "
                       "(SELECT token FROM contexts WHERE namespace=?)", (self.namespace,))
        # Executing a partly completed task again could repeat external work.
        # Retain its record and report the interruption to the original main chat.
        for row in self.broker.active(self.namespace):
            if row["state"] in ("queued", "running"):
                try:
                    context = self.broker.context(row["token"], allow_expired=True)
                except ValueError:
                    self.broker.update(row["id"], "cancelled", {"error": "重启中断且原始上下文已过期清理。"})
                    continue
                if row["kind"] == "bot_command" and json.loads(row["result"] or "{}").get("command") == "emotion":
                    self.broker.update(row["id"], "failed", {"command": "emotion", "success": False,
                        "error": "重启中断了情绪分析，请重新发送 /emotion；未自动重复分析或发送。"})
                    continue
                if row["kind"] in ("sticker", "sandbox_play"):
                    previous = json.loads(row["result"] or "{}")
                    if previous.get("sandbox_session_id"):
                        from sandbox_runtime import SandboxRuntime
                        try:
                            SandboxRuntime(self.client.app_config.sandbox.directory).finish(context,
                                previous["sandbox_session_id"], "interrupted", "机器人重启中断，保留游戏、画面和学习记录。")
                        except (ValueError, PermissionError):
                            pass
                    self.broker.update(row["id"], "unknown" if row["kind"] == "sticker" else "failed",
                        {**previous, "error": "机器人重启中断，未自动重放输入或媒体发送。"})
                    continue
                if row["kind"] == "receive_file":
                    self.broker.update(row["id"], "failed", {"success": False, "code": "INTERRUPTED",
                        "error": "重启中断了文件接收，请使用当前上下文重新接收。"})
                    continue
                self.broker.update(row["id"], "ready", {"type": "task_result", "request_id": row["id"],
                    "source_message_id": context["source_message_id"], "task": row["task"], "success": False,
                    "error": "机器人重启中断了该任务；保留已有文件，未自动重复执行。"})
        from subagent_runtime import SubagentRuntime
        self.agents = SubagentRuntime(self)

    def system_for(
        self,
        session_key,
        *,
        include_growth=True,
        components=False,
        user_text: str = "",
        user_id: str = "",
        is_master: bool = False,
        is_group: bool | None = None,
    ):
        from persona_isolation import session_group, persona_for
        group = session_group(session_key)
        effective_is_group = bool(group) if is_group is None else bool(is_group)
        cfg = self.client.app_config.bot
        persona = persona_for(self.client, group, session_key)
        names = self.client._bot_names(group, key=session_key) if hasattr(self.client, "_bot_names") else [persona.name]
        base_prompt = persona.prompt
        from agent_core.runtime import for_client
        runtime = for_client(self.client)
        if runtime:
            actor_id = runtime.bind_legacy(self.namespace, getattr(persona, "id", "") or persona.name, persona.name, persona.prompt)
            actor = runtime.store.actor(actor_id)
            base_prompt = actor["prompt"] or base_prompt
            names = list(dict.fromkeys([*names, actor["name"]]))
        from persona_isolation import identity
        growth = self.identity.preset(identity(self.client, persona))
        persona_text = base_prompt
        growth_text = growth["text"] if (include_growth and growth["text"]) else ""
        v21_kwargs = {}
        try:
            import v21_runtime
            v21 = v21_runtime.for_client(self.client)
            if v21 is not None:
                conv_id = group if effective_is_group else (user_id or session_key)
                scope = (
                    self.client._image_scope(conv_id, is_group=effective_is_group)
                    if hasattr(self.client, "_image_scope")
                    else session_key
                )
                enh = v21.prompt_enhancements(
                    self.namespace,
                    scope,
                    "",
                    user_id=str(user_id or ""),
                    is_master=bool(is_master),
                    consume_thought=False,
                    include_memory=False,
                )
                v21_kwargs = {
                    "inner_state_snapshot": enh["inner_state_snapshot"],
                    "plugin_prompt_docs": enh["plugin_prompt_docs"],
                    "enable_inner_thought": enh["enable_inner_thought"],
                }
        except Exception as exc:
            logger.debug("v21 system_for prompt enhancements skipped: %s", exc)
        protocol_mode = "console" if getattr(self.client.ai, "supports_console_tools", True) else "plain"
        system = compose_chat_system_prompt(
            base_prompt,
            cfg,
            bot_names=names,
            master_name=cfg.get_master_name(group if effective_is_group else ""),
            protocol_mode=protocol_mode,
            growth_text=growth_text,
            **v21_kwargs,
        )
        if not components:
            return system
        behavior = {"action_descriptions": cfg.enable_action_descriptions, "reply_char_limit": cfg.reply_char_limit,
            "bubble_chars": cfg.max_reply_length, "names": names, "public_name": cfg.bot_name,
            "master_name": cfg.get_master_name(group)}
        behavior["instruction"] = ("动作神态描写可适量使用。" if cfg.enable_action_descriptions else
            "纯对话台词模式：不写动作、神态、心理旁白，颜文字可保留，保留身份及其他设定。")
        behavior["instruction"] += (f"普通聊天本轮全部回复合计最多 {cfg.reply_char_limit} 字，命令结果和文件不受此限制。" if cfg.reply_char_limit else
            "普通聊天整轮没有固定总字数上限，按语境展开。")
        return system, persona_text, growth, behavior

    def prepare_startup(self):
        from persona_isolation import session_is_active
        self.start()
        if self.client.app_config.model_backend.backend == "web_gemini_manual":
            return
        if "__session_cleanup__" not in self.startup_tasks:
            self.startup_tasks["__session_cleanup__"] = asyncio.create_task(self._prepare_cleanup())
        prefix = "onebot_" if supports_send_action(self.client) else ""
        keys = {key for key in self.client.ai._sessions if key.startswith((prefix + "group_", prefix + "private_", "c2c_"))}
        keys = {key for key in keys if session_is_active(self.client, key)}
        keys.update(self.client._chat_session_key(prefix + "group_" + str(group)) for group in self.client.app_config.bot.group_settings)
        for key in keys:
            if key not in self.startup_tasks:
                self.startup_tasks[key] = asyncio.create_task(self._prepare(key))

    async def _prepare_cleanup(self):
        await main_chat_tasks.prepare_cleanup(self)

    async def _prepare(self, key):
        await main_chat_tasks.prepare_session(self, key)

    def _ensure_webchat(self, *, for_oracle: bool = False):
        backend = getattr(getattr(self.client.app_config, "model_backend", None), "backend", "")
        oracle_on = bool(getattr(getattr(self.client.app_config, "webchat", None), "allow_agent_web_oracle", False))
        if backend != "web_gemini_manual" and not oracle_on:
            return None
        with self._webchat_init_lock:
            existing = self.webchat
            if existing is not None:
                task = getattr(existing, "task", None)
                if task is not None and task.done():
                    logger.warning("检测到 WebChatRuntime 后台任务已退出，正在重新初始化。")
                    rt = getattr(existing, "runtime", None)
                    if rt is not None and hasattr(rt, "close"):
                        try:
                            rt.close()
                        except Exception:
                            logger.debug("Closing exited WebChatRuntime failed", exc_info=True)
                    self.webchat = None
            if self.webchat is None:
                from webchat_integration import QQWebChat
                self.webchat = QQWebChat(self)
        return self.webchat

    def start(self):
        if self.rpc_server is None:
            try:
                from console_tools.rpc_server import ConsoleRpcServer
                self.rpc_server = ConsoleRpcServer(self.broker.path, on_dispatch=self.notify_delivery_wakeup)
                self.rpc_server.start()
            except Exception as exc:
                logger.debug("ConsoleRpcServer start skipped: %s", exc)
                self.rpc_server = None
        self._ensure_webchat()
        if self.worker is None or self.worker.done():
            self.worker = asyncio.create_task(self._watch())

    def directory(self, session_key):
        session_key = self.client._chat_session_key(session_key)
        return self.root / hashlib.sha256((self.namespace + ":" + session_key).encode()).hexdigest()[:24]

    def remember_context(self, key, ctx):
        from conversation_routing import background_allowed
        self.contexts_by_scope[(key, ctx.scope)] = ctx
        previous = self.contexts.get(key)
        if not previous or not previous.guard() or background_allowed(self.client, ctx):
            self.contexts[key] = ctx

    def context_for(self, key, scope=""):
        ctx = self.contexts_by_scope.get((key, scope)) if scope else None
        ctx = ctx or self.contexts.get(key)
        return ctx if ctx and (not scope or ctx.scope == scope) else None

    def rules(self, session_key, system):
        directory = self.directory(session_key)
        directory.mkdir(parents=True, exist_ok=True)
        path = directory / "rules.md"
        text = compose_main_rules(system)
        if not path.exists() or path.read_text(encoding="utf-8") != text:
            atomic_write_text(path, text, encoding="utf-8")
        return path, text, sha256_bytes(text.encode())


    async def chat(self, session_key, prompt, *, ctx=None, system_prompt=None, memory_manifest=None, check_current=None,
                   idle_event=False, activity_scope="", activity_review=False, self_activity=False, agent_event=None,
                   emotion_analysis=False, memory_maintenance=False, live_event=None, internal_agent=False, **options):
        client = self.client
        session_key = session_key.removeprefix("__work__:")
        session = client.ai.get_or_create_session(session_key)
        generation = session.generation
        if ctx:
            from persona_isolation import base_session
            from live_events import ROOT, reset_activity
            if base_session(session_key) == ROOT: reset_activity(self.broker, self.namespace)
        if live_event:
            from live_events import ROOT, ROOM
            from persona_isolation import base_session
            if ctx or not idle_event or base_session(session_key) != ROOT:
                raise PermissionError("无效直播主会话绑定。")
            with self.broker.connect() as db:
                row = db.execute("SELECT 1 FROM live_events WHERE id=? AND namespace=? AND root=? AND room=? AND state='running' AND generation=?",
                    (live_event.get("event_id"), self.namespace, ROOT, ROOM, generation)).fetchone()
            if not row: raise PermissionError("直播事件不属于当前主会话。")
        self.start()
        await self.interrupt_background(session_key, foreground=bool(ctx))
        async with self.replies.turn(session_key), self.locks.setdefault(session_key, asyncio.Lock()):
            if session.generation != generation:
                raise SessionInvalidatedError("主会话已重置，本轮增量已取消。")
            if ctx and ctx.proactive_event and self.broker.has_pending_speech(self.namespace, ctx.scope, session_key, generation):
                return reply_json(plain_reply("", client.app_config.bot.max_reply_length))
            if client.app_config.model_backend.backend == "web_gemini_manual":
                if not ctx or internal_agent or emotion_analysis:
                    raise RuntimeError("当前任务需要支持该能力的模型后端。")
                if ctx.proactive_event:
                    self.remember_context(session_key, ctx)
                    proactive = getattr(client, "_proactive_chat", None)
                    state = proactive.groups.get(str(ctx.conversation_id)) if proactive else None
                    anchor_id = state.message_id if state else ""
                    self.webchat.create_proactive(session_key, generation, ctx, anchor_id=anchor_id)
                    queued = plain_reply("", client.app_config.bot.max_reply_length)
                    queued.action = "webchat_queued"
                    queued.reason = "已转交网页端 Gemini 异步处理"
                    return reply_json(queued)
                from conversation_runtime import current_event
                active = current_event.get()
                batch = (active.batch or active.merged) if active and active.scope == ctx.scope else []
                _, event = _message_event(prompt.splitlines())
                allow_skip = (ctx.is_group and bool(event) and event.get("directed") is False
                              and not client.app_config.bot.is_master(ctx.conversation_id, ctx.sender_id)
                              and not (active and active.scope == ctx.scope and active.directed))
                self.remember_context(session_key, ctx)
                if self.webchat.create(session_key, generation, ctx, allow_skip=allow_skip,
                                       turn_context=_web_turn_context(ctx, event, batch)):
                    queued = plain_reply("", client.app_config.bot.max_reply_length)
                    queued.action = "webchat_queued"
                    queued.reason = "已转交网页端 Gemini 异步处理"
                    return reply_json(queued)
                raise PermissionError("当前 QQ 消息来源已失效。")
            state = session.chat_state
            from conversation_routing import shared_memory_manifest, source_binding, binding, source_turn_state, remember_turn_state
            route = source_binding(client, ctx) if ctx else binding(client, session_key)
            memory_manifest = shared_memory_manifest(self, session_key, memory_manifest) if client.app_config.bot.memory_enabled else memory_manifest
            from idle_memory import IdleMemory
            try:
                reference = IdleMemory(self.directory(session_key), generation).reference()
            except (OSError, ValueError):
                reference = None
            if reference:
                memory_manifest = {**(memory_manifest or {}), "files": [*(memory_manifest or {}).get("files", []), reference]}
                memory_manifest["fingerprint"] = hashlib.sha256(json.dumps(memory_manifest["files"], sort_keys=True).encode()).hexdigest()[:20]
            from bot_identity import bind
            identity_binding = bind(client, session_key)
            identity_owner = identity_binding["identity_owner"]
            identity_scope = ctx.scope if ctx else activity_scope or session_key
            maintenance = self.identity.pending(identity_owner, identity_scope) if not emotion_analysis else []
            if maintenance:
                archive_refs = [{"role": "archive_summary", "path": item["path"], "version": item["version"]}
                                for item in maintenance if item.get("path") and Path(item["path"]).is_file()]
                memory_manifest = {**(memory_manifest or {}), "files": [*(memory_manifest or {}).get("files", []), *archive_refs]}
                memory_manifest["fingerprint"] = hashlib.sha256(json.dumps(memory_manifest["files"], sort_keys=True).encode()).hexdigest()[:20]
            if route["shared"] and memory_manifest:
                memory_manifest["files"] = list({str(Path(item["path"]).resolve()).casefold(): item
                                                 for item in memory_manifest.get("files", [])}.values())
                memory_manifest["fingerprint"] = hashlib.sha256(json.dumps(memory_manifest["files"], sort_keys=True).encode()).hexdigest()[:20]
            backend_name_early = getattr(client.app_config.model_backend, "backend", "antigravity")
            agy_console_bridge = backend_name_early == "agy_cli" and bool(getattr(client.ai, "supports_console_tools", False))
            turn_user_text = str(getattr(ctx, "text", "") or "") if ctx else ""
            turn_user_id = str(getattr(ctx, "user_id", "") or getattr(ctx, "sender_id", "") or "") if ctx else ""
            turn_is_group = bool(getattr(ctx, "is_group", True)) if ctx else None
            turn_is_master = (
                bool(client.app_config.bot.is_master(str(getattr(ctx, "conversation_id", "") or "") if turn_is_group else "", turn_user_id))
                if (ctx and turn_user_id)
                else False
            )
            system, persona_text, growth, behavior = self.system_for(
                session_key,
                components=True,
                user_text=turn_user_text,
                user_id=turn_user_id,
                is_master=turn_is_master,
                is_group=turn_is_group,
            )
            path, rules, fingerprint = self.rules(session_key, system)
            effective_main_rules = (MAIN_RULES + "\n\n" + AGY_CLI_BRIDGE_RULES) if agy_console_bridge else MAIN_RULES
            if agy_console_bridge:
                rules = rules + "\n\n" + AGY_CLI_BRIDGE_RULES
            protocol_hash = hashlib.sha256(effective_main_rules.encode()).hexdigest()
            bootstrap = not session.conversation_id or state.get("conversation_id") != session.conversation_id
            persona_hash = hashlib.sha256(system.encode()).hexdigest()
            persona_base_hash = hashlib.sha256(persona_text.encode()).hexdigest()
            behavior_hash = hashlib.sha256(json.dumps(behavior, sort_keys=True).encode()).hexdigest()
            parts = []
            if ctx and route["shared"]:
                parts.append(json.dumps({"conversation_source": {"scope": ctx.scope, "primary": route["primary"],
                    "mode": route["mode"], "instruction": "本轮只向当前来源回复，权限以当前 CLI 上下文为准。"}}, ensure_ascii=False, separators=(",", ":")))
            context_token = ""
            feedback_signature = None
            previous_failure = source_turn_state(state, "previous_turn_failure", ctx.scope,
                shared=route["shared"]) if ctx else None
            previous_delivery = (source_turn_state(state, "last_delivery", ctx.scope,
                shared=route["shared"]) or {}) if ctx else {}
            if ctx and not ctx.proactive_event and previous_failure:
                parts.append(json.dumps({"previous_turn_failure": previous_failure}, ensure_ascii=False))
            if not session.conversation_id:
                parts.append(f"@rules: {path.as_posix()}")
            else:
                if bootstrap:
                    parts.append(json.dumps({"type": "continuity_resume", "preserve_identity_and_history": True,
                        "instruction": "继续当前持久身份、关系和已发生的经历。本次为程序恢复连接，沿用本会话上下文与长期记忆。"}, ensure_ascii=False))
                if state.get("protocol_hash") != protocol_hash:
                    parts.append(json.dumps({"type": "protocol_update", "preserve_identity_and_history": True,
                        "rules": effective_main_rules}, ensure_ascii=False))
                if state.get("behavior_hash") != behavior_hash:
                    parts.append(json.dumps({"type": "behavior_update", "constraints": behavior,
                        "preserve_identity_and_history": True}, ensure_ascii=False))
                if state.get("persona_base_hash") and state["persona_base_hash"] != persona_base_hash:
                    parts.append(json.dumps({"type": "persona_update", "system_prompt": persona_text,
                        "preserve_identity_and_history": True}, ensure_ascii=False))
                if (state.get("growth_revision") != growth["revision"] and (growth["text"] or state.get("growth_revision", 0))):
                    parts.append(json.dumps({"type": "growth_update" if "growth_revision" in state else "growth_resume", "growth": growth,
                        "preserve_identity_and_history": True}, ensure_ascii=False))
            if ctx:
                if not ctx.proactive_event:
                    self.remember_context(session_key, ctx)
                from conversation_runtime import current_event
                active = current_event.get()
                # Individual follow-ups wait; a configured backlog can interrupt
                # this natural turn and resubmit the complete input batch.
                ctx.reply_supersedable = False
                ctx.reply_sources = list(active.batch) if active and active.scope == ctx.scope else []
                if ctx.is_group and ctx.reply_supersedable and client._chat_turns.superseded(ctx.scope, ctx.message_id, ctx.sender_id):
                    logger.info("[%s] 来源 %s 已有同轮补充，跳过过时输入。", session_key, ctx.message_id)
                    return reply_json(plain_reply("", client.app_config.bot.max_reply_length))
                prompt_lines = prompt.splitlines()
                index, message_event = _message_event(prompt_lines)
                if message_event is not None:
                    message_event.update(id=ctx.message_id, user_id=ctx.sender_id)
                    state["last_input"] = time.time()
                    if not ctx.proactive_event:
                        state["self_activity_wait_count"] = 0
                    prompt_lines[index] = json.dumps(message_event, ensure_ascii=False)
                    prompt = "\n".join(prompt_lines)
                context_file, context_token, payload = self.issue_chat_context(ctx, session_key, memory_manifest,
                    speech_check_required=message_event is not None and not ctx.proactive_event,
                    emotion_analysis=emotion_analysis, sender_name=(message_event or {}).get("sender", ""))
                ctx.console_token = context_token
                ctx.cli_messages = []
                ctx.cli_sent_texts = []
                ctx.cli_streamed = False
                quick_commands = {}
                # Only task results need a bound delivery example; ordinary
                # replies use the current context and the persistent tool schema.
                try:
                    event = json.loads(prompt.splitlines()[0])
                    if isinstance(event, dict) and event.get("type") == "task_result" and event.get("request_id"):
                        has_sources = bool(event.get("sources")) and not event.get("command_result")
                        delivery_args = {"request_id": event["request_id"], "finish": True}
                        if not event.get("command_result"):
                            delivery_args["text"] = "替换为完成台词"
                        if has_sources:
                            delivery_args["include_sources"] = True
                        quick_commands["deliver_call"] = {"action": "deliver", "context_file": context_file, "params": delivery_args}
                        if agy_console_bridge:
                            argv = ["deliver", "--request-id", event["request_id"], "--finish"]
                            if not event.get("command_result"):
                                argv.extend(["--text", "替换为完成台词"])
                            if has_sources:
                                argv.append("--include-sources")
                            quick_commands["agy_deliver_call"] = {
                                "ServerName": "qqbot",
                                "ToolName": "qqbot_cli_call",
                                "Arguments": {"context_file": context_file, "argv": argv},
                            }
                except (ValueError, IndexError):
                    pass
                files = [item for item in self.broker.inbox(context_token) if item["source_message_id"] == ctx.message_id]
                call_context = {"console_context_file": context_file, **quick_commands}
                voice_capability = payload.get("voice", {"enabled": False})
                if voice_capability.get("enabled") or state.get("voice_enabled"):
                    call_context["voice"] = {key: value for key, value in voice_capability.items() if key != "instruction"}
                state["voice_enabled"] = bool(voice_capability.get("enabled"))
                if files:
                    call_context["received_files"] = files
                if payload["reply_char_limit"]:
                    call_context["reply_char_limit"] = payload["reply_char_limit"]
                if payload.get("speech_check_required"):
                    speech = self.broker.speech_status(context_token)
                    extra = [row for row in speech["current_messages"] if row.get("id") != ctx.message_id]
                    if speech["cached_messages"] or extra:
                        call_context["speech"] = {"cached_messages": speech["cached_messages"], "current_messages": extra}
                parts.append(json.dumps(call_context, ensure_ascii=False, separators=(",", ":")))
                batch = (active.batch or active.merged) if active and active.scope == ctx.scope else []
                from reply_policy import reply_style
                turn = {"source_message_id": ctx.message_id, "reply_style": reply_style(ctx.text, batch),
                    "messages": [item for item in batch if not (item.get("id") == ctx.message_id and item.get("text") == ctx.text)]}
                if active and active.scope == ctx.scope and active.interrupted_replies:
                    turn["interrupted_replies"] = active.interrupted_replies
                    turn["instruction"] = ("聊天积压后重新合并的输入。按发言人、时间和先后关系综合理解，"
                        "由你判断回答哪些问题、如何合并回应或等待。旧轮未发送内容已取消；"
                        "interrupted_replies 中 accepted 已发送，queued 等待投递，unknown/sending 结果不确定，均不要重复发送。"
                        "已提交的后台任务继续运行，先检查现有任务再决定是否安排新工作。")
                delivery = previous_delivery
                if delivery.get("state") in ("unknown", "failed", "blocked", "queued") or delivery.get("voice_deliveries"):
                    turn["previous_delivery"] = delivery
                if turn["messages"] or turn["reply_style"] != "casual" or turn.get("previous_delivery"):
                    parts.append(json.dumps({"turn": turn}, ensure_ascii=False, separators=(",", ":")))
                if message_event is not None:
                    from browser_requests import direct_browser_request
                    browse = direct_browser_request(message_event.get("text", ""), is_master=payload["is_master"],
                                                    directed=message_event.get("directed", not ctx.is_group))
                    if browse:
                        from console_tools.files import file_error
                        try:
                            ctx.check_current()
                            receipt = await finish_thread(self.broker.sandbox, context_token, "browse", **browse)
                            ctx.check_current()
                            parts.append(json.dumps({"browser_request": {**browse, **receipt}}, ensure_ascii=False))
                            # Preparation is gated until the first reply receipt.
                            await self.poll()
                        except (OSError, ValueError) as error:
                            parts.append(json.dumps({"browser_request": {**browse, **file_error(error)}}, ensure_ascii=False))
                    else:
                        from autonomy_requests import direct_self_request
                        if direct_self_request(message_event.get("text", ""), is_master=payload["is_master"],
                                               directed=message_event.get("directed", not ctx.is_group)):
                            from console_tools.files import file_error
                            try:
                                ctx.check_current()
                                # Admission is automatic only for the owner's
                                # explicit invitation; the worker chooses real
                                # sources, not a hardcoded URL or invented trip.
                                from exploration import ensure_exploration
                                receipt = ensure_exploration(self, session_key, source_token=context_token,
                                    goal="主人邀请你自由活动：" + ctx.text + "。自主选择有兴趣的真实资料，保留阅读发现与下一步。", force=True)
                                parts.append(json.dumps({"self_action_request": receipt}, ensure_ascii=False))
                                await self.poll()
                            except (OSError, ValueError, PermissionError) as error:
                                parts.append(json.dumps({"self_action_request": file_error(error)}, ensure_ascii=False))
            else:
                context_file = ""
                if idle_event:
                    background = self.contexts.get(session_key) if self_activity else None
                    metadata = {"namespace": self.namespace, "scope": activity_scope or session_key,
                        "session_key": session_key, "idle_event": True, "is_master": False,
                        "sender_id": "", "source_text": ""}
                    if background:
                        cfg = client.app_config
                        metadata.update(main_agent=True, self_activity=True, generation=generation,
                            source_message_id="", received_at=time.time(), transport=background.transport,
                            is_group=background.is_group, conversation_id=background.conversation_id,
                            self_activity_config={"enabled": cfg.bot.self_activity_enabled and cfg.bot.autonomous_enabled},
                            work_permissions=cfg.bot.get_work_permissions(
                                background.conversation_id if background.is_group else "").model_dump(),
                            sandbox_config={**cfg.sandbox.model_dump(), "directory": str(Path(cfg.sandbox.directory).resolve())})
                        if getattr(getattr(cfg, "bilibili", None), "enabled", False) or getattr(getattr(cfg, "vtuber", None), "enabled", False):
                            from broadcast_commands import context_binding as broadcast_binding
                            cfg_path = str(Path(getattr(client, "config_path", "config.yaml")).resolve())
                            metadata.update(broadcast_binding(cfg_path, self_activity=True))
                    if live_event:
                        metadata.update(live_event=True, event_id=live_event["event_id"], root=ROOT, room=ROOM,
                            scope="live:" + ROOM, is_master=False, memory_files=[item["path"] for item in (memory_manifest or {}).get("files", [])])
                    if agent_event:
                        metadata = {**agent_event, "main_agent": True, "idle_event": True, "agent_event": True,
                            "self_activity": False, "proactive_event": False, "turn_managed": False,
                            "source_message_id": "", "source_text": "", "generation": generation,
                            "artifact_roots": [str(self.directory(session_key) / "agents")],
                            "output_dir": str(self.directory(session_key) / "agents")}
                    metadata.update(identity_binding, main_agent=True, generation=generation)
                    from exploration import configuration
                    metadata["exploration_config"] = configuration(self, session_key,
                        source=self.context_for(session_key, activity_scope))
                    if memory_maintenance:
                        metadata.update(memory_maintenance=True, turn_managed=True,
                            memory_files=[item["path"] for item in (memory_manifest or {}).get("files", [])])
                    from agent_core.runtime import for_client
                    runtime = for_client(client)
                    if runtime and metadata.get("main_agent"):
                        from persona_isolation import persona_for, session_group
                        persona = persona_for(client, session_group(session_key), session_key)
                        actor_id = runtime.bind_legacy(self.namespace, getattr(persona, "id", "") or persona.name,
                                                       persona.name, persona.prompt)
                        metadata.update(actor_id=actor_id, actor_database=str(runtime.store.path))
                    context_file = self.broker.issue_context(metadata, self.directory(session_key) / "contexts")
                    context_token = json.loads(Path(context_file).read_text(encoding="utf-8"))["token"]
                    parts.append(json.dumps({"console_context_file": context_file,
                        "internal_event": "live" if live_event else "memory_maintenance" if memory_maintenance else "agent_messages" if agent_event else "self_activity" if self_activity else
                                          "activity_observation" if activity_review else "idle"}, ensure_ascii=False))
                    if self_activity and metadata.get("broadcast_config_path"):
                        cfg = client.app_config
                        vvoice = getattr(cfg, "video_voice", None)
                        bili_cfg = getattr(cfg, "bilibili", None)
                        parts.append(json.dumps({
                            "bilibili_creator_state": {
                                "enabled": bool(getattr(bili_cfg, "enabled", False)),
                                "allow_publish": bool(getattr(bili_cfg, "allow_publish", False)),
                                "interests": list(getattr(getattr(bili_cfg, "autonomy", None), "interests", []) or []),
                                "goal": str(getattr(getattr(bili_cfg, "autonomy", None), "goal", "") or ""),
                                "video_voice": {
                                    "enabled": bool(getattr(vvoice, "enabled", False)),
                                    "default_language": getattr(vvoice, "default_language", "zh"),
                                    "streaming": bool(getattr(vvoice, "streaming", True)),
                                    "subtitle_language": getattr(vvoice, "subtitle_language", "zh"),
                                },
                                "creator_note": "你自己在自主活动时可直接构思并执行 B站动态文案发送、视频脚本设计与 compose_video 制作，无需等待轮询或转交子代理代写。",
                            }
                        }, ensure_ascii=False))
            if ctx or memory_maintenance or self_activity or agent_event:
                relevant_ids = list(dict.fromkeys([ctx.sender_id, *ctx.mentioned_user_ids,
                    *(str(row.get("sender_id", "")) for row in ctx.reply_sources)])) if ctx else []
                people = [self.identity.get(identity_owner, identity_scope, user) for user in relevant_ids if user]
                people = [row for row in people if not row.get("deleted") and row.get("state") != "missing"]
                recent = self.identity.contacts(identity_owner, identity_scope, limit=8)["contacts"]
                people += [row for row in recent if row["user_id"] not in relevant_ids]
                from bot_identity import brief_contact
                address_book = {"people": [brief_contact(person) for person in people[:16]]}
                address_hash = hashlib.sha256(json.dumps(address_book, sort_keys=True).encode()).hexdigest()
                if (people or state.get("address_hash")) and (bootstrap or state.get("address_hash") != address_hash):
                    parts.append(json.dumps({"address_book": address_book}, ensure_ascii=False))
                if maintenance:
                    parts.append(json.dumps({"memory_maintenance": maintenance}, ensure_ascii=False))
                memory_index = self.identity.memory_index(identity_owner, identity_scope, ctx.sender_id if ctx else "")
                memory_index_hash = hashlib.sha256(json.dumps(memory_index, sort_keys=True).encode()).hexdigest()
                if bootstrap or state.get("memory_index_hash") != memory_index_hash:
                    parts.append(json.dumps({"memory_index": memory_index}, ensure_ascii=False))
            agent_mail = self.agents.pending(session_key) if ctx or self_activity or agent_event else []
            if agent_event:
                with self.broker.connect() as db:
                    agent_mail = [row for row in agent_mail if db.execute(
                        "SELECT 1 FROM agent_mail WHERE seq=? AND token=?", (row["reply_to"], agent_event["_agent_source_token"])).fetchone()]
            if agent_mail:
                parts.append(json.dumps({"agent_messages": [{"seq": row["seq"], "agent_id": row["agent_id"],
                    "name": row["name"], **json.loads(row["payload"]), "text": row["text"][:1600],
                    "truncated": len(row["text"]) > 1600} for row in agent_mail]}, ensure_ascii=False))
            from agent_core.runtime import for_client
            runtime = for_client(client)
            if runtime and context_token:
                binding = self.broker.context(context_token)
                if binding.get("actor_id"):
                    actor_state = runtime.context(binding["actor_id"], scope=binding.get("scope", ""))
                    actor_hash = hashlib.sha256(json.dumps(actor_state, sort_keys=True).encode()).hexdigest()
                    if bootstrap or state.get("actor_hash") != actor_hash:
                        parts.append(json.dumps({"actor_state": actor_state}, ensure_ascii=False))
                    state["actor_hash"] = actor_hash
            from companion_life import state_for
            personal = await finish_thread(state_for, self.broker, self.namespace, session_key)
            personal = {**personal, "wishes": [{key: item[key] for key in ("id", "text", "status")}
                                              for item in personal["wishes"]]}
            personal_hash = hashlib.sha256(json.dumps(personal, sort_keys=True).encode()).hexdigest()
            if ((bootstrap and any(personal.values())) or not bootstrap and state.get("companion_hash") != personal_hash
                    and (any(personal.values()) or state.get("companion_hash"))):
                parts.append(json.dumps({"companion_state": {key: value for key, value in personal.items() if value}}, ensure_ascii=False))
            scope = ctx.scope if ctx else activity_scope
            if scope:
                feedback = await finish_thread(self.activity_feedback, session_key, scope)
                feedback_signature = self.activity_signature(feedback)
                seen_feedback = {} if bootstrap else state.get("activity_feedback_seen", {})
                changed = {key for key, value in feedback_signature.items() if seen_feedback.get(key) != value}
                if changed:
                    feedback = await finish_thread(self.activity_feedback, session_key, scope, True, changed)
                    compact = [{key: value for key, value in item.items() if key not in ("launch", "startup", "cli_steer", "cli_skip", "cli_restart") and value not in (None, "", [], {})}
                               for item in feedback if item["request_id"] in changed]
                    parts.append(json.dumps({"activity_feedback": compact}, ensure_ascii=False))
                removed = sorted(set(seen_feedback) - set(feedback_signature))
                if removed:
                    parts.append(json.dumps({"activity_feedback_removed": removed}, ensure_ascii=False))
            # Only messages omitted while a busy passive queue was coalescing
            # are replayed; the ordinary current message already is prompt.
            rows = []
            if ctx and ctx.is_group:
                rows = client.context_buffer.get_recent_messages(ctx.conversation_id, 50)
                seen_buffer = state.get("buffer_seen_by_scope", {}).get(ctx.scope, []) if route["shared"] else state.get("buffer_seen", [])
                seen = (seen_buffer if not bootstrap
                        or previous_delivery.get("state") == "blocked" else [])
                count = len(ctx.reply_sources) or 1
                pending = [row for row in rows[:-count] if row.get("event_id") not in seen and not row["is_bot"]]
                if pending:
                    parts.append(json.dumps({"unseen_messages": pending}, ensure_ascii=False))
            parts.append(prompt)
            if ctx and message_event is not None and not ctx.proactive_event:
                from idle_memory import IdleMemory
                names = {str(row["author_openid"]): row["author_name"] for row in rows}
                names[str(ctx.sender_id)] = message_event.get("sender") or getattr(ctx, "sender_name", "")
                IdleMemory(self.directory(session_key), generation).append([
                    *({**row, "source_scope": ctx.scope} for row in (pending if ctx.is_group else [])),
                    *({**row, "author_name": names.get(str(row.get("sender_id")), ""), "source_scope": ctx.scope}
                      for row in batch if row.get("id") != ctx.message_id),
                    {**message_event, "timestamp": ctx.received_at,
                             "reply_to": ctx.quoted_message_id, "source_scope": ctx.scope}])
            # Rules are sent in the event once, including on an existing CID
            # restored from older bot versions. They are not resent every turn.
            # Legacy chat timeout settings must not terminate a robot turn.
            options["timeout"] = 0
            options["allow_empty_response"] = True
            options["bind_response"] = True
            from main_agent_policy import main_cascade_config
            options["cascade_config"] = main_cascade_config()
            if ctx or idle_event:
                def stop_requested():
                    if ctx and active and active.scope == ctx.scope and active.rebatch_requested:
                        return "rebatched"
                    mode = self.broker.reply_control(context_token).get("mode")
                    return mode if mode in ("wait", "finished", "sealed") else False
                options["stop_requested"] = stop_requested
            started = time.monotonic()
            maintenance_done = False
            saved_session_model = getattr(session, "model", None)
            _effort_unset = object()
            saved_session_effort = session.effort if hasattr(session, "effort") else _effort_unset
            saved_dsh_effort = getattr(getattr(client.ai, "dsh", None), "reasoning_effort", None)
            routing_cfg = getattr(client.app_config, "model_routing", None)
            backend_name = getattr(client.app_config.model_backend, "backend", "antigravity")
            direct_llm = not getattr(client.ai, "supports_console_tools", True)
            if backend_name == "agy_cli":
                from providers.agy_cli import is_group_session_key
                turn_group_mode = bool(
                    ctx.is_group if ctx else (is_group_session_key(activity_scope) or is_group_session_key(session_key))
                )
                options["is_group"] = turn_group_mode
                # Grant all installed MCPs (gemini-web-mcp, bilibili-mcp, gflow, browser, etc.)
                # to owner/master turns, private chats, and trusted autonomous/maintenance turns.
                # Untrusted group members remain restricted to config.group_allowed_mcps.
                options["trusted_private_admin"] = bool(
                    turn_is_master
                    or (not turn_group_mode)
                    or self_activity
                    or memory_maintenance
                )
            try:
                next_prompt = "\n\n".join(parts)
                for continuation in range(1 if direct_llm else 4):
                    if routing_cfg and getattr(routing_cfg, "enabled", False) and not getattr(session, "model_locked", False):
                        from model_routing import resolve_backend_model, select_model_route
                        model_route = select_model_route(
                            routing_cfg,
                            task_kind="memory_maintenance" if memory_maintenance else "chat",
                            text=ctx.text if ctx else prompt,
                            failure_count=1 if previous_failure else 0,
                            stuck=(continuation >= 2),
                            continuation=continuation,
                            has_tools=bool(agent_mail or maintenance),
                            fallback_model=saved_session_model or "flash",
                        )
                        target_model, target_effort = resolve_backend_model(backend_name, model_route, client.app_config)
                        if hasattr(session, "model") and target_model:
                            session.model = target_model
                        if hasattr(session, "effort") and (target_effort or backend_name == "agy_cli"):
                            session.effort = target_effort
                        if hasattr(getattr(client.ai, "dsh", None), "reasoning_effort"):
                            client.ai.dsh.reasoning_effort = target_effort
                    if live_event:
                        if not await self.live_available() or not generation_is_current(client.ai, session_key, generation):
                            raise LiveUnavailable("直播关闭或主会话已改变。")
                        with self.broker.connect() as db:
                            still_running = db.execute("SELECT run FROM live_events WHERE id=? AND namespace=? AND state='running' AND generation=?", (live_event['event_id'], self.namespace, generation)).fetchone()
                        if not still_running or not self.live_run_current(still_running["run"]): raise LiveUnavailable("直播事件已停止。")
                    if direct_llm:
                        direct_prompt = prompt if (ctx and not idle_event and not memory_maintenance) else next_prompt
                        direct_system = self.system_for(session_key) if (ctx and not idle_event and not memory_maintenance) else rules
                        raw_direct = await self._chat_with_delivery(session_key, direct_prompt, ctx=ctx,
                            system_prompt=direct_system, memory_manifest=memory_manifest,
                            natural_message=bool(ctx and message_event is not None), **options)
                        if not (ctx or idle_event):
                            break
                        if not generation_is_current(client.ai, session_key, generation):
                            raise SessionInvalidatedError("主会话已重置，停止旧轮维护。")
                        if ctx:
                            ctx.check_current()
                        control = self.broker.reply_control(context_token).get("mode")
                        if control not in ("wait", "finished", "sealed"):
                            cleaned = re.sub(r"<thought>.*?</thought>", "", str(raw_direct or ""), flags=re.S).strip()
                            if ctx and not idle_event and not memory_maintenance and cleaned and cleaned != "[静默]":
                                self.broker.reply(
                                    context_token,
                                    [cleaned],
                                    request_key="direct:" + (ctx.message_id or uuid.uuid4().hex[:8]),
                                    finish=True,
                                )
                            else:
                                self.broker.finish_turn(context_token)
                        maintenance_done = self.broker.reply_control(context_token).get("mode") == "finished"
                        break
                    await self._chat_with_delivery(session_key, next_prompt, ctx=ctx, system_prompt=rules,
                        memory_manifest=memory_manifest, natural_message=bool(ctx and message_event is not None), **options)
                    if not (ctx or idle_event):
                        break
                    control = self.broker.reply_control(context_token).get("mode")
                    if control in ("wait", "finished", "sealed"):
                        maintenance_done = control == "finished"
                        break
                    if not generation_is_current(client.ai, session_key, generation):
                        raise SessionInvalidatedError("主会话已重置，停止旧轮维护。")
                    if ctx:
                        ctx.check_current()
                    if continuation == 3:
                        raise RuntimeError("主代理连续结束模型输出但未执行 finish；保留已提交回复及未完成整理。")
                    next_prompt = json.dumps({"type": "turn_continuation", "console_context_file": context_file,
                        "state": self.broker.reply_control(context_token).get("mode", "open"),
                        "next_action": "finish"}, ensure_ascii=False, separators=(",", ":"))
                if maintenance_done and maintenance:
                    reviewed = self.identity.reviewed(identity_owner, identity_scope)
                    self.identity.acknowledge(identity_owner, identity_scope,
                        [item["archive_id"] for item in maintenance if item["archive_id"] in reviewed])
            except BaseException as error:
                recoverable = ctx and isinstance(error, Exception) and not isinstance(error, SessionInvalidatedError)
                committed = recoverable and self.broker.seal_messages(
                    context_token, cancel=True, preserve_committed=True) is None
                if committed:
                    # The CLI transaction is the send decision. A missing final
                    # or late model error cannot undo a successful submission.
                    logger.warning("[%s] CLI 回复已提交，忽略随后模型结束错误: %s", session_key, type(error).__name__)
                else:
                    if ctx:
                        self.broker.seal_messages(context_token, cancel=True)
                    if (ctx and not ctx.proactive_event and isinstance(error, AgentServiceError)
                            and generation_is_current(client.ai, session_key, generation)):
                        remember_turn_state(state, "previous_turn_failure", ctx.scope,
                            {"source_message_id": ctx.message_id, "code": error.code, "reason": error.user_message})
                        remember_turn_state(state, "last_delivery", ctx.scope,
                            {"source_message_id": ctx.message_id, "state": "failed", "code": error.code})
                        client.ai._save_sessions()
                    if isinstance(error, ContentBlockedError) and generation_is_current(client.ai, session_key, generation):
                        # Consume this input batch so the next message does not
                        # automatically resubmit it as unseen_messages.
                        state.update(last_event=time.time(), last_should_reply=False,
                            buffer_seen=[row.get("event_id") for row in rows])
                        remember_turn_state(state, "last_delivery", ctx.scope if ctx else activity_scope,
                            {"source_message_id": ctx.message_id if ctx else "",
                             "state": "blocked", "code": ContentBlockedError.code})
                        if ctx and ctx.is_group and route["shared"]:
                            state.setdefault("buffer_seen_by_scope", {})[ctx.scope] = state["buffer_seen"]
                        client.ai._save_sessions()
                    raise
            finally:
                if saved_session_model is not None and hasattr(session, "model"):
                    session.model = saved_session_model
                if saved_session_effort is not _effort_unset and hasattr(session, "effort"):
                    session.effort = saved_session_effort
                if saved_dsh_effort is not None and hasattr(getattr(client.ai, "dsh", None), "reasoning_effort"):
                    client.ai.dsh.reasoning_effort = saved_dsh_effort
                if idle_event:
                    # A finished or interrupted personal turn cannot be reused
                    # later as a standing grant to start another browser.
                    self.broker.seal_messages(context_token)
            if not generation_is_current(client.ai, session_key, generation):
                if ctx and active:
                    active.rebatch_requested = False
                if ctx:
                    self.broker.seal_messages(context_token, cancel=True)
                raise SessionInvalidatedError("主会话已重置，忽略旧结果。")
            if ctx:
                from persona_isolation import session_is_active
                if not session_is_active(client, session_key):
                    if active:
                        active.rebatch_requested = False
                    self.broker.seal_messages(context_token, cancel=True)
                    raise SessionInvalidatedError("当前人设已切换，旧人设回复不再发送。")
            try:
                if ctx:
                    ctx.check_current()
                if check_current:
                    check_current()
            except BaseException:
                if ctx:
                    self.broker.seal_messages(context_token, cancel=True)
                raise
            # Model final text is an internal completion, never a send request.
            decision = plain_reply("", client.app_config.bot.max_reply_length)
            if activity_review:
                decision = plain_reply("", client.app_config.bot.max_reply_length)
            idle_wait = idle_event and self.broker.reply_control(context_token).get("mode") == "wait"
            if idle_wait:
                decision = plain_reply("", client.app_config.bot.max_reply_length)
            if idle_event and self_activity:
                state["self_activity_wait_count"] = (
                    min(SELF_ACTIVITY_WAIT_LIMIT, state.get("self_activity_wait_count", 0) + 1)
                    if idle_wait else 0)
                if state["self_activity_wait_count"] == SELF_ACTIVITY_WAIT_LIMIT:
                    logger.info("[%s] 连续 %d 次 wait，暂停空闲自由活动提醒，等待新聊天消息。",
                                session_key, SELF_ACTIVITY_WAIT_LIMIT)
            if ctx:
                control = self.broker.reply_control(context_token)
                superseded = ctx.is_group and ctx.reply_supersedable and client._chat_turns.superseded(ctx.scope, ctx.message_id, ctx.sender_id)
                ctx.cli_messages = self.broker.seal_messages(
                    context_token, cancel=control.get("mode") == "wait" or superseded)
                decision.messages = [{"text": item["text"], "action": "none"} for item in ctx.cli_messages]
                decision.reply_text = "\n\n".join(item["text"] for item in ctx.cli_messages)
                decision.should_reply = bool(ctx.cli_messages or ctx.cli_sent_texts or ctx.cli_streamed)
                decision.reason = ("直出回复已提交" if direct_llm else "CLI 已提交发送") if decision.should_reply else "未提交 CLI 发送命令"
                if control.get("mode") == "wait" or superseded:
                    ctx.cli_messages = []
                    decision.should_reply, decision.reply_text, decision.messages = False, "", []
                    decision.reason = "同一发言人已有补充，等待合并后的消息" if superseded else "等待对方说完或下一条消息"
                if not ctx.cli_streamed or ctx.cli_messages:
                    remember_turn_state(state, "last_delivery", ctx.scope,
                        {"source_message_id": ctx.message_id,
                         "state": "suppressed" if not decision.should_reply else "prepared", "reason": decision.reason})
                logger.info("[%s] 来源 %s: %s，agent 等待 %.2f 秒%s", session_key, ctx.message_id,
                    "正文准备发送" if decision.should_reply else "本轮不发送", time.monotonic() - started,
                    "；" + decision.reason if decision.reason else "")
            state.update(conversation_id=session.conversation_id, rules_hash=fingerprint,
                protocol_hash=protocol_hash, persona_hash=persona_hash, persona_base_hash=persona_base_hash,
                behavior_hash=behavior_hash, growth_revision=growth["revision"],
                companion_hash=personal_hash,
                last_event=time.time(), last_should_reply=decision.should_reply,
                rules_file=str(path))
            if ctx or memory_maintenance or self_activity or agent_event:
                state["address_hash"] = address_hash
                state["memory_index_hash"] = memory_index_hash
            if ctx and ctx.is_group:
                state["buffer_seen"] = [row.get("event_id") for row in rows]
                if route["shared"]:
                    state.setdefault("buffer_seen_by_scope", {})[ctx.scope] = state["buffer_seen"]
            if ctx and not ctx.proactive_event and previous_failure:
                state.get("previous_turn_failure_by_scope", {}).pop(ctx.scope, None)
                if previous_failure == state.get("previous_turn_failure"):
                    state.pop("previous_turn_failure", None)
            if feedback_signature is not None:
                state["activity_feedback_seen"] = feedback_signature
            client.ai._save_sessions()
            self.agents.mailbox.acknowledge(agent_mail)
            self.start()
            await self.poll()
            return reply_json(decision)


"""Bidirectional Web <-> Agent interconnection gateway with adaptive model routing.

Direction 1 (Web -> Agent):
- Executes authorized local console CLI actions, built-in tools (memory/search/bili/status/
  stickers/voice), and companion Agent backend tasks (`antigravity` / `deepseek_harness` /
  `ActorRuntime`) when the main chat backend is Gemini Web.
- Uses `model_routing.select_model_route` so simple tool/agent calls use cheap models and
  low thinking effort, escalating to high-tier models only when stuck or after failures.

Direction 2 (Agent -> Web):
- Exposes Gemini Web's unique capabilities (`image_gen`, `image_edit`/图生图, `audio_gen`/制作音乐,
  `video_gen`, `web_search`/快捷网搜, `deep_research`, `canvas`, `task`, `chat`) as a unified
  command interface callable from the Agent / console CLI, preserving per-channel conversation
  URLs and supporting attachment uploads.
"""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
import re
from typing import Any, Dict, List, Optional

from model_routing import resolve_backend_model, select_model_route

logger = logging.getLogger("WebAgentInterconnect")

WEB_CAPABILITIES: Dict[str, Dict[str, str]] = {
    "image_gen": {"web_tool": "image", "web_mode": "chat", "channel": "media:image", "label": "制作图片"},
    "image_edit": {"web_tool": "image", "web_mode": "chat", "channel": "media:image", "label": "图生图"},
    "audio_gen": {"web_tool": "music", "web_mode": "chat", "channel": "media:audio", "label": "制作音乐"},
    "music_gen": {"web_tool": "music", "web_mode": "chat", "channel": "media:audio", "label": "制作音乐"},
    "video_gen": {"web_tool": "video", "web_mode": "chat", "channel": "media:video", "label": "制作视频"},
    "web_search": {"web_tool": "search", "web_mode": "chat", "channel": "media:search", "label": "快捷网搜"},
    "deep_research": {"web_tool": "deep_research", "web_mode": "task", "channel": "task:research", "label": "Deep Research"},
    "canvas": {"web_tool": "canvas", "web_mode": "chat", "channel": "media:canvas", "label": "Canvas"},
    "task": {"web_tool": "", "web_mode": "task", "channel": "task", "label": "网页长任务"},
    "chat": {"web_tool": "", "web_mode": "chat", "channel": "chat", "label": "网页对话"},
}

SAFE_WEB_CLI_ACTIONS = {"status", "tasks", "stickers", "voice", "search", "command", "inbox", "messages", "context", "agents"}


def normalize_web_capability(name: str) -> Dict[str, str]:
    key = str(name or "chat").strip().lower().replace("-", "_")
    aliases = {
        "image": "image_gen",
        "img2img": "image_edit",
        "图生图": "image_edit",
        "生图": "image_gen",
        "制图": "image_gen",
        "audio": "audio_gen",
        "music": "audio_gen",
        "音频": "audio_gen",
        "音乐": "audio_gen",
        "video": "video_gen",
        "视频": "video_gen",
        "search": "web_search",
        "网搜": "web_search",
        "搜索": "web_search",
        "research": "deep_research",
    }
    canonical = aliases.get(key, key)
    if canonical not in WEB_CAPABILITIES:
        raise ValueError(f"不支持的网页端能力：{name}；可选：{', '.join(sorted(WEB_CAPABILITIES))}")
    return {"capability": canonical, **WEB_CAPABILITIES[canonical]}


def _check_work_permission(client, target: dict, requester: str, sender_role: str, work_kind: str) -> None:
    from console_tools.work_permissions import authorize_work, current_work_context
    wctx = current_work_context(client.app_config.bot, {
        "conversation_id": target["conversation_id"],
        "is_group": target["is_group"],
        "sender_id": requester,
        "sender_role": sender_role,
    })
    authorize_work(work_kind, wctx)


def _ensure_web_console_token(webchat, turn: dict, sender_role: str = "") -> str:
    coordinator = getattr(webchat, "coordinator", None)
    broker = getattr(coordinator, "broker", None)
    if broker is None:
        return ""
    ctx = webchat.contexts.get((turn["scope"], turn["source_id"]))
    token = getattr(ctx, "console_token", "") if ctx is not None else ""
    if token:
        return token
    try:
        from pathlib import Path
        from runtime_control import session_generation
        target = turn.get("target") or {}
        gen = session_generation(webchat.client.ai, turn["session_key"])
        payload = {
            "namespace": coordinator.namespace,
            "scope": turn["scope"],
            "session_key": turn["session_key"],
            "generation": gen,
            "conversation_id": str(target.get("conversation_id", "")),
            "is_group": bool(target.get("is_group", False)),
            "sender_id": str(turn.get("requester", "")),
            "sender_role": sender_role,
            "source_message_id": str(turn.get("source_id", "")),
            "main_agent": True,
            "turn_managed": True,
            "is_master": webchat.client.app_config.bot.is_master(
                str(target.get("conversation_id", "")) if target.get("is_group") else "",
                str(turn.get("requester", "")),
            ),
            "work_permissions": webchat.client.app_config.bot.get_work_permissions(
                str(target.get("conversation_id", "")) if target.get("is_group") else ""
            ).model_dump(),
        }
        ctx_dir = coordinator.directory(turn["session_key"]) / ".web_contexts"
        ctx_path = broker.issue_context(payload, ctx_dir)
        token = json.loads(Path(ctx_path).read_text(encoding="utf-8"))["token"]
        if ctx is not None:
            ctx.console_token = token
        return token
    except Exception as exc:
        logger.debug("Unable to mint console token for web subagent: %s", exc)
        return ""


async def _run_console_subagent(webchat, turn: dict, query: str, sender_role: str = "", *, params: Optional[dict] = None) -> Optional[Dict[str, Any]]:
    """Try spawning or messaging a persistent console SubagentRuntime worker directly."""
    coordinator = getattr(webchat, "coordinator", None)
    broker = getattr(coordinator, "broker", None)
    subagents = getattr(coordinator, "agents", None)
    if broker is None or subagents is None:
        return None
    token = _ensure_web_console_token(webchat, turn, sender_role)
    if not token:
        return None
    from agent_mailbox import AgentMailbox
    mailbox = getattr(subagents, "mailbox", None) or AgentMailbox(broker)
    params = params or {}
    agent_name = str(params.get("name") or f"web-{str(turn.get('turn_id', 'task'))[:8]}").strip()
    cfg_model = getattr(getattr(webchat.client.app_config, "antigravity", None), "subagent_model", "gemini-4-hydrogen")
    model = str(params.get("model") or cfg_model or "gemini-4-hydrogen").strip()
    res = mailbox.operate(
        token,
        "create",
        name=agent_name,
        task_type=str(params.get("task_type") or "task"),
        instructions=str(params.get("instructions") or "完成网页主会话委派的本地任务并返回清晰结果。"),
        text=query[:4000],
        request_key=str(params.get("request_key") or f"websub:{turn.get('turn_id', '')}:{turn.get('tool_rounds', 0)}"),
        spawn_new=bool(params.get("spawn_new", False)),
        model=model,
    )
    return {
        "tool": "subagent",
        "backend": "subagent_runtime",
        "queued": True,
        "model": model,
        "result": res,
    }


async def _run_companion_agent(webchat, turn: dict, query: str) -> Dict[str, Any]:
    """Run a task on the configured companion Agent backend with tiered model routing."""
    client = webchat.client
    app_cfg = client.app_config
    agent_backend = getattr(app_cfg.model_backend, "agent_backend", "disabled")
    routing_cfg = getattr(app_cfg, "model_routing", None)
    failures = int(turn.get("agent_failures", 0) or 0)
    decision = select_model_route(
        routing_cfg,
        task_kind="agent_delegation",
        text=query,
        failure_count=failures,
        has_tools=True,
    )
    resolved_model, resolved_effort = resolve_backend_model(agent_backend, decision, app_cfg)

    if agent_backend in ("antigravity", "agy_cli", "deepseek_harness"):
        companion = getattr(webchat, "_companion_ai", None)
        if companion is None or getattr(webchat, "_companion_backend", "") != agent_backend:
            temp_cfg = app_cfg.model_copy(deep=True)
            temp_cfg.model_backend.backend = agent_backend
            if agent_backend == "deepseek_harness":
                temp_cfg.deepseek_harness.model = resolved_model
                temp_cfg.deepseek_harness.reasoning_effort = resolved_effort
            elif agent_backend == "agy_cli":
                temp_cfg.agy_cli.model = resolved_model
                temp_cfg.agy_cli.effort = resolved_effort
            else:
                temp_cfg.antigravity.default_model = getattr(app_cfg.antigravity, "subagent_model", "") or "gemini-4-hydrogen"
            from model_backend import create_ai_client
            companion = create_ai_client(
                temp_cfg,
                system_prompt="你是 QQBot 的本地执行代理，负责完成网页端无法直接执行的本地检索、代码分析、命令规划与数据处理，输出简洁准确的结果。",
                sessions_file="data/webchat_companion_sessions.json",
                account_key=webchat.coordinator.namespace,
            )
            webchat._companion_ai = companion
            webchat._companion_backend = agent_backend

        session_key = f"web_bridge:{turn['scope']}"
        last_error = None
        for attempt in range(2):
            route = select_model_route(
                routing_cfg,
                task_kind="agent_delegation",
                text=query,
                failure_count=failures + attempt,
                stuck=(attempt > 0),
                has_tools=True,
            )
            model_name, effort = resolve_backend_model(agent_backend, route, app_cfg)
            if hasattr(companion, "set_session_model"):
                try:
                    companion.set_session_model(session_key, model_name)
                except Exception as exc:
                    logger.debug("Companion set_session_model(%s) skipped: %s", model_name, exc)
            if agent_backend == "deepseek_harness" and hasattr(companion, "dsh"):
                companion.dsh.reasoning_effort = effort
            elif agent_backend == "agy_cli" and hasattr(companion, "set_session_effort"):
                companion.set_session_effort(session_key, effort)
            try:
                chat_kwargs: Dict[str, Any] = {"raise_on_error": True}
                if agent_backend == "agy_cli":
                    from providers.agy_cli import is_group_session_key
                    chat_kwargs["is_group"] = is_group_session_key(str(turn.get("scope", "")))
                answer = await asyncio.wait_for(
                    companion.chat(session_key, query, **chat_kwargs),
                    timeout=180.0,
                )
                return {
                    "tool": "agent",
                    "backend": agent_backend,
                    "tier": route.tier,
                    "model": model_name,
                    "thinking": route.thinking,
                    "escalated": route.escalated,
                    "result": str(answer or "").strip()[:3500],
                }
            except Exception as exc:
                last_error = exc
                logger.warning("Companion agent attempt %d (%s/%s) failed: %s", attempt + 1, route.tier, model_name, exc)
        raise RuntimeError(f"本地 Agent 代理执行失败：{last_error}")

    # Fallback: enqueue into ActorStore when agent runtime is enabled.
    actor_cfg = app_cfg.agent
    if not getattr(actor_cfg, "enabled", False):
        raise PermissionError("本地 Agent 后端未配置（请在模型服务中设置伴生 Agent 后端或启用本地 Actor）。")
    actors_map = actor_cfg.actors if isinstance(getattr(actor_cfg, "actors", None), dict) else {}
    actors = [
        aid for aid, spec in actors_map.items()
        if (spec.get("enabled", True) if isinstance(spec, dict) else getattr(spec, "enabled", True))
    ]
    if not actors:
        return {"tool": "actor", "queued": False, "error": "未配置已启用的本地 Actor。"}
    actor_id = actors[0]
    from agent_core.store import ActorStore
    db_path = (
        actor_cfg.database_path
        or str(Path(app_cfg.bot.runtime_database_path).resolve().parent / "actors.sqlite3")
    )
    store = ActorStore(db_path)
    event_id = store.ingest(
        actor_id,
        account_id=f"webchat:{webchat.coordinator.namespace}",
        kind="webchat_delegation",
        data={
            "sender": f"webchat:{turn['scope']}",
            "subject": f"网页委派({turn['source_id']})",
            "body": query[:4000],
            "turn_id": turn["turn_id"],
            "scope": turn["scope"],
            "requester": turn["requester"],
        },
        source_id=f"{turn['turn_id']}:{turn.get('tool_rounds', 0)}",
        scope=str(turn["scope"]),
        visibility="private",
    )
    return {
        "tool": "actor",
        "queued": True,
        "actor_id": actor_id,
        "event_id": event_id,
        "tier": decision.tier,
        "model": resolved_model,
        "thinking": decision.thinking,
    }


async def _run_cli_bridge(webchat, turn: dict, command_name: str, raw_params: Any, sender_role: str) -> Dict[str, Any]:
    """Execute an authorized console_tools CLI command on behalf of a WebChat turn."""
    cmd = str(command_name or "").strip().lower()
    if cmd not in SAFE_WEB_CLI_ACTIONS:
        raise PermissionError(f"网页端 CLI 桥接暂不支持子命令：{cmd}")
    target = turn["target"]
    if cmd in ("search",):
        _check_work_permission(webchat.client, target, turn["requester"], sender_role, "search")
    elif cmd in ("command",):
        _check_work_permission(webchat.client, target, turn["requester"], sender_role, "task")

    params: Dict[str, Any] = {}
    if isinstance(raw_params, dict):
        params = dict(raw_params)
    elif isinstance(raw_params, str) and raw_params.strip():
        text = raw_params.strip()
        if text.startswith("{"):
            try:
                loaded = json.loads(text)
                if isinstance(loaded, dict):
                    params = loaded
            except json.JSONDecodeError:
                params = {"query": text, "text": text}
        else:
            params = {"query": text, "text": text}

    if cmd == "status":
        from voice_live import current_voice
        from voice_service import voice_context
        vc = voice_context(current_voice(webchat.client))
        wcfg = webchat.client.app_config.webchat
        return {
            "tool": "cli",
            "command": "status",
            "result": json.dumps({
                "scope": turn["scope"],
                "protocol_mode": wcfg.protocol_mode,
                "web_skill": wcfg.web_skill_name if wcfg.web_skill_enabled else "",
                "voice_enabled": bool(vc.get("enabled")),
                "voice_language": vc.get("language", "ja"),
                "voice_emotions": vc.get("emotions", []),
            }, ensure_ascii=False),
        }
    if cmd == "voice":
        from voice_live import current_voice
        from voice_service import voice_context
        return {"tool": "cli", "command": "voice", "result": voice_context(current_voice(webchat.client))}
    if cmd == "search":
        query = str(params.get("query") or params.get("text") or "").strip()
        if not query:
            raise ValueError("cli search 需要提供查询词。")
        searcher = getattr(webchat.client, "web_searcher", None)
        if searcher is None:
            from web_search import MemeWebSearcher
            searcher = MemeWebSearcher()
        async with asyncio.timeout(25):
            found = await searcher.search_general(query, timeout=20.0)
        summary = (
            found.get("summary") or found.get("title") or json.dumps(found, ensure_ascii=False)
            if isinstance(found, dict)
            else str(found or "未检索到公开结果。")
        )
        return {"tool": "cli", "command": "search", "query": query, "result": str(summary)[:2500]}
    if cmd == "stickers":
        query = str(params.get("query") or params.get("text") or "").strip()
        broker = getattr(webchat.coordinator, "broker", None)
        if broker is None:
            return {"tool": "cli", "command": "stickers", "results": []}
        from sticker_library import StickerLibrary
        lib = StickerLibrary(webchat.client.app_config.stickers)
        items = lib.search(query, limit=int(params.get("limit", 8) or 8))
        return {"tool": "cli", "command": "stickers", "results": items}
    if cmd == "tasks":
        broker = getattr(webchat.coordinator, "broker", None)
        if broker is None:
            return {"tool": "cli", "command": "tasks", "results": []}
        rows = [r for r in broker.active(webchat.coordinator.namespace) if r.get("scope") == turn["scope"]]
        return {"tool": "cli", "command": "tasks", "results": [{"id": r["id"], "state": r["state"], "kind": r.get("kind", "")} for r in rows[:10]]}
    if cmd == "messages":
        broker = getattr(webchat.coordinator, "broker", None)
        if broker is None:
            return {"tool": "cli", "command": "messages", "messages": []}
        limit = max(1, min(100, int(params.get("limit", 20) or 20)))
        return {"tool": "cli", "command": "messages", "messages": broker.messages_for_scope(webchat.coordinator.namespace, turn["scope"], limit)}
    if cmd == "context":
        broker = getattr(webchat.coordinator, "broker", None)
        limit = max(1, min(100, int(params.get("limit", 20) or 20)))
        msgs = broker.messages_for_scope(webchat.coordinator.namespace, turn["scope"], limit) if broker else []
        return {"tool": "cli", "command": "context", "scope": turn["scope"], "messages": msgs}
    if cmd == "inbox":
        broker = getattr(webchat.coordinator, "broker", None)
        if broker is None:
            return {"tool": "cli", "command": "inbox", "files": []}
        with broker.connect() as db:
            rows = db.execute(
                "SELECT id,source_message_id,sender_id,info,created FROM received_files "
                "WHERE namespace=? AND scope=? ORDER BY created DESC,id DESC LIMIT ?",
                (webchat.coordinator.namespace, turn["scope"], max(1, min(50, int(params.get("limit", 20) or 20)))),
            ).fetchall()
        return {"tool": "cli", "command": "inbox", "files": [{"id": r["id"], "source_message_id": r["source_message_id"], "sender_id": r["sender_id"], **json.loads(r["info"])} for r in rows]}
    if cmd == "agents":
        _check_work_permission(webchat.client, target, turn["requester"], sender_role, "task")
        op = str(params.get("operation") or params.get("op") or "create").strip().lower()
        q = str(params.get("text") or params.get("query") or "").strip()
        coordinator = getattr(webchat, "coordinator", None)
        broker = getattr(coordinator, "broker", None)
        subagents = getattr(coordinator, "agents", None)
        mailbox = getattr(subagents, "mailbox", None) if subagents is not None else None
        if op in ("create", "spawn", "run") and q:
            spawned = await _run_console_subagent(webchat, turn, q, sender_role, params=params)
            if spawned is not None:
                return {"tool": "cli", "command": "agents", **spawned}
            return await _run_companion_agent(webchat, turn, q)
        if mailbox is not None and broker is not None:
            token = _ensure_web_console_token(webchat, turn, sender_role)
            if token and op in ("list", "read", "status", "send", "stop", "start", "close"):
                op_kwargs = {k: params[k] for k in ("agent_id", "name", "text", "after", "limit", "message_id", "offset", "max_chars", "direction", "latest", "include_staged", "model", "wait_seconds") if k in params}
                if op == "send" and q and "text" not in op_kwargs:
                    op_kwargs["text"] = q
                res = mailbox.operate(token, op, **op_kwargs)
                return {"tool": "cli", "command": "agents", "operation": op, "result": res}
        if subagents is not None and hasattr(subagents, "mailbox"):
            items = [subagents.mailbox._public(a) for a in subagents.mailbox.all(coordinator.namespace) if a.get("session_key") == turn["session_key"] or a.get("scope") == turn["scope"]]
            return {"tool": "cli", "command": "agents", "results": items[:12]}
        return {"tool": "cli", "command": "agents", "results": []}
    if cmd == "command":
        text = str(params.get("text") or params.get("query") or "").strip()
        if not text:
            raise ValueError("cli command 需要提供命令文本。")
        ctx = webchat.contexts.get((turn["scope"], turn["source_id"]))
        if ctx is None:
            raise RuntimeError("当前会话上下文不可用，无法执行控制台命令。")
        from console_tools.chat_commands import execute_control, parse_command
        parsed_cmd = parse_command(text, natural=False, is_group=target["is_group"])
        if parsed_cmd is None:
            raise ValueError("未识别到有效的斜杠命令。")
        req = {"id": f"webcli:{turn['turn_id']}", "kind": parsed_cmd.name, "description": parsed_cmd.argument}
        meta = {"sender_role": sender_role, "session_key": turn["session_key"]}
        out = execute_control(webchat.coordinator, req, ctx, meta)
        return {"tool": "cli", "command": "command", "result": str(out)[:2500]}
    return {"tool": "cli", "command": cmd, "result": "ok"}


async def execute_web_to_agent_command(webchat, turn: dict, action_name: str, args: dict) -> Dict[str, Any]:
    """Unified Web -> Agent/CLI gateway called from QQWebChat.run_agent_tool."""
    if not webchat.validate(turn):
        raise PermissionError("来源上下文已失效，无法执行本地工具。")
    wcfg = webchat.client.app_config.webchat
    if not getattr(wcfg, "allow_agent_delegation", True):
        raise PermissionError("当前未启用网页端本地工具委派。")

    ctx = webchat.contexts.get((turn["scope"], turn["source_id"]))
    sender_role = getattr(ctx, "sender_role", "")
    target = turn["target"]
    whitelist = {str(x).strip().lower() for x in (getattr(wcfg, "agent_tool_whitelist", []) or [])}

    if action_name == "cli.run":
        if "cli" not in whitelist and "agent" not in whitelist:
            raise PermissionError("工具 cli 不在网页端白名单中。")
        return await _run_cli_bridge(webchat, turn, args.get("command", ""), args.get("params", ""), sender_role)

    raw_tool = str(args.get("tool", "")).strip().lower()
    _tool_aliases = {
        "subagent": "subagent",
        "sub_agent": "subagent",
        "sub-agent": "subagent",
        "worker": "subagent",
        "子代理": "subagent",
        "代理": "agent",
    }
    tool_name = _tool_aliases.get(raw_tool, raw_tool)
    query = str(args.get("query", "")).strip()
    allowed = tool_name in whitelist or (tool_name == "subagent" and bool(whitelist & {"agent", "actor", "subagent"}))
    if not allowed:
        raise PermissionError(f"工具 {tool_name} 不在网页端白名单中。")

    if tool_name in ("memory", "recall"):
        snippets = webchat.memory_query(turn, query or turn.get("text", ""))
        return {"tool": "memory", "query": query, "results": snippets}
    if tool_name == "status":
        from voice_live import current_voice
        from voice_service import voice_context
        vc = voice_context(current_voice(webchat.client))
        return {
            "tool": "status",
            "scope": turn["scope"],
            "voice_enabled": bool(vc.get("enabled")),
            "voice_language": vc.get("language", "ja"),
            "voice_character": vc.get("character", ""),
            "voice_emotions": vc.get("emotions", []),
            "protocol_mode": getattr(wcfg, "protocol_mode", "legacy"),
            "web_skill": getattr(wcfg, "web_skill_name", "") if getattr(wcfg, "web_skill_enabled", False) else "",
        }
    if tool_name == "cli":
        cmd, _, rest = query.partition(" ")
        return await _run_cli_bridge(webchat, turn, cmd, rest.strip(), sender_role)
    if tool_name == "bili":
        _check_work_permission(webchat.client, target, turn["requester"], sender_role, "search")
        if not webchat.client.app_config.bilibili.enabled:
            raise PermissionError("B 站模块未启用。")
        bvid_match = re.search(r"\bBV[0-9A-Za-z]{10}\b", query)
        if not bvid_match:
            raise ValueError("bili 工具需要提供有效 BV 号。")
        from bilibili_adapter import BilibiliAdapter
        class PublicAdapter(BilibiliAdapter):
            def credential(self, *, required=True):
                from bilibili_api import Credential
                return Credential()
        async with asyncio.timeout(20):
            info = await PublicAdapter("").video_info(bvid_match.group())
        return {"tool": "bili", "bvid": bvid_match.group(), "info": info}
    if tool_name == "search":
        _check_work_permission(webchat.client, target, turn["requester"], sender_role, "search")
        if not query:
            raise ValueError("search 工具需要提供查询词。")
        searcher = getattr(webchat.client, "web_searcher", None)
        if searcher is None:
            from web_search import MemeWebSearcher
            searcher = MemeWebSearcher()
        async with asyncio.timeout(25):
            found = await searcher.search_general(query, timeout=20.0)
        if not found:
            return {"tool": "search", "query": query, "result": "未检索到相关公开结果。"}
        if isinstance(found, dict):
            summary = found.get("summary") or found.get("title") or json.dumps(found, ensure_ascii=False)
            return {"tool": "search", "query": query, "result": str(summary)[:2500], "source": str(found.get("source", ""))}
        return {"tool": "search", "query": query, "result": str(found)[:2500]}
    if tool_name in ("subagent", "actor", "agent", "delegate"):
        _check_work_permission(webchat.client, target, turn["requester"], sender_role, "task")
        if not query:
            raise ValueError("subagent/agent/actor 工具需要提供明确的任务指令。")
        if tool_name == "subagent":
            spawned = await _run_console_subagent(webchat, turn, query, sender_role)
            if spawned is not None:
                return spawned
        try:
            return await _run_companion_agent(webchat, turn, query)
        except PermissionError:
            # Fallback to console SubagentRuntime when companion agent_backend is disabled.
            spawned = await _run_console_subagent(webchat, turn, query, sender_role)
            if spawned is not None:
                return spawned
            raise
    raise ValueError(f"暂不支持的本地工具：{tool_name}")


async def execute_agent_to_web_task(
    coordinator,
    ctx,
    *,
    capability: str = "chat",
    prompt: str = "",
    attachments: Optional[List[Dict[str, str]]] = None,
    conversation_url: str = "",
    reuse_channel: bool = True,
    check=None,
    queue_timeout: float = 45.0,
    timeout: float = 0.0,
) -> Dict[str, Any]:
    """Agent -> Web gateway: invoke Gemini Web special tools (image_edit/audio_gen/web_search/task)."""
    spec = normalize_web_capability(capability)
    text = str(prompt or "").strip()
    if not text:
        raise ValueError("web-task 需要提供明确的任务提示词。")
    webchat = getattr(coordinator, "webchat", None)
    if webchat is None:
        ensure = getattr(coordinator, "_ensure_webchat", None)
        if callable(ensure):
            webchat = ensure(for_oracle=True)
    if webchat is None:
        client = getattr(coordinator, "client", None)
        cfg = getattr(client, "app_config", None)
        backend = getattr(getattr(cfg, "model_backend", None), "backend", "")
        oracle_on = bool(getattr(getattr(cfg, "webchat", None), "allow_agent_web_oracle", False))
        if backend != "web_gemini_manual" and not oracle_on:
            raise PermissionError(
                "尚未启用 Agent 调用网页端能力。请在 config.yaml 中设置 "
                "webchat.allow_agent_web_oracle: true（或切换 model_backend.backend 为 web_gemini_manual）后重试。"
            )
        raise RuntimeError("当前未初始化 Gemini 网页桥接服务，无法调用网页端能力。请检查 Studio 与网页锁状态。")
    guard = check if callable(check) else getattr(ctx, "guard", lambda: True)
    session_key = getattr(ctx, "ai_session_key", "") or f"web_oracle:{ctx.scope}"
    return await webchat.web_oracle(
        session_key,
        text,
        ctx=ctx,
        check=guard,
        web_tool=spec["web_tool"],
        web_mode=spec["web_mode"],
        channel=spec["channel"] if reuse_channel else "",
        conversation_url=conversation_url,
        attachments=attachments or [],
        return_details=True,
        queue_timeout=queue_timeout,
        timeout=timeout,
    )

"""Comprehensive verification suite for the 2026-11-20 Web Gemini Architecture Evolution & Voice Interface Fixes."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from config import AppConfig, WebChatConfig
from console_tools.broker import ConsoleBroker
from console_tools.rpc_server import ConsoleRpcServer
from group_memory import GroupMemoryManager
from model_backend import create_ai_client
from persona_manager import PersonaManager, PersonaPreset
from voice_emotions import resolve_emotion_label
from voice_engine import _diagnose_log_tail, validate_engine_environment
from voice_service import VoiceService
from web_gemini_agent.manual import WebChatRuntime
from web_gemini_agent.tag_parser import (
    detect_incomplete_tail,
    export_plugin_tag_rules,
    parse_web_reply,
)
from webchat_integration import LocalSessionClient, build_gem_instructions, preview_webchat_prompt


SRC_DIR = Path(__file__).resolve().parent


# ---------------------------------------------------------------------------
# Module 2: Dual-Protocol Stealth Tag Parser, Concise Voice & Prompts
# ---------------------------------------------------------------------------

def test_stealth_tag_parser_compact_natural_custom_and_safety():
    # Zero-tag plain reply
    plain = parse_web_reply("今天天气真不错呀～")
    assert plain.clean_text == "今天天气真不错呀～" and plain.action is None and not plain.errors

    # Normal brackets inside chat must NOT be treated as protocol tags
    normal = parse_web_reply("哈哈 [偷笑] 昨天看到【公告】说周末放假！")
    assert normal.clean_text == "哈哈 [偷笑] 昨天看到【公告】说周末放假！" and normal.action is None

    # Compact concise voice tag (>85% shorter than legacy JSON)
    legacy_voice = '[[QQBOT:1 {"action":"reply.voice","args":{"emotion":"开心"}}]]'
    compact_voice = "[v:开心]"
    assert 1 - len(compact_voice) / len(legacy_voice) >= 0.85

    v1 = parse_web_reply("早安呀！[v:开心]")
    assert v1.clean_text == "早安呀！"
    assert v1.action == {"action": "reply.voice", "args": {"emotion": "开心"}}

    v2 = parse_web_reply("早上好 [v:自然|おはよう！]。")
    assert v2.clean_text == "早上好"
    assert v2.action == {"action": "reply.voice", "args": {"emotion": "自然", "spoken_text": "おはよう！"}}

    # Compact skip / task / agent / memory / bili
    assert parse_web_reply("[静默]").action == {"action": "reply.skip", "args": {}}
    t1 = parse_web_reply("我来查一下 [t:Rust生态|对比 Tokio 与 smol]")
    assert t1.clean_text == "我来查一下"
    assert t1.action == {"action": "task.run", "args": {"title": "Rust生态", "instruction": "对比 Tokio 与 smol"}}
    assert parse_web_reply("[t:总结今日新闻]").action == {"action": "task.run", "args": {"instruction": "总结今日新闻"}}
    assert parse_web_reply("[a:memory|Rust]").action == {"action": "agent.run", "args": {"tool": "memory", "query": "Rust"}}
    assert parse_web_reply("[m:昨天的计划]").action == {"action": "memory.query", "args": {"query": "昨天的计划"}}
    assert parse_web_reply("[b:BV1Ab411c7xY]").action == {"action": "bili.lookup", "args": {"bvid": "BV1Ab411c7xY"}}

    # Natural camouflage profile
    assert parse_web_reply("（略）").action == {"action": "reply.skip", "args": {}}
    assert parse_web_reply("【略】").action == {"action": "reply.skip", "args": {}}
    nat_v = parse_web_reply("好呀 【语·开心｜やったー！】")
    assert nat_v.clean_text == "好呀"
    assert nat_v.action == {"action": "reply.voice", "args": {"emotion": "开心", "spoken_text": "やったー！"}}
    assert parse_web_reply("【查·日报｜整理今天工作】").action == {
        "action": "task.run", "args": {"title": "日报", "instruction": "整理今天工作"}
    }
    assert parse_web_reply("【忆·咖啡偏好】").action == {"action": "memory.query", "args": {"query": "咖啡偏好"}}

    # Custom profile (rejects QQBOT injection inside custom config)
    custom = {"open": "‹", "close": "›", "sep": "::", "voice": "vo:", "skip": "noop"}
    cv = parse_web_reply("晚上好 ‹vo:happy::こんばんは›", profile="custom", custom_profile=custom)
    assert cv.clean_text == "晚上好"
    assert cv.action == {"action": "reply.voice", "args": {"emotion": "happy", "spoken_text": "こんばんは"}}

    # Safety: code blocks, blockquotes, inline backticks, mid-text/duplicate tags
    assert parse_web_reply("示例 `[v:开心]` 正文").action is None
    assert parse_web_reply("> [t:标题|不应该触发]").action is None
    assert parse_web_reply("```\n[a:memory|secret]\n```").action is None
    bad_mid = parse_web_reply("前面 [v:开心] 后面还有字")
    assert bad_mid.action is None and "multiple_or_nonfinal_tags" in bad_mid.errors and "[v:" not in bad_mid.clean_text
    bad_dup = parse_web_reply("正文 [v:开心] [m:词]")
    assert bad_dup.action is None and "multiple_or_nonfinal_tags" in bad_dup.errors

    # Streaming incomplete tail detection
    assert detect_incomplete_tail("你好呀 [v:开")
    assert detect_incomplete_tail("等一下 【查·标")
    assert not detect_incomplete_tail("你好呀 [v:开心]")
    assert not detect_incomplete_tail("普通文本 [哈哈]")


def test_stealth_prompt_removes_qqbot_and_turn_hash_and_compresses():
    wcfg = WebChatConfig(protocol_mode="compact", omit_turn_hash_in_prompt=True)
    bot_cfg = AppConfig().bot
    preset = PersonaPreset(id="p1", name="小雪", prompt="你是小雪，温柔活泼。")
    gem_inst = build_gem_instructions(preset, bot_cfg, wcfg)
    assert "QQBOT" not in gem_inst and "小雪" in gem_inst and "[v:" in gem_inst

    preview = preview_webchat_prompt("小雪", preset.prompt, bot_cfg, wcfg, bound=True, voice_emotions=["neutral", "happy"])
    assert not preview["contains_qqbot"]
    assert "0" * 32 not in preview["preview"]
    assert preview["saved_percent"] > 30.0
    assert "[v:" in preview["preview"]


# ---------------------------------------------------------------------------
# Module 1: FTS5 + CJK Bigram Memory Search, Memory Links & Soft Preset Binding
# ---------------------------------------------------------------------------

def test_structured_memory_fts5_graph_search_and_isolation(tmp_path):
    from bot_identity import IdentityStore

    store = IdentityStore(tmp_path / "identity.sqlite3")
    e1 = store.edit_event(
        "owner_a", "scope_1", "ev_rust", 0, "record", "src1",
        title="Rust 异步生态调研",
        summary="讨论了 Tokio 和 smol 的高并发性能差异",
        people=["u100"], tags=["rust", "web_gemini_task"], status="resolved",
    )
    store.edit_event(
        "owner_a", "scope_1", "ev_tea", 0, "record", "src2",
        title="下午茶偏好",
        summary="喜欢抹茶拿铁和草莓蛋糕",
        people=["u200"], tags=["food"], status="resolved",
    )
    # Isolated scope must never leak
    store.edit_event(
        "owner_a", "scope_other", "ev_secret", 0, "record", "src3",
        title="Rust 机密项目",
        summary="其他群的 Tokio 保密信息",
        people=["u100"], tags=["secret"], status="resolved",
    )
    store.link_memory("owner_a", "scope_1", "chat_turn", "turn_42", "event", e1["id"], "spawned_task", weight=2.0)

    # FTS5 hybrid search (Chinese + English)
    res = store.search_memory("owner_a", "scope_1", "异步生态 Tokio", user_id="u100", limit=5)
    assert len(res["events"]) == 1
    assert res["events"][0]["id"] == "ev_rust"
    assert res["events"][0]["score"] > 0
    assert any(link["relation"] == "spawned_task" for link in res["events"][0]["links"])

    # Adversarial FTS syntax characters must never raise OperationalError
    weird = store.search_memory("owner_a", "scope_1", 'Rust "AND" (NOT) * : ^ 抹茶', limit=5)
    assert isinstance(weird["events"], list) and len(weird["events"]) >= 1

    # Deleting an event cleans FTS5 index and links
    store.edit_event("owner_a", "scope_1", "ev_tea", 1, "forget", "src4", delete=True)
    after_del = store.search_memory("owner_a", "scope_1", "抹茶拿铁", limit=5)
    assert after_del["events"] == []


def test_soft_preset_binding_and_active_memory_query_and_debounce(tmp_path):
    cfg = WebChatConfig(
        protocol_mode="compact",
        soft_preset_binding=True,
        allow_active_memory_query=True,
        max_tool_rounds=3,
    )
    recalled_queries = []
    delivered = []

    async def deliver(turn, text, delivery_id):
        delivered.append(text)
        return {"status": "accepted", "message_id": "m-1"}

    def mem_query(turn, query):
        recalled_queries.append(query)
        return ["用户喜欢抹茶拿铁（2026-11-18）"]

    rt = WebChatRuntime(
        tmp_path / "rt.sqlite3", "onebot:acct1",
        validate=lambda t: True,
        deliver=deliver,
        memory_query=mem_query,
        config_provider=lambda: cfg,
    )
    try:
        # Turn 1 establishes binding with identity_version='id_v1' and style A
        t1 = rt.create_turn(
            scope="g:1", session_key="s1", generation=1, source_id="m1", requester="u1",
            account_alias="a", profile_alias="p", preset_version="pv_style_A",
            identity_version="id_v1", style_overlay="纯台词模式", preset="persona",
            text="你好", target={"is_group": True}, allow_summary=True,
        )
        assert rt._command("auto-prepare", {"turn_id": t1["turn_id"]})["ok"]
        assert rt._command("confirm", {
            "turn_id": t1["turn_id"], "account_alias": "a",
            "conversation_url": "https://gemini.google.com/app/boundchat1",
        })["ok"]
        assert rt._command("submit-reply", {"turn_id": t1["turn_id"], "text": "你好呀！"})["ok"]
        asyncio.run(rt._poll())

        # Turn 2 changes style_overlay & preset_version, keeping same identity_version -> NO binding_stale!
        t2 = rt.create_turn(
            scope="g:1", session_key="s1", generation=1, source_id="m2", requester="u1",
            account_alias="a", profile_alias="p", preset_version="pv_style_B",
            identity_version="id_v1", style_overlay="允许适量动作描写", preset="persona_style_B",
            text="我喜欢喝什么来着？", target={"is_group": True}, allow_summary=True,
        )
        prep2 = rt._command("auto-prepare", {"turn_id": t2["turn_id"]})
        assert prep2["ok"]
        assert prep2["turn"]["conversation_url"] == "https://gemini.google.com/app/boundchat1"
        assert "补充风格约定" in prep2["turn"]["prompt"]
        assert "QQBOT" not in prep2["turn"]["prompt"]
        assert t2["turn_id"] not in prep2["turn"]["prompt"]

        # Confirm + active memory query [m:喝什么] -> roundtrip -> final natural answer
        assert rt._command("confirm", {
            "turn_id": t2["turn_id"], "account_alias": "a",
            "conversation_url": "https://gemini.google.com/app/boundchat1",
        })["ok"]
        mem_step = rt._command("submit-reply", {"turn_id": t2["turn_id"], "text": "[m:喝什么]"})
        assert mem_step["ok"] and mem_step["turn"]["handoff"] == "tool_wait"
        asyncio.run(rt._poll())
        assert recalled_queries == ["喝什么"]

        re_armed = rt._command("auto-next", {})["turn"]
        assert re_armed and re_armed["handoff"] == "prepared" and re_armed["page_send"] == "ready"
        claim = rt._command("auto-claim", {"turn_id": t2["turn_id"], "attempt_id": "a" * 32})
        assert "抹茶拿铁" in claim["turn"]["prompt"]
        assert "QQBOT" not in claim["turn"]["prompt"]
        assert rt._command("confirm", {
            "turn_id": t2["turn_id"], "account_alias": "a",
            "conversation_url": "https://gemini.google.com/app/boundchat1",
        })["ok"]
        assert rt._command("submit-reply", {"turn_id": t2["turn_id"], "text": "你最喜欢抹茶拿铁啦！"})["ok"]
        asyncio.run(rt._poll())
        assert delivered[-1] == "你最喜欢抹茶拿铁啦！"

        # Debounce / message coalescing test
        t3 = rt.create_turn(
            scope="g:2", session_key="s2", generation=1, source_id="m3", requester="u1",
            account_alias="a", profile_alias="p", preset_version="pv1", preset="persona",
            text="第一句", target={"is_group": True}, not_before=time.time() + 10.0,
        )
        # Held by debounce window so auto-next does not pick it yet
        assert rt._command("auto-next", {})["turn"] is None
        merged = rt.coalesce_queued_turn("g:2", "u1", "第二句补充", window_seconds=10.0, new_source_id="m4")
        assert merged is not None and merged["turn_id"] == t3["turn_id"] and "第一句\n第二句补充" == merged["text"]
    finally:
        rt.close()


# ---------------------------------------------------------------------------
# Module 3: Native Rust CLI + Warm ConsoleRpcServer + WebChat TCP Fast-Path
# ---------------------------------------------------------------------------

def test_console_rpc_server_tcp_fastpath_and_rust_sources(tmp_path):
    """Verify ConsoleRpcServer handles live CLI argv over loopback TCP with exact JSON receipt."""
    import socket

    db_path = tmp_path / "console.sqlite3"
    broker = ConsoleBroker(db_path)
    ctx_file = broker.issue_context({
        "namespace": "onebot:acct1", "scope": "onebot:acct1:private:u1",
        "session_key": "onebot_private_u1", "is_group": False, "is_master": True,
        "transport": "onebot", "source_message_id": "m1", "sender_id": "u1",
        "voice": {"enabled": True, "character": "popukar", "emotions": ["neutral"]},
        "reply_sources": [{"id": "m1", "sender_id": "u1", "text": "hello", "received_at": time.time()}],
    }, tmp_path / "contexts")
    rpc = ConsoleRpcServer(db_path)
    info = rpc.start()
    try:
        sidecar = json.loads(Path(info["sidecar"]).read_text(encoding="utf-8"))
        assert sidecar["port"] == info["port"] and sidecar["token"]

        def call_rpc(argv, token=sidecar["token"]):
            req = json.dumps({"token": token, "argv": argv, "cwd": str(tmp_path)}, ensure_ascii=False) + "\n"
            with socket.create_connection(("127.0.0.1", sidecar["port"]), timeout=5) as conn:
                conn.sendall(req.encode("utf-8"))
                with conn.makefile("rb") as stream:
                    return json.loads(stream.readline(262144).decode("utf-8"))

        # Unauthorized token rejected
        bad = call_rpc(["help"], token="wrong")
        assert bad["exit_code"] == 1 and json.loads(bad["line"])["error"] == "unauthorized"

        # Warm voice query
        r_voice = call_rpc(["voice", "--context-file", ctx_file])
        assert r_voice["exit_code"] == 0
        v_payload = json.loads(r_voice["line"])
        assert v_payload["ok"] is True and v_payload["character"] == "popukar"

        # Warm reply + finish
        r_reply = call_rpc(["reply", "--context-file", ctx_file, "--text", "RPC 极速回复", "--finish"])
        assert r_reply["exit_code"] == 0
        rep_payload = json.loads(r_reply["line"])
        assert rep_payload["ok"] is True and rep_payload["state"] == "finished"
    finally:
        rpc.close()
        assert not Path(info["sidecar"]).exists()


# ---------------------------------------------------------------------------
# Module 4: Persistent __qqBridge, Read-Only AST Extractor & Anti-Ban Dispatcher
# ---------------------------------------------------------------------------







# ---------------------------------------------------------------------------
# Module 5 & 6: Chat Auto-Split, Agent Tools, WebOracle, Slash Commands & Studio GUI API
# ---------------------------------------------------------------------------

def test_chat_auto_split_agent_tools_web_oracle_and_slash_commands(tmp_path, monkeypatch):
    async def scenario():
        from onebot_client import OneBotClient

        monkeypatch.chdir(tmp_path)
        cfg = AppConfig(model_backend={"backend": "web_gemini_manual"})
        cfg.bot.memory_enabled = True
        cfg.bot.max_reply_length = 40
        cfg.bot.master_id = "master_1"
        cfg.bot.runtime_database_path = str(tmp_path / "rt.sqlite3")
        cfg.webchat.protocol_mode = "compact"
        cfg.webchat.chat_auto_split = True
        cfg.webchat.chat_max_chunks = 3
        cfg.webchat.hard_max_chars = 500
        cfg.webchat.allow_agent_delegation = True
        cfg.webchat.agent_tool_whitelist = ["status", "memory"]
        cfg.webchat.tool_result_mode = "roundtrip"
        cfg.webchat.allow_agent_web_oracle = False

        ai = create_ai_client(cfg, sessions_file=str(tmp_path / "sessions.json"))
        personas = PersonaManager(str(tmp_path / "personas.yaml"))
        bot = OneBotClient(cfg, ai, personas, GroupMemoryManager(storage_dir=str(tmp_path / "mem")))
        bot.self_id = "999"
        bot._identity_confirmed = True
        bot._is_ws_connected = lambda: True
        sent = []

        async def send_action(action, params):
            sent.append((action, params))
            return {"status": "ok", "retcode": 0, "data": {"message_id": f"m-{len(sent)}"}}

        bot.send_action = AsyncMock(side_effect=send_action)
        key = bot._chat_session_key("onebot_group_888")
        ctx = bot._make_media_context(
            session_key=key, user_id="master_1", conversation_id="888",
            message_id="msg-1", text="帮我看看状态然后多说一点", is_group=True,
        )
        try:
            await bot._main_chat(key, "帮我看看状态然后多说一点", media_context=ctx)
            coord = bot._get_main_coordinator()
            rt = coord.webchat.runtime
            turn = rt._command("auto-next", {})["turn"]
            prep = rt._command("auto-prepare", {"turn_id": turn["turn_id"]})
            assert prep["ok"] and "QQBOT" not in prep["turn"]["prompt"]
            assert rt._command("confirm", {
                "turn_id": turn["turn_id"], "account_alias": "default",
                "conversation_url": "https://gemini.google.com/app/agent1",
            })["ok"]

            # Agent tool call [a:status] -> roundtrip back to web chat!
            tool_call = rt._command("submit-reply", {"turn_id": turn["turn_id"], "text": "[a:status]"})
            assert tool_call["ok"] and tool_call["turn"]["handoff"] == "tool_wait"
            await rt._poll()
            re_armed = rt._command("auto-next", {})["turn"]
            assert re_armed and re_armed["handoff"] == "prepared"
            claim = rt._command("auto-claim", {"turn_id": turn["turn_id"], "attempt_id": "c" * 32})
            assert "protocol_mode" in claim["turn"]["prompt"]
            assert rt._command("confirm", {
                "turn_id": turn["turn_id"], "account_alias": "default",
                "conversation_url": "https://gemini.google.com/app/agent1",
            })["ok"]

            # Layer 3 hard circuit breaker (>500 chars rejected)
            huge = rt._command("submit-reply", {"turn_id": turn["turn_id"], "text": "长" * 505})
            assert not huge["ok"] and huge["error"] == "invalid_reply_length"

            # Layer 2 smooth chat auto-split (85 chars > max_reply_length=40 -> 3 bubbles, NOT rejected!)
            multi_text = "第一段内容在这里说明当前运行一切正常，各项状态良好。" + "第二段补充说明：隐蔽协议已经生效，并且平滑分段可以避免卡死。"
            ok_sub = rt._command("submit-reply", {"turn_id": turn["turn_id"], "text": multi_text})
            assert ok_sub["ok"]
            await rt._poll()
            assert len(sent) >= 2

            # Agent -> Web Oracle: blocked by default, succeeds when enabled
            assert isinstance(ai, LocalSessionClient)
            with pytest.raises(RuntimeError):
                await ai.chat("k", "p")
            ai.set_web_oracle(AsyncMock(return_value="oracle answer"), allow_oracle=True)
            assert await ai.chat("k", "p") == "oracle answer"

            # Slash commands: /web_mode, /gem, /web_pause, /web_resume, /reset_web
            from console_tools.chat_commands import execute_control
            meta = {"session_key": key, "sender_role": "owner", "namespace": coord.namespace}
            req = lambda cmd, arg="": {"id": "r1", "token": "t1", "result": json.dumps({"command": cmd, "argument": arg})}
            assert "协议=compact" in execute_control(coord, req("web_mode", "status"), ctx, meta)
            assert "自然拟态" in execute_control(coord, req("web_mode", "natural"), ctx, meta)
            assert cfg.webchat.protocol_mode == "natural"
            assert "暂停" in execute_control(coord, req("web_pause"), ctx, meta)
            assert ctx.scope in cfg.webchat.paused_scopes
            assert "恢复" in execute_control(coord, req("web_resume"), ctx, meta)
            assert ctx.scope not in cfg.webchat.paused_scopes
            assert "未绑定" in execute_control(coord, req("gem", "view"), ctx, meta)
            assert "已清空" in execute_control(coord, req("reset_web"), ctx, meta)
        finally:
            await bot._close_runtime()

    asyncio.run(scenario())




# ---------------------------------------------------------------------------
# Voice Interface Fixes: Alias Resolution, Broken .pth Diagnostics & Log Tail
# ---------------------------------------------------------------------------

def test_voice_emotion_alias_resolution_and_environment_diagnostics(tmp_path):
    assert resolve_emotion_label("自然", ["neutral", "sad"]) == "neutral"
    assert resolve_emotion_label("默认", ["neutral"]) == "neutral"
    assert resolve_emotion_label("开心", ["neutral", "happy"]) == "happy"
    assert resolve_emotion_label("难过", ["neutral", "sad"]) == "sad"
    assert resolve_emotion_label("坚定", ["neutral", "firm"]) == "firm"
    assert resolve_emotion_label("NEUTRAL", ["neutral"]) == "neutral"
    # Strictly refuses unknown/unconfigured emotions!
    assert resolve_emotion_label("开心", ["neutral"]) is None
    assert resolve_emotion_label("totally_unknown", ["neutral", "sad"]) is None

    # Broken .pth detection in validate_engine_environment
    fake_venv = tmp_path / "venv"
    py = fake_venv / "Scripts" / "python.exe"
    sp = fake_venv / "Lib" / "site-packages"
    py.parent.mkdir(parents=True)
    sp.mkdir(parents=True)
    py.write_bytes(b"")
    (sp / "qqbot_torch.pth").write_text("G:/nonexistent/emotion_studio/.venv/Lib/site-packages\n", encoding="utf-8")
    cfg = AppConfig().voice.model_copy(update={"engine_python": str(py)})
    diag = validate_engine_environment(cfg)
    assert not diag["ok"] and any("qqbot_torch.pth" in item for item in diag["issues"])

    # _diagnose_log_tail surfaces exact traceback root error
    log = tmp_path / "engine.log"
    log.write_text("Traceback...\n  File api_v2.py\nModuleNotFoundError: No module named 'typing_extensions'\n", encoding="utf-8")
    assert "ModuleNotFoundError" in _diagnose_log_tail(log)


def test_voice_canonical_emotion_resolution_in_service_and_console_outgoing(tmp_path):
    from console_tools.files import ConsoleFileError

    ref_wav = tmp_path / "ref.wav"
    ref_wav.write_bytes(b"RIFF" + b"\x00" * 40)
    catalog_path = tmp_path / "catalog.json"
    catalog_path.write_text(
        json.dumps(
            {
                "version": 1,
                "characters": {
                    "popukar": {
                        "name": "Popukar",
                        "gpt_weights": str(tmp_path / "g.ckpt"),
                        "sovits_weights": str(tmp_path / "s.pth"),
                        "emotions": {
                            "neutral": {
                                "reference_audio": str(ref_wav),
                                "prompt_text": "こんにちは",
                                "prompt_language": "ja",
                                "description": "默认切片",
                            }
                        },
                    }
                },
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    cfg = AppConfig().voice.model_copy(
        update={
            "enabled": True,
            "character": "popukar",
            "catalog_path": str(catalog_path),
            "provider": "voicestudio",
        }
    )
    svc = VoiceService(cfg)
    canonical, char, ref = svc.resolve_emotion("自然")
    assert canonical == "neutral"
    assert char["name"] == "Popukar"
    assert ref["prompt_text"] == "こんにちは"
    assert svc.resolve_emotion("默认")[0] == "neutral"
    with pytest.raises(ValueError):
        svc.resolve_emotion("开心")

    # Console outgoing _voice_payload resolves Chinese aliases and inline [emotion:默认]
    ctx = {
        "voice": {
            "enabled": True,
            "emotions": ["neutral"],
            "emotion_descriptions": {"neutral": "默认切片"},
        }
    }
    payload = ConsoleBroker._voice_payload(ctx, True, "自然", "你好[emotion:默认]呀", "你好呀")
    assert payload["emotion"] == "neutral"
    assert payload["voice"] is True
    with pytest.raises(ConsoleFileError):
        ConsoleBroker._voice_payload(ctx, True, "开心", "你好", "你好")
    with pytest.raises(ConsoleFileError):
        ConsoleBroker._voice_payload(ctx, True, "自然", "你好[emotion:不存在]呀", "你好呀")


def test_tag_parser_nested_voice_brackets_multichar_and_standalone_voice(tmp_path):
    # Nested brackets inside compact [v:emotion|spoken_text]
    nested = parse_web_reply("听我用日语说 [v:happy|[ja]こんにちは[/ja][fast]ね[/fast]]", profile="compact")
    assert not nested.errors
    assert nested.clean_text == "听我用日语说"
    assert nested.action == {
        "action": "reply.voice",
        "args": {"emotion": "happy", "spoken_text": "[ja]こんにちは[/ja][fast]ね[/fast]"},
    }

    # Multi-char custom delimiter profile
    custom = {"open": "{{", "close": "}}", "sep": "::", "voice": "vo:", "skip": "noop"}
    r = parse_web_reply("正文 {{vo:calm::轻轻读}}", profile="custom", custom_profile=custom)
    assert not r.errors
    assert r.clean_text == "正文"
    assert r.action == {"action": "reply.voice", "args": {"emotion": "calm", "spoken_text": "轻轻读"}}
    assert detect_incomplete_tail("正文 {{vo:calm::未完", profile="custom", custom_profile=custom)
    rules = export_plugin_tag_rules("compact")
    assert "[[QQBOT:" not in rules["protect_markers"]

    # Standalone [v:emotion|spoken_text] in WebChatRuntime does not fail with empty_reply
    cfg = AppConfig()
    cfg.webchat.protocol_mode = "compact"
    rt = WebChatRuntime(
        tmp_path / "rt_voice.sqlite3",
        "onebot:a1",
        validate=lambda _t: True,
        deliver=lambda *_a: {"status": "accepted"},
        config_provider=lambda: cfg.webchat,
    )
    try:
        turn = rt.create_turn(
            scope="private:u1", session_key="s1", generation=1, source_id="m_v1",
            requester="u1", account_alias="a1", profile_alias="p1", preset_version="pv1",
            preset="preset", text="说句日语", target={"is_group": False, "conversation_id": "u1", "received_at": time.time()},
            voice_emotions=["neutral"], voice_character="popukar",
        )
        assert rt._command("auto-prepare", {"turn_id": turn["turn_id"]})["ok"]
        assert rt._command("confirm", {"turn_id": turn["turn_id"], "account_alias": "a1", "conversation_url": "https://gemini.google.com/app/abc123456789"})["ok"]
        sub = rt._command("submit-reply", {"turn_id": turn["turn_id"], "text": "[v:自然|こんにちは！]"})
        assert sub["ok"] is True
        assert sub["turn"]["reply"] == "accepted"
        with rt._db() as db:
            saved = rt._get(db, turn["turn_id"])
        assert saved["reply_text"] == "こんにちは！"
        assert saved["reply_voice"] == {"emotion": "neutral", "spoken_text": "こんにちは！"}
    finally:
        rt.close()


def test_structured_memory_user_isolation_against_other_users_spawned_tasks(tmp_path):
    from bot_identity import IdentityStore

    store = IdentityStore(tmp_path / "iso.sqlite3")
    owner, scope = "persona:p1", "group:g1"
    ev_other = store.edit_event(
        owner, scope, "webtask_other", 0, "task", "s1",
        title="别人触发的 Rust 调研", summary="Rust 异步生态总结", people=["u_other"], tags=["web_gemini_task"],
    )
    store.link_memory(owner, scope, "chat_turn", "t_other", "event", ev_other["id"], "spawned_task", weight=1.5)
    ev_mine = store.edit_event(
        owner, scope, "webtask_mine", 0, "task", "s2",
        title="我触发的 Rust 调研", summary="Rust 异步生态总结", people=["u_me"], tags=["web_gemini_task"],
    )
    res = store.search_memory(owner, scope, "Rust 异步生态", user_id="u_me", limit=5)
    ids = [e["id"] for e in res["events"]]
    assert ev_mine["id"] in ids
    assert ev_other["id"] not in ids


def test_webchat_agent_tools_search_actor_and_hot_reload_oracle(tmp_path):
    from bot_identity import IdentityStore
    from webchat_integration import QQWebChat
    from agent_core.configuration import ActorConfig

    cfg = AppConfig()
    cfg.bot.runtime_database_path = str(tmp_path / "rt.sqlite3")
    cfg.bot.work_permissions.access = "all"
    cfg.agent.enabled = True
    cfg.agent.database_path = str(tmp_path / "actors.sqlite3")
    cfg.agent.actors = {"actor_main": ActorConfig(name="TestActor", enabled=True)}
    cfg.webchat.allow_agent_delegation = True
    cfg.webchat.allow_agent_web_oracle = False

    class FakeSearcher:
        async def search_general(self, query, timeout=20.0):
            return {"title": "Rust", "summary": f"Result for {query}", "source": "mock"}

    class FakeClient:
        app_config = cfg
        web_searcher = FakeSearcher()
        ai = LocalSessionClient("sys", str(tmp_path / "s.json"))

    class FakeCoord:
        namespace = "onebot:acc1"
        client = FakeClient()
        identity = IdentityStore(tmp_path / "id.sqlite3")

    async def scenario():
        wc = QQWebChat(FakeCoord())
        wc.validate = lambda _turn: True
        turn = {
            "turn_id": "t_tool_1",
            "scope": "private:u1",
            "source_id": "m1",
            "requester": "u1",
            "tool_rounds": 1,
            "target": {"conversation_id": "u1", "is_group": False},
        }
        try:
            # 1. search tool uses MemeWebSearcher.search_general cleanly
            res_search = await wc.run_agent_tool(turn, "agent.run", {"tool": "search", "query": "Tokio"})
            assert res_search["tool"] == "search" and "Tokio" in res_search["result"]

            # 2. actor tool uses ActorStore.ingest cleanly
            res_actor = await wc.run_agent_tool(turn, "agent.run", {"tool": "actor", "query": "整理今日日记"})
            assert res_actor["tool"] == "actor" and res_actor["queued"] is True and res_actor["event_id"]
            from agent_core.store import ActorStore
            pending = ActorStore(cfg.agent.database_path).events("actor_main", pending=True)
            assert any(e["id"] == res_actor["event_id"] and e["kind"] == "webchat_delegation" for e in pending)

            # 3. Dynamic hot-reload of allow_agent_web_oracle on LocalSessionClient
            oracle_called = []
            async def fake_oracle(*a, **kw):
                oracle_called.append((a, kw))
                return "oracle-live-ok"
            wc.client.ai.set_web_oracle(fake_oracle, allow_oracle=lambda: bool(cfg.webchat.allow_agent_web_oracle))
            with pytest.raises(RuntimeError):
                await wc.client.ai.chat("s1", "hello")
            cfg.webchat.allow_agent_web_oracle = True
            assert await wc.client.ai.chat("s1", "hello") == "oracle-live-ok"
            assert len(oracle_called) == 1
        finally:
            await wc.close()

    asyncio.run(scenario())


def test_rpc_server_thread_safety_and_cli_bind_url_parity(tmp_path):
    import os
    import socket
    from console_tools import cli as console_cli

    # 1. Thread-safe ConsoleRpcServer handles relative --context-file without mutating os.getcwd()/sys.stdout
    db_path = tmp_path / "broker.sqlite3"
    broker = ConsoleBroker(db_path)
    ctx_dir = tmp_path / "sub"
    ctx_dir.mkdir()
    ctx_file = Path(broker.issue_context({
        "namespace": "onebot:acc1", "scope": "onebot:acc1:private:u1",
        "session_key": "s1", "is_group": False, "is_master": True,
        "transport": "onebot", "source_message_id": "m1", "sender_id": "u1",
        "voice": {"enabled": False, "emotions": []},
        "reply_sources": [{"id": "m1", "sender_id": "u1", "text": "hi", "received_at": time.time()}],
    }, ctx_dir))
    ctx_name = ctx_file.name

    before_cwd = os.getcwd()
    before_stdout = sys.stdout
    srv = ConsoleRpcServer(db_path)
    info = srv.start()
    try:
        req = json.dumps({"token": srv.token, "argv": ["voice", "--context-file", ctx_name], "cwd": str(ctx_dir)}) + "\n"
        with socket.create_connection(("127.0.0.1", info["port"]), timeout=3) as s:
            s.sendall(req.encode("utf-8"))
            resp = json.loads(s.makefile("r", encoding="utf-8").readline())
        assert resp["exit_code"] == 0
        payload = json.loads(resp["line"])
        assert payload["ok"] is True and payload["enabled"] is False
        assert os.getcwd() == before_cwd
        assert sys.stdout is before_stdout
    finally:
        srv.close()

    # 2. Python CLI fallback supports webchat bind-url + --scope matching Rust CLI
    code, line = console_cli.run_argv(
        ["webchat", "bind-url", "--namespace", "onebot:acc1", "--scope", "private:u1", "--conversation-url", "https://gemini.google.com/app/abc123"],
        base_dir=str(tmp_path),
    )
    obj = json.loads(line)
    # Without config.yaml in tmp_path it returns structured JSON error (not argparse choice error!)
    assert code == 1 and obj["ok"] is False and "invalid choice" not in obj.get("error", "")


def test_tag_parser_nested_incomplete_and_code_blocks():
    # Unclosed outer bracket containing inner [ja]...[/ja] MUST be flagged incomplete and NOT parsed as valid voice
    unclosed = "你好\n[v:happy|[ja]おはよう[/ja]"
    assert detect_incomplete_tail(unclosed, profile="compact") is True
    parsed_unclosed = parse_web_reply(unclosed, profile="compact")
    assert parsed_unclosed.action is None

    # Properly closed nested 1-level & 2-level voice tags parse cleanly and are NOT incomplete
    closed1 = "你好\n[v:happy|[ja]おはよう[/ja][fast]ね[/fast]]"
    assert detect_incomplete_tail(closed1, profile="compact") is False
    p1 = parse_web_reply(closed1, profile="compact")
    assert p1.action == {"action": "reply.voice", "args": {"emotion": "happy", "spoken_text": "[ja]おはよう[/ja][fast]ね[/fast]"}}

    closed2 = "你好\n[v:happy|[[a]] test]"
    assert detect_incomplete_tail(closed2, profile="compact") is False
    p2 = parse_web_reply(closed2, profile="compact")
    assert p2.action == {"action": "reply.voice", "args": {"emotion": "happy", "spoken_text": "[[a]] test"}}

    # Completed fenced code block or inline backtick span containing unclosed [v:... MUST NOT block streaming
    fenced = '示例代码：\n```\nx = "[v:foo"\n```\n完成！'
    assert detect_incomplete_tail(fenced, profile="compact") is False
    inline_bt = "不要写 `[v:开心`"
    assert detect_incomplete_tail(inline_bt, profile="compact") is False
    quoted = "> [v:开心"
    assert detect_incomplete_tail(quoted, profile="compact") is False




def test_structured_memory_small_corpus_ranking_and_large_user_filter(tmp_path):
    from bot_identity import IdentityStore

    store = IdentityStore(tmp_path / "id.sqlite3")
    store.edit_event("o1", "s1", "e_one", 0, "init", "src", title="东京拉面探店", summary="豚骨拉面", people=["u1"], tags=["food"])
    store.edit_event("o1", "s1", "e_two", 0, "init", "src", title="大阪章鱼烧", summary="逛道顿堀吃章鱼烧", people=["u2"], tags=["food"])
    res = store.search_memory("o1", "s1", "东京 章鱼烧", limit=5)
    assert [e["id"] for e in res["events"]] == ["e_two", "e_one"]
    assert res["events"][0]["score"] > res["events"][1]["score"]

    # Ensure user_id filter is NOT starved when > 30 other users' events match the same keyword
    for i in range(36):
        store.edit_event("o1", "s2", f"other_{i}", 0, "init", "src", title=f"拉面日记 {i}", summary="豚骨拉面", people=["u_other"])
    store.edit_event("o1", "s2", "target_u1", 0, "init", "src", title="专属拉面回忆", summary="和 u1 吃拉面", people=["u1"])
    filtered = store.search_memory("o1", "s2", "拉面", user_id="u1", limit=5)
    assert [e["id"] for e in filtered["events"]] == ["target_u1"]


def test_webchat_paused_scopes_standalone_voice_strip_and_reset_web_auth(tmp_path):
    from console_tools.chat_commands import execute_control
    from webchat_integration import QQWebChat

    cfg = AppConfig()
    cfg.bot.master_id = "master1"
    cfg.webchat.enabled = True
    cfg.webchat.protocol_mode = "compact"
    cfg.webchat.allow_zero_tag_reply = True
    cfg.webchat.paused_scopes = ["onebot:acc:group:100"]

    db_path = tmp_path / "rt.sqlite3"
    rt = WebChatRuntime(
        db_path, "onebot:acc", validate=lambda t: True, deliver=lambda *a: {"status": "accepted"},
        config_provider=lambda: cfg.webchat,
    )
    turn = rt.create_turn(
        scope="onebot:acc:private:u1", session_key="s1", generation=1, source_id="m1", requester="u1",
        account_alias="a1", profile_alias="p1", preset_version="pv1", preset="p", text="hi",
        target={"conversation_id": "u1", "is_group": False}, voice_emotions=["neutral"],
    )
    rt._command("auto-prepare", {"turn_id": turn["turn_id"]})
    rt._command("confirm", {"turn_id": turn["turn_id"], "account_alias": "a1", "conversation_url": "https://gemini.google.com/app/abc123"})
    sub = rt._command("submit-reply", {"turn_id": turn["turn_id"], "text": "[v:自然|[ja]おはよう[/ja][fast]ね[/fast]]"})
    assert sub["ok"] is True
    with rt._db() as db:
        saved = rt._get(db, turn["turn_id"])
    assert saved["reply_text"] == "おはようね"
    assert saved["reply_voice"] == {"emotion": "neutral", "spoken_text": "[ja]おはよう[/ja][fast]ね[/fast]"}

    class DummyClient:
        app_config = cfg
        config_path = str(tmp_path / "config.yaml")

    class DummyCoord:
        namespace = "onebot:acc"
        client = DummyClient()
        webchat = SimpleNamespace(runtime=rt)

    ctx_member = SimpleNamespace(scope="onebot:acc:group:100", conversation_id="100", is_group=True, sender_id="member9", message_id="m2", text="hello")
    with pytest.raises(PermissionError):
        execute_control(
            DummyCoord(),
            {"id": "r1", "result": json.dumps({"command": "reset_web", "argument": ""})},
            ctx_member,
            {"sender_role": "member", "session_key": "s1"},
        )

    # paused_scopes prevents queueing in QQWebChat.create()
    wc_stub = object.__new__(QQWebChat)
    wc_stub.client = DummyClient()
    wc_stub.policy = lambda scope: SimpleNamespace(account_alias="a1", profile_alias="p1")
    assert wc_stub.create("s1", 1, ctx_member) is False






def test_manual_bind_url_after_task_turn_and_fresh_scope_persistence(tmp_path):
    cfg = AppConfig()
    cfg.webchat.soft_preset_binding = False
    rt = WebChatRuntime(
        tmp_path / "bind_url.sqlite3",
        "onebot:acc1",
        validate=lambda _t: True,
        deliver=lambda *_a: {"status": "accepted"},
        config_provider=lambda: cfg.webchat,
    )
    try:
        common = dict(
            session_key="s1", generation=1, requester="u1",
            account_alias="a1", profile_alias="p1", preset_version="pv1", preset="preset",
            target={"is_group": False, "conversation_id": "u1"},
            start_url="https://gemini.google.com/gem/mygem",
        )
        # 1. Chat turn followed by a task turn (start_url=/app): bind-url must bind using chat turn identity
        t_chat = rt.create_turn(scope="private:u1", source_id="m1", text="hi", **common)
        assert rt._command("auto-prepare", {"turn_id": t_chat["turn_id"]})["ok"]
        assert rt._command("cancel", {"turn_id": t_chat["turn_id"]})["ok"]
        t_task = rt.create_turn(
            scope="private:u1", source_id="m_task", text="do task",
            turn_kind="task", **{**common, "start_url": ""},
        )
        assert rt._command("auto-prepare", {"turn_id": t_task["turn_id"]})["ok"]
        assert rt._command("cancel", {"turn_id": t_task["turn_id"]})["ok"]

        captured_url = "https://gemini.google.com/gem/mygem/chat999"
        bound = rt._command("bind-url", {"scope": "private:u1", "conversation_url": captured_url + "?hl=zh-CN"})
        assert bound == {"ok": True, "scope": "private:u1", "conversation_url": captured_url}

        t_next = rt.create_turn(scope="private:u1", source_id="m2", text="next", **common)
        prep = rt._command("auto-prepare", {"turn_id": t_next["turn_id"]})
        assert prep["ok"] is True
        assert prep["turn"]["conversation_url"] == captured_url

        # 2. Fresh scope with no prior chat turns: manual pre-binding is adopted on first eligible turn
        fresh_url = "https://gemini.google.com/app/freshchat123"
        bound2 = rt._command("bind-url", {"scope": "private:u2", "conversation_url": fresh_url})
        assert bound2["ok"] is True

        t_fresh = rt.create_turn(scope="private:u2", source_id="m3", text="hello", **{**common, "start_url": ""})
        st = rt._command("status", {"turn_id": t_fresh["turn_id"]})
        assert st["turn"]["conversation_url"] == fresh_url
        prep2 = rt._command("auto-prepare", {"turn_id": t_fresh["turn_id"]})
        assert prep2["ok"] is True and prep2["turn"]["conversation_url"] == fresh_url
        assert rt._command("confirm", {"turn_id": t_fresh["turn_id"], "account_alias": "a1", "conversation_url": fresh_url})["ok"]
        assert rt._command("submit-reply", {"turn_id": t_fresh["turn_id"], "text": "ok"})["ok"]

        # Subsequent persona change still triggers binding_stale on manual prepare (adopted real identity)
        t_stale = rt.create_turn(
            scope="private:u2", source_id="m4", text="changed",
            **{**common, "start_url": "", "preset_version": "pv2"},
        )
        assert rt._command("prepare", {"turn_id": t_stale["turn_id"]})["error"] == "binding_stale"

        # 3. Legacy NULL identity row must still be treated as stale (not adopted)
        with rt._db() as db:
            db.execute(
                "INSERT INTO webchat_bindings(namespace,scope,url,version,identity) VALUES(?,?,?,1,NULL)",
                ("onebot:acc1", "private:legacy", "https://gemini.google.com/app/legacy999"),
            )
        t_legacy = rt.create_turn(scope="private:legacy", source_id="m5", text="old", **{**common, "start_url": ""})
        assert rt._command("prepare", {"turn_id": t_legacy["turn_id"]})["error"] == "binding_stale"
    finally:
        rt.close()







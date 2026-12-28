"""Comprehensive tests for the 2026-11-21 WebChat & Agent Boost (Requirements 1-11)."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import time
from types import SimpleNamespace

import pytest

from config import AppConfig, WebChatConfig
from console_tools.broker import ConsoleBroker
from console_tools.chat_commands import parse_command
from console_tools.contracts import COMMANDS
from model_routing import ModelRoutingConfig, resolve_backend_model, select_model_route
from persona_manager import PersonaManager, PersonaPreset
from web_gemini_agent.interconnect import (
    execute_agent_to_web_task,
    execute_web_to_agent_command,
    normalize_web_capability,
)
from web_gemini_agent.manual import WebChatRuntime
from web_gemini_agent.skill_builder import (
    build_web_protocol_skill,
    export_web_skill_markdown,
    prepend_web_skill_invocation,
)
from web_gemini_agent.tag_parser import (
    export_plugin_tag_rules,
    parse_tagged_reply,
)
from web_gemini_agent.urls import GEMINI_APP_URL, GEMINI_SKILLS_URL, is_gemini_page_url, is_gemini_skills_url
from webchat_integration import LocalSessionClient


# ---------------------------------------------------------------------------
# Req 1 & 2 & 5: Multi-tag / multi-bubble parsing + Voice/Task/CLI/Agent tags
# ---------------------------------------------------------------------------

def test_req1_multi_bubble_all_protocols_and_code_safety():
    # V1 legacy: 2 reply.text tags -> 2 bubbles
    v1 = (
        '第一句话！[[QQBOT:1 {"action":"reply.text","args":{}}]]\n'
        '第二句话～[[QQBOT:1 {"action":"reply.text","args":{}}]]'
    )
    p1 = parse_tagged_reply(v1, profile="legacy")
    assert not p1.errors
    assert [b.text for b in p1.bubbles] == ["第一句话！", "第二句话～"]

    # V1 mixed text + voice
    v1_mix = (
        '先发文字[[QQBOT:1 {"action":"reply.text","args":{}}]]\n'
        '再发语音[[QQBOT:1 {"action":"reply.voice","args":{"emotion":"happy","spoken_text":"啦啦啦"}}]]'
    )
    p1m = parse_tagged_reply(v1_mix, profile="legacy")
    assert len(p1m.bubbles) == 2
    assert p1m.bubbles[0].text == "先发文字" and p1m.bubbles[0].voice is None
    assert p1m.bubbles[1].text == "再发语音" and p1m.bubbles[1].voice == {"emotion": "happy", "spoken_text": "啦啦啦"}

    # V2 compact: 3 end tags -> 3 bubbles (2 text + 1 voice)
    v2c = "早安呀 [end]\n今天天气很好 [end]\n出门记得带伞 [v:happy|出门记得带伞哦]"
    p2c = parse_tagged_reply(v2c, profile="compact")
    assert len(p2c.bubbles) == 3
    assert [b.text for b in p2c.bubbles] == ["早安呀", "今天天气很好", "出门记得带伞"]
    assert p2c.bubbles[2].voice == {"emotion": "happy", "spoken_text": "出门记得带伞哦"}

    # V2 natural: 2 end tags + task tag
    v2n = "好呀我这就查【完】\n稍微等我一下【完】\n【查·Rust资料｜整理 Rust 异步生态现状】"
    p2n = parse_tagged_reply(v2n, profile="natural")
    assert [b.text for b in p2n.bubbles] == ["好呀我这就查", "稍微等我一下"]
    assert p2n.action == {"action": "task.run", "args": {"title": "Rust资料", "instruction": "整理 Rust 异步生态现状"}}

    # Custom profile: multi-bubble + cli tag
    custom = {"open": "‹", "close": "›", "sep": "::", "end": "done", "cli": "cmd:"}
    p_cust = parse_tagged_reply("一‹done›二‹done›‹cmd:status›", profile="custom", custom_profile=custom)
    assert [b.text for b in p_cust.bubbles] == ["一", "二"]
    assert p_cust.action == {"action": "cli.run", "args": {"command": "status"}}

    # Safety: code fence, blockquote, inline backticks must NOT split or trigger actions
    safe = "看代码 `[end]`\n> [v:happy]\n```\n第一行 [end]\n[t:不要触发|nope]\n```"
    p_safe = parse_tagged_reply(safe, profile="compact")
    assert len(p_safe.bubbles) == 1
    assert p_safe.action is None and p_safe.actions == []


def test_req1_and_req5_agent_outgoing_multi_bubble_and_tag_protocol(tmp_path):
    broker = ConsoleBroker(tmp_path / "console.sqlite3")
    ctx_file = broker.issue_context({
        "namespace": "onebot:100",
        "scope": "group:1",
        "session_key": "s1",
        "generation": 1,
        "transport": "onebot",
        "turn_managed": True,
        "reply_slots": 5,
        "source_message_id": "m1",
        "sender_id": "u1",
        "is_group": True,
        "conversation_id": "1",
        "reply_tag_protocol": "compact",
        "voice": {"enabled": True, "emotions": ["happy", "neutral"]},
    }, tmp_path / "contexts")
    token = json.loads(Path(ctx_file).read_text(encoding="utf-8"))["token"]

    # Agent passes a single tagged string containing 2 end tags + 1 voice tag -> 3 separate outgoing rows!
    broker.reply(token, "第一条泡泡 [end]\n第二条泡泡 [end]\n第三条语音 [v:happy]", finish=True)
    msgs = broker.committed_messages(token)
    assert len(msgs) == 3
    assert msgs[0]["text"] == "第一条泡泡" and not msgs[0].get("voice")
    assert msgs[1]["text"] == "第二条泡泡" and not msgs[1].get("voice")
    assert msgs[2]["text"] == "第三条语音" and msgs[2].get("voice") is True and msgs[2].get("emotion") == "happy"

    # When reply_tag_protocol == "off", tags stay literal and are NOT split.
    ctx_off = broker.issue_context({
        "namespace": "onebot:100",
        "scope": "group:2",
        "session_key": "s2",
        "generation": 1,
        "transport": "onebot",
        "turn_managed": True,
        "reply_slots": 5,
        "source_message_id": "m2",
        "sender_id": "u1",
        "is_group": True,
        "conversation_id": "2",
        "reply_tag_protocol": "off",
    }, tmp_path / "contexts")
    token_off = json.loads(Path(ctx_off).read_text(encoding="utf-8"))["token"]
    broker.reply(token_off, "原样发送 [end] 不拆分 [end]", finish=True)
    msgs_off = broker.committed_messages(token_off)
    assert len(msgs_off) == 1
    assert "[end]" in msgs_off[0]["text"]


def test_req1_and_req2_webchat_runtime_multi_bubble_and_bubble_plus_task(tmp_path):
    delivered = []

    async def deliver(turn, text, delivery_id):
        delivered.append((turn.get("reply_bubbles"), text, delivery_id))
        return {"status": "accepted", "message_id": "mid1"}

    rt = WebChatRuntime(
        tmp_path / "rt.sqlite3",
        "onebot:1",
        validate=lambda t: True,
        deliver=deliver,
        protocol_mode="compact",
        allow_agent_delegation=True,
        agent_tools=["status", "cli"],
        tool_handler=lambda t, a, args: {"ok": True},
    )
    try:
        t1 = rt.create_turn(
            scope="group:10", session_key="s10", generation=1, source_id="msg1",
            requester="u1", account_alias="a1", profile_alias="p1",
            preset_version="pv1", preset="你是测试助手", text="你好",
            target={"scope": "group:10", "conversation_id": "10", "is_group": True, "self_id": "999", "received_at": time.time(), "sequence": 0},
            voice_emotions=["happy", "neutral"],
        )
        assert rt._command("auto-prepare", {"turn_id": t1["turn_id"]})["ok"]
        assert rt._command("confirm", {"turn_id": t1["turn_id"], "account_alias": "a1", "conversation_url": "https://gemini.google.com/app/chat01"})["ok"]
        # Submit 2 text bubbles + 1 voice bubble
        sub = rt._command("submit-reply", {
            "turn_id": t1["turn_id"],
            "text": "第一句[end]\n第二句[end]\n语音句[v:happy]",
        })
        assert sub["ok"]
        bubbles = sub["turn"]["reply_bubbles"]
        assert len(bubbles) == 3
        assert bubbles[0] == {"text": "第一句"}
        assert bubbles[1] == {"text": "第二句"}
        assert bubbles[2]["text"] == "语音句" and bubbles[2]["voice"]["emotion"] == "happy"

        # Submit text bubble + task.run together -> BOTH delivered AND child task spawned!
        t2 = rt.create_turn(
            scope="group:10", session_key="s10", generation=1, source_id="msg2",
            requester="u1", account_alias="a1", profile_alias="p1",
            preset_version="pv1", preset="你是测试助手", text="帮我深入研究一下",
            target={"scope": "group:10", "conversation_id": "10", "is_group": True, "self_id": "999", "received_at": time.time(), "sequence": 0},
        )
        assert rt._command("auto-prepare", {"turn_id": t2["turn_id"]})["ok"]
        assert rt._command("confirm", {"turn_id": t2["turn_id"], "account_alias": "a1", "conversation_url": "https://gemini.google.com/app/chat01"})["ok"]
        sub2 = rt._command("submit-reply", {
            "turn_id": t2["turn_id"],
            "text": "收到啦，我马上新建长任务帮你查！[end]\n[t:深度研究|调研 WebView2 CDP 文件上传细节]",
        })
        assert sub2["ok"]
        assert sub2["turn"]["delivery"] == "queued"
        assert len(sub2["turn"]["reply_bubbles"]) == 1
        assert sub2["task_turn"]["turn_kind"] == "task"
        assert sub2["task_turn"]["web_mode"] == "task"
    finally:
        rt.close()


# ---------------------------------------------------------------------------
# Req 2 & 4: Gemini Web Skill builder + @skill invocation at prompt start
# ---------------------------------------------------------------------------

def test_req2_and_req4_web_skill_builder_and_at_invocation(tmp_path):
    wcfg = WebChatConfig(
        protocol_mode="compact",
        web_skill_enabled=True,
        web_skill_name="qqbot-console-protocol",
        web_skill_invoke_mode="every_turn",
    )
    skill = build_web_protocol_skill(wcfg, voice_emotions=["happy", "neutral"], voice_character="小玉")
    assert skill["name"] == "qqbot-console-protocol"
    assert "QQBOT" not in skill["instructions"]
    assert "[end]" in skill["instructions"]
    assert "[v:" in skill["instructions"]
    assert "[cli:" in skill["instructions"]
    assert "[t:" in skill["instructions"]

    md_path = export_web_skill_markdown(tmp_path, skill)
    assert md_path.is_file()
    assert "qqbot-console-protocol" in md_path.read_text(encoding="utf-8")

    # Idempotent @skill prefix at index 0
    prefixed = prepend_web_skill_invocation("〔QQ 消息〕\n你好", "qqbot-console-protocol")
    assert prefixed.startswith("@qqbot-console-protocol ")
    assert prepend_web_skill_invocation(prefixed, "qqbot-console-protocol") == prefixed

    # WebChatRuntime prepends @skill at very beginning AND compresses prompt
    rt = WebChatRuntime(
        tmp_path / "skill_rt.sqlite3",
        "onebot:1",
        validate=lambda t: True,
        deliver=lambda *a: None,
        config_provider=lambda: wcfg,
    )
    try:
        t = rt.create_turn(
            scope="group:1", session_key="s1", generation=1, source_id="m1",
            requester="u1", account_alias="a1", profile_alias="p1",
            preset_version="pv1", preset="你是小玉", text="今天吃啥",
            target={"scope": "group:1", "conversation_id": "1", "is_group": True, "self_id": "1", "received_at": time.time(), "sequence": 0},
        )
        prep = rt._command("auto-prepare", {"turn_id": t["turn_id"]})
        assert prep["ok"]
        prompt = prep["turn"]["prompt"]
        assert prompt.startswith("@qqbot-console-protocol ")
        assert "特殊动作（纯文本" not in prompt  # full manual moved into Skill!
    finally:
        rt.close()

    assert is_gemini_skills_url(GEMINI_SKILLS_URL)
    assert is_gemini_page_url(GEMINI_SKILLS_URL)


# ---------------------------------------------------------------------------
# Req 3: Per-persona normal chat mode & unbind Gem
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# Req 5: Tag protocol switching persists & hot-reloads on Web & Agent
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# Req 6 & 11: Bidirectional Web <-> Agent interconnect + Adaptive Model Routing
# ---------------------------------------------------------------------------

def test_req11_adaptive_model_routing_cheap_then_escalate_on_stuck():
    rcfg = ModelRoutingConfig(
        enabled=True,
        simple_model="flash_lite",
        simple_thinking="low",
        standard_model="flash",
        standard_thinking="medium",
        escalation_model="pro",
        escalation_thinking="high",
        escalate_after_failures=2,
    )
    # Simple chat -> cheap model + low thinking
    r_simple = select_model_route(rcfg, task_kind="chat", text="早安呀今天吃什么")
    assert r_simple.tier == "simple" and r_simple.model == "flash_lite" and r_simple.thinking == "low" and not r_simple.escalated

    # Tool / moderate task -> standard tier before escalating
    r_std = select_model_route(rcfg, task_kind="agent_delegation", text="查一下当前状态", has_tools=True)
    assert r_std.tier == "standard" and r_std.model == "flash" and r_std.thinking == "medium" and not r_std.escalated

    # Stuck or >=2 failures -> escalates to pro + high thinking
    r_stuck = select_model_route(rcfg, task_kind="chat", text="早安", stuck=True)
    assert r_stuck.tier == "escalation" and r_stuck.model == "pro" and r_stuck.thinking == "high" and r_stuck.escalated

    r_fail = select_model_route(rcfg, task_kind="chat", text="早安", failure_count=2)
    assert r_fail.tier == "escalation" and r_fail.model == "pro" and r_fail.escalated

    # Backend resolution maps DSH aliases cleanly
    app_cfg = AppConfig()
    dsh_model, dsh_effort = resolve_backend_model("deepseek_harness", r_simple, app_cfg)
    assert dsh_model == "deepseek-v4-flash" and dsh_effort == "low"
    dsh_hi, dsh_hi_effort = resolve_backend_model("deepseek_harness", r_stuck, app_cfg)
    assert dsh_hi == "deepseek-v4-pro" and dsh_hi_effort == "high"


def test_req6_web_to_agent_cli_and_companion_escalation_and_agent_to_web():
    assert "web-task" in COMMANDS
    assert normalize_web_capability("图生图")["web_tool"] == "image"
    assert normalize_web_capability("制作音乐" if False else "audio_gen")["web_tool"] == "music"
    assert normalize_web_capability("web_search")["web_tool"] == "search"
    assert normalize_web_capability("deep_research")["web_mode"] == "task"

    # Web -> Agent: CLI status + companion agent automatic escalation on first attempt failure
    app_cfg = AppConfig()
    app_cfg.model_backend.agent_backend = "antigravity"
    app_cfg.bot.master_id = "u_master"
    calls = []

    class FakeCompanion:
        def __init__(self):
            self.models = []

        def set_session_model(self, key, model):
            self.models.append(model)

        async def chat(self, key, query, **kw):
            calls.append(self.models[-1] if self.models else "")
            if len(calls) == 1:
                raise RuntimeError("stuck on first try")
            return "已用高阶模型解决完成"

    fake_webchat = SimpleNamespace(
        client=SimpleNamespace(app_config=app_cfg, config_path=""),
        coordinator=SimpleNamespace(namespace="onebot:1", broker=None),
        contexts={},
        validate=lambda t: True,
        _companion_ai=FakeCompanion(),
        _companion_backend="antigravity",
    )
    turn = {
        "turn_id": "t1",
        "scope": "group:1",
        "source_id": "m1",
        "requester": "u_master",
        "target": {"conversation_id": "1", "is_group": True},
        "session_key": "s1",
    }
    cli_res = asyncio.run(execute_web_to_agent_command(fake_webchat, turn, "cli.run", {"command": "status"}))
    assert cli_res["tool"] == "cli" and cli_res["command"] == "status"

    agent_res = asyncio.run(execute_web_to_agent_command(fake_webchat, turn, "agent.run", {"tool": "agent", "query": "检查本地构建"}))
    assert agent_res["result"] == "已用高阶模型解决完成"
    assert agent_res["escalated"] is True
    assert calls == ["flash", "pro"]  # Started cheap/standard, escalated to pro only after stuck!

    # Agent -> Web: routes image_edit with attachments and channel URL tracking
    oracle_calls = []

    async def fake_oracle(session_key, prompt, **kw):
        oracle_calls.append((session_key, prompt, kw))
        return {"reply_text": "图片已生成", "conversation_url": "https://gemini.google.com/app/imgchat1", "media": [{"kind": "image", "url": "https://example.com/a.png"}]}

    coord = SimpleNamespace(webchat=SimpleNamespace(web_oracle=fake_oracle))
    ctx = SimpleNamespace(scope="group:9", ai_session_key="s9", guard=lambda: True)
    out = asyncio.run(execute_agent_to_web_task(
        coord, ctx, capability="image_edit", prompt="改成夕阳背景",
        attachments=[{"path": "C:/tmp/a.png", "name": "a.png", "kind": "image"}],
    ))
    assert out["conversation_url"] == "https://gemini.google.com/app/imgchat1"
    assert oracle_calls[0][2]["web_tool"] == "image"
    assert oracle_calls[0][2]["channel"] == "media:image"
    assert len(oracle_calls[0][2]["attachments"]) == 1


# ---------------------------------------------------------------------------
# Req 7, 8, 9, 10: Attachments, Task mode unlimited timeout, URL ledger, Silent browser
# ---------------------------------------------------------------------------





def test_req9_conversation_url_ledger_and_local_session_persistence(tmp_path):
    # LocalSessionClient persists chat, task, and media conversation URLs across restart
    sess_file = tmp_path / "sessions.json"
    cli1 = LocalSessionClient("sys", str(sess_file))
    cli1.set_conversation_url("group:1", "https://gemini.google.com/app/chat_aaa", channel="chat")
    cli1.set_conversation_url("group:1", "https://gemini.google.com/app/task_bbb", channel="task")
    cli1.set_conversation_url("group:1", "https://gemini.google.com/app/img_ccc", channel="media:image")

    cli2 = LocalSessionClient("sys", str(sess_file))
    assert cli2.get_conversation_url("group:1", channel="chat") == "https://gemini.google.com/app/chat_aaa"
    assert cli2.get_conversation_url("group:1", channel="task") == "https://gemini.google.com/app/task_bbb"
    assert cli2.get_conversation_url("group:1", channel="media:image") == "https://gemini.google.com/app/img_ccc"

    # WebChatRuntime webchat_url_sessions tracks chat + task + media channels and reuses task URL when configured
    wcfg = WebChatConfig(reuse_task_conversation_url=True)
    rt = WebChatRuntime(
        tmp_path / "urls.sqlite3",
        "onebot:1",
        validate=lambda t: True,
        deliver=lambda *a: None,
        config_provider=lambda: wcfg,
    )
    try:
        b1 = rt._command("bind-channel-url", {
            "scope": "group:7", "channel": "task",
            "conversation_url": "https://gemini.google.com/app/task_reused_1", "title": "长期研究",
        })
        assert b1["ok"]
        b2 = rt._command("bind-channel-url", {
            "scope": "group:7", "channel": "media:image",
            "conversation_url": "https://gemini.google.com/app/img_reused_2", "title": "生图会话",
        })
        assert b2["ok"]
        listed = rt._command("list-urls", {"scope": "group:7"})
        assert listed["ok"]
        by_chan = {item["channel"]: item["conversation_url"] for item in listed["urls"]}
        assert by_chan["task"] == "https://gemini.google.com/app/task_reused_1"
        assert by_chan["media:image"] == "https://gemini.google.com/app/img_reused_2"

        # New task turn automatically reuses the saved task conversation URL!
        t_task = rt.create_turn(
            scope="group:7", session_key="s7", generation=1, source_id="task_m1",
            requester="u1", account_alias="a1", profile_alias="p1",
            preset_version="pv1", preset="sys", text="继续调研",
            target={"scope": "group:7", "conversation_id": "7", "is_group": True, "self_id": "1", "received_at": time.time(), "sequence": 0},
            turn_kind="task", channel="task",
        )
        prep = rt._command("auto-prepare", {"turn_id": t_task["turn_id"]})
        assert prep["ok"]
        assert prep["turn"]["conversation_url"] == "https://gemini.google.com/app/task_reused_1"
    finally:
        rt.close()


# ---------------------------------------------------------------------------
# Node DOM tests for gemini_page_plugin.js new actions (Reqs 2, 6, 7, 8, 9)
# ---------------------------------------------------------------------------





def test_qqwebchat_deliver_multi_bubble_sends_distinct_onebot_messages(tmp_path):
    from onebot_client import OneBotClient
    from group_memory import GroupMemoryManager
    from model_backend import create_ai_client
    from unittest.mock import AsyncMock

    async def scenario():
        cfg = AppConfig(model_backend={"backend": "web_gemini_manual"})
        cfg.bot.runtime_database_path = str(tmp_path / "rt.sqlite3")
        cfg.webchat.protocol_mode = "compact"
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
        key = bot._chat_session_key("onebot_group_777")
        ctx = bot._make_media_context(
            session_key=key, user_id="u1", conversation_id="777",
            message_id="msg-mb-1", text="跟我打三次招呼", is_group=True,
        )
        try:
            await bot._main_chat(key, "跟我打三次招呼", media_context=ctx)
            coord = bot._get_main_coordinator()
            rt = coord.webchat.runtime
            turn = rt._command("auto-next", {})["turn"]
            assert rt._command("auto-prepare", {"turn_id": turn["turn_id"]})["ok"]
            assert rt._command("confirm", {
                "turn_id": turn["turn_id"], "account_alias": "default",
                "conversation_url": "https://gemini.google.com/app/multibubble1",
            })["ok"]
            sub = rt._command("submit-reply", {
                "turn_id": turn["turn_id"],
                "text": "你好呀！[end]\n今天过得怎么样？[end]\n记得开心哦～[end]",
            })
            assert sub["ok"] and len(sub["turn"]["reply_bubbles"]) == 3
            await rt._poll()
            assert len(sent) == 3
            assert ai.get_conversation_url(key, channel="chat") == "https://gemini.google.com/app/multibubble1"
        finally:
            await bot._close_runtime()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# Review Round Regression Tests (Real CLI -> Broker -> Oracle, URL Reuse,
# Image-Only Web Replies, @Skill Chip Tolerance, Async Menus, Tag Edge Cases)
# ---------------------------------------------------------------------------



def test_regression_channel_and_task_url_reuse_no_binding_conflict(tmp_path):
    wcfg = WebChatConfig(reuse_task_conversation_url=True)
    rt = WebChatRuntime(
        tmp_path / "reuse.sqlite3",
        "onebot:1",
        validate=lambda t: True,
        deliver=lambda *a: None,
        config_provider=lambda: wcfg,
    )
    target_g1 = {"scope": "group:42", "conversation_id": "42", "is_group": True, "self_id": "1", "received_at": time.time(), "sequence": 0}
    target_g2 = {"scope": "group:99", "conversation_id": "99", "is_group": True, "self_id": "1", "received_at": time.time(), "sequence": 0}
    try:
        rt._private_checks[("group:42", "img1")] = lambda: True
        rt._private_checks[("group:42", "img2")] = lambda: True
        rt._private_checks[("group:99", "img3")] = lambda: True
        # Turn 1 on media:image creates & binds URL
        t1 = rt.create_turn(
            scope="group:42", session_key="s42", generation=1, source_id="img1",
            requester="u1", account_alias="a1", profile_alias="p1",
            preset_version="pv1", preset="sys", text="画一只猫", target=target_g1,
            private_result=True, web_tool="image", channel="media:image",
        )
        assert rt._command("auto-prepare", {"turn_id": t1["turn_id"]})["ok"]
        assert rt._command("auto-claim", {"turn_id": t1["turn_id"], "attempt_id": "1" * 32})["ok"]
        c1 = rt._command("confirm", {
            "turn_id": t1["turn_id"], "account_alias": "a1",
            "conversation_url": "https://gemini.google.com/app/img42shared",
        })
        assert c1["ok"], f"Turn 1 confirm failed: {c1}"
        s1 = rt._command("submit-reply", {
            "turn_id": t1["turn_id"], "text": "",
            "media": [{"kind": "image", "url": "https://lh3.googleusercontent.com/cat1"}],
        })
        assert s1["ok"]

        # Turn 2 on SAME channel reuses the exact same URL and MUST NOT hit binding_conflict!
        t2 = rt.create_turn(
            scope="group:42", session_key="s42", generation=1, source_id="img2",
            requester="u1", account_alias="a1", profile_alias="p1",
            preset_version="pv1", preset="sys", text="把猫改成蓝色", target=target_g1,
            private_result=True, web_tool="image", channel="media:image",
        )
        p2 = rt._command("auto-prepare", {"turn_id": t2["turn_id"]})
        assert p2["ok"]
        assert p2["turn"]["conversation_url"] == "https://gemini.google.com/app/img42shared"
        assert rt._command("auto-claim", {"turn_id": t2["turn_id"], "attempt_id": "2" * 32})["ok"]
        c2 = rt._command("confirm", {
            "turn_id": t2["turn_id"], "account_alias": "a1",
            "conversation_url": "https://gemini.google.com/app/img42shared",
        })
        assert c2["ok"], f"Turn 2 channel reuse confirm failed: {c2}"
        assert rt._command("submit-reply", {
            "turn_id": t2["turn_id"], "text": "已改为蓝色猫咪",
        })["ok"]

        # Turn 3 from a DIFFERENT group MUST still be blocked with binding_conflict!
        t3 = rt.create_turn(
            scope="group:99", session_key="s99", generation=1, source_id="img3",
            requester="u2", account_alias="a1", profile_alias="p1",
            preset_version="pv1", preset="sys", text="越权复用", target=target_g2,
            private_result=True, web_tool="image", channel="media:image",
        )
        assert rt._command("auto-prepare", {"turn_id": t3["turn_id"]})["ok"]
        assert rt._command("auto-claim", {"turn_id": t3["turn_id"], "attempt_id": "3" * 32})["ok"]
        c3 = rt._command("confirm", {
            "turn_id": t3["turn_id"], "account_alias": "a1",
            "conversation_url": "https://gemini.google.com/app/img42shared",
        })
        assert not c3["ok"] and c3["error"] == "binding_conflict"

        # web.tool action in chat turn spawns child task turn with web_tool & channel
        t_chat = rt.create_turn(
            scope="group:42", session_key="s42", generation=1, source_id="chat_wt1",
            requester="u1", account_alias="a1", profile_alias="p1",
            preset_version="pv1", preset="sys", text="画张图", target=target_g1,
        )
        assert rt._command("auto-prepare", {"turn_id": t_chat["turn_id"]})["ok"]
        assert rt._command("confirm", {
            "turn_id": t_chat["turn_id"], "account_alias": "a1",
            "conversation_url": "https://gemini.google.com/app/chat42",
        })["ok"]
        wt = rt._command("submit-reply", {
            "turn_id": t_chat["turn_id"],
            "text": "好呀，我马上画！[end]\n[w:image_gen|画一只太空橘猫]",
        })
        assert wt["ok"]
        assert wt["task_turn"]["web_tool"] == "image"
        assert wt["task_turn"]["channel"] == "media:image"
    finally:
        rt.close()




def test_regression_tag_parser_v1_trailing_brackets_voice_spoken_and_legacy_rules(tmp_path):
    # 1. V1 tag followed by [[other]] on the same line must NOT fail with invalid_tag
    raw = '第一句 [[QQBOT:1 {"action":"reply.text","args":{}}]] 顺便看看 [[这个]]'
    parsed = parse_tagged_reply(raw, profile="legacy")
    assert not parsed.errors
    assert [b.text for b in parsed.bubbles] == ["第一句", "顺便看看 [[这个]]"]

    # 2. Standalone [v:happy|大家早安] populates bubble.text and clean_text
    pv = parse_tagged_reply("先打招呼[end]\n[v:happy|大家早安]", profile="compact")
    assert len(pv.bubbles) == 2
    assert pv.bubbles[1].text == "大家早安"
    assert "大家早安" in pv.clean_text

    # 3. export_plugin_tag_rules("legacy") must NOT include V2 compact markers
    leg_rules = export_plugin_tag_rules("legacy")
    assert "[[QQBOT:" in leg_rules["protect_markers"]
    assert "[end" not in leg_rules["protect_markers"]
    assert "[v:" not in leg_rules["protect_markers"]

    # 4. outgoing.py still rejects voice=False + emotion="happy" even when reply_tag_protocol="auto"
    from console_tools.broker import ConsoleBroker
    from console_tools.files import ConsoleFileError
    broker = ConsoleBroker(tmp_path / "voice_guard.sqlite3")
    vg_ctx = broker.issue_context({
        "namespace": "onebot:1",
        "scope": "group:1",
        "session_key": "s1",
        "generation": 1,
        "source_message_id": "m1",
        "sender_id": "u1",
        "is_group": True,
        "conversation_id": "1",
        "main_agent": True,
        "transport": "onebot",
        "reply_tag_protocol": "auto",
        "voice": {"enabled": True, "emotions": ["happy"]},
    }, tmp_path / "vg_dir")
    token = json.loads(Path(vg_ctx).read_text(encoding="utf-8"))["token"]
    with pytest.raises(ConsoleFileError) as exc_info:
        broker.reply(token, ["普通文字"], voice=False, emotion="happy")
    assert exc_info.value.code == "VOICE_INVALID"








def test_rust_cli_snapshots_and_spec_resources_in_sync():
    import os
    root = Path(os.environ.get("QQBOT_TEST_SOURCE_ROOT") or Path(__file__).resolve().parent)
    help_snap = json.loads((root / "rust_cli" / "src" / "help_snapshot.json").read_text(encoding="utf-8"))
    schema_snap = json.loads((root / "rust_cli" / "src" / "schema_snapshot.json").read_text(encoding="utf-8"))
    assert "web-task" in help_snap.get("actions", {})
    assert "web-task" in schema_snap.get("commands", {})
    assert "capability" in schema_snap["commands"]["web-task"].get("flags", {})
    spec_text = (root / "build_support" / "qqbot.spec").read_text(encoding="utf-8")
    assert "skills/web-protocol" in spec_text
    assert (root / "skills" / "web-protocol" / "SKILL.md").is_file()


# ---------------------------------------------------------------------------
# Boost v3 (2026-11-21):
# 1. Built-in protocol skill + startup skill reminder + sensitive tag recognition
# 2. File attachment duplicate paste bug fix (single dispatch + path/hash/turn dedup)
# 3. Built-in web memory archive skill + temporary conversation (delete-after-use)
# 4. Concise reusable query tags (2..8 chars) distillation & tag-boosted retrieval
# ---------------------------------------------------------------------------

def test_builtin_protocol_skill_startup_reminder_and_sensitive_tags(tmp_path):
    from bot_identity import IdentityStore
    from web_gemini_agent.skill_builder import (
        DEFAULT_MEMORY_ARCHIVE_SKILL_NAME,
        DEFAULT_WEB_SKILL_NAME,
        ensure_builtin_web_skills,
    )

    # 1. WebChatConfig defaults to built-in skills enabled out-of-the-box without manual filling
    wcfg = WebChatConfig(protocol_mode="compact")
    assert wcfg.web_skill_enabled is True
    assert wcfg.web_skill_name == DEFAULT_WEB_SKILL_NAME
    assert wcfg.memory_archive_skill_enabled is True
    assert wcfg.memory_archive_skill_name == DEFAULT_MEMORY_ARCHIVE_SKILL_NAME

    skills_info = ensure_builtin_web_skills(tmp_path, wcfg, voice_emotions=["happy", "gentle"], voice_character="小玉")
    assert Path(skills_info["protocol_path"]).is_file()
    assert Path(skills_info["archive_path"]).is_file()
    assert skills_info["protocol_skill"]["builtin"] is True
    assert "预设成长标签" in skills_info["protocol_skill"]["instructions"]
    assert "## 2. 语音与说话方式" in skills_info["protocol_skill"]["instructions"]

    # 2. Startup reminder is injected on the first turn of each bot startup (even when conversation is already bound!)
    rt = WebChatRuntime(
        tmp_path / "startup_skill.sqlite3",
        "onebot:1",
        validate=lambda t: True,
        deliver=lambda *a: {"status": "accepted"},
        config_provider=lambda: wcfg,
    )
    try:
        # Pre-bind the scope to simulate an existing conversation across bot restart
        assert rt._command("bind-url", {
            "scope": "group:100",
            "conversation_url": "https://gemini.google.com/app/existingchat100",
        })["ok"]

        t1 = rt.create_turn(
            scope="group:100", session_key="s100", generation=1, source_id="m1",
            requester="u1", account_alias="a1", profile_alias="p1",
            preset_version="pv1", preset="你是小玉", text="早安",
            target={"scope": "group:100", "conversation_id": "100", "is_group": True, "self_id": "1", "received_at": time.time(), "sequence": 0},
            voice_emotions=["happy", "gentle"], voice_character="小玉",
        )
        p1 = rt._command("auto-prepare", {"turn_id": t1["turn_id"]})
        assert p1["ok"]
        prompt1 = p1["turn"]["prompt"]
        assert prompt1.startswith(f"@{DEFAULT_WEB_SKILL_NAME} ")
        assert "〔内置协议 Skill 唤醒" in prompt1
        assert "输出形式（多气泡）" in prompt1
        assert "语音输出方式(小玉)" in prompt1
        assert "预设成长记录" in prompt1

        # Complete turn 1
        assert rt._command("confirm", {
            "turn_id": t1["turn_id"], "account_alias": "a1",
            "conversation_url": "https://gemini.google.com/app/existingchat100",
        })["ok"]
        assert rt._command("submit-reply", {"turn_id": t1["turn_id"], "text": "早安呀！"})["ok"]

        # Turn 2 in same startup does NOT repeat the long startup reminder block
        t2 = rt.create_turn(
            scope="group:100", session_key="s100", generation=1, source_id="m2",
            requester="u1", account_alias="a1", profile_alias="p1",
            preset_version="pv1", preset="你是小玉", text="第二句",
            target={"scope": "group:100", "conversation_id": "100", "is_group": True, "self_id": "1", "received_at": time.time(), "sequence": 0},
        )
        p2 = rt._command("auto-prepare", {"turn_id": t2["turn_id"]})
        assert p2["ok"]
        assert "〔内置协议 Skill 唤醒" not in p2["turn"]["prompt"]
    finally:
        rt.close()

    # 3. Sensitive tag recognition for inline task, voice, preset growth, memory tags (aliases + full-width/half-width)
    raw_sentence = (
        "哼，我才没有特意记呢！[语音:傲娇|べ、別に覚えてないんだからね！][结束]"
        "[预设成长:开发者喜欢口嫌体正直的吐槽|互动时保持自信俏皮的反击风格]"
        "[任务:截图复盘|对比分析雪村奈々子长截图与本尊设定的差异]"
        "[记忆:风魔小玉]"
    )
    parsed = parse_tagged_reply(raw_sentence, profile="auto")
    assert not parsed.errors
    assert len(parsed.bubbles) == 1
    assert parsed.bubbles[0].text == "哼，我才没有特意记呢！"
    assert parsed.bubbles[0].voice == {"emotion": "傲娇", "spoken_text": "べ、別に覚えてないんだからね！"}
    act_map = {a["action"]: a["args"] for a in parsed.actions}
    assert act_map["preset.growth"] == {
        "observation": "开发者喜欢口嫌体正直的吐槽",
        "proposal": "互动时保持自信俏皮的反击风格",
    }
    assert act_map["task.run"] == {
        "title": "截图复盘",
        "instruction": "对比分析雪村奈々子长截图与本尊设定的差异",
    }
    assert act_map["memory.query"] == {"query": "风魔小玉"}

    # Natural brackets with full-width colons also recognized sensitively
    nat_parsed = parse_tagged_reply("收到啦！【语音：开心｜了解！】 【预设成长：主人喜欢精简标签｜归档时输出2到8字短标签】", profile="auto")
    assert not nat_parsed.errors
    assert nat_parsed.bubbles[0].voice == {"emotion": "开心", "spoken_text": "了解！"}
    assert any(a["action"] == "preset.growth" for a in nat_parsed.actions)

    # Console Agent outgoing._expand_tagged_texts applies preset.growth directly to IdentityStore
    id_db = tmp_path / "growth_id.sqlite3"
    id_store = IdentityStore(id_db)
    broker = ConsoleBroker(tmp_path / "growth_broker.sqlite3")
    ctx_payload = {
        "reply_tag_protocol": "auto",
        "identity_database": str(id_db),
        "identity_owner": "persona:kodama",
        "source_message_id": "msg_g1",
        "voice": {"enabled": False, "emotions": []},
    }
    expanded = broker._expand_tagged_texts(
        ctx_payload,
        ["记好啦！[end][g:主人要求精简标签|以后总结记忆都用2-8字精简短标签]"],
    )
    assert len(expanded) == 1 and expanded[0][0] == "记好啦！"
    saved_preset = id_store.preset("persona:kodama")
    assert "以后总结记忆都用2-8字精简短标签" in saved_preset["text"]
    assert saved_preset["revision"] == 1






def test_memory_system_concise_query_tags_distillation_and_retroactive_migration(tmp_path):
    """Verify long sentence-like tags (from user screenshot) are distilled into <=8 char reusable tags and retroactive DB migration works."""
    from bot_identity import IdentityStore
    from structured_memory import compact_query_tags

    long_screenshot_tags = [
        "正版风魔小玉的绝对自信与不可撼动地位确立",
        "雪村奈々子长截图复盘与小玉“本尊评判”（仿其形难得其神）",
        "小玉一针见血点破开发者“睹物思人”的口嫌体正直心理",
        "雪村奈々子主动索求“语音挨骂”",
        "语音接口未修“大失败”戏剧性反转与小玉爆笑反嘲",
    ]
    concise = compact_query_tags(long_screenshot_tags, limit=12, max_len=8)
    assert concise
    for t in concise:
        assert 2 <= len(t) <= 8, f"Tag {t!r} exceeded 8 chars!"
        assert "，" not in t and "（" not in t and "“" not in t
    # Key reusable entities & concepts must be preserved
    joined = " ".join(concise)
    assert "风魔小玉" in joined
    assert "本尊评判" in joined or "雪村奈々子" in joined
    assert "睹物思人" in joined or "口嫌体正直" in joined
    assert "语音挨骂" in joined
    assert "大失败" in joined or "语音接口" in joined

    # Retroactive migration in IdentityStore: pre-populate an event with long tags in SQLite, then re-open IdentityStore
    db_path = tmp_path / "legacy_long_tags.sqlite3"
    store1 = IdentityStore(db_path)
    owner, scope = "persona:kodama", "onebot:account_1:group:2000000001"
    with store1.connect() as db:
        raw_event = {
            "title": "小玉与奈々子截图复盘及语音测试",
            "summary": "复盘了雪村奈々子长截图，测试了语音接口挨骂反转。",
            "started_at": "2026-11-21T08:00:00+00:00",
            "ended_at": "2026-11-21T08:30:00+00:00",
            "people": ["u1"],
            "tags": long_screenshot_tags,
            "status": "resolved",
        }
        db.execute(
            "INSERT INTO memory_events(owner,scope,id,data,revision,deleted,updated) VALUES(?,?,?,?,1,0,?)",
            (owner, scope, "ev_legacy_1", json.dumps(raw_event, ensure_ascii=False), time.time()),
        )

    # Re-opening IdentityStore triggers prepare_structured() which retroactively compacts tags > 8 chars
    store2 = IdentityStore(db_path)
    migrated = store2.event(owner, scope, "ev_legacy_1")
    assert all(2 <= len(t) <= 8 for t in migrated["tags"])

    # Fast tag/keyword search hits immediately with tag bonus and formats [#tag] snippet prefix
    search_res = store2.search_memory(owner, scope, "风魔小玉 语音挨骂", limit=5)
    assert len(search_res["events"]) == 1
    hit = search_res["events"][0]
    assert hit["id"] == "ev_legacy_1"
    assert hit["snippet"].startswith("[#")
    assert search_res["query_tags"]


def test_proactive_turn_does_not_steal_startup_skill_reminder_and_rebind_preserves_reminder(tmp_path):
    """Ensure an idle proactive turn or an unsubmitted rebind never swallows the first real chat turn's startup skill reminder."""
    from web_gemini_agent.skill_builder import DEFAULT_WEB_SKILL_NAME

    wcfg = WebChatConfig(protocol_mode="compact")
    rt = WebChatRuntime(
        tmp_path / "proactive_reminder.sqlite3",
        "onebot:1",
        validate=lambda t: True,
        deliver=lambda *a: {"status": "accepted"},
        config_provider=lambda: wcfg,
    )
    try:
        # 1. An idle proactive turn runs first (which has no voice_emotions)
        tp = rt.create_turn(
            scope="group:200", session_key="s200", generation=1, source_id="proactive:1",
            requester="proactive_idle", account_alias="a1", profile_alias="p1",
            preset_version="pv1", preset="你是小玉", text="空闲话题",
            target={"scope": "group:200", "conversation_id": "200", "is_group": True, "self_id": "1", "received_at": time.time(), "sequence": 0},
            turn_kind="proactive", proactive=True, allow_skip=True,
        )
        pp = rt._command("auto-prepare", {"turn_id": tp["turn_id"]})
        assert pp["ok"]
        assert "〔内置协议 Skill 唤醒" not in pp["turn"]["prompt"]
        # Cancel proactive turn when real message arrives
        rt.cancel_pending_proactive("group:200")

        # 2. Now the first real user message arrives with voice_emotions
        t1 = rt.create_turn(
            scope="group:200", session_key="s200", generation=1, source_id="m_real_1",
            requester="u1", account_alias="a1", profile_alias="p1",
            preset_version="pv1", preset="你是小玉", text="你好小玉",
            target={"scope": "group:200", "conversation_id": "200", "is_group": True, "self_id": "1", "received_at": time.time(), "sequence": 0},
            voice_emotions=["happy", "tsundere"], voice_character="小玉",
        )
        p1 = rt._command("auto-prepare", {"turn_id": t1["turn_id"]})
        assert p1["ok"]
        assert "〔内置协议 Skill 唤醒" in p1["turn"]["prompt"]
        assert "语音输出方式(小玉)" in p1["turn"]["prompt"]
        assert "happy/tsundere" in p1["turn"]["prompt"]

        # 3. If the user rebinds t1 before it is submitted, re-preparing t1 STILL includes the startup reminder!
        assert rt._command("rebind", {"turn_id": t1["turn_id"]})["ok"]
        p1_rebound = rt._command("auto-prepare", {"turn_id": t1["turn_id"]})
        assert p1_rebound["ok"]
        assert "〔内置协议 Skill 唤醒" in p1_rebound["turn"]["prompt"]
        assert f"@{DEFAULT_WEB_SKILL_NAME}" in p1_rebound["turn"]["prompt"]
    finally:
        rt.close()














def test_v5_ephemeral_archive_json_preserves_literal_bracket_tags(tmp_path):
    """Archive JSON discussing literal [语音:...] or [任务:...] tags must NOT be rejected or mutated by tag_parser."""
    from webchat_integration import QQWebChat

    rt = WebChatRuntime(
        tmp_path / "archive_tags.sqlite3",
        "onebot:1",
        validate=lambda t: True,
        deliver=lambda *a: {"status": "accepted"},
        visible=lambda t: True,
    )
    try:
        rt._private_checks[("onebot:1:memory_archive", "arch-tags-1")] = lambda: None
        turn = rt.create_turn(
            scope="onebot:1:memory_archive",
            session_key="group_summary_123",
            generation=0,
            source_id="arch-tags-1",
            requester="memory_archiver",
            account_alias="default",
            profile_alias="default",
            preset_version="memory_archive_v1",
            preset="",
            text="@qqbot-memory-archiver\n{}",
            target={"scope": "onebot:1:memory_archive", "conversation_id": "123", "is_group": True, "message_id": "m1"},
            private_result=True,
            ephemeral=True,
        )
        tid = turn["turn_id"]
        import uuid
        assert rt._command("auto-prepare", {"turn_id": tid})["ok"]
        assert rt._command("auto-claim", {"turn_id": tid, "attempt_id": uuid.uuid4().hex})["ok"]
        assert rt._command("confirm", {"turn_id": tid, "account_alias": "default", "conversation_url": "https://gemini.google.com/app"})["ok"]
        archive_json = '```json\n{"summary": "群友测试了[语音:开心|哼]和[任务:检查日志]标签", "key_topics": ["语音标签", "任务标签"]}\n```'
        sub = rt._command("submit-reply", {"turn_id": tid, "text": archive_json})
        assert sub["ok"], f"Ephemeral archive reply was wrongly rejected: {sub}"
        with rt._db() as db:
            stored = rt._get(db, tid)
        assert stored["reply_text"] == archive_json
        extracted = QQWebChat._extract_archive_json(stored["reply_text"])
        parsed = json.loads(extracted)
        assert "[语音:开心|哼]" in parsed["summary"]
        assert "[任务:检查日志]" in parsed["summary"]
    finally:
        rt.close()




def test_v5_sensitive_tag_parser_colon_voice_and_memory_query_aliases():
    """Single-sentence natural colon voice tags and [查记忆:...] aliases must parse sensitively without leakage."""
    from web_gemini_agent.tag_parser import parse_tagged_reply

    p1 = parse_tagged_reply("【语·开心：哼，笨蛋】【查·日志】【长·记住他怕辣|以后别推辣菜】", profile="auto")
    assert [a["action"] for a in p1.actions] == ["reply.voice", "task.run", "preset.growth"]
    assert p1.actions[0]["args"] == {"emotion": "开心", "spoken_text": "哼，笨蛋"}
    assert len(p1.bubbles) == 1 and p1.bubbles[0].text == "哼，笨蛋"

    p2 = parse_tagged_reply("没问题[查记忆:风魔小玉][预设成长:爱喝奶茶|记住她爱喝奶茶]", profile="auto")
    assert [a["action"] for a in p2.actions] == ["memory.query", "preset.growth"]
    assert p2.actions[0]["args"]["query"] == "风魔小玉"
    assert "[查记忆:" not in p2.clean_text


def test_v5_compact_query_tags_real_archive_quality_and_legacy_search_read_compaction(tmp_path):
    """Verify compact_query_tags handles real archive phrases cleanly (no mid-word chops, preserves 本尊评判,
    splits 雪村奈々子长截图) and IdentityStore.search_memory/events compact legacy tags on read."""
    from bot_identity import IdentityStore
    from structured_memory import compact_query_tags

    # 1. Previously broken legacy memory_events tags
    legacy_tags = ["风魔小玉", "自信", "不可撼动", "本尊评判", "雪村奈々子长截图", "小玉"]
    comp1 = compact_query_tags(legacy_tags, limit=10, max_len=8)
    assert "风魔小玉" in comp1
    assert "本尊评判" in comp1
    assert "雪村奈々子" in comp1
    assert "雪村奈々子长截图" not in comp1

    # 2. Other real live archive topics must never produce mid-word chops or glued internal spaces
    live_topics = [
        "网页端功能接口缺失排查（语音发送未生效）",
        "反重力旧版特性（野性哈气、独立自主）与新实例的落差比对",
        "控制台“自动提交”机制验证与自动化限制发现",
        "新版本系统连通性实测",
        "184 个事件碎片总览（技术攻坚、音游冲榜、十三万字论文、群友日常）",
    ]
    comp2 = compact_query_tags(live_topics, limit=12, max_len=8)
    for tag in comp2:
        assert " " not in tag, f"Tag must not contain internal space: {tag!r}"
        assert tag not in ("网页端功能接", "新版本系统连", "184 个事", "落差比", "个事件"), f"Butchered tag: {tag!r}"
    assert "自动提交" in comp2 and "网页端" in comp2

    # 3. IdentityStore.search_memory and events() compact legacy long tags on read without mutating SQLite
    db_path = tmp_path / "legacy_read_search.sqlite3"
    store = IdentityStore(db_path)
    long_tags = [
        "正版风魔小玉的绝对自信与不可撼动地位确立",
        "语音接口未修“大失败”戏剧性反转与小玉爆笑反嘲",
    ]
    with store.connect() as db:
        db.execute(
            "INSERT INTO memory_events(owner,scope,id,data,revision,deleted,updated) VALUES(?,?,?,?,1,0,?)",
            (
                "owner1",
                "group:1",
                "ev_raw_legacy",
                json.dumps(
                    {
                        "title": "小玉语音测试",
                        "summary": "语音接口未修导致大失败",
                        "started_at": "2026-11-21",
                        "people": ["u1"],
                        "tags": long_tags,
                        "status": "historical",
                    },
                    ensure_ascii=False,
                ),
                time.time(),
            ),
        )
    res = store.search_memory("owner1", "group:1", "#风魔小玉 #语音接口", limit=5)
    assert len(res["events"]) == 1
    hit = res["events"][0]
    assert "风魔小玉" in hit["tags"] and "语音接口" in hit["tags"]
    assert all(len(t) <= 8 for t in hit["tags"])
    assert "[#风魔小玉" in hit["snippet"]
    evs = store.events("owner1", "group:1", tag="语音接口")
    assert len(evs["events"]) == 1 and all(len(t) <= 8 for t in evs["events"][0]["tags"])
    # Disk row untouched
    with store.connect() as db:
        disk = json.loads(db.execute("SELECT data FROM memory_events WHERE id='ev_raw_legacy'").fetchone()[0])
    assert disk["tags"] == long_tags
















"""Regression tests for 2026-11-24 bugfixes and natural-tone refinements."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from agent_mailbox import AgentMailbox
from console_tools.broker import ConsoleBroker
from web_gemini_agent.interconnect import execute_web_to_agent_command
from web_gemini_agent.skill_builder import build_web_protocol_skill
from webchat_integration import build_gem_instructions


def _issue_main_context(broker: ConsoleBroker, tmp_path: Path, *, sender_id: str = "master_1"):
    return broker.issue_context(
        {
            "namespace": "ns1",
            "scope": "onebot:acc:group:1001",
            "session_key": "onebot_group_1001",
            "generation": 1,
            "sender_id": sender_id,
            "is_group": True,
            "conversation_id": "1001",
            "main_agent": True,
            "turn_managed": True,
            "is_master": True,
            "output_dir": str(tmp_path / "out"),
        },
        tmp_path / "ctx",
    )


def test_broker_records_all_speakers_for_messages(tmp_path: Path):
    broker = ConsoleBroker(tmp_path / "console.sqlite3")
    broker.record_message("ns1", "onebot:acc:group:1001", "m1", "member_a", "大家好", 100.0)
    broker.record_message("ns1", "onebot:acc:group:1001", "m2", "member_b", "今天吃啥", 101.0)
    broker.record_message("ns1", "onebot:acc:group:1001", "m3", "master_1", "看看群里", 102.0)

    ctx_path = _issue_main_context(broker, tmp_path)
    _, token = ConsoleBroker.from_context(ctx_path)
    msgs = broker.messages(token, limit=10)
    assert [m["sender_id"] for m in msgs] == ["member_a", "member_b", "master_1"]
    assert [m["text"] for m in msgs] == ["大家好", "今天吃啥", "看看群里"]


def test_subagent_mailbox_stop_start_status_and_read_enhancements(tmp_path: Path):
    broker = ConsoleBroker(tmp_path / "console.sqlite3")
    ctx_path = _issue_main_context(broker, tmp_path)
    _, token = ConsoleBroker.from_context(ctx_path)
    mailbox = AgentMailbox(broker)

    created = mailbox.operate(token, "create", name="资料员", task_type="search", text="查一下资料")
    agent_id = created["id"]

    # List should include queue/unread/last_message metadata
    listed = mailbox.operate(token, "list")["agents"]
    assert len(listed) == 1
    assert listed[0]["queued_count"] == 1
    assert listed[0]["last_message"]["direction"] == "to_agent"

    # Stop pauses the subagent and cancels queued work without permanently closing
    stopped = mailbox.operate(token, "stop", name="资料员")
    assert stopped["state"] == "paused"
    status = mailbox.operate(token, "status", agent_id=agent_id)
    assert status["state"] == "paused"
    assert status["queued"] == []

    # Start resumes the paused subagent and can immediately enqueue a new task
    started = mailbox.operate(token, "start", name="资料员", text="继续查第二部分")
    assert started["state"] == "queued"

    # Latest read + direction filter
    read_res = mailbox.operate(token, "read", name="资料员", direction="to_agent", latest=True, limit=1)
    assert len(read_res["messages"]) == 1
    assert read_res["messages"][0]["text"] == "继续查第二部分"


def test_web_cli_bridge_messages_and_agents_control(tmp_path: Path):
    broker = ConsoleBroker(tmp_path / "console.sqlite3")
    broker.record_message("ns1", "onebot:acc:group:1001", "m1", "member_a", "群友消息", 100.0)
    coordinator = SimpleNamespace(
        namespace="ns1",
        broker=broker,
        agents=SimpleNamespace(mailbox=AgentMailbox(broker)),
        directory=lambda key: tmp_path / "sess",
    )
    app_cfg = SimpleNamespace(
        webchat=SimpleNamespace(allow_agent_delegation=True, agent_tool_whitelist=["cli", "agent", "memory"]),
        bot=SimpleNamespace(
            is_master=lambda g, u: u == "master_1",
            is_admin=lambda g, u, r="": False,
            get_work_permissions=lambda g: SimpleNamespace(model_dump=lambda: {"access": "all", "allowlist": []}),
        ),
    )
    client = SimpleNamespace(
        app_config=app_cfg,
        ai=SimpleNamespace(_sessions={}, get_or_create_session=lambda k: SimpleNamespace(generation=1)),
    )
    webchat = SimpleNamespace(
        coordinator=coordinator,
        client=client,
        validate=lambda turn: True,
        contexts={},
    )
    turn = {
        "turn_id": "t1",
        "scope": "onebot:acc:group:1001",
        "session_key": "onebot_group_1001",
        "source_id": "m_src",
        "requester": "master_1",
        "target": {"conversation_id": "1001", "is_group": True},
    }
    res = asyncio.run(execute_web_to_agent_command(webchat, turn, "cli.run", {"command": "messages", "params": {"limit": 5}}))
    assert res["command"] == "messages"
    assert len(res["messages"]) == 1
    assert res["messages"][0]["sender_id"] == "member_a"

    spawned = asyncio.run(execute_web_to_agent_command(webchat, turn, "cli.run", {"command": "agents", "params": {"operation": "create", "text": "查日志"}}))
    assert spawned["tool"] == "subagent"
    aid = spawned["result"]["id"]

    stopped = asyncio.run(execute_web_to_agent_command(webchat, turn, "cli.run", {"command": "agents", "params": {"operation": "stop", "agent_id": aid}}))
    assert stopped["result"]["state"] == "paused"


def test_prompts_and_skills_avoid_prohibitive_and_rp_awareness_tone():
    persona = SimpleNamespace(name="雪村樱吹雪", prompt="你是哥哥的妹妹。")
    bot_cfg = SimpleNamespace(enable_action_descriptions=True, reply_char_limit=120)
    wc_cfg = SimpleNamespace(soft_reply_chars=120, protocol_mode="natural", tag_profile_custom={})
    inst = build_gem_instructions(persona, bot_cfg, wc_cfg)
    for bad in ("角色设定", "严禁", "禁用", "作为AI", "v2.1"):
        assert bad not in inst

    skill = build_web_protocol_skill(wc_cfg, bot_cfg)
    for bad in ("严禁", "禁用", "禁止向群友", "v2.1 拟人", "作为AI"):
        assert bad not in skill["instructions"]


def test_per_turn_markers_and_context_are_invisible_and_natural():
    from agent_transcript import select_request_rows
    from antigravity_client import _make_request_marker
    from main_chat import _web_turn_context

    marker = _make_request_marker()
    assert len(marker) == 12
    assert "qqbot_input" not in marker
    assert marker.strip("\u200b\u200c\u200d\u2060") == ""

    rows = [
        {"step_index": 1, "type": "USER_INPUT", "content": "上一句"},
        {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "旧回复"},
        {"step_index": 3, "type": "USER_INPUT", "content": "你好呀" + marker},
        {"step_index": 4, "type": "PLANNER_RESPONSE", "status": "DONE", "content": "来啦！"},
    ]
    selected, found, interrupted = select_request_rows(rows, 0, marker)
    assert found and not interrupted
    assert len(selected) == 2
    assert selected[-1]["content"] == "来啦！"

    ctx = SimpleNamespace(is_group=True, message_id="m2", text="今天吃啥")
    turn_ctx = _web_turn_context(ctx, {"sender": "小明"}, [{"id": "m1", "sender_name": "小红", "text": "好饿"}])
    assert "应答风格" not in turn_ctx
    assert "群聊 · 小明" in turn_ctx
    assert "小红：好饿" in turn_ctx

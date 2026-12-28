"""End-to-end and unit tests for the redesigned Gemini webpage workflow:
1. Unrestricted built-in browser HTTP/HTTPS navigation, address bar normalization, and new-window handling.
2. Tag-driven reply vs new-conversation task delegation, Enter-key submission, and task memory persistence.
3. Disabled background autonomous activities with enabled idle proactive topics on web_gemini_manual.
4. Humanized CDP interaction, fixed-ratio layout fallback, and Gemini Gem persona management.
"""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import re
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest

from config import AppConfig
from group_memory import GroupMemoryManager
from model_backend import create_ai_client
from persona_manager import PersonaManager, PersonaPreset
from web_gemini_agent.manual import WebChatRuntime
from web_gemini_agent.tag_parser import parse_web_reply
from web_gemini_agent.urls import (
    GEMINI_APP_URL,
    GEMINI_GEMS_CREATE_URL,
    extract_gem_id,
    gem_start_url_from_any,
    is_gemini_conversation_url,
    is_gemini_gem_url,
    is_gemini_start_url,
    is_matching_new_chat_transition,
)
from webchat_integration import build_gem_instructions


# ---------------------------------------------------------------------------
# 1. Unrestricted built-in browser navigation & URL utilities
# ---------------------------------------------------------------------------



def test_gemini_url_helpers_cover_app_gems_and_multiaccount():
    assert is_gemini_start_url("https://gemini.google.com/app")
    assert is_gemini_start_url("https://gemini.google.com/u/0/app")
    assert is_gemini_start_url("https://gemini.google.com/gem/abc123")
    assert is_gemini_start_url("https://gemini.google.com/u/1/gem/abc123")
    assert not is_gemini_start_url("https://gemini.google.com/app/chat1")

    assert is_gemini_conversation_url("https://gemini.google.com/app/chat1")
    assert is_gemini_conversation_url("https://gemini.google.com/u/0/app/chat1")
    assert is_gemini_conversation_url("https://gemini.google.com/gem/abc123/chat1")
    assert is_gemini_conversation_url("https://gemini.google.com/u/2/gem/abc123/chat1")
    assert not is_gemini_conversation_url("https://gemini.google.com/gem/abc123")

    assert is_gemini_gem_url("https://gemini.google.com/gem/abc123")
    assert extract_gem_id("https://gemini.google.com/gem/abc123/chat9") == "abc123"
    assert gem_start_url_from_any("https://gemini.google.com/gem/abc123/chat9") == "https://gemini.google.com/gem/abc123"

    assert is_matching_new_chat_transition("https://gemini.google.com/app", "https://gemini.google.com/app/c1")
    assert is_matching_new_chat_transition("https://gemini.google.com/gem/g1", "https://gemini.google.com/gem/g1/c1")
    assert is_matching_new_chat_transition("https://gemini.google.com/gem/g1", "https://gemini.google.com/app/c1")
    assert not is_matching_new_chat_transition("https://gemini.google.com/gem/g1", "https://gemini.google.com/gem/g2/c1")


# ---------------------------------------------------------------------------
# 2. Tag parser (sentence-end + task.run) and end-to-end task delegation + memory
# ---------------------------------------------------------------------------

def test_tag_parser_sentence_end_and_task_run_and_safety():
    # Sentence-end reply tag is cleanly stripped.
    inline = parse_web_reply('今天天气很舒服呀！[[QQBOT:1 {"action":"reply.text","args":{}}]]')
    assert inline.clean_text == "今天天气很舒服呀！"
    assert inline.action is None and not inline.errors

    # Task tag (standalone and sentence-end, including inner brackets [[1, 2]]).
    task_standalone = parse_web_reply(
        '[[QQBOT:1 {"action":"task.run","args":{"instruction":"分析 [[1, 2]] 的含义","title":"括号分析"}}]]'
    )
    assert task_standalone.clean_text == ""
    assert task_standalone.action == {
        "action": "task.run",
        "args": {"instruction": "分析 [[1, 2]] 的含义", "title": "括号分析"},
    }
    assert not task_standalone.errors

    task_inline = parse_web_reply(
        '我来帮你查一下 [[QQBOT:1 {"action":"task.run","args":{"instruction":"查询东京天气"}}]]'
    )
    assert task_inline.clean_text == "我来帮你查一下"
    assert task_inline.action == {"action": "task.run", "args": {"instruction": "查询东京天气"}}
    assert not task_inline.errors

    # Inline backticks and blockquotes and code fences remain inert.
    code_span = parse_web_reply('示例标签：`[[QQBOT:1 {"action":"task.run","args":{"instruction":"evil"}}]]`')
    assert code_span.action is None and not code_span.errors

    quoted = parse_web_reply('> [[QQBOT:1 {"action":"task.run","args":{"instruction":"evil"}}]]')
    assert quoted.action is None

    # Invalid / empty / duplicate task tags are rejected without leaking raw tag text.
    empty_inst = parse_web_reply('正文\n[[QQBOT:1 {"action":"task.run","args":{"instruction":"   "}}]]')
    assert empty_inst.action is None and empty_inst.errors == ["invalid_action"]
    assert "[[QQBOT:" not in empty_inst.clean_text

    extra_arg = parse_web_reply('正文\n[[QQBOT:1 {"action":"task.run","args":{"instruction":"x","bad":1}}]]')
    assert extra_arg.action is None and extra_arg.errors == ["invalid_action"]

    mid_text = parse_web_reply('前面 [[QQBOT:1 {"action":"reply.text","args":{}}]] 后面')
    assert mid_text.action is None and mid_text.errors == ["invalid_tag"]
    assert "[[QQBOT:" not in mid_text.clean_text




def test_task_turn_cannot_spawn_recursive_task_or_skip(tmp_path):
    runtime = WebChatRuntime(str(tmp_path / "state.db"), "bot", validate=lambda turn: True, deliver=None)
    try:
        main = runtime.create_turn(
            scope="g", session_key="s", generation=1, source_id="1", requester="u",
            account_alias="a", profile_alias="p", preset_version="v", preset="p",
            text="帮我查资料", target={"is_group": True}, allow_skip=True,
        )
        assert runtime._command("auto-prepare", {"turn_id": main["turn_id"]})["ok"]
        assert runtime._command("confirm", {
            "turn_id": main["turn_id"], "account_alias": "a",
            "conversation_url": "https://gemini.google.com/app/main1",
        })["ok"]
        task_tag = '[[QQBOT:1 {"action":"task.run","args":{"instruction":"执行查询","title":"查询"}}]]'
        first = runtime._command("submit-reply", {"turn_id": main["turn_id"], "text": task_tag})
        assert first["ok"] and first["turn"]["reply"] == "task_dispatched"
        child_id = first["task_turn"]["turn_id"]
        # Idempotent replay does NOT create a second task turn.
        replay = runtime._command("submit-reply", {"turn_id": main["turn_id"], "text": task_tag})
        assert replay["ok"]
        with runtime._db() as db:
            assert db.execute("SELECT COUNT(*) FROM webchat_turns").fetchone()[0] == 2

        assert runtime._command("auto-prepare", {"turn_id": child_id})["ok"]
        assert runtime._command("confirm", {
            "turn_id": child_id, "account_alias": "a",
            "conversation_url": "https://gemini.google.com/app/task1",
        })["ok"]
        # Recursive task.run without clean text is rejected.
        rec = runtime._command("submit-reply", {"turn_id": child_id, "text": task_tag})
        assert not rec["ok"] and rec["error"] == "invalid_reply"
        # reply.skip on a task turn is rejected.
        skip = runtime._command("submit-reply", {
            "turn_id": child_id, "text": '[[QQBOT:1 {"action":"reply.skip","args":{}}]]',
        })
        assert not skip["ok"] and skip["error"] == "empty_reply"
    finally:
        runtime.close()


# ---------------------------------------------------------------------------
# 2B. CDP Enter-key submission & humanized click tests on StudioBrowserHost
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# 2C & 4B. StudioBrowserHost.create_gem humanized CDP trajectory + plugin contract
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# 3. Disabled autonomous activities + enabled idle proactive topics on web_gemini_manual
# ---------------------------------------------------------------------------

def test_web_mode_disables_autonomous_activities_but_allows_idle_topics(tmp_path, monkeypatch):
    async def scenario():
        from agent_core.runtime import for_client
        from exploration import ensure_exploration
        from onebot_client import OneBotClient

        monkeypatch.chdir(tmp_path)
        cfg = AppConfig(model_backend={"backend": "web_gemini_manual"})
        cfg.bot.memory_enabled = False
        cfg.bot.autonomous_enabled = False  # Intentionally OFF: no passive group spam!
        cfg.bot.proactive_chat_enabled = True  # Idle topics ON!
        cfg.bot.proactive_interval_minutes = 1
        cfg.bot.never_sleep = True
        cfg.bot.self_activity_enabled = True
        cfg.sandbox.enabled = True
        cfg.sandbox.autonomous_enabled = True
        cfg.bot.runtime_database_path = str(tmp_path / "runtime.sqlite3")

        ai = create_ai_client(cfg, sessions_file=str(tmp_path / "sessions.json"))
        bot = OneBotClient(cfg, ai, PersonaManager(str(tmp_path / "personas.yaml")),
                           GroupMemoryManager(storage_dir=str(tmp_path / "memory")))
        bot.self_id = "999"
        bot._identity_confirmed = True
        bot._is_running = True
        bot._is_ws_connected = lambda: True
        bot.send_action = AsyncMock(return_value={"status": "ok", "retcode": 0, "data": {"message_id": "idle-1"}})

        coord = bot._get_main_coordinator()
        key = bot._chat_session_key("onebot_group_77777")
        try:
            # All background autonomous activities stay firmly disabled.
            assert for_client(bot) is None
            assert ensure_exploration(coord, key, force=True) is None
            await coord.schedule_self_activity()
            await coord.schedule_activity_reviews()
            await coord.schedule_learning()
            assert not coord.self_activity_tasks
            assert not coord.activity_review_tasks

            # Observe one group message 70s ago (> 1 min idle interval).
            import time as _time
            base = _time.time() - 70.0
            bot._proactive_chat.observe("77777", "m-anchor", received_at=base)
            bot._proactive_chat.tick()
            if bot._runtime:
                await asyncio.gather(*list(bot._runtime.chat_workers.values()))

            runtime = coord.webchat.runtime
            queued = runtime._command("auto-next", {})["turn"]
            assert queued is not None
            assert queued["turn_kind"] == "proactive"
            assert queued["proactive"] is True

            # Calling tick() again while a turn is pending does NOT pile up duplicate turns.
            with patch("time.time", return_value=_time.time() + 200):
                bot._proactive_chat.tick()
                if bot._runtime:
                    await asyncio.gather(*list(bot._runtime.chat_workers.values()))
            with runtime._db() as db:
                assert db.execute("SELECT COUNT(*) FROM webchat_turns").fetchone()[0] == 1

            # Prepare, confirm, and submit an idle topic reply -> delivered WITHOUT reply_to quote.
            prep = runtime._command("auto-prepare", {"turn_id": queued["turn_id"]})
            assert prep["ok"] and "reply.skip" in prep["turn"]["prompt"]
            assert "task.run" not in prep["turn"]["prompt"]
            assert runtime._command("confirm", {
                "turn_id": queued["turn_id"], "account_alias": "default",
                "conversation_url": "https://gemini.google.com/app/group777",
            })["ok"]
            assert runtime._command("submit-reply", {
                "turn_id": queued["turn_id"],
                "text": '大家晚上吃什么呀？[[QQBOT:1 {"action":"reply.text","args":{}}]]',
            })["ok"]
            await runtime._poll()
            bot.send_action.assert_awaited_once()
            segments = bot.send_action.await_args.args[1]["message"]
            assert [seg["type"] for seg in segments] == ["text"]
            assert segments[0]["data"]["text"] == "大家晚上吃什么呀？"
            assert "77777" in bot._last_autonomous_reply_time

            # New incoming message immediately cancels a pending proactive idle turn!
            state = bot._proactive_chat.groups["77777"]
            state.last_incoming = _time.time() - 120.0
            state.last_reply = _time.time() - 120.0
            state.last_attempt = _time.time() - 120.0
            bot._proactive_chat.tick()
            if bot._runtime:
                await asyncio.gather(*list(bot._runtime.chat_workers.values()))
            second = runtime._command("auto-next", {})["turn"]
            assert second is not None and second["proactive"] is True
            bot._proactive_chat.observe("77777", "m-fresh", received_at=_time.time())
            status = runtime._command("status", {"turn_id": second["turn_id"]})["turn"]
            assert status["handoff"] == "cancelled"
        finally:
            await bot._close_runtime()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 4. Humanized layout resolution & Gemini Gem character management
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# 5. Deep review regressions: unsafe schemes, query URLs, tag edge cases,
#    panel visibility, busy-guard, private task continuity, official proactive,
#    multi-scope concurrency, and JS DOM plugin safety
# ---------------------------------------------------------------------------

def test_query_gemini_urls_normalization():
    from web_gemini_agent.urls import normalize_gemini_url, is_gemini_gem_management_url

    # Gemini URLs with locale/account query strings normalize cleanly while strict DB checks stay canonical.
    assert normalize_gemini_url("https://gemini.google.com/app?hl=zh-CN") == "https://gemini.google.com/app"
    assert normalize_gemini_url("https://gemini.google.com/app/c1?authuser=0#top") == "https://gemini.google.com/app/c1"
    assert is_gemini_gem_management_url("https://gemini.google.com/gems/create?hl=zh-CN")
    assert not is_gemini_conversation_url("https://gemini.google.com/app/c1?hl=zh-CN")
    assert extract_gem_id("https://gemini.google.com/gems/edit/g123?hl=zh-CN") == "g123"
    assert gem_start_url_from_any("https://gemini.google.com/gems/edit/g123?hl=zh-CN") == "https://gemini.google.com/gem/g123"
    assert gem_start_url_from_any("https://gemini.google.com/u/1/gems/edit/g123") == "https://gemini.google.com/u/1/gem/g123"
    assert is_matching_new_chat_transition("https://gemini.google.com/gem/g1?hl=zh-CN", "https://gemini.google.com/gem/g1/c9?hl=zh-CN")


def test_tag_parser_stray_backtick_and_trailing_punctuation():
    # Unpaired backtick before an active task.run containing inline backticks must not swallow the tag.
    res = parse_web_reply('一个反引号 ` 在前面 [[QQBOT:1 {"action":"task.run","args":{"instruction":"分析 `x`"}}]]')
    assert res.action == {"action": "task.run", "args": {"instruction": "分析 `x`"}}
    assert res.clean_text == "一个反引号 ` 在前面"
    assert not res.errors

    # Double-backtick inline code wrapping single backticks stays inert.
    inert = parse_web_reply('示例 ``[[QQBOT:1 {"action":"task.run","args":{"instruction":"分析 `x`"}}]]``')
    assert inert.action is None and not inert.errors

    # Benign trailing sentence punctuation after a terminal tag is stripped cleanly.
    task_dot = parse_web_reply('[[QQBOT:1 {"action":"task.run","args":{"instruction":"查天气"}}]]。')
    assert task_dot.action == {"action": "task.run", "args": {"instruction": "查天气"}}
    assert task_dot.clean_text == ""
    assert not task_dot.errors

    reply_dot = parse_web_reply('好呀！[[QQBOT:1 {"action":"reply.text","args":{}}]]。')
    assert reply_dot.action is None and not reply_dot.errors
    assert reply_dot.clean_text == "好呀！"

    # Real trailing words after a tag are still rejected.
    trailing_word = parse_web_reply('好呀 [[QQBOT:1 {"action":"reply.text","args":{}}]] 多余内容')
    assert trailing_word.action is None and trailing_word.errors == ["invalid_tag"]






def test_private_chat_followup_continuity_and_concurrent_multiscope_tasks(tmp_path):
    from web_gemini_agent.manual import WebChatRuntime

    delivered = []

    async def deliver(turn, text, delivery_id):
        delivered.append((turn["scope"], turn.get("turn_kind"), text))
        return {"status": "accepted", "message_id": "ok"}

    async def scenario():
        rt = WebChatRuntime(tmp_path / "rt.db", "onebot:acc", validate=lambda t: True, deliver=deliver)
        try:
            # Group A (bound to Gem) and Private B both queue turns concurrently.
            t_a1 = rt.create_turn(
                scope="onebot:acc:group:A", session_key="onebot_group_A", generation=1,
                source_id="mA1", requester="u1", account_alias="default", profile_alias="default",
                preset_version="pv1", preset="persona", text="帮我查资料",
                target={"is_group": True, "conversation_id": "A", "self_id": "999"},
                allow_summary=True, start_url="https://gemini.google.com/gem/gemA", gem_intro="gem intro",
            )
            t_b1 = rt.create_turn(
                scope="onebot:acc:private:B", session_key="onebot_private_B", generation=1,
                source_id="mB1", requester="B", account_alias="default", profile_alias="default",
                preset_version="pv1", preset="persona", text="帮我总结 Rust",
                target={"is_group": False, "conversation_id": "B", "self_id": "999"},
                allow_summary=True, start_url="https://gemini.google.com/gem/gemB", gem_intro="gem intro",
            )

            # Group A turn 1 runs on /gem/gemA/chatA and dispatches a task.
            p_a1 = rt._command("auto-prepare", {"turn_id": t_a1["turn_id"]})["turn"]
            assert p_a1["start_url"] == "https://gemini.google.com/gem/gemA"
            assert rt._command("confirm", {"turn_id": t_a1["turn_id"], "account_alias": "default", "conversation_url": "https://gemini.google.com/gem/gemA/chatA"})["ok"]
            disp_a = rt._command("submit-reply", {"turn_id": t_a1["turn_id"], "text": '[[QQBOT:1 {"action":"task.run","args":{"instruction":"查 Group A 资料","title":"资料A"}}]]'})
            assert disp_a["ok"] and disp_a["task_turn"]["start_url"] == GEMINI_APP_URL
            t_a_task_id = disp_a["task_turn"]["turn_id"]

            # Next auto-next picks Private B (older than child task), keeping Group A isolated.
            nxt = rt._command("auto-next", {})["turn"]
            assert nxt["turn_id"] == t_b1["turn_id"]
            assert rt._command("auto-prepare", {"turn_id": t_b1["turn_id"]})["ok"]
            assert rt._command("confirm", {"turn_id": t_b1["turn_id"], "account_alias": "default", "conversation_url": "https://gemini.google.com/gem/gemB/chatB"})["ok"]
            disp_b = rt._command("submit-reply", {"turn_id": t_b1["turn_id"], "text": '[[QQBOT:1 {"action":"task.run","args":{"instruction":"总结 Rust 异步","title":"Rust异步"}}]]'})
            assert disp_b["ok"]
            t_b_task_id = disp_b["task_turn"]["turn_id"]

            # Execute both child tasks on brand-new /app chats without disturbing main bindings.
            for tid, chat_url, reply in (
                (t_a_task_id, "https://gemini.google.com/app/taskA", "Group A 任务结论：Alpha"),
                (t_b_task_id, "https://gemini.google.com/app/taskB", "Private B 任务结论：Tokio 运行时详解"),
            ):
                assert rt._command("auto-prepare", {"turn_id": tid})["turn"]["conversation_url"] == ""
                assert rt._command("confirm", {"turn_id": tid, "account_alias": "default", "conversation_url": chat_url})["ok"]
                assert rt._command("submit-reply", {"turn_id": tid, "text": reply + ' [[QQBOT:1 {"action":"reply.text","args":{}}]]'})["ok"]
                await rt._poll()

            assert ("onebot:acc:group:A", "task", "Group A 任务结论：Alpha") in delivered
            assert ("onebot:acc:private:B", "task", "Private B 任务结论：Tokio 运行时详解") in delivered

            # Private B sends a follow-up with ZERO keyword overlap ("能再展开讲讲吗？")!
            t_b2 = rt.create_turn(
                scope="onebot:acc:private:B", session_key="onebot_private_B", generation=1,
                source_id="mB2", requester="B", account_alias="default", profile_alias="default",
                preset_version="pv1", preset="persona", text="能再展开讲讲吗？",
                target={"is_group": False, "conversation_id": "B", "self_id": "999"},
                allow_summary=True, start_url="https://gemini.google.com/gem/gemB", gem_intro="gem intro",
            )
            p_b2 = rt._command("auto-prepare", {"turn_id": t_b2["turn_id"]})["turn"]
            assert p_b2["conversation_url"] == "https://gemini.google.com/gem/gemB/chatB"
            assert "Tokio 运行时详解" in p_b2["prompt"]
            assert "Group A 任务结论" not in p_b2["prompt"]
        finally:
            rt.close()

    asyncio.run(scenario())


def test_official_qq_proactive_idle_topic_reserves_sequence_and_respects_window(tmp_path, monkeypatch):
    async def scenario():
        import time
        from bot_client import GeminiQQBot

        monkeypatch.chdir(tmp_path)
        cfg = AppConfig(model_backend={"backend": "web_gemini_manual"})
        cfg.qq.appid = "app123"
        cfg.bot.autonomous_enabled = False
        cfg.bot.proactive_chat_enabled = True
        cfg.bot.proactive_interval_minutes = 1
        cfg.bot.never_sleep = True
        cfg.bot.memory_enabled = True
        cfg.bot.runtime_database_path = str(tmp_path / "runtime.sqlite3")

        ai = create_ai_client(cfg, sessions_file=str(tmp_path / "sessions.json"))
        personas = PersonaManager(str(tmp_path / "personas.yaml"))
        bot = GeminiQQBot(cfg, ai, personas, memory_manager=GroupMemoryManager(storage_dir=str(tmp_path / "memory")))
        sent_official = []

        async def post_group_message(**kwargs):
            sent_official.append(kwargs)
            return {"id": f"off-{len(sent_official)}"}

        bot.api = SimpleNamespace(post_group_message=post_group_message)
        monkeypatch.setattr(type(bot), "safe_robot", property(lambda self: SimpleNamespace(id="app123", name="Bot")))
        try:
            key = bot._chat_session_key("group_g1")
            now = time.time()
            # Anchor message arrived 90s ago (> 60s proactive interval, < 300s official reply window).
            state = bot._proactive_chat.observe("g1", "anchor-msg-1", received_at=now - 90)
            anchor_ctx = bot._make_media_context(
                session_key=key, user_id="u1", conversation_id="g1",
                message_id="anchor-msg-1", text="hi", is_group=True, received_at=now - 90,
            )
            state.reply_context = anchor_ctx
            coord = bot._get_main_coordinator()
            coord.start()
            rt = coord.webchat.runtime

            bot._proactive_chat.tick()
            for _ in range(40):
                if rt._command("list", {})["turns"]:
                    break
                await asyncio.sleep(0.05)

            turns = rt._command("list", {})["turns"]
            assert len(turns) == 1 and turns[0]["turn_kind"] == "proactive"
            tid = turns[0]["turn_id"]
            assert rt._command("auto-prepare", {"turn_id": tid})["ok"]
            assert rt._command("confirm", {"turn_id": tid, "account_alias": "default", "conversation_url": "https://gemini.google.com/app/off1"})["ok"]
            assert rt._command("submit-reply", {"turn_id": tid, "text": '好安静呀，大家在忙吗？[[QQBOT:1 {"action":"reply.text","args":{}}]]'})["ok"]
            await rt._poll()

            assert len(sent_official) == 1
            assert sent_official[0]["msg_id"] == "anchor-msg-1"
            assert sent_official[0]["msg_seq"] == 1
            assert sent_official[0]["content"] == "好安静呀，大家在忙吗？"

            # Expired 300s official window prevents proactive topic scheduling.
            expired_state = bot._proactive_chat.observe("g2", "old-msg", received_at=now - 400)
            expired_state.reply_context = bot._make_media_context(
                session_key=bot._chat_session_key("group_g2"), user_id="u2", conversation_id="g2",
                message_id="old-msg", text="old", is_group=True, received_at=now - 400,
            )
            assert not bot._proactive_chat._available(expired_state)
        finally:
            await bot._close_runtime()

    asyncio.run(scenario())




# ---------------------------------------------------------------------------
# 6. Follow-up fixes: persona Gem unbind, long task chunking, humanized new-chat,
#    create_gem edge cases, StudioAPI validation, web-mode background/passive guards
# ---------------------------------------------------------------------------



def test_long_task_output_chunks_on_onebot_and_official_while_chat_stays_single_limit(tmp_path, monkeypatch):
    from messaging import SendUnavailable

    async def scenario():
        from bot_client import GeminiQQBot
        from onebot_client import OneBotClient

        monkeypatch.chdir(tmp_path)
        # --- OneBot long task result (> max_reply_length) ---
        cfg = AppConfig(model_backend={"backend": "web_gemini_manual"})
        cfg.bot.memory_enabled = True
        cfg.bot.max_reply_length = 80
        cfg.bot.reply_char_limit = 60
        cfg.bot.runtime_database_path = str(tmp_path / "ob_runtime.sqlite3")
        ai = create_ai_client(cfg, sessions_file=str(tmp_path / "ob_sessions.json"))
        personas = PersonaManager(str(tmp_path / "ob_personas.yaml"))
        bot = OneBotClient(cfg, ai, personas, GroupMemoryManager(storage_dir=str(tmp_path / "ob_memory")))
        bot.self_id = "999"
        bot._identity_confirmed = True
        bot._is_ws_connected = lambda: True
        sent_payloads = []

        async def send_action(action, params):
            sent_payloads.append((action, params))
            return {"status": "ok", "retcode": 0, "data": {"message_id": f"m-{len(sent_payloads)}"}}

        bot.send_action = AsyncMock(side_effect=send_action)
        key = bot._chat_session_key("onebot_group_55555")
        ctx = bot._make_media_context(
            session_key=key, user_id="456", conversation_id="55555",
            message_id="msg-long-1", text="帮我写一份详细对比报告", is_group=True,
        )
        try:
            await bot._main_chat(key, "帮我写一份详细对比报告", media_context=ctx)
            coord = bot._get_main_coordinator()
            rt = coord.webchat.runtime
            main = rt._command("auto-next", {})["turn"]
            assert rt._command("auto-prepare", {"turn_id": main["turn_id"]})["ok"]
            assert rt._command("confirm", {
                "turn_id": main["turn_id"], "account_alias": "default",
                "conversation_url": "https://gemini.google.com/app/mainlong1",
            })["ok"]

            # Regular chat turn still enforces single-message max_reply_length!
            too_long_chat = rt._command("submit-reply", {"turn_id": main["turn_id"], "text": "甲" * 81})
            assert not too_long_chat["ok"] and too_long_chat["error"] == "invalid_reply_length"

            # Dispatch a task turn.
            dispatched = rt._command("submit-reply", {
                "turn_id": main["turn_id"],
                "text": '[[QQBOT:1 {"action":"task.run","args":{"instruction":"详细对比 A 与 B","title":"AB详细对比"}}]]',
            })
            assert dispatched["ok"]
            child_id = dispatched["task_turn"]["turn_id"]
            assert rt._command("auto-prepare", {"turn_id": child_id})["ok"]
            assert rt._command("confirm", {
                "turn_id": child_id, "account_alias": "default",
                "conversation_url": "https://gemini.google.com/app/tasklong1",
            })["ok"]

            long_result = (
                "第一部分：核心架构差异分析，涵盖事件循环与调度机制，内容清晰完整。\n"
                "第二部分：性能与内存开销评测，在并发连接场景下各具优势与取舍。\n"
                "第三部分：生态与迁移建议，针对小型工具与大型服务给出落地步骤。"
            )
            assert len(long_result) > cfg.bot.max_reply_length
            submitted = rt._command("submit-reply", {
                "turn_id": child_id,
                "text": long_result + ' [[QQBOT:1 {"action":"reply.text","args":{}}]]',
            })
            assert submitted["ok"], submitted

            await rt._poll()
            assert len(sent_payloads) >= 2
            for action_name, params in sent_payloads:
                assert action_name == "send_group_msg"
                assert params["group_id"] == 55555
                assert all(seg["type"] == "text" for seg in params["message"])
                assert len(params["message"][-1]["data"]["text"]) <= cfg.bot.max_reply_length
            reassembled = "".join(params["message"][-1]["data"]["text"] for _, params in sent_payloads)
            assert reassembled == long_result
            status = rt._command("status", {"turn_id": child_id})["turn"]
            assert status["delivery"] == "accepted"
            assert len(status["delivery_receipt"]["message_ids"]) == len(sent_payloads)

            # Full task result is saved in memory.
            from persona_isolation import identity, persona_for
            owner = identity(bot, persona_for(bot, "55555", key))
            events = coord.identity.events(owner, ctx.scope, query="生态与迁移")["events"]
            assert len(events) == 1 and "第三部分" in events[0]["summary"]

            # Partial-send failure safety: chunk 0 succeeds, chunk 1 raises SendUnavailable -> status 'unknown' (NOT 'queued').
            call_count = 0

            async def fail_on_second(action, params):
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    return {"status": "ok", "retcode": 0, "data": {"message_id": "part-ok-1"}}
                raise SendUnavailable("disconnect mid-chunk")

            bot.send_action = AsyncMock(side_effect=fail_on_second)
            with rt._db() as db:
                raw_child = json.loads(db.execute("SELECT data FROM webchat_turns WHERE id=?", (child_id,)).fetchone()[0])
            partial_res = await coord.webchat.deliver(raw_child, long_result, child_id + ":partial")
            assert partial_res["status"] == "unknown"
        finally:
            await bot._close_runtime()

        # --- Official QQ long task result reserves sequential msg_seq ---
        off_cfg = AppConfig(model_backend={"backend": "web_gemini_manual"})
        off_cfg.qq.appid = "off123"
        off_cfg.bot.memory_enabled = False
        off_cfg.bot.max_reply_length = 80
        off_cfg.bot.runtime_database_path = str(tmp_path / "off_runtime.sqlite3")
        off_ai = create_ai_client(off_cfg, sessions_file=str(tmp_path / "off_sessions.json"))
        off_bot = GeminiQQBot(
            off_cfg, off_ai, PersonaManager(str(tmp_path / "off_personas.yaml")),
            memory_manager=GroupMemoryManager(storage_dir=str(tmp_path / "off_memory")),
        )
        off_sent = []

        async def post_group(**kwargs):
            off_sent.append(kwargs)
            return {"id": f"off-msg-{len(off_sent)}"}

        off_bot.api = SimpleNamespace(post_group_message=post_group)
        monkeypatch.setattr(type(off_bot), "safe_robot", property(lambda self: SimpleNamespace(id="off123", name="Bot")))
        off_key = off_bot._chat_session_key("group_g99")
        off_ctx = off_bot._make_media_context(
            session_key=off_key, user_id="u1", conversation_id="g99",
            message_id="off-src-1", text="写个长总结", is_group=True,
        )
        try:
            await off_bot._main_chat(off_key, "写个长总结", media_context=off_ctx)
            off_rt = off_bot._get_main_coordinator().webchat.runtime
            m_turn = off_rt._command("auto-next", {})["turn"]
            assert off_rt._command("auto-prepare", {"turn_id": m_turn["turn_id"]})["ok"]
            assert off_rt._command("confirm", {
                "turn_id": m_turn["turn_id"], "account_alias": "default",
                "conversation_url": "https://gemini.google.com/app/offmain1",
            })["ok"]
            disp = off_rt._command("submit-reply", {
                "turn_id": m_turn["turn_id"],
                "text": '[[QQBOT:1 {"action":"task.run","args":{"instruction":"总结三点"}}]]',
            })
            c_id = disp["task_turn"]["turn_id"]
            assert off_rt._command("auto-prepare", {"turn_id": c_id})["ok"]
            assert off_rt._command("confirm", {
                "turn_id": c_id, "account_alias": "default",
                "conversation_url": "https://gemini.google.com/app/offtask1",
            })["ok"]
            # Exceeding official group 5-chunk quota is still rejected cleanly.
            huge = "这是一段很长的测试内容。" * 60
            assert off_rt._command("submit-reply", {"turn_id": c_id, "text": huge})["error"] == "invalid_reply_length"
            # Within 5 chunks succeeds and uses msg_seq 1, 2, 3...
            ok_long = (
                "一、背景与目标说明，保证信息结构完整且清晰易读，便于群友直接参考。\n"
                "二、核心结论汇总，包含主要数据对比与实际落地需要注意的边界条件。\n"
                "三、后续行动建议，列出优先事项并留出后续跟进空间。"
            )
            assert off_rt._command("submit-reply", {"turn_id": c_id, "text": ok_long})["ok"]
            await off_rt._poll()
            assert len(off_sent) >= 2
            assert [item["msg_seq"] for item in off_sent] == list(range(1, len(off_sent) + 1))
            assert "".join(item["content"] for item in off_sent) == ok_long
        finally:
            await off_bot._close_runtime()

    asyncio.run(scenario())








def test_web_mode_blocks_memory_archive_and_passive_group_spam_even_when_autonomous_on(tmp_path, monkeypatch):
    async def scenario():
        from bot_client import GeminiQQBot
        from onebot_client import OneBotClient

        monkeypatch.chdir(tmp_path)
        cfg = AppConfig(model_backend={"backend": "web_gemini_manual"})
        cfg.bot.memory_enabled = True
        cfg.bot.memory_archive_interval_minutes = 1
        cfg.bot.autonomous_enabled = True  # Even if user left autonomous_enabled ON!
        cfg.bot.proactive_chat_enabled = True
        cfg.bot.proactive_interval_minutes = 1
        cfg.bot.never_sleep = True
        cfg.bot.runtime_database_path = str(tmp_path / "web_guard.sqlite3")

        ai = create_ai_client(cfg, sessions_file=str(tmp_path / "sessions.json"))
        personas = PersonaManager(str(tmp_path / "personas.yaml"))
        memory = GroupMemoryManager(storage_dir=str(tmp_path / "memory"))
        bot = OneBotClient(cfg, ai, personas, memory)
        bot.self_id = "999"
        bot._identity_confirmed = True
        bot._is_running = True
        bot._is_ws_connected = lambda: True
        bot.send_action = AsyncMock(return_value={"status": "ok", "retcode": 0, "data": {"message_id": "ok"}})
        bot.memory_mgr.summarize_and_save_session = AsyncMock(side_effect=AssertionError("must not call summarize in web mode"))

        coord = bot._get_main_coordinator()
        coord.start()
        try:
            # 1. _tick_memory_archive must NOT schedule summarize_and_save_session in web mode.
            bot.memory_mgr.record_session_message("88888", "u1", "路人", "普通聊天")
            bot._last_memory_archive = 0
            bot._tick_memory_archive()
            assert getattr(bot, "_memory_archive_task", None) is None
            bot.memory_mgr.summarize_and_save_session.assert_not_called()

            # 2. schedule_identity_maintenance and recall_idle return immediately in web mode.
            await coord.schedule_identity_maintenance()
            await coord.recall_idle()
            assert not coord.identity_tasks and not coord.recall_tasks

            # 3. Unmentioned group message from non-master does NOT queue a webchat turn even with autonomous_enabled=True!
            await bot._handle_group_message({
                "post_type": "message", "message_type": "group", "group_id": 88888,
                "user_id": 123456, "message_id": "unmentioned-1", "raw_message": "今天午饭吃什么呀",
                "sender": {"nickname": "路人甲"},
            })
            rt = coord.webchat.runtime
            assert rt._command("list", {})["turns"] == []
            # Yet ProactiveChat DID observe the group so idle topics still work!
            assert "88888" in bot._proactive_chat.groups

            # 4. Unmentioned group image does NOT trigger background work queue in web mode!
            assert bot._passive_group_autonomous_enabled() is False

            # 5. Official QQ client also blocks passive unmentioned group messages in web mode even with autonomous_enabled=True!
            off_cfg = AppConfig(model_backend={"backend": "web_gemini_manual"})
            off_cfg.qq.appid = "off_app"
            off_cfg.bot.memory_enabled = True
            off_cfg.bot.autonomous_enabled = True
            off_cfg.bot.proactive_chat_enabled = True
            off_cfg.bot.runtime_database_path = str(tmp_path / "off_guard.sqlite3")
            off_ai = create_ai_client(off_cfg, sessions_file=str(tmp_path / "off_sessions.json"))
            off_bot = GeminiQQBot(
                off_cfg, off_ai, PersonaManager(str(tmp_path / "off_personas.yaml")),
                memory_manager=GroupMemoryManager(storage_dir=str(tmp_path / "off_memory")),
            )
            off_bot.memory_mgr.summarize_and_save_session = AsyncMock(side_effect=AssertionError("must not call summarize in web mode"))
            off_bot.api = SimpleNamespace(post_group_message=AsyncMock(return_value={"id": "o1"}))
            monkeypatch.setattr(type(off_bot), "safe_robot", property(lambda self: SimpleNamespace(id="off_app", name="Bot")))
            try:
                assert off_bot._passive_group_autonomous_enabled() is False
                off_bot._get_main_coordinator().start()
                msg = SimpleNamespace(
                    id="off-unmentioned-1",
                    group_openid="g_off",
                    content="路人随便说一句",
                    author=SimpleNamespace(member_openid="u_plain"),
                    mentions=[],
                    attachments=[],
                    message_reference=None,
                )
                await off_bot._handle_group_message(msg, is_at_event=False)
                assert off_bot._get_main_coordinator().webchat.runtime._command("list", {})["turns"] == []
                off_bot._last_memory_archive = 0
                off_bot._tick_memory_archive()
                assert getattr(off_bot, "_memory_archive_task", None) is None
                # Shutdown closes run cleanly without invoking AI summarization.
                off_bot.close = AsyncMock()
                await off_bot.graceful_stop()
                off_bot.memory_mgr.summarize_and_save_session.assert_not_awaited()
            finally:
                await off_bot._close_runtime()

            # 6. OneBot shutdown closes run cleanly without invoking AI summarization.
            await bot.graceful_stop()
            bot.memory_mgr.summarize_and_save_session.assert_not_awaited()
        finally:
            await bot._close_runtime()

    asyncio.run(scenario())










def test_official_qq_task_quota_sync_with_sequence_ledger_and_retry(tmp_path, monkeypatch):
    """Bug #3 regression: _task_max_chunks agrees with webchat_official_sequences ledger, retries cleanly, and returns 0 when exhausted."""
    from messaging import SendUnavailable

    async def scenario():
        from bot_client import GeminiQQBot

        monkeypatch.chdir(tmp_path)
        cfg = AppConfig(model_backend={"backend": "web_gemini_manual"})
        cfg.qq.appid = "off_quota"
        cfg.bot.memory_enabled = False
        cfg.bot.max_reply_length = 80
        cfg.bot.runtime_database_path = str(tmp_path / "quota.sqlite3")
        ai = create_ai_client(cfg, sessions_file=str(tmp_path / "sessions.json"))
        bot = GeminiQQBot(
            cfg, ai, PersonaManager(str(tmp_path / "personas.yaml")),
            memory_manager=GroupMemoryManager(storage_dir=str(tmp_path / "memory")),
        )
        sent = []
        fail_first = {"should_fail": True}

        async def post_group(**kwargs):
            if fail_first["should_fail"]:
                fail_first["should_fail"] = False
                raise SendUnavailable("transient network hiccup before chunk 0")
            sent.append(kwargs)
            return {"id": f"ok-{len(sent)}"}

        bot.api = SimpleNamespace(post_group_message=post_group)
        monkeypatch.setattr(type(bot), "safe_robot", property(lambda self: SimpleNamespace(id="off_quota", name="Bot")))
        key = bot._chat_session_key("group_gq")
        ctx = bot._make_media_context(
            session_key=key, user_id="u1", conversation_id="gq",
            message_id="msg-q1", text="帮我汇总", is_group=True,
        )
        try:
            await bot._main_chat(key, "帮我汇总", media_context=ctx)
            wc = bot._get_main_coordinator().webchat
            rt = wc.runtime
            m_turn = rt._command("auto-next", {})["turn"]
            assert rt._command("auto-prepare", {"turn_id": m_turn["turn_id"]})["ok"]
            assert rt._command("confirm", {
                "turn_id": m_turn["turn_id"], "account_alias": "default",
                "conversation_url": "https://gemini.google.com/app/qm1",
            })["ok"]
            disp = rt._command("submit-reply", {
                "turn_id": m_turn["turn_id"],
                "text": '[[QQBOT:1 {"action":"task.run","args":{"instruction":"分三点总结"}}]]',
            })
            c_id = disp["task_turn"]["turn_id"]
            assert rt._command("auto-prepare", {"turn_id": c_id})["ok"]
            assert rt._command("confirm", {
                "turn_id": c_id, "account_alias": "default",
                "conversation_url": "https://gemini.google.com/app/qt1",
            })["ok"]

            # Simulate 2 sequences already spent on source_id msg-q1 -> only 3 of 5 slots remain.
            with rt._db() as db:
                db.execute(
                    "CREATE TABLE IF NOT EXISTS webchat_official_sequences "
                    "(namespace TEXT, scope TEXT, source_id TEXT, delivery_id TEXT, sequence INTEGER, "
                    "PRIMARY KEY(namespace, delivery_id))"
                )
                db.execute("INSERT INTO webchat_official_sequences VALUES (?,?,?,?,?)",
                           (bot._get_main_coordinator().namespace, ctx.scope, "msg-q1", "earlier:1", 1))
                db.execute("INSERT INTO webchat_official_sequences VALUES (?,?,?,?,?)",
                           (bot._get_main_coordinator().namespace, ctx.scope, "msg-q1", "earlier:2", 2))

            four_chunks = "\n".join(["一二三四五六七八九十" * 7 for _ in range(4)])
            rej = rt._command("submit-reply", {"turn_id": c_id, "text": four_chunks})
            assert not rej["ok"] and rej["error"] == "invalid_reply_length"

            three_chunks = "\n".join(["甲乙丙丁戊己庚辛壬癸" * 7 for _ in range(3)])
            ok_sub = rt._command("submit-reply", {"turn_id": c_id, "text": three_chunks})
            assert ok_sub["ok"]

            # Poll 1: reserves [3, 4, 5], chunk 0 raises SendUnavailable -> stays 'queued' (NOT failed!).
            await rt._poll()
            st1 = rt._command("status", {"turn_id": c_id})["turn"]
            assert st1["delivery"] == "queued" and sent == []

            # Poll 2: retries cleanly using its own reserved [3, 4, 5] without double-counting!
            await rt._poll()
            st2 = rt._command("status", {"turn_id": c_id})["turn"]
            assert st2["delivery"] == "accepted"
            assert [item["msg_seq"] for item in sent] == [3, 4, 5]

            # Exhausted quota (5/5 used) -> _task_max_chunks returns 0 and rejects even a 1-chunk reply.
            dummy_turn = {
                "turn_id": "other", "scope": ctx.scope, "source_id": "msg-q1",
                "delivery_id": "other:reply", "turn_kind": "task",
                "target": {"is_group": True, "sequence": 0},
            }
            assert wc._task_max_chunks(dummy_turn) == 0
            assert wc.validate_reply(dummy_turn, "短回复") is False
        finally:
            await bot._close_runtime()

    asyncio.run(scenario())




# ---------------------------------------------------------------------------
# 5. Extended side-by-side browser window & live Gemini DOM regressions
# ---------------------------------------------------------------------------
























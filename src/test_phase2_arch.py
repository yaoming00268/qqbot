# -*- coding: utf-8 -*-
"""Unit tests for Phase 2/3 architecture additions: OpenAI-compat provider, lightweight embeddings, cleanup audit, model validation."""
from __future__ import annotations

import asyncio
import json
import sqlite3
from unittest.mock import patch

from antigravity_client import is_valid_model_name
from config import AppConfig
from maintenance_cleanup import audit_workspace, run_cleanup
from memory_v2 import UnifiedMemoryEngine, _cosine_similarity, char_ngram_embedding
from model_backend import create_ai_client
from providers.openai_compat import OpenAICompatClient, OpenAICompatConfig


def test_openai_compat_provider_factory_and_session_lifecycle(tmp_path):
    cfg = AppConfig()
    cfg.model_backend.backend = "openai_compatible"
    cfg.openai_compatible = OpenAICompatConfig(
        base_url="http://127.0.0.1:11434/v1",
        model="qwen2.5:7b",
        model_aliases={"fast": "qwen2.5:3b"},
    )
    sessions_file = tmp_path / "sessions.json"
    client = create_ai_client(cfg, system_prompt="sys", sessions_file=str(sessions_file))
    assert isinstance(client, OpenAICompatClient)
    assert client.set_session_model("g1", "fast") is True
    assert client.get_or_create_session("g1").model == "qwen2.5:3b"
    assert client.set_session_model("g1", "bad model name") is False
    assert client.set_session_model("g1", "") is False
    gen0 = client.get_or_create_session("g1").generation
    client.reset_session("g1")
    assert client.get_or_create_session("g1").generation == gen0 + 1
    asyncio.run(client.aclose())


def test_openai_compat_chat_mocked_http(tmp_path):
    from aiohttp import web

    async def run():
        seen = {}

        async def handle_models(_req):
            return web.json_response({"data": [{"id": "gpt-4o-mini"}]})

        async def handle_chat(req):
            seen["body"] = await req.json()
            seen["auth"] = req.headers.get("Authorization", "")
            return web.json_response({"choices": [{"message": {"content": "hello from mock"}}]})

        app = web.Application()
        app.router.add_get("/v1/models", handle_models)
        app.router.add_post("/v1/chat/completions", handle_chat)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        client = OpenAICompatClient(
            OpenAICompatConfig(base_url=f"http://127.0.0.1:{port}/v1", model="gpt-4o-mini"),
            system_prompt="be concise",
            sessions_file=str(tmp_path / "s.json"),
        )
        try:
            with patch.dict("os.environ", {"OPENAI_API_KEY": "sk-test-123"}):
                ok, msg = await client.probe(timeout=5.0)
                assert ok and "gpt-4o-mini" in msg
                reply = await client.chat("s1", "hi")
                assert reply == "hello from mock"
                assert seen["auth"] == "Bearer sk-test-123"
                assert seen["body"]["messages"][0] == {"role": "system", "content": "be concise"}
                assert seen["body"]["messages"][-1] == {"role": "user", "content": "hi"}
        finally:
            await client.aclose()
            await runner.cleanup()

    asyncio.run(run())


def test_char_ngram_embedding_and_hybrid_recall(tmp_path):
    v1 = char_ngram_embedding("我喜欢玩音游 osu! 打谱")
    v2 = char_ngram_embedding("最近又在玩 osu 音游")
    v3 = char_ngram_embedding("今天中午吃了番茄炒蛋米饭")
    assert _cosine_similarity(v1, v2) > _cosine_similarity(v1, v3)

    engine = UnifiedMemoryEngine(tmp_path / "mem.sqlite3")
    engine.remember(namespace="ns", scope="g1", content="小明喜欢玩音游 osu!，常练高星谱面", memory_type="fact", importance=0.9)
    engine.remember(namespace="ns", scope="g1", content="小红今天去超市买了苹果和牛奶", memory_type="fact", importance=0.9)
    hits = engine.recall_semantic("ns", "g1", query="osu 音游", limit=2, embedding_fn=char_ngram_embedding)
    assert hits and "osu" in hits[0]["content"]


def test_model_name_validation_rejects_invalid_and_accepts_known():
    assert is_valid_model_name("flash") is True
    assert is_valid_model_name("pro") is True
    assert is_valid_model_name("flash_lite") is True
    assert is_valid_model_name("gemini-4-neon-high") is True
    assert is_valid_model_name("claude-sonnet-4") is True
    assert is_valid_model_name("custom-live-model", discovered={"custom-live-model"}) is True
    assert is_valid_model_name("invalid_xyz") is False
    assert is_valid_model_name("not a model!") is False
    assert is_valid_model_name("") is False


def test_maintenance_cleanup_dry_run_and_apply(tmp_path):
    data = tmp_path / "data"
    (data / "main_chat").mkdir(parents=True)
    (data / "cache").mkdir(parents=True)
    orphan = data / "identity.sqlite3"
    orphan.write_bytes(b"")
    console_db = data / "main_chat/console.sqlite3"
    conn = sqlite3.connect(str(console_db))
    conn.execute("CREATE TABLE t (x TEXT)")
    conn.execute("INSERT INTO t VALUES ('abc')")
    conn.commit()
    conn.close()

    report = audit_workspace(tmp_path)
    assert "data\\identity.sqlite3" in report["zero_byte_sqlite_orphans"] or "data/identity.sqlite3" in report["zero_byte_sqlite_orphans"]

    dry = run_cleanup(tmp_path, apply=False, remove_zero_byte_orphans=True, vacuum_console=True)
    assert dry["actions"]["removed_orphans"] == []
    assert orphan.exists()

    applied = run_cleanup(tmp_path, apply=True, remove_zero_byte_orphans=True, vacuum_console=True)
    assert len(applied["actions"]["removed_orphans"]) == 1
    assert not orphan.exists()
    assert applied["actions"]["sqlite_maintenance"][0]["ok"] is True


def test_openai_compat_validation_multimodal_and_malformed_responses(tmp_path):
    from aiohttp import web

    client = OpenAICompatClient(
        OpenAICompatConfig(base_url="http://127.0.0.1:9/v1", model="sandbox-test-model"),
        sessions_file=str(tmp_path / "s.json"),
    )
    assert client.supports_console_tools is False
    assert client.set_session_model("g1", "invalid_xyz") is False
    assert client.set_session_model("g1", "sandbox-test-model") is True
    assert client.set_session_model("g1", "flash") is True
    assert client.get_or_create_session("g1").model == "sandbox-test-model"

    async def run_edge_cases():
        async def handle_models(_req):
            return web.json_response(["custom-list-item"])

        async def handle_chat(req):
            body = await req.json()
            msg = body["messages"][-1]["content"]
            if msg == "bad-json":
                return web.Response(text="<html>bad gateway</html>", status=200)
            return web.json_response({
                "choices": [{"message": {"content": [{"type": "text", "text": "part1 "}, {"type": "text", "text": "part2"}]}}]
            })

        app = web.Application()
        app.router.add_get("/v1/models", handle_models)
        app.router.add_post("/v1/chat/completions", handle_chat)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        c = OpenAICompatClient(
            OpenAICompatConfig(base_url=f"http://127.0.0.1:{port}/v1", model="sandbox-test-model"),
            sessions_file=str(tmp_path / "s2.json"),
        )
        try:
            ok, msg = await c.probe(timeout=5.0)
            assert ok and "sandbox-test-model" in msg
            assert await c.chat("u1", "parts") == "part1 part2"
            try:
                await c.chat("u1", "bad-json")
                raise AssertionError("expected RuntimeError on invalid JSON")
            except RuntimeError as exc:
                assert "invalid JSON" in str(exc)
        finally:
            await c.aclose()
            await runner.cleanup()

    asyncio.run(run_edge_cases())
    asyncio.run(client.aclose())


def test_openai_compat_direct_reply_in_main_chat(tmp_path):
    from unittest.mock import AsyncMock
    from aiohttp import web
    from onebot_client import OneBotClient
    from group_memory import GroupMemoryManager

    async def run():
        async def handle_chat(_req):
            return web.json_response({"choices": [{"message": {"content": "你好，我是沙箱直接回复！"}}]})

        app = web.Application()
        app.router.add_post("/v1/chat/completions", handle_chat)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]

        cfg = AppConfig()
        cfg.model_backend.backend = "openai_compatible"
        cfg.openai_compatible = OpenAICompatConfig(
            base_url=f"http://127.0.0.1:{port}/v1",
            model="sandbox-test-model",
        )
        cfg.bot.runtime_database_path = str(tmp_path / "runtime.sqlite3")
        cfg.media.database_path = str(tmp_path / "media.sqlite3")
        cfg.media.cache_dir = str(tmp_path / "media_cache")
        ai = create_ai_client(cfg, system_prompt="be helpful", sessions_file=str(tmp_path / "sess.json"))
        ob = OneBotClient(config=cfg, antigravity_client=ai, memory_manager=GroupMemoryManager(storage_dir=str(tmp_path / "mem")))
        ob.self_id = "123456"
        ob._identity_confirmed = True
        ob._is_ws_connected = lambda: True
        ob.send_group_message = AsyncMock()
        try:
            await ob._handle_group_message({
                "group_id": "99999001",
                "user_id": "20000002",
                "message_id": "m1",
                "raw_message": "[CQ:at,qq=123456] 你好呀",
                "sender": {"nickname": "Tester"},
                "self_id": "123456",
            })
            # Wait for async runtime turn
            for _ in range(80):
                rt = ob._get_runtime()
                workers = [t for t in rt.chat_workers.values() if not t.done()]
                if not workers and ob.send_group_message.await_count >= 1:
                    break
                await asyncio.sleep(0.05)
            assert ob.send_group_message.await_count >= 1
            sent_text = ob.send_group_message.call_args[0][1]
            assert "你好，我是沙箱直接回复！" in sent_text

            # Also verify /help routes via direct delivery without hitting finish RuntimeError.
            ob.send_group_message.reset_mock()
            await ob._handle_group_message({
                "group_id": "99999001",
                "user_id": "20000002",
                "message_id": "m2",
                "raw_message": "[CQ:at,qq=123456] /help",
                "sender": {"nickname": "Tester"},
                "self_id": "123456",
            })
            for _ in range(80):
                rt = ob._get_runtime()
                coord = getattr(ob, "_main_coordinator", None)
                pending = [t for t in rt.chat_workers.values() if not t.done()]
                if coord:
                    pending.extend(t for t in coord.delivery_tasks.values() if not t.done())
                if not pending and ob.send_group_message.await_count >= 1:
                    break
                await asyncio.sleep(0.05)
            assert ob.send_group_message.await_count >= 1
            help_text = ob.send_group_message.call_args[0][1]
            assert "/model" in help_text or "帮助" in help_text or "命令" in help_text
        finally:
            await ob._close_runtime()
            await ai.aclose()
            await runner.cleanup()

    asyncio.run(run())


def test_memory_v2_default_hybrid_recall_uses_local_embedding(tmp_path):
    engine = UnifiedMemoryEngine(tmp_path / "mem_default.sqlite3")
    engine.remember(namespace="ns", scope="g1", content="小明最喜欢玩音游 osu! 打谱", memory_type="fact", importance=0.9)
    engine.remember(namespace="ns", scope="g1", content="小红中午买了牛奶和苹果", memory_type="fact", importance=0.9)
    hits = engine.recall_semantic("ns", "g1", query="osu 音游", limit=2)
    assert hits and "osu" in hits[0]["content"]


def test_maintenance_cleanup_refuses_live_console_vacuum(tmp_path):
    from process_lifecycle import write_core_pid, remove_core_pid

    data = tmp_path / "data"
    (data / "main_chat").mkdir(parents=True)
    console_db = data / "main_chat/console.sqlite3"
    conn = sqlite3.connect(str(console_db))
    conn.execute("CREATE TABLE t (x TEXT)")
    conn.close()
    write_core_pid(tmp_path, mode="onebot")
    try:
        res = run_cleanup(tmp_path, apply=True, vacuum_console=True)
        assert res["actions"]["sqlite_maintenance"][0]["ok"] is False
        assert "core_running" in res["actions"]["sqlite_maintenance"][0]["error"]
    finally:
        remove_core_pid(tmp_path)

# -*- coding: utf-8 -*-
"""Round-3 remediation regression tests (2026-12-20).

Covers:
- agent_transport.configured_command passing config/client tier_overrides & cache keying
- memory_v2 Hybrid RAG (BM25 + SQLite FTS5 trigram + bigram + optional embedding + RRF)
- onebot_client group_poke / friend_poke notice dispatch & zero silent pass in onebot_client/v21_runtime
- GroupOpsStore & PluginManager context manager + weakref.finalize cleanup on Windows
- webchat_operator / cli.py / rust_cli parity (including reset-skill-reminders) & Cargo.toml version
- config.yaml.example secret_env / tier_overrides documentation
"""
from __future__ import annotations

import asyncio
import gc
import json
import os
from pathlib import Path
import re
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

SRC_DIR = Path(__file__).resolve().parent


def test_configured_command_wires_tier_overrides_and_cache_key(monkeypatch):
    import aiohttp
    import agent_transport

    seen_models = []

    class FakeResponse:
        def __init__(self, data, status=200):
            self._data = data
            self.status = status

        async def text(self):
            return json.dumps(self._data)

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class FakeSession:
        def __init__(self, *args, **kwargs):
            pass

        def post(self, url, json=None, allow_redirects=False):
            if url.endswith("GetCascadeModelConfigData"):
                return FakeResponse({
                    "clientModelConfigs": [
                        {"modelId": "gemini-4-hydrogen-medium", "label": "Gemini 4 Hydrogen Medium", "modelOrAlias": {"model": "M_HYD"}},
                        {"modelId": "gemini-4-neon-high", "label": "Gemini 4 Neon High", "modelOrAlias": {"model": "M_NEON"}},
                    ]
                })
            if url.endswith("StartCascade"):
                return FakeResponse({"cascadeId": "cid-override-test"})
            if url.endswith("SendUserCascadeMessage"):
                seen_models.append(json["cascadeConfig"]["plannerConfig"]["requestedModel"])
                return FakeResponse({})
            raise AssertionError(f"Unexpected RPC url: {url}")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    monkeypatch.setattr(aiohttp, "ClientSession", FakeSession)

    from config import AppConfig
    cfg = AppConfig(antigravity={"tier_overrides": {"flash": "gemini-4-neon-high"}})
    assert cfg.antigravity.tier_overrides == {"flash": "gemini-4-neon-high"}

    client = SimpleNamespace(
        _connection_generation=1,
        _content_is_blocked=lambda _: False,
        _invalid_media=lambda _: False,
        _cancel_native_conversation=AsyncMock(),
        tier_overrides={"flash": "gemini-4-neon-high"},
    )
    cascade_cfg = {"plannerConfig": {}}
    env = {"ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:1234", "ANTIGRAVITY_CSRF_TOKEN": "tok"}

    asyncio.run(agent_transport.configured_command(client, ["new-conversation", "--model=flash", "hi"], cascade_cfg, timeout=5, env=env))
    assert seen_models[-1] == {"model": "M_NEON"}

    # Changing tier_overrides must invalidate the cache key and resolve the new target.
    client.tier_overrides = {}
    asyncio.run(agent_transport.configured_command(client, ["new-conversation", "--model=flash", "hi2"], cascade_cfg, timeout=5, env=env))
    assert seen_models[-1] == {"model": "M_HYD"}


def test_memory_v2_hybrid_rag_bm25_trigram_embedding_rrf(tmp_path):
    from memory_v2 import UnifiedMemoryEngine, _bm25_scores, _rrf_fuse

    # Unit check BM25 + RRF helpers
    scores = _bm25_scores(["osu", "节奏"], [["osu", "13kpp", "节奏"], ["今天", "晚饭", "火锅"]])
    assert scores[0] > scores[1] == 0.0
    fused = _rrf_fuse([["a", "b", "c"], ["b", "d", "a"]])
    assert fused["a"] > fused["c"] and fused["b"] > fused["d"]

    db_path = tmp_path / "mem_hybrid.sqlite3"
    mem = UnifiedMemoryEngine(db_path)
    assert mem._fts_trigram_available is True

    e1 = mem.remember("ns", "g1", "群友阿明最喜欢打 osu 音游，目前 13kpp", entity_key="u1", attr_key="game", tags=["osu", "音游"])
    e2 = mem.remember("ns", "g1", "周五晚上一起去吃麻辣火锅", entity_key="u2", attr_key="food", tags=["火锅", "聚餐"])
    e3 = mem.remember("ns", "g1", "旧的临时备注内容将被替换", entity_key="u3", attr_key="note", tags=["备注"])

    # Trigram partial substring match (CJK >= 3 chars)
    hits_tri = mem.recall_semantic("ns", "g1", "麻辣火", limit=3, touch_access=False)
    assert hits_tri and hits_tri[0]["entry_id"] == e2["entry_id"]

    # Optional embedding cosine channel recalls semantically even with zero lexical overlap
    def fake_embed(text: str):
        t = text.lower()
        if "音游" in t or "节奏" in t or "osu" in t:
            return [1.0, 0.0]
        if "火锅" in t:
            return [0.0, 1.0]
        return [0.0, 0.0]

    hits_emb = mem.recall_semantic("ns", "g1", "节奏", limit=3, touch_access=False, embedding_fn=fake_embed)
    assert hits_emb and hits_emb[0]["entry_id"] == e1["entry_id"]

    # Tombstoned/forgotten entries are removed from mem_v2_fts
    mem.forget_with_tombstone("ns", "g1", e3["entry_id"], reason="cleanup")
    hits_dead = mem.recall_semantic("ns", "g1", "临时备注", limit=3, touch_access=False)
    assert all(h["entry_id"] != e3["entry_id"] for h in hits_dead)


def test_onebot_group_poke_and_no_silent_except_pass():
    from onebot_client import OneBotClient

    for rel in ("onebot_client.py", "v21_runtime.py"):
        src = (SRC_DIR / rel).read_text(encoding="utf-8")
        assert not re.search(r"except\s+Exception(?:\s+as\s+\w+)?:\s*\n\s*pass\b", src), f"Silent except Exception: pass left in {rel}"

    # Verify _handle_notice_event routes group_poke and friend_poke to _handle_poke_event
    client = OneBotClient.__new__(OneBotClient)
    client.self_id = "123456"
    called = []

    async def fake_poke(data):
        called.append(data["notice_type"])

    client._handle_poke_event = fake_poke
    asyncio.run(client._handle_notice_event({"notice_type": "group_poke", "group_id": "100", "user_id": "200", "target_id": "123456"}))
    asyncio.run(client._handle_notice_event({"notice_type": "friend_poke", "user_id": "200", "target_id": "123456"}))
    assert called == ["group_poke", "friend_poke"]


def test_group_ops_and_plugin_manager_release_sqlite_handles(tmp_path):
    from group_ops import GroupOpsStore
    from plugin_system import PluginManager

    db = tmp_path / "ops_close.sqlite3"
    with GroupOpsStore(db) as store:
        store.record_message("ns", "g1", "u1", "Alice")
        assert store.activity_overview("ns", "g1")["today_messages"] == 1

    # Even without explicit close(), weakref.finalize should release SQLite handles upon GC.
    store2 = GroupOpsStore(db)
    store2.record_message("ns", "g1", "u2", "Bob")
    del store2
    gc.collect()
    renamed = tmp_path / "ops_close_moved.sqlite3"
    os.replace(db, renamed)
    assert renamed.is_file()

    # PluginManager context manager & weakref owner break reference cycle.
    pdata = tmp_path / "pdata"
    with PluginManager(pdata, db_path=pdata / "id.sqlite3") as pm:
        pm.load_builtin_plugins()
        assert pm.ctx._lazy_owner() is pm
        assert pm.has_command("打卡")
    # Re-entering shutdown is idempotent
    pm.shutdown()


def test_cli_rust_version_and_config_example_parity():
    import webchat_operator
    from console_tools.cli import _WEBCHAT_OPS, run_argv

    assert "reset-skill-reminders" in webchat_operator.OPERATIONS
    assert "reset-skill-reminders" in _WEBCHAT_OPS
    code, line = run_argv(["webchat", "--help"])
    assert code == 0 and "reset-skill-reminders" in json.loads(line)["operations"]

    rust_dir = SRC_DIR / "rust_cli"
    if not rust_dir.is_dir():
        import os
        env_src = os.environ.get("QQBOT_TEST_SOURCE_ROOT")
        if env_src:
            rust_dir = Path(env_src).resolve() / "rust_cli"
    if rust_dir.is_dir():
        from version import APP_VERSION
        cargo = (rust_dir / "Cargo.toml").read_text(encoding="utf-8")
        ws_cargo = (rust_dir.parent.parent / "Cargo.toml").read_text(encoding="utf-8")
        assert "version.workspace = true" in cargo
        assert f'version = "{APP_VERSION}"' in ws_cargo
        rs = (rust_dir / "src/main.rs").read_text(encoding="utf-8")
        assert '"reset-skill-reminders"' in rs

    for cfg_example in (SRC_DIR / "config.yaml.example", SRC_DIR.parent / "config.yaml.example"):
        if cfg_example.is_file():
            txt = cfg_example.read_text(encoding="utf-8")
            assert "secret_env" in txt and "QQ_BOT_SECRET" in txt
            assert "tier_overrides" in txt


def test_review_fixes_fts_beyond_256_and_consolidate_sync(tmp_path):
    from memory_v2 import UnifiedMemoryEngine

    mem = UnifiedMemoryEngine(tmp_path / "mem_scale.sqlite3")
    needle = mem.remember(
        "ns", "g1", "罕见暗号 紫罗兰星云 坐标七号",
        entity_key="u0", attr_key="secret", importance=0.15, now=1000.0,
    )
    for i in range(270):
        mem.remember(
            "ns", "g1", f"日常记录 第{i}条 普通闲聊",
            entity_key=f"u{i+1}", attr_key=f"note{i}", importance=0.8, now=2000.0 + i,
        )
    # Must find older low-importance row beyond the LIMIT 256 window via trigram FTS.
    hits = mem.recall_semantic("ns", "g1", "紫罗兰星云 坐标七号", limit=5, touch_access=False, now=3000.0)
    assert any(h["entry_id"] == needle["entry_id"] for h in hits)

    # Consolidate must drop duplicate/archived entries from mem_v2_fts.
    dup1 = mem.remember("ns", "g2", "重复的蓝莓松饼食谱", entity_key="a", attr_key="r1", importance=0.9, now=4000.0)
    dup2 = mem.remember("ns", "g2", "重复的蓝莓松饼食谱", entity_key="b", attr_key="r2", importance=0.5, now=4001.0)
    mem.consolidate("ns", "g2", now=4002.0)
    import sqlite3
    with sqlite3.connect(str(tmp_path / "mem_scale.sqlite3")) as con:
        fts_ids = {r[0] for r in con.execute("SELECT entry_id FROM mem_v2_fts WHERE scope='g2'").fetchall()}
    assert dup1["entry_id"] in fts_ids and dup2["entry_id"] not in fts_ids


def test_review_fixes_friend_poke_and_notice_queue_routing():
    from onebot_client import OneBotClient
    from config import AppConfig, BotBehaviorConfig, OneBotAccountConfig
    from persona_manager import PersonaManager

    client = OneBotClient.__new__(OneBotClient)
    client.self_id = "123456"
    client.account_key = "acct1"
    client.app_config = AppConfig(bot=BotBehaviorConfig(memory_enabled=False))
    client.account_config = OneBotAccountConfig(name="t", ws_url="ws://127.0.0.1:1")
    client._processed_msg_ids = set()
    client._prepare_file_event = lambda d: d
    client._control = SimpleNamespace(poll=lambda _c: None)
    client.sync_system_prompt = lambda: None
    client.personas = SimpleNamespace(get_active_persona=lambda: SimpleNamespace(name="小美"))
    client.ai = SimpleNamespace(sessions={}, get_or_create_session=lambda _k: SimpleNamespace(generation=1))
    client._chat_session_key = lambda k: k
    client._make_media_context = lambda **kw: SimpleNamespace(**kw, reply_supersedable=True)
    client._main_chat = AsyncMock(return_value="[静默]")
    client._reply_turn = lambda *_a, **_k: _AsyncNoopCM()
    group_info_calls = []

    async def fake_member_info(gid, uid):
        group_info_calls.append((gid, uid))
        return {"nickname": "不应该调用"}

    client.get_group_member_info = fake_member_info
    client.get_cached_member_name = lambda gid, uid: "群友_0001"
    asyncio.run(client._handle_poke_event({
        "notice_type": "friend_poke", "user_id": "200", "target_id": "123456",
        "sender": {"nickname": "好友小明"},
    }))
    assert group_info_calls == []

    # _queue_event must route group_decrease / group_recall / friend_recall instead of dropping them.
    submitted = []
    client._get_runtime = lambda: SimpleNamespace(submit_chat=lambda ev, fn, batchable=False: submitted.append((ev.scope, fn)))
    for payload in (
        {"post_type": "notice", "notice_type": "group_decrease", "group_id": "100", "user_id": "123456", "sub_type": "kick_me"},
        {"post_type": "notice", "notice_type": "group_recall", "group_id": "100", "user_id": "200", "message_id": "99"},
        {"post_type": "notice", "notice_type": "friend_recall", "user_id": "200", "message_id": "88"},
    ):
        client._queue_event(payload)
    assert len(submitted) == 3


class _AsyncNoopCM:
    async def __aenter__(self):
        return self
    async def __aexit__(self, *args):
        return False


def test_review_fixes_config_secret_env_preserved_and_voice_reload(tmp_path, monkeypatch):
    from config import AppConfig
    import voice_live

    monkeypatch.setenv("QQ_TEST_SECRET_VAR", "super-secret-value")
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text('qq:\n  appid: "123"\n  secret: "${QQ_TEST_SECRET_VAR}"\n  secret_env: "QQ_TEST_SECRET_VAR"\n', encoding="utf-8")

    loaded = AppConfig.load(str(cfg_path), create=False)
    assert loaded.qq.secret == "super-secret-value"
    AppConfig.update_fields(str(cfg_path), {"antigravity": {"tier_overrides": {"flash": "gemini-4-neon-high"}}})
    disk_txt = cfg_path.read_text(encoding="utf-8")
    assert "super-secret-value" not in disk_txt
    assert "${QQ_TEST_SECRET_VAR}" in disk_txt

    # voice_live.reload_config must refresh antigravity.tier_overrides onto client.ai.tier_overrides.
    ai = SimpleNamespace(tier_overrides={})
    fake_client = SimpleNamespace(config_path=str(cfg_path), app_config=loaded, ai=ai, _saved_config_signature=("old",))
    changed = voice_live.reload_config(fake_client, force=True)
    assert changed is True
    assert ai.tier_overrides == {"flash": "gemini-4-neon-high"}


def test_review_fixes_cli_missing_config_and_plugin_reload_atomicity(tmp_path):
    from console_tools.cli import run_argv
    from plugin_system import PluginManager

    code, line = run_argv(["webchat", "accounts", "--config", str(tmp_path / "missing.yaml")])
    assert code == 2 and json.loads(line)["ok"] is False

    # PluginManager closes lazy stores on shutdown and preserves old plugin if reload fails.
    ext = tmp_path / "ext"
    ext.mkdir()
    pfile = ext / "sample_ext.py"
    pfile.write_text(
        "from plugin_system import BasePlugin, PluginManifest, PluginResponse\n"
        "class SampleExt(BasePlugin):\n"
        "    manifest = PluginManifest(plugin_id='sample_ext', name='Sample', commands=['shello'])\n"
        "    def on_command(self, cmd, args, event):\n"
        "        return PluginResponse(handled=True, reply_text='ok-v1')\n",
        encoding="utf-8",
    )
    pm = PluginManager(tmp_path / "pdata", db_path=tmp_path / "pdata" / "id.sqlite3", external_plugins_dir=ext)
    pm.discover_external_plugins()
    closed_flags = []
    pm.inner_state = SimpleNamespace(close=lambda: closed_flags.append("inner"))
    pm.memory_v2 = SimpleNamespace(close=lambda: closed_flags.append("mem"))

    pfile.write_text("this is broken syntax (((", encoding="utf-8")
    with pytest.raises(SyntaxError):
        pm.reload_plugin("sample_ext")
    assert pm.has_command("shello") is True

    pm.shutdown()
    assert set(closed_flags) == {"inner", "mem"}

"""E2E Tier 1 & Tier 2 tests for R5: Main-Agent Autonomous Bilibili Dynamic & Video Flow."""
from __future__ import annotations

from testing_sandbox import bootstrap_test_module
bootstrap_test_module(__name__, __file__)

import asyncio
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

import bilibili_operations
from broadcast_commands import context_binding, operate
from broadcast_service import BroadcastService
from config import AppConfig
from console_tools.broker import ConsoleBroker
from console_tools.cli import execute
from console_tools.contracts import capabilities
from tests_e2e.conftest import make_green_portrait


@pytest.mark.tier1
def test_r5_tier1_polling_disabled_and_self_activity_has_broadcast_capabilities(tmp_path: Path):
    """Scheduled polling is disabled, while main-agent self_activity exposes full broadcast capabilities."""
    cfg_path = tmp_path / "config.yaml"
    cfg = AppConfig.model_validate(
        {
            "bilibili": {"enabled": True, "allow_publish": True, "database_path": str(tmp_path / "bili.sqlite3")},
            "video_voice": {"enabled": False, "subtitle_language": "zh"},
        }
    )
    cfg.save(str(cfg_path))

    svc = BroadcastService(cfg_path)
    sched_res = bilibili_operations.schedule(svc, force=True)
    assert sched_res["scheduled"] is False
    assert sched_res.get("disabled") is True

    auto_res = asyncio.run(svc.execute("autonomy_run"))
    assert auto_res["scheduled"] is False
    assert auto_res.get("disabled") is True
    asyncio.run(svc.close())

    binding = context_binding(cfg_path, self_activity=True)
    assert binding.get("broadcast_config_path") == str(cfg_path.resolve())
    caps = capabilities({**binding, "main_agent": True, "self_activity": True})
    assert {"draft", "draft_show", "publish", "compose_video", "avatars_list", "avatar_matting"} <= set(caps.get("broadcast", []))


@pytest.mark.tier2
def test_r5_tier2_actor_runtime_skips_bilibili_account_cycle_without_model(tmp_path: Path):
    """Stale bilibili.account_cycle actor events are skipped without invoking subagent model."""
    from agent_core.runtime import ActorRuntime

    cfg_path = tmp_path / "config.yaml"
    cfg = AppConfig.model_validate(
        {
            "agent": {"enabled": True, "autonomous_model_enabled": True, "database_path": str(tmp_path / "actors.sqlite3")},
            "bilibili": {"enabled": True, "allow_publish": True, "database_path": str(tmp_path / "bili.sqlite3")},
        }
    )
    cfg.agent.actors["op"] = cfg.agent.actors.get("op") or __import__("agent_core.configuration", fromlist=["ActorConfig"]).ActorConfig(
        name="运营角色", prompt="运营角色设定", persona_id="", enabled=True
    )
    cfg.save(str(cfg_path))

    called = []

    async def fake_chat(*args, **kwargs):
        called.append(args)
        return "should not run"

    async def _run():
        rt = ActorRuntime(cfg.agent, ai=SimpleNamespace(chat=fake_chat))
        rt.store.ingest("op", "bilibili:account:op", "bilibili.account_cycle", {"source": "test"}, source_id="r5-skip-1")
        try:
            await rt.tick()
            if rt.model_tasks:
                await asyncio.gather(*(t for _, t in rt.model_tasks.values()))
            assert called == []
            assert rt.store.events("op")[0]["state"] == "skipped"
        finally:
            await rt.close()

    asyncio.run(_run())


@pytest.mark.tier2
def test_r5_tier2_main_agent_self_activity_proposes_and_executes_dynamic_and_video(tmp_path: Path):
    """Main agent in self_activity directly authors dynamic + video compose/draft/publish with observable records."""
    from avatar_library import AvatarLibrary

    cfg_path = tmp_path / "config.yaml"
    cfg = AppConfig.model_validate(
        {
            "bilibili": {
                "enabled": True,
                "allow_publish": True,
                "database_path": str(tmp_path / "bili.sqlite3"),
                "autonomy": {"enabled": True, "allow_dynamics": True, "allow_video_uploads": True, "interests": ["日常分享"]},
            },
            "video_voice": {"enabled": False, "default_language": "zh", "subtitle_language": "zh"},
        }
    )
    cfg.save(str(cfg_path))

    lib = AvatarLibrary(tmp_path / "data" / "avatars")
    av = lib.import_file(make_green_portrait(tmp_path / "happy.jpg"), ["开心"], category="expression")

    adapter = MagicMock()
    adapter.status.return_value = {"sdk_ready": True, "sdk_version": "17.4.2", "credentials_present": True}
    adapter.credential.return_value = object()
    adapter.publish_dynamic = AsyncMock(return_value={"dynamic_id": "dyn-r5-001", "url": "https://t.bilibili.com/dyn-r5-001"})
    svc = BroadcastService(cfg_path, adapter=adapter)

    broker = ConsoleBroker(tmp_path / "console.sqlite3")
    binding = context_binding(cfg_path, self_activity=True)
    ctx_file = broker.issue_context(
        {
            "namespace": "e2e",
            "scope": "self:main",
            "session_key": "shared_main",
            "generation": 1,
            "main_agent": True,
            "self_activity": True,
            "idle_event": True,
            "turn_managed": True,
            **binding,
        },
        tmp_path / "contexts",
    )

    def local_gateway(_path, operation, params):
        return asyncio.run(svc.execute(operation, params))

    try:
        with patch("broadcast_host.execute", side_effect=local_gateway):
            # 1. Main agent designs & composes video in self_activity
            vid = execute(
                "broadcast",
                ctx_file,
                operation="compose_video",
                params={
                    "title": "自主活动日常 vlog",
                    "scenes": [{"text": "今天自己想了个新视频点子，和大家分享一下！", "emotion": "happy", "avatar_tag": "开心", "duration": 1.2}],
                    "resolution": "640x360",
                },
            )
            assert vid["ok"] is True
            assert Path(vid["video_path"]).is_file()
            assert Path(vid["cover_path"]).is_file()
            assert Path(vid["subtitle_path"]).is_file()

            # 2. Main agent drafts video submission referencing composed assets
            vdraft = execute(
                "broadcast",
                ctx_file,
                operation="draft",
                params={
                    "broadcast_kind": "video",
                    "title": "自主活动日常 vlog",
                    "text": "主代理自主构思并合成的带立绘与字幕短视频。",
                    "tags": ["日常", "分享"],
                    "category_id": 17,
                    "video_path": vid["video_path"],
                    "cover_path": vid["cover_path"],
                },
            )
            assert vdraft["ok"] is True and vdraft["kind"] == "video"

            # 3. Main agent authors dynamic post with portrait cutout and publishes it
            ddraft = execute(
                "broadcast",
                ctx_file,
                operation="draft",
                params={
                    "broadcast_kind": "dynamic",
                    "text": "刚自己在休息时剪了一条小视频，还挑了一张开心的立绘配图！",
                    "images": [av["cutout_path"]],
                    "topic": "日常分享",
                },
            )
            assert ddraft["ok"] is True and ddraft["kind"] == "dynamic"

            pub = execute(
                "broadcast",
                ctx_file,
                operation="publish",
                params={"draft_id": ddraft["id"], "revision": ddraft["revision"], "request_key": "r5-dyn-pub-1"},
            )
            assert pub["ok"] is True and pub["state"] == "accepted"
            assert pub["result"]["dynamic_id"] == "dyn-r5-001"

            ops = execute("broadcast", ctx_file, operation="operations", params={"limit": 10})
            assert ops["ok"] is True
            assert any(op["request_key"] == "r5-dyn-pub-1" for op in ops["operations"])

        fin = execute("finish", ctx_file)
        assert fin["ok"] is True and fin["state"] == "finished"
    finally:
        asyncio.run(svc.close())


@pytest.mark.tier2
def test_r5_tier2_schedule_self_activity_never_auto_spawns_exploration(tmp_path: Path):
    """MainChat.schedule_self_activity runs main agent self_activity turn without auto-spawning ensure_exploration."""
    import main_chat as mc_mod

    called = {"chat": 0, "poll": 0}
    ai = SimpleNamespace(
        get_or_create_session=lambda key: SimpleNamespace(
            chat_state={"last_input": 0.0, "last_self_attempt": 0.0, "self_activity_wait_count": 0},
            generation=1,
            conversation_id="cid-1",
        ),
        _save_sessions=lambda: None,
        _sessions={},
    )
    app_cfg = AppConfig.model_validate(
        {"bot": {"self_activity_enabled": True, "autonomous_enabled": True, "self_activity_interval_minutes": 1}}
    )
    runtime_stub = SimpleNamespace(closed=False, chat_workers={}, inboxes={})
    client_stub = SimpleNamespace(
        app_config=app_cfg,
        ai=ai,
        config_path=str(tmp_path / "config.yaml"),
        _graceful_stopped=False,
        _get_runtime=lambda: runtime_stub,
    )
    mgr = mc_mod.MainChat.__new__(mc_mod.MainChat)
    mgr.client = client_stub
    mgr.namespace = "e2e"
    mgr.closed = False
    mgr.self_activity_tasks = {}
    mgr.self_activity_was_enabled = False
    mgr.locks = {}
    mgr.contexts = {
        "k1": SimpleNamespace(
            scope="private:1",
            is_group=False,
            conversation_id="1",
            received_at=0.0,
            guard=lambda: True,
        )
    }

    async def fake_chat(*args, **kwargs):
        called["chat"] += 1
        return {"ok": True}

    async def fake_poll():
        called["poll"] += 1

    mgr.chat = fake_chat
    mgr.poll = fake_poll

    async def _run():
        with patch("conversation_routing.background_allowed", return_value=True), \
             patch("persona_isolation.session_is_active", return_value=True), \
             patch.object(mc_mod, "session_generation", return_value=1), \
             patch.object(mc_mod, "generation_is_current", return_value=True), \
             patch("exploration.ensure_exploration", side_effect=AssertionError("ensure_exploration should not be auto-spawned")):
            await mgr.schedule_self_activity()
            tasks = list(mgr.self_activity_tasks.values())
            if tasks:
                await asyncio.gather(*tasks)

    asyncio.run(_run())
    assert called["chat"] == 1
    assert called["poll"] == 1

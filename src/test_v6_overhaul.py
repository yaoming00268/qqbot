# -*- coding: utf-8 -*-
"""Comprehensive regression tests for QQBot v6 architectural overhaul."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from gemini_web_worker_config import GeminiWebWorkerConfig
from onebot_client import OneBotClient
from onebot_media import OneBotMediaMixin
from onebot_transport import OneBotTransportMixin
from plugin_system import PluginEvent, PluginManager
from prompt_builder import (
    CHAT_OUTPUT_RULES,
    JSON_DECISION_RULES,
    PromptContext,
    TOOL_OFFLOAD_HINT,
    compose_system_prompt,
    compose_unified_system_prompt,
    resolve_active_persona_prompt,
)
from providers.gemini_web_worker import (
    GeminiWebWorkerBridge,
    auto_select_model,
    capability_to_worker_spec,
    extract_worker_output,
)


class TestUnifiedPrompting(unittest.TestCase):
    def test_protocol_modes_never_emit_contradictory_rules(self):
        console_prompt = compose_unified_system_prompt(
            PromptContext(base_prompt="你是樱吹雪。", protocol_mode="console", compact=False)
        )
        self.assertIn("qqbot_cli action=wait", console_prompt)
        self.assertIn(TOOL_OFFLOAD_HINT, console_prompt)
        self.assertNotIn(JSON_DECISION_RULES, console_prompt)

        json_prompt = compose_unified_system_prompt(
            PromptContext(base_prompt="你是樱吹雪。", protocol_mode="json_decision", compact=False)
        )
        self.assertIn(JSON_DECISION_RULES, json_prompt)
        self.assertNotIn("qqbot_cli action=wait", json_prompt)
        self.assertNotIn(TOOL_OFFLOAD_HINT, json_prompt)

        plain_prompt = compose_unified_system_prompt(
            PromptContext(base_prompt="你是樱吹雪。", protocol_mode="plain", compact=True)
        )
        self.assertNotIn("qqbot_cli action=wait", plain_prompt)
        self.assertNotIn(TOOL_OFFLOAD_HINT, plain_prompt)
        self.assertNotIn(CHAT_OUTPUT_RULES, plain_prompt)

    def test_unified_prompt_includes_identity_growth_and_v21_blocks(self):
        prompt = compose_system_prompt(
            base_prompt="基础设定",
            bot_names=["樱吹雪", "小樱"],
            bot_name="雪村樱吹雪",
            master_name="哥哥",
            reply_char_limit=300,
            growth_text="最近喜欢猫咖啡",
            inner_state_snapshot="心情不错",
            rhythm_hint="短句轻快",
            memory_v2_block="【记忆】喜欢抹茶",
            plugin_prompt_docs="【插件】/ping",
            enable_inner_thought=True,
            compact=True,
        )
        for expected in (
            "基础设定",
            "最近喜欢猫咖啡",
            "雪村樱吹雪",
            "哥哥",
            "樱吹雪、小樱",
            "最多 300 字",
            "心情不错",
            "短句轻快",
            "喜欢抹茶",
            "/ping",
            "<thought>",
        ):
            self.assertIn(expected, prompt)

    def test_resolve_active_persona_prefers_persona_manager_over_stale_config(self):
        cfg = MagicMock()
        cfg.bot.system_prompt = "旧版遗留设定"
        cfg.bot.bot_name = "旧名"
        cfg.bot.get_persona_name = MagicMock(return_value="")

        active = MagicMock(name="雪村樱吹雪", prompt="新版激活人设")
        active.name = "雪村樱吹雪"
        pm = MagicMock()
        pm.get_active_persona.return_value = active

        name, prompt = resolve_active_persona_prompt(cfg, pm)
        self.assertEqual(name, "雪村樱吹雪")
        self.assertEqual(prompt, "新版激活人设")


class TestWebGeminiMcpMigration(unittest.TestCase):
    def test_worker_config_defaults_to_paste_and_auto_model(self):
        from config import GeminiWebConfig
        cfg = GeminiWebWorkerConfig()
        self.assertEqual(cfg.default_typing_preset, "paste")
        self.assertEqual(cfg.default_model, "auto")
        self.assertEqual(GeminiWebConfig().transport, "mcp")

    def test_send_followup_and_client_models_honor_poll_wait_and_neon_helium(self):
        from providers.gemini_web_worker import GeminiWebWorkerClient
        bridge = GeminiWebWorkerBridge(GeminiWebWorkerConfig())
        calls = []

        async def fake_request(method, path, payload=None, **kwargs):
            calls.append((method, path, payload))
            if path == "/api/followup":
                return {
                    "ok": True,
                    "data": {
                        "conv_id": "c_fu_1",
                        "state": "running",
                        "wait_capped": True,
                        "next_action": "poll_wait",
                    },
                }
            if path == "/api/wait":
                return {
                    "ok": True,
                    "data": {
                        "conv_id": "c_fu_1",
                        "state": "completed",
                        "completed": True,
                        "next_action": "done",
                        "latest_response": "跟进完成",
                    },
                }
            raise AssertionError(f"unexpected {path}")

        bridge.request = fake_request  # type: ignore[method-assign]
        res = asyncio.run(bridge.send_followup("c_fu_1", "继续", wait=True, wait_timeout_secs=120))
        self.assertEqual(res["data"]["latest_response"], "跟进完成")
        self.assertEqual([c[1] for c in calls], ["/api/followup", "/api/wait"])

        with tempfile.TemporaryDirectory() as td:
            client = GeminiWebWorkerClient(
                GeminiWebWorkerConfig(),
                sessions_file=str(Path(td) / "sess.json"),
            )
            self.assertTrue(client.set_session_model("g1", "neon"))
            self.assertTrue(client.set_session_model("g1", "helium"))
            self.assertTrue(client.set_session_model("g1", "auto"))
            self.assertFalse(client.set_session_model("g1", "invalid_model"))

    def test_model_and_capability_routing(self):
        self.assertEqual(auto_select_model("image_gen"), "neon")
        self.assertEqual(auto_select_model("video_gen"), "neon")
        self.assertEqual(auto_select_model("deep_research"), "helium")
        self.assertEqual(auto_select_model("code"), "helium")
        self.assertEqual(capability_to_worker_spec("image_edit"), ("task", "neon"))
        self.assertEqual(capability_to_worker_spec("deep_research"), ("deep_research", "helium"))
        self.assertEqual(capability_to_worker_spec("task", "neon"), ("task", "neon"))

    def test_extract_worker_output_prefers_drive_and_local_artifact(self):
        with tempfile.TemporaryDirectory() as td:
            art = Path(td) / "out.md"
            art.write_text("# 完整云盘产物", encoding="utf-8")
            text = extract_worker_output({
                "latest_response": "简短摘要",
                "drive_artifact": {"local_path": str(art)},
            })
            self.assertEqual(text, "# 完整云盘产物")

    def test_submit_subtask_follows_poll_wait_until_done(self):
        bridge = GeminiWebWorkerBridge(GeminiWebWorkerConfig())
        calls = []

        async def fake_request(method, path, payload=None, **kwargs):
            calls.append((method, path, payload))
            if path == "/api/subtasks":
                return {
                    "ok": True,
                    "data": {
                        "conv_id": "c_poll_1",
                        "state": "running",
                        "wait_capped": True,
                        "next_action": "poll_wait",
                        "fallback": {"fallback_recommended": False},
                    },
                }
            if path == "/api/wait":
                return {
                    "ok": True,
                    "data": {
                        "conv_id": "c_poll_1",
                        "state": "completed",
                        "completed": True,
                        "next_action": "done",
                        "latest_response": "最终结果",
                    },
                }
            raise AssertionError(f"unexpected {path}")

        bridge.request = fake_request  # type: ignore[method-assign]
        res = asyncio.run(
            bridge.submit_subtask(
                "分析架构",
                model="helium",
                attachments=["a.py"],
                images=["ref.png"],
                drive_files=["https://docs.google.com/document/d/abc/edit"],
                wait=True,
                wait_timeout_secs=120,
            )
        )
        self.assertEqual(res["data"]["latest_response"], "最终结果")
        self.assertEqual([c[1] for c in calls], ["/api/subtasks", "/api/wait"])
        self.assertEqual(calls[0][2]["model"], "helium")
        self.assertEqual(
            calls[0][2]["attachments"],
            [
                {"kind": "file", "path": "a.py"},
                {"kind": "image", "path": "ref.png"},
                {"kind": "drive", "drive_url": "https://docs.google.com/document/d/abc/edit"},
            ],
        )
        self.assertNotIn("images", calls[0][2])
        self.assertNotIn("drive_files", calls[0][2])
        self.assertEqual(calls[0][2]["typing_preset"], "paste")

    def test_execute_web_task_routes_directly_to_gemini_web_mcp(self):
        from main_chat_tasks import _execute_web_task

        with tempfile.TemporaryDirectory() as td:
            out_dir = Path(td) / "out"
            out_dir.mkdir()
            coord = MagicMock()
            coord.client.app_config.gemini_web_worker = GeminiWebWorkerConfig()
            coord._ensure_webchat = MagicMock(side_effect=AssertionError("legacy webchat must not be called"))

            request = {
                "id": "req_mcp_1",
                "task": json.dumps({"capability": "deep_research", "prompt": "调研 Rust GUI"}),
            }
            ctx = MagicMock()
            metadata = {"output_dir": str(out_dir), "artifact_roots": [str(out_dir)]}
            skill_ctx = MagicMock()

            fake_bridge = MagicMock()
            fake_bridge.submit_subtask = AsyncMock(
                return_value={
                    "ok": True,
                    "data": {
                        "conv_id": "conv_99",
                        "state": "completed",
                        "latest_response": "Rust egui 深度调研报告",
                        "conversation_url": "https://gemini.google.com/app/conv_99",
                    },
                }
            )
            fake_bridge.aclose = AsyncMock()

            with patch("providers.gemini_web_worker.GeminiWebWorkerBridge", return_value=fake_bridge), patch(
                "skills.task_skills.RunTaskSkill.deliver_text",
                new=AsyncMock(side_effect=lambda txt, sc, **kw: {"text": txt, "data": kw.get("data")}),
            ):
                result = asyncio.run(_execute_web_task(coord, request, ctx, metadata, [], skill_ctx))

            self.assertEqual(result["text"], "Rust egui 深度调研报告")
            self.assertEqual(result["data"]["provider"], "gemini_web_mcp")
            self.assertEqual(result["data"]["model"], "helium")
            fake_bridge.submit_subtask.assert_awaited_once()
            fake_bridge.aclose.assert_awaited_once()


class TestArchitectureAndPlugins(unittest.TestCase):
    def test_onebot_client_uses_extracted_mixins(self):
        self.assertTrue(issubclass(OneBotClient, OneBotTransportMixin))
        self.assertTrue(issubclass(OneBotClient, OneBotMediaMixin))
        for attr in ("send_action", "send_group_message", "send_private_message", "_process_qq_images", "_prepare_file_event"):
            self.assertTrue(hasattr(OneBotClient, attr), f"missing {attr}")

    def test_builtin_diagnostics_and_prompt_inspector_plugins(self):
        with tempfile.TemporaryDirectory() as td:
            data_dir = Path(td) / "data"
            db_path = data_dir / "identity.sqlite3"
            mgr = PluginManager(data_dir, db_path=db_path)
            self.addCleanup(mgr.shutdown)
            loaded = mgr.load_builtin_plugins()
            self.assertIn("runtime_diagnostics", loaded)
            self.assertIn("prompt_inspector", loaded)

            r_ping = mgr.dispatch_message(PluginEvent(scope="g1", user_id="u1", sender_name="测试", text="/ping", namespace="ns"))
            self.assertIsNotNone(r_ping)
            self.assertTrue(r_ping.handled)
            self.assertIn("pong", r_ping.reply_text)

            r_diag = mgr.dispatch_message(PluginEvent(scope="g1", user_id="u1", sender_name="测试", text="/diag", namespace="ns"))
            self.assertIsNotNone(r_diag)
            self.assertIn("QQBot 诊断", r_diag.reply_text)

            r_prompt = mgr.dispatch_message(PluginEvent(scope="g1", user_id="u1", sender_name="测试", text="/promptinfo", namespace="ns"))
            self.assertIsNotNone(r_prompt)
            self.assertIn("当前人设", r_prompt.reply_text)

    def test_prompt_inspector_reads_custom_home_personas_and_config(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            data_dir = home / "data"
            db_path = data_dir / "identity.sqlite3"
            (home / "personas.yaml").write_text(
                "active: 自定义测试人设\npresets:\n  自定义测试人设:\n    id: custom_id_1\n    name: 自定义测试人设\n    prompt: 你是隔离目录人设。\n",
                encoding="utf-8",
            )
            (home / "config.yaml").write_text(
                "bot:\n  enable_action_descriptions: false\n  reply_char_limit: 250\n",
                encoding="utf-8",
            )
            mgr = PluginManager(data_dir, db_path=db_path)
            self.addCleanup(mgr.shutdown)
            mgr.load_builtin_plugins()
            r_prompt = mgr.dispatch_message(
                PluginEvent(scope="g1", user_id="u1", sender_name="测试", text="/promptinfo", namespace="ns")
            )
            self.assertIsNotNone(r_prompt)
            self.assertIn("自定义测试人设", r_prompt.reply_text)
            self.assertIn("共 1 套预设", r_prompt.reply_text)


class TestPrunedContextResilience(unittest.TestCase):
    def test_activity_feedback_skips_pruned_context_without_crashing(self):
        from types import SimpleNamespace
        from console_tools.broker import ConsoleBroker
        from sandbox_runtime import SandboxRuntime
        import main_chat_tasks
        import time

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            broker = ConsoleBroker(home / "console.sqlite3")
            sb_dir = home / "sandbox"
            runtime = SandboxRuntime(sb_dir)
            tok = "tok_pruned_1"
            req_id = "req_pruned_1"
            with broker.connect() as db:
                db.execute(
                    "INSERT INTO contexts(token,namespace,scope,payload,expires) VALUES(?,?,?,?,?)",
                    (tok, "ns", "sc", '{"session_key":"s1","is_master":true,"sender_id":"u1","generation":0}', time.time() - 7200.0),
                )
                db.execute(
                    "INSERT INTO requests(id,token,namespace,scope,kind,task,state,result,created,request_key) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    (req_id, tok, "ns", "sc", "sandbox_play", "test", "completed", "{}", time.time() - 7200.0, "rk1"),
                )
            with runtime.connect() as db:
                cols = [r[1] for r in db.execute("PRAGMA table_info(sessions)").fetchall()]
                if "updated" in cols:
                    db.execute(
                        "INSERT INTO sessions(id,namespace,scope,owner,target,state,request_id,created,updated) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        ("sess_1", "ns", "sc", "self:test", "t1", "completed", req_id, time.time() - 7200.0, time.time() - 7200.0),
                    )
                else:
                    db.execute(
                        "INSERT INTO sessions(id,namespace,scope,owner,target,state,request_id,created) "
                        "VALUES(?,?,?,?,?,?,?,?)",
                        ("sess_1", "ns", "sc", "self:test", "t1", "completed", req_id, time.time() - 7200.0),
                    )

            pruned = broker.prune_stale()
            self.assertEqual(pruned["contexts"], 1)

            coord = SimpleNamespace(
                namespace="ns",
                broker=broker,
                client=SimpleNamespace(
                    app_config=SimpleNamespace(
                        sandbox=SimpleNamespace(enabled=True, directory=str(sb_dir))
                    ),
                    ai=SimpleNamespace(_sessions={}),
                ),
            )
            self.assertEqual(main_chat_tasks.activity_feedback(coord, "s1", "sc"), [])

    def test_broker_prune_stale_preserves_active_request_contexts(self):
        from console_tools.broker import ConsoleBroker
        import time

        with tempfile.TemporaryDirectory() as td:
            broker = ConsoleBroker(Path(td) / "console.sqlite3")
            expired = time.time() - 7200.0
            with broker.connect() as db:
                db.execute("INSERT INTO contexts(token,namespace,scope,payload,expires) VALUES(?,?,?,?,?)", ("tok_active", "ns", "sc", "{}", expired))
                db.execute("INSERT INTO contexts(token,namespace,scope,payload,expires) VALUES(?,?,?,?,?)", ("tok_orphan", "ns", "sc", "{}", expired))
                db.execute(
                    "INSERT INTO requests(id,token,namespace,scope,kind,task,state,result,created,request_key) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    ("req_active", "tok_active", "ns", "sc", "task", "t", "queued", "{}", expired, "rk_a"),
                )
                db.execute(
                    "INSERT INTO requests(id,token,namespace,scope,kind,task,state,result,created,request_key) "
                    "VALUES(?,?,?,?,?,?,?,?,?,?)",
                    ("req_done", "tok_orphan", "ns", "sc", "task", "t", "completed", "{}", expired, "rk_d"),
                )

            pruned = broker.prune_stale()
            self.assertEqual(pruned["contexts"], 1)
            self.assertEqual(broker.context("tok_active", allow_expired=True), {})
            with self.assertRaises(ValueError):
                broker.context("tok_orphan", allow_expired=True)

    def test_work_ready_returns_false_on_missing_context(self):
        from types import SimpleNamespace
        from console_tools.broker import ConsoleBroker
        from main_chat_delivery import MainChatDeliveryMixin

        with tempfile.TemporaryDirectory() as td:
            broker = ConsoleBroker(Path(td) / "console.sqlite3")
            mixin = MainChatDeliveryMixin()
            mixin.broker = broker
            self.assertFalse(mixin.work_ready("nonexistent_token"))


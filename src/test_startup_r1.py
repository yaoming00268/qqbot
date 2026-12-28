"""Regression and startup smoke tests for Milestone M1 (R1 / F1)."""
from __future__ import annotations

from testing_sandbox import bootstrap_test_module
bootstrap_test_module(__name__, __file__)

import asyncio
import inspect
import os
from pathlib import Path
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

import yaml

from antigravity_client import AntigravityClient
from config import AntigravityConfig, AppConfig
from dsh_client import DeepSeekHarnessClient
from model_backend import create_ai_client
from webchat_integration import LocalSessionClient


class StartupR1Tests(unittest.TestCase):
    def test_antigravity_client_direct_init_subagent_model_variants(self):
        import tempfile

        with tempfile.TemporaryDirectory(prefix="qqbot_r1_init_") as tmpdir:
            root = Path(tmpdir)

            # 1. Default subagent_model falls back to default_model
            c_default = AntigravityClient(sessions_file=str(root / "s1.json"))
            self.assertEqual(c_default.default_model, "flash")
            self.assertEqual(c_default.subagent_model, "flash")

            c_empty = AntigravityClient(
                default_model="pro",
                subagent_model="",
                sessions_file=str(root / "s2.json"),
            )
            self.assertEqual(c_empty.default_model, "pro")
            self.assertEqual(c_empty.subagent_model, "pro")

            # 2. Explicit subagent_model overrides fallback
            c_explicit = AntigravityClient(
                default_model="pro",
                subagent_model="gemini-4-hydrogen",
                sessions_file=str(root / "s3.json"),
            )
            self.assertEqual(c_explicit.default_model, "pro")
            self.assertEqual(c_explicit.subagent_model, "gemini-4-hydrogen")

            # 3. Positional backward compatibility (10 original positional args)
            c_pos = AntigravityClient(
                "flash",
                None,
                None,
                None,
                None,
                0,
                30,
                "prompt",
                str(root / "s4.json"),
                "acc1",
            )
            self.assertEqual(c_pos.account_key, "acc1")
            self.assertEqual(c_pos.subagent_model, "flash")

            # 4. Unpacking AntigravityConfig().model_dump() directly succeeds
            dumped = AppConfig().antigravity.model_dump()
            self.assertIn("subagent_model", dumped)
            c_dumped = AntigravityClient(**dumped, sessions_file=str(root / "s5.json"))
            self.assertEqual(c_dumped.default_model, "flash")
            self.assertEqual(c_dumped.subagent_model, "gemini-4-hydrogen-medium")

    def test_create_ai_client_default_and_loaded_config(self):
        import tempfile

        with tempfile.TemporaryDirectory(prefix="qqbot_r1_cfg_") as tmpdir:
            root = Path(tmpdir)
            # Default AppConfig()
            default_cfg = AppConfig()
            default_ai = create_ai_client(
                default_cfg,
                sessions_file=str(root / "default_sessions.json"),
            )
            self.assertIsInstance(default_ai, AntigravityClient)
            self.assertEqual(default_ai.default_model, "flash")
            self.assertEqual(default_ai.subagent_model, "gemini-4-hydrogen-medium")

            # Loaded realistic config.yaml with explicit subagent_model
            cfg_path = root / "config.yaml"
            raw = {
                "model_backend": {"backend": "antigravity"},
                "antigravity": {
                    "default_model": "pro",
                    "subagent_model": "gemini-4-hydrogen",
                    "timeout_seconds": 0,
                    "session_timeout_minutes": 15,
                },
                "bot": {"system_prompt": "测试人设", "mode": "onebot"},
            }
            cfg_path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
            loaded_cfg = AppConfig.load(str(cfg_path), create=False)
            loaded_ai = create_ai_client(
                loaded_cfg,
                sessions_file=str(root / "loaded_sessions.json"),
                account_key="acct_a",
            )
            self.assertIsInstance(loaded_ai, AntigravityClient)
            self.assertEqual(loaded_ai.default_model, "pro")
            self.assertEqual(loaded_ai.subagent_model, "gemini-4-hydrogen")
            self.assertEqual(loaded_ai.system_prompt, "测试人设")
            self.assertEqual(loaded_ai.account_key, "acct_a")

    def test_create_ai_client_other_backends_and_signature_filtering(self):
        import tempfile

        with tempfile.TemporaryDirectory(prefix="qqbot_r1_backends_") as tmpdir:
            root = Path(tmpdir)

            # DeepSeek Harness backend still succeeds
            dsh_cfg = AppConfig()
            dsh_cfg.model_backend.backend = "deepseek_harness"
            dsh_cfg.deepseek_harness.home = str(root / "dsh")
            dsh_ai = create_ai_client(dsh_cfg, sessions_file=str(root / "s.json"))
            self.assertIsInstance(dsh_ai, DeepSeekHarnessClient)

            # Web Gemini manual backend still succeeds
            manual_cfg = AppConfig()
            manual_cfg.model_backend.backend = "web_gemini_manual"
            manual_ai = create_ai_client(manual_cfg, sessions_file=str(root / "s.json"))
            self.assertIsInstance(manual_ai, LocalSessionClient)

            # Signature filtering ignores unexpected future config-dump keys without dropping subagent_model
            synthetic_cfg = SimpleNamespace(
                bot=SimpleNamespace(system_prompt="base"),
                model_backend=SimpleNamespace(backend="antigravity"),
                antigravity=SimpleNamespace(
                    model_dump=lambda: {
                        "default_model": "pro",
                        "subagent_model": "gemini-4-hydrogen",
                        "future_unknown_metadata": {"foo": "bar"},
                        "sessions_file": "should_not_collide.json",
                    }
                ),
            )
            filtered_ai = create_ai_client(
                synthetic_cfg,
                sessions_file=str(root / "filtered.json"),
                account_key="k1",
            )
            self.assertIsInstance(filtered_ai, AntigravityClient)
            self.assertEqual(filtered_ai.default_model, "pro")
            self.assertEqual(filtered_ai.subagent_model, "gemini-4-hydrogen")
            self.assertTrue(filtered_ai.sessions_file.endswith("filtered_k1.json"))

            # Verify VAR_KEYWORD path if a subclass/patched __init__ accepts **kwargs
            sig_params = inspect.signature(AntigravityClient.__init__).parameters
            self.assertIn("subagent_model", sig_params)

    def _write_startup_config(self, root: Path, *, mode: str, appid: str = "", secret: str = "") -> Path:
        cfg_path = root / "config.yaml"
        raw = {
            "qq": {"appid": appid, "secret": secret, "is_sandbox": True},
            "model_backend": {"backend": "antigravity"},
            "antigravity": {
                "default_model": "flash",
                "subagent_model": "gemini-4-hydrogen",
                "timeout_seconds": 0,
                "session_timeout_minutes": 30,
            },
            "bot": {
                "mode": mode,
                "memory_enabled": False,
                "runtime_database_path": str(root / "data" / "runtime.sqlite3"),
            },
            "media": {
                "database_path": str(root / "data" / "media.sqlite3"),
            },
        }
        cfg_path.write_text(yaml.safe_dump(raw, allow_unicode=True), encoding="utf-8")
        return cfg_path

    def test_main_startup_onebot_official_and_dual_offline(self):
        import tempfile
        import main as main_mod
        import bot_client
        import napcat_manager
        import onebot_client

        prev_cwd = Path.cwd()
        try:
            prev_loop = asyncio.get_event_loop()
        except RuntimeError:
            prev_loop = None

        try:
            # 1. OneBot mode
            with tempfile.TemporaryDirectory(prefix="qqbot_r1_onebot_") as tmpdir:
                root = Path(tmpdir)
                self._write_startup_config(root, mode="onebot")
                os.chdir(root)
                try:
                    with patch.object(AntigravityClient, "probe", AsyncMock(return_value=(True, "OK"))), \
                         patch.object(napcat_manager.NapCatManager, "is_port_open", return_value=True), \
                         patch.object(onebot_client.OneBotClient, "start", AsyncMock()) as mock_ob_start, \
                         patch.object(onebot_client.OneBotClient, "graceful_stop", AsyncMock()) as mock_ob_stop:
                        main_mod.main([])
                        mock_ob_start.assert_awaited_once()
                        mock_ob_stop.assert_awaited_once()
                finally:
                    os.chdir(prev_cwd)

            # 2. Official mode (missing credentials early exit)
            with tempfile.TemporaryDirectory(prefix="qqbot_r1_official_nocred_") as tmpdir:
                root = Path(tmpdir)
                self._write_startup_config(root, mode="official", appid="", secret="")
                os.chdir(root)
                try:
                    with patch.object(AntigravityClient, "probe", AsyncMock(return_value=(True, "OK"))):
                        main_mod.main([])
                finally:
                    os.chdir(prev_cwd)

            # 3. Official mode (with credentials + mocked botpy/GeminiQQBot.run)
            with tempfile.TemporaryDirectory(prefix="qqbot_r1_official_") as tmpdir:
                root = Path(tmpdir)
                self._write_startup_config(root, mode="official", appid="app_123", secret="sec_456")
                os.chdir(root)
                try:
                    with patch.object(AntigravityClient, "probe", AsyncMock(return_value=(True, "OK"))), \
                         patch.object(bot_client.GeminiQQBot, "run", MagicMock()) as mock_bot_run:
                        main_mod.main([])
                        mock_bot_run.assert_called_once_with(appid="app_123", secret="sec_456")
                finally:
                    os.chdir(prev_cwd)

            # 4. Dual mode (verifies main.py:216 OneBot dual thread create_ai_client succeeds)
            with tempfile.TemporaryDirectory(prefix="qqbot_r1_dual_") as tmpdir:
                root = Path(tmpdir)
                self._write_startup_config(root, mode="dual", appid="app_123", secret="sec_456")
                os.chdir(root)
                try:
                    ob_started = threading.Event()
                    captured_ob_ai = []

                    orig_ob_init = onebot_client.OneBotClient.__init__

                    def spy_ob_init(self_ob, *args, **kwargs):
                        captured_ob_ai.append(kwargs.get("antigravity_client") or (args[1] if len(args) > 1 else None))
                        orig_ob_init(self_ob, *args, **kwargs)

                    async def fake_ob_start(self_ob):
                        ob_started.set()

                    def fake_bot_run(self_bot, **kwargs):
                        self.assertTrue(ob_started.wait(timeout=5.0), "OneBotDualThread did not reach start()")

                    with patch.object(AntigravityClient, "probe", AsyncMock(return_value=(True, "OK"))), \
                         patch.object(onebot_client.OneBotClient, "__init__", spy_ob_init), \
                         patch.object(onebot_client.OneBotClient, "start", fake_ob_start), \
                         patch.object(onebot_client.OneBotClient, "graceful_stop", AsyncMock()), \
                         patch.object(bot_client.GeminiQQBot, "run", fake_bot_run):
                        main_mod.main([])

                    self.assertEqual(len(captured_ob_ai), 1)
                    self.assertIsInstance(captured_ob_ai[0], AntigravityClient)
                    self.assertEqual(captured_ob_ai[0].subagent_model, "gemini-4-hydrogen")
                finally:
                    os.chdir(prev_cwd)
        finally:
            os.chdir(prev_cwd)
            asyncio.set_event_loop(prev_loop)

    def test_agent_cli_serve_creates_ai_client_without_typeerror(self):
        import tempfile
        from agent_core import cli as agent_cli
        from agent_core.runtime import ActorRuntime

        with tempfile.TemporaryDirectory(prefix="qqbot_r1_agent_studio_") as tmpdir:
            root = Path(tmpdir)
            cfg_path = root / "config.yaml"
            cfg = AppConfig()
            cfg.model_backend.backend = "antigravity"
            cfg.antigravity.subagent_model = "gemini-4-hydrogen"
            cfg.bot.runtime_database_path = str(root / "data" / "runtime.sqlite3")
            cfg.media.database_path = str(root / "data" / "media.sqlite3")
            cfg.agent.database_path = str(root / "data" / "actors.sqlite3")
            cfg.agent.autonomous_model_enabled = True
            cfg.save(str(cfg_path))

            # agent_core.cli.serve creates AntigravityClient without TypeError
            captured_ai = []
            orig_runtime_init = ActorRuntime.__init__

            def spy_runtime_init(self_rt, *args, **kwargs):
                captured_ai.append(kwargs.get("ai"))
                orig_runtime_init(self_rt, *args, **kwargs)

            async def run_serve_once():
                with patch.object(ActorRuntime, "__init__", spy_runtime_init), \
                     patch.object(ActorRuntime, "tick", AsyncMock(side_effect=asyncio.CancelledError())):
                    try:
                        await agent_cli.serve(cfg, config_file=str(cfg_path))
                    except asyncio.CancelledError:
                        pass

            asyncio.run(run_serve_once())
            self.assertEqual(len(captured_ai), 1)
            self.assertIsInstance(captured_ai[0], AntigravityClient)
            self.assertEqual(captured_ai[0].subagent_model, "gemini-4-hydrogen")

# -*- coding: utf-8 -*-
"""Regression tests for v6.0.0 Rust refactor & long-running core/UI stability fixes."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import patch

import pytest

SRC_DIR = Path(__file__).resolve().parent
REPO_ROOT = SRC_DIR.parent
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


def test_app_config_cache_reuses_snapshot_and_invalidates_on_save_and_env(tmp_path, monkeypatch):
    import config as cfg_mod

    cfg_mod.invalidate_config_cache()
    cfg_path = tmp_path / "config.yaml"
    cfg_path.write_text("bot:\n  mode: onebot\nqq:\n  appid: '100'\n  secret: ''\n", encoding="utf-8")

    parse_calls = 0
    orig_safe_load = cfg_mod.yaml.safe_load

    def counting_safe_load(*args, **kwargs):
        nonlocal parse_calls
        parse_calls += 1
        return orig_safe_load(*args, **kwargs)

    monkeypatch.setattr(cfg_mod.yaml, "safe_load", counting_safe_load)
    monkeypatch.delenv("QQ_BOT_SECRET", raising=False)

    c1 = cfg_mod.AppConfig.load(str(cfg_path))
    c2 = cfg_mod.AppConfig.load(str(cfg_path))
    assert parse_calls == 1
    assert c1 is not c2  # Deep copy isolation: mutating c1 cannot corrupt cache.
    c1.bot.master_id = "mutated"
    c3 = cfg_mod.AppConfig.load(str(cfg_path))
    assert parse_calls == 1
    assert c3.bot.master_id != "mutated"

    # Changing referenced env secret must miss cache cleanly.
    monkeypatch.setenv("QQ_BOT_SECRET", "env-secret-abc")
    c4 = cfg_mod.AppConfig.load(str(cfg_path))
    assert parse_calls == 2
    assert c4.qq.secret == "env-secret-abc"

    # Saving must invalidate cache.
    c4.bot.master_id = "9999"
    c4.save(str(cfg_path))
    c5 = cfg_mod.AppConfig.load(str(cfg_path))
    assert c5.bot.master_id == "9999"
    assert parse_calls == 3

    # Multi-threaded reads must not race or crash.
    errors = []

    def reader():
        try:
            for _ in range(10):
                loaded = cfg_mod.AppConfig.load(str(cfg_path))
                assert loaded.bot.master_id == "9999"
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=reader) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors
    assert parse_calls == 3


def test_broadcast_tick_skips_auto_listen_when_room_id_zero(tmp_path, caplog):
    import broadcast_commands
    from config import AppConfig

    cfg_path = tmp_path / "config.yaml"
    cfg = AppConfig()
    cfg.bilibili.enabled = True
    cfg.bilibili.auto_listen = True
    cfg.bilibili.room_id = 0
    cfg.vtuber.enabled = False
    cfg.save(str(cfg_path))

    client = SimpleNamespace(app_config=cfg, config_path=str(cfg_path), _broadcast_check_after=0.0)
    calls = []

    def fake_ensure(path):
        return {"running": True, "started": False, "status": {"listener": "stopped"}}

    def fake_exec(path, op, params=None, **kw):
        calls.append((op, params))
        raise RuntimeError("请先启用运营服务并填写直播间号。")

    with patch("broadcast_host.ensure_server", side_effect=fake_ensure), patch(
        "broadcast_host.execute", side_effect=fake_exec
    ), caplog.at_level(logging.WARNING, logger="Broadcast"):
        asyncio.run(broadcast_commands.tick_client(client))
        # Second tick after cooldown reset with same config must NOT re-warn or call listener.
        client._broadcast_check_after = 0.0
        asyncio.run(broadcast_commands.tick_client(client))

    assert calls == []
    warnings = [r for r in caplog.records if "room_id" in r.getMessage()]
    assert len(warnings) == 1


def test_main_chat_prepare_cleanup_deduplicates_broken_archive_warning(tmp_path, caplog):
    from main_chat import MainChat

    db_path = tmp_path / "broker.sqlite3"
    with sqlite3.connect(db_path) as db:
        db.execute("CREATE TABLE requests (id TEXT, namespace TEXT, kind TEXT, state TEXT, result TEXT)")
        db.execute(
            "INSERT INTO requests VALUES (?, ?, ?, ?, ?)",
            (
                "req-broken-1",
                "ns",
                "task",
                "completed",
                json.dumps({"success": True, "result": {"job_id": "j1", "archive": str(tmp_path / "missing.json"), "agent_session_key": "k"}}),
            ),
        )

    class FakeBroker:
        def connect(self):
            conn = sqlite3.connect(db_path)
            conn.row_factory = sqlite3.Row
            return conn

    class FakeAI:
        def queue_probe_cleanup(self):
            pass

        def queue_work_cleanup(self, *a, **kw):
            raise AssertionError("Should not queue missing archive")

        def tick_archives(self):
            pass

    chat = object.__new__(MainChat)
    chat.namespace = "ns"
    chat.broker = FakeBroker()
    chat.client = SimpleNamespace(ai=FakeAI(), app_config=SimpleNamespace(bot=SimpleNamespace(memory_enabled=False)))

    with patch("activity_memory.flush_activity_memories", return_value=None), caplog.at_level(
        logging.WARNING, logger="MainChat"
    ):
        # Use asyncio.coroutine-friendly patch
        async def _noop(_self):
            return None

        with patch("activity_memory.flush_activity_memories", side_effect=_noop):
            asyncio.run(chat._prepare_cleanup())
            asyncio.run(chat._prepare_cleanup())

    warns = [r for r in caplog.records if "req-broken-1" in r.getMessage() and r.levelno == logging.WARNING]
    assert len(warns) == 1


def _resolve_repo_root() -> Path:
    if (REPO_ROOT / "target" / "release").is_dir():
        return REPO_ROOT
    env_src = os.environ.get("QQBOT_TEST_SOURCE_ROOT")
    if env_src:
        cand = Path(env_src).resolve().parent
        if (cand / "target" / "release").is_dir():
            return cand
    return REPO_ROOT


def test_supervised_logging_skips_duplicate_runtime_log_handler(tmp_path):
    from logging.handlers import RotatingFileHandler
    import logging
    import stability_guard

    root = logging.getLogger("test_supervised_guard_isolated")
    root.handlers.clear()
    try:
        stability_guard.install_crash_diagnostics(
            log_dir=tmp_path / "logs",
            root_logger=root,
            attach_runtime_log=False,
        )
        assert not any(isinstance(h, RotatingFileHandler) for h in root.handlers)
        assert (tmp_path / "logs").is_dir()
    finally:
        for h in list(root.handlers):
            root.removeHandler(h)
            h.close()
        stability_guard.close_crash_diagnostics(tmp_path / "logs")


def test_rust_workspace_release_binaries_end_to_end(tmp_path):
    # Verify native Rust core / cli / egui studio release binaries and version parity.
    repo_root = _resolve_repo_root()
    assert (repo_root / "Cargo.toml").is_file()
    assert (repo_root / "target" / "release" / "qqbot_core.exe").is_file()
    assert (repo_root / "target" / "release" / "qqbot_cli.exe").is_file()
    assert (repo_root / "target" / "release" / "qqbot_studio.exe").is_file()
    if os.environ.get("QQBOT_TEST_ALLOW_RUST_EXEC") != "1":
        # Repo conftest testing_sandbox blocks spawning non-Python .exe files inside pytest.
        # Full binary execution E2E is verified directly outside the sandbox with QQBOT_TEST_ALLOW_RUST_EXEC=1.
        assert (repo_root / "crates" / "qqbot-core" / "src" / "lib.rs").is_file()
        assert (repo_root / "crates" / "qqbot-daemon" / "src" / "main.rs").is_file()
        assert (repo_root / "crates" / "qqbot-studio" / "src" / "main.rs").is_file()
        return

    rel_dir = repo_root / "target" / "release"
    core = rel_dir / "qqbot_core.exe"
    cli = rel_dir / "qqbot_cli.exe"
    studio = rel_dir / "qqbot_studio.exe"
    assert core.is_file() and cli.is_file() and studio.is_file(), f"Missing Rust release binaries under {rel_dir}"

    # 1. Unified version across all 3 binaries + src/version.py
    from version import APP_VERSION

    assert subprocess.check_output([str(core), "--version"], text=True).strip() == APP_VERSION
    assert subprocess.check_output([str(studio), "--version"], text=True).strip() == APP_VERSION
    cli_ver = json.loads(subprocess.check_output([str(cli), "--version"], text=True))
    assert cli_ver["ok"] is True and cli_ver["version"] == APP_VERSION

    # 2. Core self-test (HTTP health, 401 auth, cached config issue, stale lock cleanup)
    st = json.loads(subprocess.check_output([str(core), "--self-test"], text=True))
    assert st["ok"] is True and st["unauth_code"] == 401 and st["stale_lock_cleaned"] is True

    # 3. Studio headless smoke (native Rust egui engine, version parity, model catalog)
    smoke = json.loads(subprocess.check_output([str(studio), "--home", str(repo_root), "--smoke"], text=True))
    assert smoke["ok"] is True and smoke["engine"] == "rust-egui" and smoke["app_version"] == APP_VERSION

    # 4. CLI doctor / faults / locks / hygiene on isolated tmp workspace
    (tmp_path / "data" / "logs").mkdir(parents=True)
    (tmp_path / "config.yaml").write_text(
        "bot:\n  mode: onebot\nbilibili:\n  enabled: true\n  auto_listen: true\n  room_id: 0\n",
        encoding="utf-8",
    )
    (tmp_path / "data" / "runtime.sqlite3.webchat-dead.json.lock").write_text(
        '\n{"pid":99999999,"namespace":"onebot:dead"}',
        encoding="utf-8",
    )
    doc = json.loads(subprocess.check_output([str(cli), "--home", str(tmp_path), "doctor"], text=True))
    assert doc["ok"] is False
    assert doc["config_error"] is None
    assert any(i["code"] == "BILIBILI_AUTO_LISTEN_NO_ROOM" for i in doc["config_issues"])
    assert any(l["stale"] for l in doc["locks"])

    cleaned = json.loads(
        subprocess.check_output([str(cli), "--home", str(tmp_path), "locks", "--clean-stale"], text=True)
    )
    assert cleaned["ok"] is True and any(l["removed"] for l in cleaned["locks"])

    # 5. Core supervisor spawns a crashing worker, backs off, logs exit code, and exits cleanly when circuit opens
    worker_py = tmp_path / "crash_once_or_fail.py"
    worker_py.write_text("import sys; print('worker-started', flush=True); sys.exit(42)\n", encoding="utf-8")
    proc = subprocess.run(
        [
            str(core),
            "--home",
            str(tmp_path),
            "--config",
            str(tmp_path / "config.yaml"),
            "--control-port",
            "0",
            "--max-restarts",
            "0",
            "--worker-exe",
            sys.executable,
            "--worker-arg",
            str(worker_py),
        ],
        capture_output=True,
        text=True,
        timeout=20,
    )
    assert proc.returncode == 42
    assert "worker-started" in (tmp_path / "data" / "logs" / "core_runtime.log").read_text(encoding="utf-8")
    assert not (tmp_path / "data" / "core_runtime.json").exists()
    assert not (tmp_path / "data" / "rust_core_control.json").exists()

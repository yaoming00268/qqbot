# -*- coding: utf-8 -*-
"""Tests for coordinated QQBot Studio / Core / Service shutdown lifecycle."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import sys
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from process_lifecycle import (
    WindowsJobObject,
    process_create_time,
    read_core_pid,
    remove_core_pid,
    terminate_pid_tree,
    terminate_process_tree,
    write_core_pid,
)


def _spawn_parent_and_child(child_pid_file: Path) -> subprocess.Popen:
    script = (
        "import pathlib, subprocess, sys, time\n"
        f"p = subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(60)'])\n"
        f"pathlib.Path({str(child_pid_file)!r}).write_text(str(p.pid), encoding='utf-8')\n"
        "time.sleep(60)\n"
    )
    return subprocess.Popen(
        [sys.executable, "-c", script],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )


def _pid_alive(pid: int) -> bool:
    import psutil
    try:
        p = psutil.Process(pid)
        return p.is_running() and p.status() != psutil.STATUS_ZOMBIE
    except psutil.Error:
        return False


def test_core_pid_record_validates_home_and_create_time(tmp_path):
    other_home = tmp_path / "other"
    other_home.mkdir()
    rec = write_core_pid(tmp_path, mode="onebot")
    assert rec["pid"] == os.getpid()
    assert read_core_pid(tmp_path) is not None
    assert read_core_pid(other_home) is None

    # Tampered create_time must not match a live PID.
    pid_file = tmp_path / "data/core_runtime.json"
    tampered = json.loads(pid_file.read_text(encoding="utf-8"))
    tampered["create_time"] = float(tampered["create_time"]) + 1000.0
    pid_file.write_text(json.dumps(tampered), encoding="utf-8")
    assert read_core_pid(tmp_path) is None

    remove_core_pid(tmp_path, expected_pid=os.getpid())
    assert not pid_file.exists()


def test_terminate_pid_tree_kills_parent_and_grandchild(tmp_path):
    child_pid_file = tmp_path / "child.pid"
    proc = _spawn_parent_and_child(child_pid_file)
    try:
        for _ in range(50):
            if child_pid_file.exists():
                break
            time.sleep(0.05)
        assert child_pid_file.exists()
        child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        ct = process_create_time(proc.pid)
        assert ct is not None
        assert _pid_alive(child_pid)

        # Mismatched create_time must refuse to kill.
        assert terminate_pid_tree(proc.pid, expected_create_time=ct + 999.0, timeout=1.0) is False
        assert proc.poll() is None

        assert terminate_pid_tree(proc.pid, expected_create_time=ct, timeout=3.0) is True
        proc.wait(timeout=5)
        for _ in range(40):
            if not _pid_alive(child_pid):
                break
            time.sleep(0.05)
        assert not _pid_alive(child_pid)
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3)


@pytest.mark.skipif(os.name != "nt", reason="Windows Job Object test")
def test_windows_job_object_kills_child_on_close(tmp_path):
    child_pid_file = tmp_path / "job_child.pid"
    proc = _spawn_parent_and_child(child_pid_file)
    job = WindowsJobObject()
    try:
        assert job._handle is not None
        assigned = job.assign(proc.pid)
        assert assigned is True
        for _ in range(50):
            if child_pid_file.exists():
                break
            time.sleep(0.05)
        assert child_pid_file.exists()
        child_pid = int(child_pid_file.read_text(encoding="utf-8").strip())
        job.close()
        proc.wait(timeout=5)
        for _ in range(40):
            if not _pid_alive(child_pid):
                break
            time.sleep(0.05)
        assert not _pid_alive(child_pid)
    finally:
        job.close()
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=3)


def test_runtime_control_dual_mode_unlink_stale_false_and_on_stop(tmp_path, monkeypatch):
    import runtime_control
    ctrl_path = tmp_path / "runtime_control.json"
    monkeypatch.setattr(runtime_control, "CONTROL_PATH", ctrl_path)
    ctrl_path.write_text(json.dumps({"id": "stale-1", "action": "stop", "time": time.time() - 5}), encoding="utf-8")

    fired = []
    rc1 = runtime_control.RuntimeControl(namespace="dual_a", unlink_stale=False, on_stop=lambda: fired.append("a"))
    rc2 = runtime_control.RuntimeControl(namespace="dual_b", unlink_stale=False, on_stop=lambda: fired.append("b"))
    assert ctrl_path.exists(), "dual mode must not unlink stale stop file before sibling reads it"

    runtime_control.request_stop()
    fake_client = MagicMock()
    async def noop():
        return None
    fake_client.graceful_stop = noop
    rc1.poll(fake_client)
    rc2.poll(fake_client)
    assert set(fired) == {"a", "b"}


def test_agent_serve_stops_on_runtime_control_stop(tmp_path, monkeypatch):
    import runtime_control
    from agent_core import cli as agent_cli
    from config import AppConfig

    ctrl_path = tmp_path / "data/runtime_control.json"
    monkeypatch.setattr(runtime_control, "CONTROL_PATH", ctrl_path)
    cfg = AppConfig()
    cfg.agent.database_path = str(tmp_path / "data/actors.sqlite3")
    cfg.agent.autonomous_model_enabled = False

    async def run():
        task = asyncio.create_task(agent_cli.serve(cfg, created_at=time.time() - 1.0))
        await asyncio.sleep(0.25)
        runtime_control.request_stop()
        await asyncio.wait_for(task, timeout=3.0)

    asyncio.run(run())






def test_main_version_reads_sys_argv_and_home_logging_isolated(tmp_path, monkeypatch, capsys):
    import main as main_mod
    from version import APP_VERSION

    monkeypatch.delenv("QQBOT_HOME", raising=False)
    other_cwd = tmp_path / "caller_cwd"
    sandbox_home = tmp_path / "sandbox_home"
    other_cwd.mkdir()
    sandbox_home.mkdir()
    monkeypatch.chdir(other_cwd)
    monkeypatch.setattr(sys, "argv", ["QQBot.exe", "--home", str(sandbox_home), "--version"])
    rc = main_mod.main()
    assert rc == 0
    assert APP_VERSION in capsys.readouterr().out
    assert not (other_cwd / "data/logs/core_runtime.log").exists()

    (sandbox_home / "config.yaml").write_text("bot:\n  mode: onebot\n", encoding="utf-8")
    monkeypatch.setattr(sys, "argv", ["QQBot.exe", "--home", str(sandbox_home), "--check"])
    rc2 = main_mod.main()
    assert rc2 == 0
    assert (sandbox_home / "data/logs/core_runtime.log").exists()
    assert not (other_cwd / "data/logs/core_runtime.log").exists()


def test_runtime_control_defaults_prevent_startup_stop_race(tmp_path, monkeypatch):
    import runtime_control

    ctrl_path = tmp_path / "runtime_control.json"
    monkeypatch.setattr(runtime_control, "CONTROL_PATH", ctrl_path)
    core_started = time.time() - 5.0
    ctrl_path.write_text(
        json.dumps({"id": "fast-stop-1", "action": "stop", "time": core_started + 0.05}),
        encoding="utf-8",
    )
    fired = []
    with runtime_control.control_defaults(created_at=core_started, unlink_stale=False):
        rc = runtime_control.RuntimeControl(namespace="race_ns", on_stop=lambda: fired.append("stopped"))
    assert ctrl_path.exists(), "fresh stop command must not be unlinked during init"
    fake_client = MagicMock()
    async def noop():
        return None
    fake_client.graceful_stop = noop
    rc.poll(fake_client)
    assert fired == ["stopped"]


def test_stop_auxiliary_services_stops_voice_when_cwd_differs_from_home(tmp_path, monkeypatch):
    from config import AppConfig
    from process_lifecycle import stop_auxiliary_services

    caller_cwd = tmp_path / "other_cwd"
    home = tmp_path / "bot_home"
    caller_cwd.mkdir()
    home.mkdir()
    monkeypatch.chdir(caller_cwd)

    seen_homes = []

    def fake_studio_status(cfg=None, *, home=None):
        seen_homes.append(("studio_status", home))
        return {"running": True, "owned": True}

    def fake_stop_studio(cfg=None, *, home=None):
        seen_homes.append(("stop_studio", home))
        return {"running": False, "owned": True}

    def fake_engine_status(cfg=None, *, home=None):
        return {"running": False, "owned": False}

    with patch("broadcast_host.stop_server", return_value={"stopped": False}), \
         patch("vtuber_host.stop_server", return_value={"stopped": False}), \
         patch("voice_engine.studio_status", side_effect=fake_studio_status), \
         patch("voice_engine.stop_studio", side_effect=fake_stop_studio), \
         patch("voice_engine.engine_status", side_effect=fake_engine_status), \
         patch("napcat_manager.NapCatManager.stop_owned", return_value={"stopped": False, "owned": False}):
        res = stop_auxiliary_services(home, AppConfig(), home / "config.yaml")

    assert any(kind == "stop_studio" and h == home.resolve() for kind, h in seen_homes)
    assert "voice" in res and res["voice"]





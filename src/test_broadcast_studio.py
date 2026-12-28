"""Broadcast voice/control persistence boundaries, without account/device connections."""
from testing_sandbox import bootstrap_test_module
bootstrap_test_module(__name__, __file__)

from pathlib import Path
from unittest.mock import patch

from config import AppConfig


def test_live_engine_stop_preserves_qq_engine_and_bridge(tmp_path, monkeypatch):
    import json
    import sys
    import psutil
    from voice_engine import runtime_directory, stop_engine, stop_studio, engine_status, studio_status
    monkeypatch.chdir(tmp_path)
    config = AppConfig()
    terminated, processes = [], {}
    class Process:
        def __init__(self, pid):
            self.pid, self.alive = pid, True
        def create_time(self): return float(self.pid)
        def exe(self): return sys.executable
        def cmdline(self): return ["worker.py", "settings.json"]
        def children(self, recursive=False): return []
        def is_running(self): return self.alive
        def terminate(self):
            terminated.append(self.pid)
            self.alive = False
    for profile, start in ((config.voice, 100), (config.broadcast_voice, 200)):
        directory = runtime_directory(profile)
        directory.mkdir(parents=True)
        for name, pid in (("engine-process.json", start), ("studio-process.json", start+1)):
            processes[pid] = Process(pid)
            (directory / name).write_text(json.dumps({"pid": pid, "create_time": float(pid),
                "python": sys.executable, "script": "worker.py", "config": "settings.json"}), encoding="utf-8")
    monkeypatch.setattr(psutil, "Process", lambda pid: processes[pid])
    monkeypatch.setattr(psutil, "wait_procs", lambda children, timeout: (children, []))
    stop_studio(config.broadcast_voice)
    stop_engine(config.broadcast_voice)
    assert set(terminated) == {200, 201}
    assert engine_status(config.voice)["running"]
    assert studio_status(config.voice)["running"]


def test_finished_owner_turn_cannot_reuse_broadcast_control(tmp_path):
    import json
    import pytest
    from broadcast_commands import operate
    from console_tools.broker import ConsoleBroker
    config = AppConfig()
    config.vtuber.enabled = True
    path = tmp_path / "config.yaml"
    config.save(str(path))
    broker = ConsoleBroker(tmp_path / "console.sqlite3")
    context_file = broker.issue_context({"namespace": "fixture", "scope": "fixture", "session_key": "fixture",
        "main_agent": True, "is_master": True, "broadcast_config_path": str(path)}, tmp_path / "contexts")
    token = json.loads(Path(context_file).read_text(encoding="utf-8"))["token"]
    broker.seal_messages(token)
    with patch("broadcast_host.execute") as remote:
        with pytest.raises(Exception, match="本轮已经结束"):
            operate(broker, token, "avatar", cue="reset")
        remote.assert_not_called()


# -*- coding: utf-8 -*-
"""Regression tests for Round-1 live test fixes (2026-12-25): P0-1..P2-2."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from agy_cli_config import AgyCliConfig
from config import AppConfig
from console_delivery import deliver_console_result
from console_tools.broker import ConsoleBroker
from group_memory import GroupMemoryManager
from messaging import OutboundText
from native_retrieval import NativeRetrievalResult
from providers.agy_cli import AgyCliClient, build_agy_command
from skills.task_skills import completed_tools, completed_work_tools
from visual_verification import viewed_image, viewed_image_hashes


def test_p0_1_agy_cli_console_tools_policy_and_probe_isolation():
    default_cfg = AgyCliConfig()
    default_client = AgyCliClient(default_cfg)
    assert default_client.supports_console_tools is False

    cfg = AgyCliConfig(
        enable_console_tools=True,
        execution_mode="auto",
        group_execution_mode="plan",
        group_sandbox=True,
        allow_dangerous_skip_permissions=False,
        mcp_servers_hint=["qqbot", "gemini-web-mcp"],
    )
    client = AgyCliClient(cfg)
    assert client.supports_console_tools is True

    fake_bin = Path("C:/fake/agy.exe")
    argv, transport, temps = build_agy_command(
        fake_bin, cfg, prompt="hi", is_group=True, trusted_private_admin=True
    )
    try:
        assert transport == "stream-json"
        assert "--sandbox" in argv
        assert "--mode" not in argv
        assert "--dangerously-skip-permissions" not in argv
        assert "--settings" in argv
        merged = json.loads(temps[0].read_text(encoding="utf-8"))
        allow = set(merged["permissions"]["allow"])
        deny = set(merged["permissions"]["deny"])
        assert {
            "mcp(qqbot/qqbot_cli_call)",
            "mcp(qqbot/qqbot_worker_delegate)",
            "mcp(qqbot/qqbot_status)",
            "mcp(gemini-web-mcp/*)",
        }.issubset(allow)
        assert {"command(*)", "write_file(*)"}.issubset(deny)
        assert "mcp(*/*)" not in deny
        assert "mcp(qqbot/*)" not in deny
    finally:
        for p in temps:
            p.unlink(missing_ok=True)

    # Probe sessions must STILL enforce strict isolation even when enable_console_tools=True.
    p_argv, _, p_temps = build_agy_command(fake_bin, cfg, prompt="ping", is_probe=True, trusted_private_admin=True)
    try:
        assert "--mode" in p_argv and p_argv[p_argv.index("--mode") + 1] == "plan"
        assert "--sandbox" in p_argv
        merged_p = json.loads(p_temps[0].read_text(encoding="utf-8"))
        assert "mcp(*/*)" in merged_p["permissions"]["deny"]
    finally:
        for p in p_temps:
            p.unlink(missing_ok=True)


def test_p0_2_agy_cli_trace_visual_verification_and_work_tools(tmp_path: Path):
    img = tmp_path / "preview.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake-png-bytes")
    other = tmp_path / "other.png"
    other.write_bytes(b"\x89PNG\r\n\x1a\nother-bytes")

    active_only_trace = [
        {
            "step_index": 2,
            "state": "ACTIVE",
            "step_type": "tool",
            "tool_name": "read_file",
            "tool_info": {"name": "read_file", "parameters": {"Path": img.as_posix()}},
        }
    ]
    assert viewed_image(active_only_trace, img) is False

    done_trace = [
        *active_only_trace,
        {
            "step_index": 2,
            "state": "DONE",
            "step_type": "tool",
            "tool_name": "read_file",
            "duration_seconds": 0.49,
            "tool_info": {"name": "read_file", "parameters": {"Path": img.as_posix()}},
        },
    ]
    assert viewed_image(done_trace, img) is True
    assert viewed_image(done_trace, other) is False

    hashes = viewed_image_hashes(done_trace, tmp_path)
    assert len(hashes) == 1

    # Failed step on same step_index must invalidate DONE.
    failed_trace = [
        *done_trace,
        {
            "step_index": 2,
            "state": "ERROR",
            "step_type": "tool",
            "tool_name": "read_file",
            "tool_info": {"name": "read_file", "parameters": {"Path": img.as_posix()}, "error": "permission denied"},
        },
    ]
    assert viewed_image(failed_trace, img) is False

    # completed_tools / completed_work_tools / NativeRetrievalResult with agy_cli trace
    work_trace = [
        {
            "step_index": 1,
            "state": "DONE",
            "step_type": "tool",
            "tool_name": "search_web",
            "tool_info": {
                "name": "search_web",
                "parameters": {"query": "test"},
                "result": "Found https://example.com/game-info",
            },
        },
        {
            "step_index": 2,
            "state": "DONE",
            "step_type": "tool",
            "tool_name": "call_mcp_tool",
            "tool_info": {
                "name": "call_mcp_tool",
                "parameters": {"ServerName": "qqbot", "ToolName": "qqbot_worker_delegate", "Arguments": {"action": "submit"}},
            },
        },
        {
            "step_index": 3,
            "state": "ERROR",
            "step_type": "tool",
            "tool_name": "run_command",
            "tool_info": {"name": "run_command", "error": "denied"},
        },
    ]
    tools = completed_tools(work_trace)
    assert "search_web" in tools
    assert "mcp_worker_fetch:qqbot_worker_delegate" in tools
    assert "run_command" not in tools
    assert "search_web" in completed_work_tools(work_trace)
    assert "mcp_worker_fetch:qqbot_worker_delegate" in completed_work_tools(work_trace)

    nr = NativeRetrievalResult.from_trace("ok", work_trace)
    assert "search_web" in nr.tools
    assert "https://example.com/game-info" in nr.urls


def test_p0_3_failed_task_never_silently_delivered_with_empty_text(tmp_path: Path):
    broker = ConsoleBroker(tmp_path / "console.sqlite3")
    ctx_file = broker.issue_context({
        "namespace": "onebot:account_1",
        "scope": "onebot:account_1:group:2000000001",
        "session_key": "onebot_group_2000000001",
        "generation": 0,
        "sender_id": "1000000001",
    }, tmp_path / "contexts")
    token = json.loads(Path(ctx_file).read_text(encoding="utf-8"))["token"]
    req = broker.submit(token, "generate_image", "画出她的全身像")
    payload = {
        "type": "task_result",
        "request_id": req["id"],
        "source_message_id": "514860577",
        "task": "画出她的全身像",
        "success": False,
        "result": {},
        "error": "网页端 Gemini 未登录或认证已过期 <@all>",
        "delivery": {"approved_by": token, "mode": "main_agent", "text": "", "reply_to": "", "mention": ""},
    }
    broker.update(req["id"], "ready", payload)

    sent_messages: list[OutboundText] = []

    class _FakeClient:
        app_config = AppConfig()
        ai = SimpleNamespace(get_or_create_session=lambda key: SimpleNamespace(generation=0))
        personas = SimpleNamespace(
            get_persona=lambda name: None,
            get_active_persona=lambda: SimpleNamespace(name="雪村樱吹雪"),
        )
        _ws_connected = True

        def _is_ws_connected(self):
            return True

        def _get_main_coordinator(self):
            return SimpleNamespace(broker=broker, closed=False, directory=lambda key: tmp_path)

        def _get_media_service(self):
            return None

        def _get_runtime(self):
            return None

        async def send_action(self, action, params):
            return {"status": "ok", "retcode": 0}

        async def send_group_message(self, group_id, msg):
            sent_messages.append(msg)
            return {"status": "ok", "retcode": 0}

        def _record_console_text(self, *args, **kwargs):
            pass

        def _record_dialogue_reply(self, *args, **kwargs):
            pass

        def _finish_console_work(self, *args, **kwargs):
            pass

    ctx = SimpleNamespace(
        scope="onebot:account_1:group:2000000001",
        media_scope="onebot:account_1:group:2000000001",
        conversation_id="2000000001",
        sender_id="1000000001",
        message_id="514860577",
        text="/generate-image 画出她的全身像",
        is_group=True,
        ai_session_key="onebot_group_2000000001",
        sequence=0,
        guard=lambda: True,
        check_reply_available=lambda: None,
    )
    meta = {
        "session_key": "onebot_group_2000000001",
        "generation": 0,
        "sender_id": "1000000001",
    }
    asyncio.run(deliver_console_result(_FakeClient(), req["id"], ctx, meta))
    assert len(sent_messages) == 1
    assert "未登录" in sent_messages[0].body
    assert "<@all>" not in sent_messages[0].body
    assert broker.record(req["id"])["state"] == "delivered"


def test_p1_1_deterministic_help_not_fragmented_by_small_max_reply_length(tmp_path: Path):
    from console_tools.chat_commands import format_help, submit_command

    help_text = format_help()
    assert len(help_text) > 1000

    broker = ConsoleBroker(tmp_path / "console.sqlite3")
    ctx_file = broker.issue_context({
        "namespace": "onebot:account_1",
        "scope": "onebot:account_1:group:2000000001",
        "session_key": "onebot_group_2000000001",
        "generation": 0,
        "sender_id": "1000000001",
    }, tmp_path / "contexts")
    token = json.loads(Path(ctx_file).read_text(encoding="utf-8"))["token"]
    req = submit_command(broker, token, "/help")
    payload = {
        "type": "task_result",
        "request_id": req["id"],
        "source_message_id": "1150926979",
        "task": "/help",
        "success": True,
        "result": {"answer": help_text, "files": []},
        "error": "",
        "delivery": {"approved_by": token, "mode": "main_agent", "text": "", "reply_to": "", "mention": ""},
    }
    broker.update(req["id"], "ready", payload)

    cfg = AppConfig()
    cfg.bot.max_reply_length = 100
    captured: list[OutboundText] = []

    class _FakeClient:
        app_config = cfg
        ai = SimpleNamespace(get_or_create_session=lambda key: SimpleNamespace(generation=0))
        personas = SimpleNamespace(
            get_persona=lambda name: None,
            get_active_persona=lambda: SimpleNamespace(name="雪村樱吹雪"),
        )

        def _is_ws_connected(self):
            return True

        def _get_main_coordinator(self):
            return SimpleNamespace(broker=broker, closed=False, directory=lambda key: tmp_path)

        def _get_media_service(self):
            return None

        def _get_runtime(self):
            return None

        async def send_action(self, action, params):
            return {"status": "ok", "retcode": 0}

        async def send_group_message(self, group_id, msg):
            captured.append(msg)
            return {"status": "ok", "retcode": 0}

        def _record_console_text(self, *args, **kwargs):
            pass

        def _record_dialogue_reply(self, *args, **kwargs):
            pass

        def _finish_console_work(self, *args, **kwargs):
            pass

    ctx = SimpleNamespace(
        scope="onebot:account_1:group:2000000001",
        media_scope="onebot:account_1:group:2000000001",
        conversation_id="2000000001",
        sender_id="1000000001",
        message_id="1150926979",
        text="/help",
        is_group=True,
        ai_session_key="onebot_group_2000000001",
        sequence=0,
        guard=lambda: True,
        check_reply_available=lambda: None,
    )
    meta = {"session_key": "onebot_group_2000000001", "generation": 0, "sender_id": "1000000001"}
    asyncio.run(deliver_console_result(_FakeClient(), req["id"], ctx, meta))
    assert len(captured) == 1
    assert captured[0].max_chunk_length is not None and captured[0].max_chunk_length >= 2000
    from messaging import split_text
    chunks = split_text(captured[0].body, captured[0].max_chunk_length)
    assert len(chunks) <= 2


class _StreamingFakeProc:
    def __init__(self, args: list[str], spawn_id: int):
        self.args = args
        self.spawn_id = spawn_id
        self.returncode: int | None = None
        self._out_q: asyncio.Queue[bytes] = asyncio.Queue()
        self._err_eof = asyncio.Event()
        self.stdin = _StreamingFakeStdin(self)
        self.stdout = _StreamingFakeStdout(self._out_q)
        self.stderr = _StreamingFakeStderr(self._err_eof)
        self.turns = 0

    def handle_line(self, line: str):
        self.turns += 1
        msg = json.loads(line)["message"]["content"]
        cid = f"11111111-1111-1111-1111-{self.spawn_id:012d}"
        if "CRASH_BEFORE_OUTPUT" in msg:
            self.returncode = 1
            self._out_q.put_nowait(b"")
            self._err_eof.set()
            return
        self._out_q.put_nowait((json.dumps({"event": "init", "conversation_id": cid, "init": {"tools": []}}) + "\n").encode("utf-8"))
        self._out_q.put_nowait((json.dumps({"event": "result", "result": {"conversation_id": cid, "status": "SUCCESS", "response": f"spawn={self.spawn_id} turn={self.turns}"}}) + "\n").encode("utf-8"))

    def terminate(self):
        self.returncode = 0
        self._out_q.put_nowait(b"")
        self._err_eof.set()

    def kill(self):
        self.terminate()

    async def wait(self):
        self.returncode = 0 if self.returncode is None else self.returncode
        return self.returncode


class _StreamingFakeStdin:
    def __init__(self, proc: _StreamingFakeProc):
        self._proc = proc
        self._closed = False
        self._buf = bytearray()

    def is_closing(self) -> bool:
        return self._closed

    def write(self, data: bytes) -> None:
        self._buf.extend(data)
        while b"\n" in self._buf:
            idx = self._buf.index(b"\n")
            raw = bytes(self._buf[:idx]).decode("utf-8")
            del self._buf[:idx + 1]
            self._proc.handle_line(raw)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self._closed = True


class _StreamingFakeStdout:
    def __init__(self, q: asyncio.Queue[bytes]):
        self._q = q

    async def readline(self) -> bytes:
        return await self._q.get()


class _StreamingFakeStderr:
    def __init__(self, ev: asyncio.Event):
        self._ev = ev

    async def read(self, n: int = -1) -> bytes:
        await self._ev.wait()
        return b""


def test_p1_2_persistent_warm_stream_session_reuses_and_recycles(tmp_path: Path, monkeypatch):
    fake_exe = tmp_path / "agy.exe"
    fake_exe.write_bytes(b"")
    spawns: list[_StreamingFakeProc] = []

    async def _fake_exec(prog, *args, **kwargs):
        proc = _StreamingFakeProc(list(args), len(spawns) + 1)
        spawns.append(proc)
        return proc

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    cfg = AgyCliConfig(
        binary_path=str(fake_exe),
        enable_console_tools=True,
        persistent_stream_session=True,
        model="gemini-4-hydrogen-medium",
    )

    async def _run():
        client = AgyCliClient(cfg, sessions_file=str(tmp_path / "s_warm.json"))
        try:
            r1 = await client.chat("onebot_group_2000000001", "hello 1")
            r2 = await client.chat("onebot_group_2000000001", "hello 2")
            assert r1 == "spawn=1 turn=1"
            assert r2 == "spawn=1 turn=2"
            assert len(spawns) == 1

            # Changing model cleanly recycles the warm process.
            r3 = await client.chat("onebot_group_2000000001", "hello 3", model="gemini-4-neon-high")
            assert r3 == "spawn=2 turn=1"
            assert len(spawns) == 2

            # Resetting session closes warm process and forces fresh spawn.
            client.reset_session("onebot_group_2000000001")
            r4 = await client.chat("onebot_group_2000000001", "hello 4")
            assert r4 == "spawn=3 turn=1"
            assert len(spawns) == 3
        finally:
            await client.aclose()

    asyncio.run(_run())


def test_p2_2_no_duplicate_profile_and_skip_replayed_incomplete_recovery(tmp_path: Path):
    mgr = GroupMemoryManager(storage_dir=str(tmp_path), max_entries=5)
    calls = 0
    orig = mgr.summarize_group_profile

    def _counted(*args, **kwargs):
        nonlocal calls
        calls += 1
        return orig(*args, **kwargs)

    mgr.summarize_group_profile = _counted
    # Turn 5 triggers BOTH total_dialog_turns % 5 == 0 AND len(recent_interactions) >= max_entries (5).
    for i in range(5):
        mgr.record_interaction("g1", "u1", f"msg {i}", f"reply {i}", author_name="测试")
    # Turn 3 called it once; Turn 5 must call it ONLY once (via compress_memory), total == 2 (not 3).
    assert calls == 2

    # Startup recovery must NOT replay already-archived incomplete historical runs when retry=False.
    async def _run_recovery():
        mgr.record_session_message("g1", "u1", "测试", "未完成的历史消息")
        failing_ai = MagicMock()
        failing_ai.local_only = False
        failing_ai.chat = AsyncMock(side_effect=RuntimeError("offline"))
        first = await mgr.summarize_and_save_session(failing_ai)
        assert "g1" in first

        restarted = GroupMemoryManager(storage_dir=str(tmp_path), max_entries=5)
        ok_ai = MagicMock()
        ok_ai.local_only = False
        ok_ai.chat = AsyncMock(return_value=json.dumps({"summary": "已完成摘要"}, ensure_ascii=False))
        # recover_only=True without retry skips the already-archived incomplete run completely.
        replayed = await restarted.summarize_and_save_session(ok_ai, recover_only=True)
        assert replayed == {}
        assert ok_ai.chat.await_count == 0

        # Explicit retry=True still summarizes and completes it.
        retried = await restarted.summarize_and_save_session(ok_ai, recover_only=True, retry=True)
        assert "g1" in retried
        assert ok_ai.chat.await_count == 1
        assert restarted.run_memory.pending() == []

    asyncio.run(_run_recovery())


def test_live_config_yaml_validates_with_round1_fixes():
    import yaml

    import os, pytest
    env_src = os.environ.get("QQBOT_TEST_SOURCE_ROOT")
    cfg_path = (Path(env_src).resolve().parent if env_src else Path(__file__).resolve().parents[1]) / "config.yaml"
    if not cfg_path.is_file():
        pytest.skip("local config.yaml not present")
    raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8"))
    cfg = AppConfig.model_validate(raw)
    assert cfg.model_backend.backend == "agy_cli"
    assert cfg.agy_cli.enable_console_tools is True
    assert cfg.agy_cli.persistent_stream_session is True
    assert cfg.bot.qq_window_capture is False
    assert cfg.bot.chat_buffer_seconds <= 1.5
    assert cfg.media.image_generation_provider == "native"


def test_review_fix_group_console_tools_denies_file_edits_and_other_mcps():
    cfg = AgyCliConfig(
        enable_console_tools=True,
        execution_mode="auto",
        group_execution_mode="plan",
        group_sandbox=True,
        allow_dangerous_skip_permissions=False,
        mcp_servers_hint=["qqbot", "gemini-web-mcp"],
    )
    fake_bin = Path("C:/fake/agy.exe")
    argv, _, temps = build_agy_command(
        fake_bin,
        cfg,
        prompt="hi",
        is_group=True,
        discovered_mcp_servers=["qqbot", "gemini-web-mcp", "colab-cli-mcp", "gflow", "repomix", "budget_router"],
    )
    try:
        merged = json.loads(temps[0].read_text(encoding="utf-8"))
        deny = set(merged["permissions"]["deny"])
        allow = set(merged["permissions"]["allow"])
        assert {
            "command(*)",
            "write_file(*)",
            "edit_file(*)",
            "replace_file_content(*)",
            "multi_replace_file_content(*)",
            "sed_file(*)",
            "mcp(qqbot/qqbot_reply)",
            "mcp(colab-cli-mcp/*)",
            "mcp(gflow/*)",
            "mcp(repomix/*)",
            "mcp(budget_router/*)",
        }.issubset(deny)
        assert "mcp(qqbot/*)" not in deny
        assert "mcp(gemini-web-mcp/*)" not in deny
        assert "mcp(qqbot/qqbot_cli_call)" in allow
        assert "mcp(gemini-web-mcp/*)" in allow
    finally:
        for p in temps:
            p.unlink(missing_ok=True)


def test_review_fix_vision_view_sessions_are_temp_and_skip_warm_pool():
    from providers.agy_cli_protocol import is_temp_or_probe_session

    assert is_temp_or_probe_session("__incoming_image__") is True
    assert is_temp_or_probe_session("__incoming_image__:view:abcdef123456") is True
    assert is_temp_or_probe_session("onebot_group_2000000001:view:abcdef123456") is True
    assert is_temp_or_probe_session("onebot_group_2000000001") is False


def test_review_fix_warm_stream_preserves_cid_on_rebatch_and_reaps_idle(tmp_path: Path, monkeypatch):
    from antigravity_errors import ReplyDeferred
    import time

    fake_bin = tmp_path / "agy.exe"
    fake_bin.write_text("", encoding="utf-8")
    cfg = AgyCliConfig(
        binary_path=str(fake_bin),
        enable_console_tools=True,
        persistent_stream_session=True,
        session_timeout_minutes=1,
    )
    client = AgyCliClient(cfg, sessions_file=str(tmp_path / "sessions.json"))

    class _AbortingProc:
        def __init__(self, cid: str):
            self.returncode = None
            self._cid = cid
            self._emitted_init = False
            self.stdin = self
            self.stdout = self
            self.stderr = self

        def is_closing(self):
            return self.returncode is not None

        def write(self, data: bytes):
            pass

        async def drain(self):
            pass

        def close(self):
            self.returncode = 0

        async def readline(self) -> bytes:
            if not self._emitted_init:
                self._emitted_init = True
                return (json.dumps({"event": "init", "conversation_id": self._cid}) + "\n").encode("utf-8")
            await asyncio.sleep(5.0)
            return b""

        async def read(self, n: int = 4096) -> bytes:
            await asyncio.sleep(5.0)
            return b""

        def terminate(self):
            self.returncode = 0

        def kill(self):
            self.returncode = -9

        async def wait(self):
            self.returncode = 0
            return 0

    async def _run():
        cid = "11111111-2222-3333-4444-555555555555"
        proc = _AbortingProc(cid)

        async def _fake_exec(*args, **kwargs):
            return proc

        monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
        calls = 0

        def _stop():
            nonlocal calls
            calls += 1
            return "rebatched" if calls >= 2 else False

        with pytest.raises(ReplyDeferred):
            await client.chat("onebot_group_2000000001", "hi", stop_requested=_stop)
        # Even though Turn 1 was aborted by ReplyDeferred, the observed conversation_id MUST be preserved.
        assert client.get_or_create_session("onebot_group_2000000001").conversation_id == cid

        # Idle warm procs must be reaped by tick_archives().
        idle_proc = _AbortingProc("22222222-2222-3333-4444-555555555555")
        client._warm_procs["onebot_group_idle"] = {
            "sig": ("x",),
            "proc": idle_proc,
            "stderr_task": None,
            "stderr_state": {"chunks": [], "bytes": 0},
            "temp_files": [],
            "conversation_id": "22222222-2222-3333-4444-555555555555",
            "busy": False,
            "last_used": time.monotonic() - 120.0,
        }
        client.tick_archives()
        await asyncio.sleep(0.05)
        assert "onebot_group_idle" not in client._warm_procs
        await client.aclose()

    asyncio.run(_run())


def test_review_fix_split_step_updates_and_string_mcp_params(tmp_path: Path):
    img = tmp_path / "preview.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\nfake")

    # ACTIVE has Path; subsequent DONE omits parameters on same step_index -> must still pass.
    split_done = [
        {
            "step_index": 5,
            "state": "ACTIVE",
            "step_type": "tool",
            "tool_name": "read_file",
            "tool_info": {"name": "read_file", "parameters": {"Path": img.as_posix()}},
        },
        {
            "step_index": 5,
            "state": "DONE",
            "step_type": "tool",
            "tool_name": "read_file",
            "tool_info": {"name": "read_file"},
        },
    ]
    assert viewed_image(split_done, img) is True

    # Subsequent ERROR without parameters on same step_index MUST invalidate DONE.
    split_err = [
        *split_done,
        {
            "step_index": 5,
            "state": "ERROR",
            "step_type": "tool",
            "tool_name": "read_file",
            "tool_info": {"name": "read_file", "error": "boom"},
        },
    ]
    assert viewed_image(split_err, img) is False

    # JSON-string parameters on call_mcp_tool must be recognized by both completed_tools and NativeRetrievalResult.
    mcp_trace = [
        {
            "step_index": 9,
            "state": "DONE",
            "step_type": "tool",
            "tool_name": "call_mcp_tool",
            "tool_info": {
                "name": "call_mcp_tool",
                "parameters": json.dumps({"ServerName": "gemini-web-mcp", "ToolName": "gemini_submit_subtask"}),
                "result": "Source: https://example.org/doc",
            },
        }
    ]
    assert "mcp_worker_fetch:gemini_submit_subtask" in completed_tools(mcp_trace)
    nr = NativeRetrievalResult.from_trace("ok", mcp_trace)
    assert "mcp_worker_fetch:gemini_submit_subtask" in nr.tools
    assert "https://example.org/doc" in nr.urls

# -*- coding: utf-8 -*-
"""Tests for the independent agy_cli backend (config, routing, isolation, protocol, cleanup)."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import sys
import textwrap
import time

import pytest
from pydantic import ValidationError

from agy_cli_config import AgyCliConfig
from antigravity_client import AgentServiceError, AntigravityClient, ConversationMissingError
from config import AppConfig
from model_backend import create_ai_client
from model_routing import RouteDecision, resolve_backend_model
from providers.agy_cli import (
    AgyCliClient,
    AgyCliServiceError,
    build_agy_command,
    is_group_session_key,
    is_temp_or_probe_session,
    parse_conversations_list_output,
    parse_json_envelope,
    parse_mcp_list_output,
    parse_models_output,
    parse_stream_json_lines,
    resolve_model_and_effort,
)


def test_config_validation_and_backend_factory_isolation(tmp_path: Path):
    cfg = AppConfig()
    assert cfg.model_backend.backend == "antigravity"
    ag_client = create_ai_client(cfg, sessions_file=str(tmp_path / "sessions.json"))
    assert isinstance(ag_client, AntigravityClient)

    cfg.model_backend.backend = "agy_cli"
    cli_client = create_ai_client(cfg, sessions_file=str(tmp_path / "sessions.json"))
    assert isinstance(cli_client, AgyCliClient)
    assert cli_client.sessions_file.name == "sessions_agy_cli.json"
    assert cli_client.supports_console_tools is False

    lite_model, lite_effort = resolve_backend_model(
        "agy_cli", RouteDecision("simple", "flash_lite", "minimal", "", "t", False), cfg
    )
    pro_model, pro_effort = resolve_backend_model(
        "agy_cli", RouteDecision("escalation", "pro", "high", "", "t", True), cfg
    )
    assert (lite_model, lite_effort) == ("gemini-4-hydrogen-low", "low")
    assert (pro_model, pro_effort) == ("gemini-4-neon-high", "high")

    with pytest.raises(ValidationError):
        AgyCliConfig(settings_json="{not valid json")
    with pytest.raises(ValidationError):
        AgyCliConfig(default_json_schema="[1, 2, 3]")


def test_resolve_model_and_effort_prevents_cli_conflicts():
    cfg = AgyCliConfig(model="gemini-4-hydrogen-medium")
    assert resolve_model_and_effort("gemini-4-hydrogen-low", "none", cfg) == (
        "gemini-4-hydrogen-low",
        "",
    )
    assert resolve_model_and_effort("gemini-4-hydrogen-medium", "high", cfg) == (
        "gemini-4-hydrogen-medium",
        "",
    )
    discovered = {"gemini-4-hydrogen-low", "gemini-4-hydrogen-medium", "gemini-4-hydrogen-high"}
    assert resolve_model_and_effort(
        "gemini-4-hydrogen-medium", "high", cfg, discovered_models=discovered
    ) == ("gemini-4-hydrogen-high", "")
    assert resolve_model_and_effort("gemini-pro-orchestrator", "high", cfg) == (
        "gemini-pro-orchestrator",
        "high",
    )
    assert resolve_model_and_effort("auto", "xhigh", cfg) == ("", "xhigh")


def test_default_unrestricted_mode_skips_permissions_except_probe():
    cfg = AgyCliConfig()
    assert cfg.execution_mode == "unrestricted"
    assert cfg.group_execution_mode == "unrestricted"
    assert cfg.group_sandbox is False
    assert cfg.allow_dangerous_skip_permissions is True

    fake_bin = Path("C:/fake/agy.exe")
    for is_group, trusted in ((False, False), (False, True), (True, False), (True, True)):
        argv, _, temps = build_agy_command(
            fake_bin, cfg, prompt="hi", is_group=is_group, trusted_private_admin=trusted
        )
        try:
            assert "--dangerously-skip-permissions" in argv
            assert "--mode" not in argv
            assert "--sandbox" not in argv
        finally:
            for p in temps:
                p.unlink(missing_ok=True)

    probe_argv, _, probe_temps = build_agy_command(
        fake_bin, cfg, prompt="ping", is_probe=True, trusted_private_admin=True
    )
    try:
        assert "--dangerously-skip-permissions" not in probe_argv
        assert "--mode" in probe_argv and probe_argv[probe_argv.index("--mode") + 1] == "plan"
        assert "--sandbox" in probe_argv
    finally:
        for p in probe_temps:
            p.unlink(missing_ok=True)


def test_build_agy_command_permission_isolation_and_flags(tmp_path: Path):
    cfg = AgyCliConfig(
        execution_mode="auto",
        group_execution_mode="plan",
        group_sandbox=True,
        allow_dangerous_skip_permissions=False,
        server_mode="embedded",
        disable_slash_commands=False,
    )
    fake_bin = Path("C:/fake/agy.exe")

    # Group chat in explicit restricted mode enforces strict --settings + deny rules
    grp_temps: list[Path] = []
    bom_settings = tmp_path / "group_bom.json"
    bom_settings.write_text(
        json.dumps({"customKey": "kept", "toolPermission": "auto", "permissions": {"deny": ["custom_tool(*)"]}}),
        encoding="utf-8-sig",
    )
    cfg_grp = cfg.model_copy(update={"group_settings_json": str(bom_settings)})
    grp_argv, grp_tr, grp_temps = build_agy_command(
        fake_bin, cfg_grp, prompt="hi", model="gemini-4-hydrogen-medium", is_group=True, trusted_private_admin=True
    )
    try:
        assert grp_tr == "stream-json"
        assert "--no-server" in grp_argv
        assert "--mode" in grp_argv and grp_argv[grp_argv.index("--mode") + 1] == "plan"
        assert "--sandbox" in grp_argv
        assert "--dangerously-skip-permissions" not in grp_argv
        assert "--disable-slash-commands" not in grp_argv
        assert "--settings" in grp_argv
        assert len(grp_temps) == 1
        merged_grp = json.loads(grp_temps[0].read_text(encoding="utf-8"))
        assert merged_grp["agentMode"] == ""
        assert merged_grp["toolPermission"] == "strict"
        assert merged_grp["customKey"] == "kept"
        deny_set = set(merged_grp["permissions"]["deny"])
        assert {
            "command(*)",
            "write_file(*)",
            "edit_file(*)",
            "mcp(*/*)",
            "mcp(qqbot/*)",
            "mcp(gemini-web-mcp/*)",
            "custom_tool(*)",
        }.issubset(deny_set)
    finally:
        for p in grp_temps:
            p.unlink(missing_ok=True)

    # Probe NEVER gets --dangerously-skip-permissions and forces strict settings even if caller passes custom settings
    probe_temps: list[Path] = []
    probe_argv, _, probe_temps = build_agy_command(
        fake_bin,
        cfg,
        prompt="ping",
        is_probe=True,
        trusted_private_admin=True,
        settings={"toolPermission": "auto"},
    )
    try:
        assert "--mode" in probe_argv and probe_argv[probe_argv.index("--mode") + 1] == "plan"
        assert "--sandbox" in probe_argv
        assert "--dangerously-skip-permissions" not in probe_argv
        merged_probe = json.loads(probe_temps[0].read_text(encoding="utf-8"))
        assert merged_probe["toolPermission"] == "strict"
        assert "mcp(*/*)" in merged_probe["permissions"]["deny"]
    finally:
        for p in probe_temps:
            p.unlink(missing_ok=True)

    # Restricted private non-trusted call NEVER gets --dangerously-skip-permissions
    priv_argv, _, _ = build_agy_command(
        fake_bin, cfg, prompt="hi", is_group=False, trusted_private_admin=False
    )
    assert "--dangerously-skip-permissions" not in priv_argv

    # Explicit unrestricted config passes --dangerously-skip-permissions and preserves raw settings
    cfg_admin = cfg.model_copy(update={"allow_dangerous_skip_permissions": True})
    admin_argv, _, _ = build_agy_command(
        fake_bin,
        cfg_admin,
        prompt="hi",
        is_group=False,
        trusted_private_admin=True,
        json_schema={"type": "object", "properties": {"ok": {"type": "boolean"}}},
        settings={"foo": "bar"},
    )
    try:
        assert "--dangerously-skip-permissions" in admin_argv
        assert "--json-schema" in admin_argv
        assert "--settings" in admin_argv
        schema_path = Path(admin_argv[admin_argv.index("--json-schema") + 1])
        settings_path = Path(admin_argv[admin_argv.index("--settings") + 1])
        assert json.loads(schema_path.read_text(encoding="utf-8"))["type"] == "object"
        assert json.loads(settings_path.read_text(encoding="utf-8")) == {"foo": "bar"}
    finally:
        for flag in ("--json-schema", "--settings"):
            Path(admin_argv[admin_argv.index(flag) + 1]).unlink(missing_ok=True)

    # Long prompts fall back from json to stream-json
    cfg_json = AgyCliConfig(transport="json", server_mode="shared", disable_slash_commands=True)
    short_argv, short_tr, _ = build_agy_command(fake_bin, cfg_json, prompt="hello")
    assert short_tr == "json" and "--server" in short_argv and "--disable-slash-commands" in short_argv
    long_argv, long_tr, _ = build_agy_command(fake_bin, cfg_json, prompt="x" * 9000)
    assert long_tr == "stream-json" and "-p" not in long_argv

    assert is_group_session_key("onebot_group_123") is True
    assert is_group_session_key("group_456") is True
    assert is_group_session_key("web_bridge:onebot_group_123") is True
    assert is_group_session_key("web_bridge:onebot:acct:group:456") is True
    assert is_group_session_key("__work__:group_789::persona:abc") is True
    assert is_group_session_key("onebot_private_789") is False
    assert is_group_session_key("onebot_private_789::persona:abc") is False
    assert is_group_session_key("web_bridge:onebot:acct:private:123") is False
    assert is_temp_or_probe_session("__system_probe__") is True
    assert is_temp_or_probe_session("__work__:task:abc") is True
    assert is_temp_or_probe_session("onebot_group_123") is False


def test_parsers_handle_real_agy_outputs():
    models = parse_models_output(
        "Fetching available models...\n"
        "gemini-4-neon-high\tGemini Neon (High)\n"
        "gemini-4-hydrogen-low\tGemini Hydrogen (Low)\n"
    )
    assert [m["id"] for m in models] == ["gemini-4-neon-high", "gemini-4-hydrogen-low"]

    mcps = parse_mcp_list_output(
        "NAME            TYPE   STATUS   COMMAND/URL\n"
        "gemini-web-mcp  stdio  enabled  G:\\gemini mcp\\target\\release\\gemini-web-mcp.exe mcp\n"
        "qqbot           stdio  enabled  G:\\qqbot\\target\\release\\qqbot_cli.exe mcp --home G:\\qqbot\n"
    )
    assert {m["name"] for m in mcps if m["status"] == "enabled"} == {"gemini-web-mcp", "qqbot"}

    convs = parse_conversations_list_output(
        "Saved conversations: 1 (total 1.0 MB)\n\n"
        "ID                                    SIZE    MODIFIED          STATUS  TITLE\n"
        "5227635e-d6df-4319-bb1b-a5800a95a229  1.0 MB  2026-12-23 11:16  idle    Hello\n"
    )
    assert len(convs) == 1 and convs[0]["id"] == "5227635e-d6df-4319-bb1b-a5800a95a229"

    env = parse_json_envelope(
        json.dumps({
            "conversation_id": "abc",
            "status": "SUCCESS",
            "response": "ok",
            "structured_output": {"status": "ok"},
        })
    )
    assert env["structured_output"] == {"status": "ok"}

    stream = parse_stream_json_lines([
        json.dumps({"event": "init", "conversation_id": "cid-1", "init": {"permission_mode": "request-review", "tools": ["run_command"]}}),
        json.dumps({"event": "step_update", "step_update": {"step_index": 1, "text_delta": "hel"}}),
        json.dumps({"event": "step_update", "step_update": {"step_index": 1, "text_delta": "lo"}}),
        json.dumps({"event": "result", "result": {"conversation_id": "cid-1", "status": "SUCCESS", "response": ""}}),
    ])
    assert stream["conversation_id"] == "cid-1"
    assert stream["response"] == "hello"
    assert stream["permission_mode"] == "request-review"


class _FakeAsyncStdin:
    def __init__(self, on_write):
        self._buf = bytearray()
        self._on_write = on_write
        self.closed = False

    def write(self, data: bytes) -> None:
        self._buf.extend(data)

    async def drain(self) -> None:
        return None

    def close(self) -> None:
        self.closed = True
        self._on_write(bytes(self._buf).decode("utf-8", errors="replace"))


class _FakeAsyncStream:
    def __init__(self, data: bytes = b""):
        self._lines = data.splitlines(keepends=True)
        self._raw = data
        self._offset = 0
        self._ready = asyncio.Event()
        if data:
            self._ready.set()

    def feed(self, data: bytes) -> None:
        self._lines = data.splitlines(keepends=True)
        self._raw = data
        self._offset = 0
        self._ready.set()

    async def readline(self) -> bytes:
        await self._ready.wait()
        if self._lines:
            return self._lines.pop(0)
        return b""

    async def read(self, n: int = -1) -> bytes:
        await self._ready.wait()
        if self._offset >= len(self._raw):
            return b""
        end = len(self._raw) if n < 0 else self._offset + n
        chunk = self._raw[self._offset:end]
        self._offset = end
        return chunk


class _FakeAsyncProc:
    def __init__(self, args: list[str], handler, calls: list[dict], *, has_stdin: bool):
        self._args = args
        self._handler = handler
        self._calls = calls
        self.returncode: int | None = None
        self.stdout = _FakeAsyncStream()
        self.stderr = _FakeAsyncStream(b"")
        self._done = asyncio.Event()
        self.terminated = False
        self.killed = False
        if has_stdin:
            self.stdin = _FakeAsyncStdin(self._finish_with_stdin)
        else:
            self.stdin = None
            asyncio.get_running_loop().create_task(self._run(""))

    def _finish_with_stdin(self, stdin_text: str) -> None:
        asyncio.get_running_loop().create_task(self._run(stdin_text))

    async def _run(self, stdin_text: str) -> None:
        rc, out_s, err_s = await self._handler(self._args, stdin_text, self._calls)
        self.stdout.feed(out_s.encode("utf-8"))
        self.stderr.feed(err_s.encode("utf-8"))
        self.returncode = rc
        self._done.set()

    async def wait(self) -> int:
        await self._done.wait()
        return int(self.returncode or 0)

    async def communicate(self) -> tuple[bytes, bytes]:
        await self._done.wait()
        return await self.stdout.read(), await self.stderr.read()

    def terminate(self) -> None:
        self.terminated = True
        if self.returncode is None:
            self.returncode = -15
            self._done.set()

    def kill(self) -> None:
        self.killed = True
        if self.returncode is None:
            self.returncode = -9
            self._done.set()


def test_agy_cli_client_end_to_end_with_fake_binary(tmp_path: Path, monkeypatch):
    fake_exe = tmp_path / "agy.exe"
    fake_exe.write_bytes(b"")
    calls: list[dict] = []
    seen_temp_files: list[Path] = []
    inflight = 0
    max_inflight = 0

    async def _handler(args: list[str], stdin_data: str, log: list[dict]):
        nonlocal inflight, max_inflight
        log.append({"args": list(args), "stdin": stdin_data})
        if args == ["models"]:
            return (
                0,
                "Fetching available models...\n"
                "gemini-4-hydrogen-medium\tGemini Hydrogen (Medium)\n"
                "gemini-4-hydrogen-high\tGemini Hydrogen (High)\n",
                "",
            )
        if args == ["mcp", "list"]:
            return (
                0,
                "NAME            TYPE   STATUS   COMMAND/URL\n"
                "qqbot           stdio  enabled  qqbot_cli.exe mcp\n"
                "gemini-web-mcp  stdio  enabled  gemini-web-mcp.exe mcp\n",
                "",
            )
        if args[:2] == ["conversations", "list"]:
            return (
                0,
                "Saved conversations: 1 (total 1.0 MB)\n"
                "ID                                    SIZE    MODIFIED          STATUS  TITLE\n"
                "11111111-2222-3333-4444-555555555555  1.0 MB  2026-12-23 11:16  idle    probe\n",
                "",
            )
        if args[:2] == ["conversations", "clean"]:
            return 0, "Deleted 1 conversation(s), reclaimed 1.0 MB.\n", ""

        inflight += 1
        max_inflight = max(max_inflight, inflight)
        try:
            msg = ""
            if stdin_data.strip():
                obj = json.loads(stdin_data.strip().splitlines()[0])
                msg = obj["message"]["content"]
            elif "-p" in args:
                msg = args[args.index("-p") + 1]

            if "SLOW" in msg:
                await asyncio.sleep(0.1)
            if "MISSING_CONV" in msg:
                return (
                    1,
                    json.dumps({
                        "event": "result",
                        "result": {"conversation_id": "", "status": "ERROR", "error": "conversation not found"},
                    }) + "\n",
                    "",
                )

            cid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
            if "--conversation" in args:
                cid = args[args.index("--conversation") + 1]

            if "--json-schema" in args:
                schema_file = Path(args[args.index("--json-schema") + 1])
                assert schema_file.is_file()
                seen_temp_files.append(schema_file)
                res = {"conversation_id": cid, "status": "SUCCESS", "response": "ok", "structured_output": {"answer": 42}}
            else:
                res = {"conversation_id": cid, "status": "SUCCESS", "response": f"echo:{msg}"}

            if "--output-format" in args and args[args.index("--output-format") + 1] == "stream-json":
                body = (
                    json.dumps({"event": "init", "conversation_id": cid, "init": {"permission_mode": "plan", "tools": []}})
                    + "\n"
                    + json.dumps({"event": "result", "result": res})
                    + "\n"
                )
                return 0, body, ""
            return 0, json.dumps(res) + "\n", ""
        finally:
            inflight -= 1

    async def _fake_exec(prog, *args, **kwargs):
        assert Path(prog) == fake_exe
        has_stdin = kwargs.get("stdin") == asyncio.subprocess.PIPE
        return _FakeAsyncProc(list(args), _handler, calls, has_stdin=has_stdin)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    cfg = AgyCliConfig(
        binary_path=str(fake_exe),
        model="gemini-4-hydrogen-medium",
        execution_mode="auto",
        group_execution_mode="plan",
        group_sandbox=True,
        allow_dangerous_skip_permissions=False,
        max_concurrent_processes=1,
        max_idle_sessions=10,
        auto_clean_temp_conversations=True,
    )

    async def _run():
        client = AgyCliClient(cfg, system_prompt="SYS_PROMPT", sessions_file=str(tmp_path / "s.json"))
        try:
            ok, msg = await client.probe(timeout=10.0)
            assert ok and "2 个模型可用" in msg and "qqbot" in msg and "gemini-web-mcp" in msg, msg

            # Group chat turn 1 + turn 2 reuse conversation_id and enforce isolation
            r1 = await client.chat("onebot_group_1001", "hello")
            assert r1 == "echo:SYS_PROMPT\n\nhello"
            r2 = await client.chat("onebot_group_1001", "follow up")
            assert r2 == "echo:follow up"

            # Structured JSON output
            parsed, raw = await client.chat_structured(
                "onebot_private_42",
                "give number",
                {"type": "object", "properties": {"answer": {"type": "integer"}}},
            )
            assert parsed == {"answer": 42}
            assert json.loads(raw) == {"answer": 42}

            # Temp/probe session cleans up automatically
            pr = await client.chat("__system_probe__", "ping")
            assert "echo:" in pr

            # Stale conversation ID cleared on ConversationMissingError
            with pytest.raises(ConversationMissingError):
                await client.chat("onebot_group_1001", "MISSING_CONV")
            assert client.get_or_create_session("onebot_group_1001").conversation_id == ""

            # Guarded clean_conversations rejects unsafe empty blanket delete and bad UUIDs
            bad_ok, _ = await client.clean_conversations([])
            assert bad_ok is False
            bad_uuid_ok, _ = await client.clean_conversations(["not-a-uuid"])
            assert bad_uuid_ok is False

            # Bounded concurrency smoke check
            a, b = await asyncio.gather(
                client.chat("onebot_private_1", "SLOW1"),
                client.chat("onebot_private_2", "SLOW2"),
            )
            assert "SLOW1" in a and "SLOW2" in b
            assert max_inflight == 1

            # Bounded session eviction
            for idx in range(25):
                client.get_or_create_session(f"onebot_private_evict_{idx}")
            assert len(client._sessions) <= cfg.max_idle_sessions

            # Verify no leftover temp schema files created by this test run
            assert seen_temp_files and all(not p.exists() for p in seen_temp_files)
        finally:
            await client.aclose()

    asyncio.run(_run())
    group_turn_1 = next(c for c in calls if "SYS_PROMPT" in c["stdin"])
    assert "--mode" in group_turn_1["args"]
    assert group_turn_1["args"][group_turn_1["args"].index("--mode") + 1] == "plan"
    assert "--sandbox" in group_turn_1["args"]
    assert "--dangerously-skip-permissions" not in group_turn_1["args"]

    group_turn_2 = next(c for c in calls if "follow up" in c["stdin"])
    assert "--conversation" in group_turn_2["args"]

    clean_calls = [c for c in calls if c["args"][:2] == ["conversations", "clean"]]
    assert any("aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee" in c["args"] for c in clean_calls)


def test_agy_cli_review_regressions(tmp_path: Path, monkeypatch):
    fake_exe = tmp_path / "agy.exe"
    fake_exe.write_bytes(b"")
    calls: list[dict] = []

    async def _handler(args: list[str], stdin_data: str, log: list[dict]):
        log.append({"args": list(args), "stdin": stdin_data})
        if args[:2] == ["conversations", "clean"]:
            return 0, "Deleted 1 conversation(s).\n", ""
        if args == ["models"]:
            return 0, "gemini-4-hydrogen-low\tGemini Hydrogen (Low)\ngemini-pro-orchestrator\tOrchestrator\n", ""
        if args == ["mcp", "list"]:
            return 0, "NAME  TYPE  STATUS  COMMAND/URL\nqqbot  stdio  enabled  qqbot_cli.exe mcp\n", ""
        if args[:2] == ["conversations", "list"]:
            return 0, "No saved conversations found.\n", ""
        msg = json.loads(stdin_data.strip().splitlines()[0])["message"]["content"]
        if "DENIED_EMPTY" in msg:
            return (
                0,
                json.dumps({"event": "init", "conversation_id": "12345678-1234-1234-1234-1234567890ab", "init": {"permission_mode": "strict"}})
                + "\n"
                + json.dumps({"event": "result", "result": {"conversation_id": "12345678-1234-1234-1234-1234567890ab", "status": "SUCCESS", "response": ""}})
                + "\n",
                'jetski: no output produced — a tool required the "write_file" permission that headless mode cannot prompt for, so it was auto-denied.\n',
            )
        if "NESTED_CID_FAIL" in msg:
            return (
                1,
                json.dumps({"event": "step_update", "step_update": {"conversation_id": "22345678-1234-1234-1234-1234567890ab", "step_index": 0}})
                + "\n",
                "boom",
            )
        if "PLAIN_JSON_NO_STRUCT" in msg:
            return (
                0,
                json.dumps({"event": "result", "result": {"conversation_id": "32345678-1234-1234-1234-1234567890ab", "status": "SUCCESS", "response": "{\"answer\": 99}"}})
                + "\n",
                "",
            )
        return (
            0,
            json.dumps({"event": "result", "result": {"conversation_id": "32345678-1234-1234-1234-1234567890ab", "status": "SUCCESS", "response": "ok", "structured_output": {"answer": 1}}})
            + "\n",
            "",
        )

    async def _fake_exec(prog, *args, **kwargs):
        has_stdin = kwargs.get("stdin") == asyncio.subprocess.PIPE
        return _FakeAsyncProc(list(args), _handler, calls, has_stdin=has_stdin)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)

    cfg = AgyCliConfig(binary_path=str(fake_exe), model="gemini-pro-orchestrator", effort="high")

    async def _run():
        client = AgyCliClient(cfg, sessions_file=str(tmp_path / "s2.json"))
        try:
            # Explicit "" effort clears config.effort="high"; None restores config inheritance
            assert client.set_session_effort("onebot_private_9", "") is True
            await client.chat("onebot_private_9", "check effort cleared")
            cleared_call = calls[-1]["args"]
            assert "--effort" not in cleared_call

            assert client.set_session_effort("onebot_private_9", None) is True
            await client.chat("onebot_private_9", "check effort inherited")
            inh_call = calls[-1]["args"]
            assert "--effort" in inh_call and inh_call[inh_call.index("--effort") + 1] == "high"

            # Switching to a suffixed model clears stale session.effort
            assert client.set_session_model("onebot_private_9", "gemini-4-hydrogen-low") is True
            assert client.get_or_create_session("onebot_private_9").effort == ""

            # rc=0 auto-denied empty response surfaces stderr as typed AgyCliServiceError
            with pytest.raises(AgyCliServiceError) as exc_info:
                await client.chat("onebot_group_55", "DENIED_EMPTY")
            assert isinstance(exc_info.value, AgentServiceError)
            assert "write_file" in str(exc_info.value)

            # Nested step_update.conversation_id captured on temp failure and cleaned up
            with pytest.raises(AgyCliServiceError):
                await client.chat("__agy_probe__:nested", "NESTED_CID_FAIL")

            # Stale structured_output never leaks into subsequent chat_structured call
            p1, _ = await client.chat_structured("onebot_private_77", "first", {"type": "object"})
            p2, _ = await client.chat_structured("onebot_private_77", "PLAIN_JSON_NO_STRUCT", {"type": "object"})
            assert p1 == {"answer": 1}
            assert p2 == {"answer": 99}

            # 0-valued durations rejected locally (agy rejects 0s/0d)
            for bad in ("0s", "0m", "0h", "0d"):
                ok, _ = await client.clean_conversations(older_than=bad)
                assert ok is False

            # Probe caches _last_models
            ok, _ = await client.probe(timeout=5.0)
            assert ok and len(client._last_models) == 2
        finally:
            await client.aclose()

    asyncio.run(_run())
    clean_calls = [c["args"] for c in calls if c["args"][:2] == ["conversations", "clean"]]
    assert any("22345678-1234-1234-1234-1234567890ab" in args for args in clean_calls)


def test_interconnect_agy_cli_group_guard():
    from types import SimpleNamespace
    from web_gemini_agent import interconnect

    # Interconnect passes is_group=True for group scopes
    captured: list[dict] = []

    class _FakeCompanion:
        def set_session_model(self, key, model):
            return True

        def set_session_effort(self, key, effort):
            return True

        async def chat(self, key, query, **kwargs):
            captured.append({"key": key, "kwargs": kwargs})
            return "companion ok"

    app_cfg = AppConfig()
    app_cfg.model_backend.agent_backend = "agy_cli"
    fake_webchat = SimpleNamespace(
        client=SimpleNamespace(app_config=app_cfg),
        coordinator=SimpleNamespace(namespace="onebot:123"),
        _companion_ai=_FakeCompanion(),
        _companion_backend="agy_cli",
    )
    out = asyncio.run(interconnect._run_companion_agent(fake_webchat, {"scope": "onebot:123:group:999"}, "hello"))
    assert out["result"] == "companion ok"
    assert captured and captured[0]["kwargs"]["is_group"] is True

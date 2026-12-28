"""Comprehensive regression & conflict-audit tests for 2026-12-20 audit remediation."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

SRC_DIR = Path(__file__).resolve().parent
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


# ---------------------------------------------------------------------------
# 1. WebChatRuntime lock lifecycle, health diagnostics & fast-fail request_private
# ---------------------------------------------------------------------------
def _make_runtime(db_path: Path, namespace: str = "onebot:test"):
    from web_gemini_agent.manual import WebChatRuntime

    return WebChatRuntime(
        db_path,
        namespace,
        validate=lambda t: True,
        deliver=AsyncMock(return_value={"status": "accepted"}),
    )


def test_webchat_lock_reports_pid_and_reopens_cleanly(tmp_path):
    db = tmp_path / "rt.sqlite3"
    rt1 = _make_runtime(db, "onebot:locktest")
    try:
        os.environ["QQBOT_WEBCHAT_LOCK_TIMEOUT"] = "0.15"
        try:
            with pytest.raises(RuntimeError, match=rf"namespace already active \(pid={os.getpid()}\)"):
                _make_runtime(db, "onebot:locktest")
        finally:
            os.environ.pop("QQBOT_WEBCHAT_LOCK_TIMEOUT", None)
    finally:
        rt1.close()
        rt1.close()  # idempotent

    rt2 = _make_runtime(db, "onebot:locktest")
    try:
        ping = rt2._command("ping", {})
        assert ping["ok"] is True
        assert ping["pid"] == os.getpid()
        assert ping["client_active"] is False
        assert ping["pending_turns"] == 0
        health = rt2._command("health", {})
        assert health["ok"] is True and health["namespace"] == "onebot:locktest"
    finally:
        rt2.close()


def test_webchat_request_private_fast_fails_without_client_and_reports_pause_reason(tmp_path):
    async def scenario():
        db = tmp_path / "rt.sqlite3"
        rt = _make_runtime(db, "onebot:oracle")
        try:
            base = dict(
                scope="onebot:oracle:group:1",
                session_key="onebot_group_1",
                generation=0,
                source_id="src-1",
                requester="u1",
                account_alias="default",
                profile_alias="default",
                preset_version="v1",
                preset="",
                text="hello web",
                target={"conversation_id": "1", "is_group": True},
                ttl=120,
            )
            with pytest.raises(RuntimeError, match="未检测到 Studio 或浏览器扩展轮询网页端"):
                await rt.request_private(check=lambda: None, queue_timeout=0.12, max_wait=5.0, **base)

            # Specific pause_reason must propagate in error text
            async def pause_soon():
                for _ in range(40):
                    nxt = rt._command("auto-next", {})["turn"]
                    if nxt:
                        rt._command("pause", {"turn_id": nxt["turn_id"], "reason": "login_required"})
                        return
                    await asyncio.sleep(0.02)

            pacer = asyncio.create_task(pause_soon())
            try:
                with pytest.raises(RuntimeError, match="login_required"):
                    await rt.request_private(
                        check=lambda: None,
                        queue_timeout=5.0,
                        max_wait=5.0,
                        **{**base, "source_id": "src-2"},
                    )
            finally:
                await pacer
        finally:
            rt.close()

    asyncio.run(scenario())


# ---------------------------------------------------------------------------
# 2. Agent -> Web gateway error clarity & lazy init
# ---------------------------------------------------------------------------
def test_execute_agent_to_web_task_actionable_disabled_error():
    from web_gemini_agent.interconnect import execute_agent_to_web_task

    coord = SimpleNamespace(
        webchat=None,
        client=SimpleNamespace(
            app_config=SimpleNamespace(
                model_backend=SimpleNamespace(backend="antigravity"),
                webchat=SimpleNamespace(allow_agent_web_oracle=False),
            )
        ),
    )
    ctx = SimpleNamespace(scope="s", ai_session_key="k", guard=lambda: True)
    with pytest.raises(PermissionError, match="allow_agent_web_oracle"):
        asyncio.run(execute_agent_to_web_task(coord, ctx, capability="web_search", prompt="test"))


# ---------------------------------------------------------------------------
# 3. WebChatDispatcher tool/attachment failure surfacing & bounded task timeout
# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# 4. agent_transport.resolve_model Gemini 4+ catalog fallback + strict legacy guard
# ---------------------------------------------------------------------------
def test_resolve_model_gemini4_fallback_and_strict_legacy():
    from agent_transport import resolve_model

    g4_catalog = {
        "clientModelConfigs": [
            {"label": "Gemini 4 Neon (High)", "modelId": "gemini-4-neon-high", "modelOrAlias": {"model": "M_NEON_H"}},
            {"label": "Gemini 4 Neon (Low)", "modelId": "gemini-4-neon-low", "modelOrAlias": {"model": "M_NEON_L"}},
            {"label": "Gemini 4 Carbon (Low)", "modelId": "gemini-4-carbon-low", "modelOrAlias": {"model": "M_CARBON_L"}},
            {"label": "Gemini 4 Hydrogen (Medium)", "modelId": "gemini-4-hydrogen-medium", "modelOrAlias": {"model": "M_HYDRO_M"}},
            {"label": "Gemini 4 Hydrogen (High)", "modelId": "gemini-4-hydrogen-high", "modelOrAlias": {"model": "M_HYDRO_H"}},
        ]
    }
    assert resolve_model(g4_catalog, "flash") == {"model": "M_HYDRO_M"}
    assert resolve_model(g4_catalog, "flash_lite") == {"model": "M_CARBON_L"}
    assert resolve_model(g4_catalog, "pro") == {"model": "M_NEON_H"}
    assert resolve_model(g4_catalog, "flash", tier_overrides={"flash": "gemini-4-neon-high"}) == {"model": "M_NEON_H"}
    with pytest.raises(RuntimeError, match="totally-unknown-model"):
        resolve_model(g4_catalog, "totally-unknown-model")

    # Legacy server advertising Gemini Flash MUST still fail on missing 'pro'
    legacy_catalog = {"clientModelConfigs": [{"label": "Gemini Flash", "modelOrAlias": {"model": "FLASH"}}]}
    with pytest.raises(RuntimeError, match="pro"):
        resolve_model(legacy_catalog, "pro")


# ---------------------------------------------------------------------------
# 5. GroupOpsStore cross-group unique users, >500 users, legacy backfill & conn reuse
# ---------------------------------------------------------------------------
def test_group_ops_cross_group_dedup_over_500_and_legacy_backfill(tmp_path):
    from group_ops import GroupOpsStore

    db = tmp_path / "identity.sqlite3"
    # Seed legacy table before GroupOpsStore init
    with sqlite3.connect(str(db)) as con:
        con.execute(
            "CREATE TABLE ops_daily_activity (namespace TEXT, scope TEXT, day_str TEXT, msg_count INTEGER, unique_users_json TEXT, PRIMARY KEY (namespace, scope, day_str))"
        )
        con.execute(
            "INSERT INTO ops_daily_activity VALUES ('ns', 'g1', '2026-12-19', 2, '[\"u1\",\"u2\"]')"
        )
        con.execute(
            "INSERT INTO ops_daily_activity VALUES ('ns', 'g2', '2026-12-19', 3, '[\"u2\",\"u3\",\"u4\"]')"
        )

    store = GroupOpsStore(db)
    try:
        conn_id = id(store._get_conn())
        now = time.mktime(time.strptime("2026-12-20 12:00:00", "%Y-%m-%d %H:%M:%S"))
        # Cross-group overlap: g1 has u1..u3, g2 has u2..u4 => union = 4 (not max=3)
        for u in ("u1", "u2", "u3"):
            store.record_message("ns", "g1", u, u, now=now)
        for u in ("u2", "u3", "u4"):
            store.record_message("ns", "g2", u, u, now=now)
        assert id(store._get_conn()) == conn_id  # persistent connection reused

        ov_all = store.activity_overview("ns", "", days=2, now=now)
        assert ov_all["today_messages"] == 6
        assert ov_all["today_unique_users"] == 4
        yday = next(t for t in ov_all["trend"] if t["day"] == "2026-12-19")
        assert yday["messages"] == 5 and yday["unique_users"] == 4

        # Verify no 500-user truncation
        for i in range(550):
            store.record_message("ns", "big", f"m{i}", f"m{i}", now=now)
        ov_big = store.activity_overview("ns", "big", days=1, now=now)
        assert ov_big["today_unique_users"] == 550
    finally:
        store.close()


# ---------------------------------------------------------------------------
# 6. PluginSystem timeout isolation, tool registry, fullwidth prefix, reload & RBAC
# ---------------------------------------------------------------------------
def test_plugin_system_timeout_tools_reload_and_group_ops_rbac(tmp_path):
    from plugin_system import BasePlugin, PluginEvent, PluginManager, PluginManifest, PluginResponse
    from plugins.group_ops_plugin import GroupOpsPlugin

    mgr = PluginManager(tmp_path / "data", db_path=tmp_path / "data/id.sqlite3", hook_timeout=0.15)
    try:
        class SlowPlugin(BasePlugin):
            manifest = PluginManifest(plugin_id="slow", name="Slow", commands=["slowcmd"], permissions=["memory", "tools"])

            def get_tools(self):
                return {"echo_tool": {"description": "echo", "schema": {}, "handler": lambda msg="": f"echo:{msg}"}}

            def on_command(self, cmd, args, event):
                time.sleep(0.6)
                return PluginResponse(handled=True, reply_text="late")

        mgr.register(SlowPlugin())
        mgr.register(GroupOpsPlugin())

        assert mgr.has_command("打卡")
        assert mgr.has_command("／打卡")
        assert mgr.has_command("plugins")
        assert mgr.invoke_tool("echo_tool", {"msg": "ok"}) == "echo:ok"
        assert any(t["name"] == "echo_tool" for t in mgr.list_tools())

        # Fullwidth command executes cleanly
        resp = mgr.dispatch_message(PluginEvent(scope="g1", user_id="u1", sender_name="Alice", text="／打卡", is_group=True))
        assert resp and resp.handled and "打卡成功" in resp.reply_text

        # Timeout isolation catches hung plugin
        timeout_resp = mgr.dispatch_message(PluginEvent(scope="g1", user_id="u1", text="/slowcmd"))
        assert timeout_resp and timeout_resp.handled and "超时" in timeout_resp.reply_text
        assert mgr.get_plugin_info("slow")["timeout_count"] == 1

        # RBAC: regular member denied, admin allowed
        denied = mgr.dispatch_message(PluginEvent(scope="g1", user_id="u2", text="/welcome hi", is_group=True, is_master=False, sender_role="member"))
        assert denied and "管理员" in denied.reply_text
        allowed = mgr.dispatch_message(PluginEvent(scope="g1", user_id="u3", text="/welcome 欢迎！", is_group=True, is_master=False, sender_role="admin"))
        assert allowed and "已更新" in allowed.reply_text

        # External plugin hot-reload
        ext_dir = tmp_path / "ext"
        ext_dir.mkdir()
        pfile = ext_dir / "demo_ext.py"
        pfile.write_text(
            "from plugin_system import BasePlugin, PluginManifest, PluginResponse\n"
            "class Demo(BasePlugin):\n"
            "    manifest = PluginManifest(plugin_id='demo_ext', name='Demo', commands=['demo'])\n"
            "    def on_command(self, cmd, args, event):\n"
            "        return PluginResponse(handled=True, reply_text='v1')\n",
            encoding="utf-8",
        )
        assert "demo_ext" in mgr.discover_external_plugins(ext_dir)
        assert mgr.dispatch_message(PluginEvent(scope="g1", text="/demo")).reply_text == "v1"
        pfile.write_text(
            "from plugin_system import BasePlugin, PluginManifest, PluginResponse\n"
            "class Demo(BasePlugin):\n"
            "    manifest = PluginManifest(plugin_id='demo_ext', name='Demo', commands=['demo'])\n"
            "    def on_command(self, cmd, args, event):\n"
            "        return PluginResponse(handled=True, reply_text='v2')\n",
            encoding="utf-8",
        )
        mgr.reload_plugin("demo_ext")
        assert mgr.dispatch_message(PluginEvent(scope="g1", text="/demo")).reply_text == "v2"
    finally:
        mgr.shutdown()


# ---------------------------------------------------------------------------
# 7. Plugin commands bypass route_explicit_work COMMAND_UNKNOWN hijacking
# ---------------------------------------------------------------------------
def test_route_explicit_work_allows_plugin_commands():
    from request_routing import route_explicit_work

    fake_v21 = SimpleNamespace(has_plugin_command=lambda cmd: cmd.lower() in {"打卡", "checkin", "plugins", "remind"})
    client = SimpleNamespace(_v21_runtime=fake_v21, app_config=SimpleNamespace(plugins=SimpleNamespace(enabled=True)))
    ctx = SimpleNamespace(is_group=True)
    # Monkeypatch lookup via client attr isn't used by v21_runtime.for_client; test with real patch
    import v21_runtime
    orig = v21_runtime.for_client
    v21_runtime.for_client = lambda _c: fake_v21
    try:
        assert asyncio.run(route_explicit_work(client, ctx, "/打卡")) is False
        assert asyncio.run(route_explicit_work(client, ctx, "／checkin")) is False
        assert asyncio.run(route_explicit_work(client, ctx, "/plugins list")) is False
        # Truly unknown command still routes to console error queue
        submitted = []

        class Coord:
            async def submit_chat_command(self, _ctx, text):
                submitted.append(text)

        client._get_main_coordinator = lambda: Coord()
        assert asyncio.run(route_explicit_work(client, ctx, "/definitely_unknown_cmd")) is True
        assert submitted == ["/definitely_unknown_cmd"]
    finally:
        v21_runtime.for_client = orig


# ---------------------------------------------------------------------------
# 8. QQ_BOT_SECRET env resolution
# ---------------------------------------------------------------------------
def test_config_qq_secret_env_support(tmp_path, monkeypatch):
    from config import AppConfig

    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text("qq:\n  appid: '12345'\n  secret: '${QQ_BOT_SECRET}'\n", encoding="utf-8")
    monkeypatch.setenv("QQ_BOT_SECRET", "env-super-secret")
    cfg = AppConfig.load(str(cfg_file), create=False)
    assert cfg.qq.secret == "env-super-secret"

    cfg_file.write_text("qq:\n  appid: '12345'\n  secret: ''\n", encoding="utf-8")
    cfg2 = AppConfig.load(str(cfg_file), create=False)
    assert cfg2.qq.secret == "env-super-secret"


# ---------------------------------------------------------------------------
# 9. OneBot v11 new actions & notice handlers
# ---------------------------------------------------------------------------
def test_onebot_v11_actions_and_notices():
    from config import AppConfig
    from onebot_client import OneBotClient
    from persona_manager import PersonaManager

    bot = OneBotClient(AppConfig(), SimpleNamespace(), PersonaManager())
    bot.send_action = AsyncMock(return_value={"status": "ok", "retcode": 0})
    asyncio.run(bot.set_group_ban(100, 200, 60))
    asyncio.run(bot.set_group_kick(100, 200, True))
    asyncio.run(bot.delete_msg(999))
    asyncio.run(bot.send_group_forward_msg(100, [{"type": "node", "data": {"name": "bot", "uin": "1", "content": "hi"}}]))
    asyncio.run(bot.set_msg_emoji_like(999, 128077))
    actions = [c.args[0] for c in bot.send_action.await_args_list]
    assert actions == ["set_group_ban", "set_group_kick", "delete_msg", "send_group_forward_msg", "set_msg_emoji_like"]

    # Notice handlers must execute cleanly without raising
    asyncio.run(bot._handle_notice_event({"post_type": "notice", "notice_type": "group_decrease", "group_id": 100, "user_id": 200, "sub_type": "leave"}))
    asyncio.run(bot._handle_notice_event({"post_type": "notice", "notice_type": "group_recall", "group_id": 100, "user_id": 200, "message_id": 1}))
    asyncio.run(bot._handle_notice_event({"post_type": "notice", "notice_type": "friend_recall", "user_id": 200, "message_id": 2}))


# ---------------------------------------------------------------------------
# 10. Exhaustive CLI & Command Conflict Audit (Python CLI, Rust CLI, Chat, Plugins)
# ---------------------------------------------------------------------------
def test_zero_command_and_flag_conflicts():
    from console_tools.chat_commands import ALIASES
    from console_tools.cli import _WEBCHAT_OPS, run_argv
    from console_tools.contracts import COMMANDS, FIELDS, GROUPS, flag, help_schema, schema
    import webchat_operator

    # A. Chat command alias uniqueness
    seen_alias = {}
    for name, raw in ALIASES.items():
        for alias in raw.split("|"):
            key = alias.strip().lower()
            assert key not in seen_alias, f"Alias collision: {key} -> {seen_alias[key]} & {name}"
            seen_alias[key] = name

    # B. Plugin commands unique & disjoint from chat_commands.ALIASES
    plugin_cmds = {}
    for py in sorted((SRC_DIR / "plugins").glob("*.py")):
        if py.name == "__init__.py":
            continue
        txt = py.read_text(encoding="utf-8")
        m = re.search(r"commands\s*=\s*[\(\[](.*?)[\)\]]", txt, re.S)
        cmds = re.findall(r"[\"']([^\"']+)[\"']", m.group(1)) if m else []
        for c in cmds:
            low = c.lower()
            assert low not in plugin_cmds, f"Plugin cmd dupe: {low} in {plugin_cmds[low]} and {py.stem}"
            assert low not in seen_alias, f"Plugin/chat cmd collision: {low} ({py.stem} vs {seen_alias[low]})"
            plugin_cmds[low] = py.stem

    # C. CLI COMMANDS vs GROUPS disjoint & flag types consistent
    assert not (set(COMMANDS) & set(GROUPS))
    for action, spec in COMMANDS.items():
        flags = [flag(p) for p in spec["params"]]
        assert len(flags) == len(set(flags)), f"Duplicate flags in {action}"
    for grp, ops in GROUPS.items():
        types = {}
        for op, ospec in ops.items():
            for p in ospec["params"]:
                assert types.setdefault(p, FIELDS[p]["type"]) == FIELDS[p]["type"], f"Type conflict in {grp}.{op}.{p}"

    # D. Python CLI <-> webchat_operator <-> Rust CLI parity
    non_internal = {op for op in webchat_operator.OPERATIONS if not op.startswith("auto-")}
    assert set(_WEBCHAT_OPS) == non_internal
    rust_dir = SRC_DIR / "rust_cli"
    if not rust_dir.is_dir():
        env_src = os.environ.get("QQBOT_TEST_SOURCE_ROOT")
        if env_src:
            rust_dir = Path(env_src).resolve() / "rust_cli"
    if rust_dir.is_dir():
        rust_src = (rust_dir / "src/main.rs").read_text(encoding="utf-8")
        for op in non_internal:
            assert f'"{op}"' in rust_src, f"Rust CLI missing webchat op: {op}"

        # E. Rust CLI snapshots match live contracts.py (normalize sandbox temp cli.py path)
        assert json.loads((rust_dir / "src/help_snapshot.json").read_text(encoding="utf-8")) == {"ok": True, **help_schema()}
        snap_schema = json.loads((rust_dir / "src/schema_snapshot.json").read_text(encoding="utf-8"))
        live_schema = {"ok": True, **schema()}
        def _norm(obj):
            if isinstance(obj, str):
                s = re.sub(r"[A-Za-z]:\\[^\"']+?\\cli\.py", "<CLI_PY>", obj)
                s = re.sub(r"src/console_tools/cli\.py", "<CLI_PY>", s)
                s = re.sub(r"[A-Za-z]:\\[^\"'\s]+?python(?:\.exe)?", "python", s, flags=re.I)
                return s
            if isinstance(obj, list):
                return [_norm(x) for x in obj]
            if isinstance(obj, dict):
                return {k: _norm(v) for k, v in obj.items()}
            return obj
        assert _norm(snap_schema) == _norm(live_schema)

    # F. Python CLI prefix options & JSON webchat help & conflicts
    from version import APP_VERSION
    code, line = run_argv(["--version"])
    assert code == 0 and json.loads(line)["version"] == APP_VERSION
    code, line = run_argv(["--home", str(SRC_DIR.parent), "webchat", "--help"])
    assert code == 0 and "reinject-preset" in json.loads(line)["operations"]
    code, line = run_argv(["webchat", "list", "--help"])
    assert code == 0 and json.loads(line)["command"] == "webchat"
    code, line = run_argv(["webchat", "list", "--text", "a", "--text-file", "b"])
    assert code == 2 and json.loads(line)["ok"] is False

    # G. main.py honors --version & rejects unknown flags (in-process to respect offline sandbox)
    import io
    from contextlib import redirect_stdout
    import main as main_mod
    buf = io.StringIO()
    with redirect_stdout(buf):
        assert main_mod.main(["--version"]) == 0
    assert APP_VERSION in buf.getvalue()
    with pytest.raises(SystemExit) as exc_info:
        main_mod.main(["--nonexistent-flag"])
    assert exc_info.value.code == 2


# ---------------------------------------------------------------------------
# 11. Round-2 skeptic review regressions
# ---------------------------------------------------------------------------
def test_round2_rbac_webchat_heartbeat_and_cli_path_isolation(tmp_path, monkeypatch):
    from plugin_system import PluginEvent, PluginManager
    from console_tools.cli import run_argv
    from web_gemini_agent.manual import WebChatRuntime

    # A. Non-master private chat cannot disable/reload plugins; private chat cannot mutate /welcome
    pm = PluginManager(tmp_path / "data", db_path=tmp_path / "data/id.sqlite3")
    pm.load_builtin_plugins()
    deny_priv = pm.dispatch_message(PluginEvent(
        scope="onebot:1:private:stranger", user_id="stranger", sender_name="路人",
        text="/plugins disable reminder", is_group=False, is_master=False, namespace="onebot:1",
    ))
    assert deny_priv is not None and deny_priv.handled and "仅主人" in deny_priv.reply_text
    assert pm.get_plugin_info("reminder")["enabled"] is True
    deny_welcome = pm.dispatch_message(PluginEvent(
        scope="onebot:1:private:master", user_id="master", sender_name="主人",
        text="/welcome hi", is_group=False, is_master=True, namespace="onebot:1",
    ))
    assert deny_welcome is not None and deny_welcome.handled and "仅群聊" in deny_welcome.reply_text
    pm.shutdown()

    # B. Invalid QQBOT_WEBCHAT_LOCK_TIMEOUT falls back safely; status keeps warm heartbeat only after dispatcher poll
    monkeypatch.setenv("QQBOT_WEBCHAT_LOCK_TIMEOUT", "not-a-number")
    rt = WebChatRuntime(
        str(tmp_path / "rt.sqlite3"), "onebot:hb",
        validate=lambda _t: True, deliver=lambda *_a: None,
    )
    try:
        assert rt.is_client_active() is False
        rt._command("status", {"turn_id": "missing"})
        assert rt.is_client_active() is False
        rt._command("auto-next", {})
        assert rt.is_client_active() is True
        rt._last_client_poll = time.monotonic() - 25.0
        rt._command("status", {"turn_id": "missing"})
        assert (time.monotonic() - rt._last_client_poll) < 5.0
    finally:
        rt.close()

    # D. CLI --home must NOT hijack --output relative path; --home missing value -> exit 2; --mode doc matches inplace
    other_cwd = tmp_path / "caller_cwd"
    other_cwd.mkdir()
    home_dir = tmp_path / "bot_home"
    home_dir.mkdir()
    monkeypatch.chdir(other_cwd)
    code, line = run_argv(["--home", str(home_dir), "help", "--output", "rel_out.json"])
    assert code == 0
    assert (other_cwd / "rel_out.json").is_file()
    assert not (home_dir / "rel_out.json").exists()
    code, line = run_argv(["--home"])
    assert code == 2 and json.loads(line)["ok"] is False
    code, line = run_argv(["webchat", "--help"])
    assert code == 0 and "inplace/new_chat" in json.loads(line)["flags"]["--mode"]

# -*- coding: utf-8 -*-
"""Regression tests for full MCP access on trusted turns and extended Bilibili operations."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from agy_cli_config import AgyCliConfig
from providers.agy_cli_protocol import build_agy_command
import bilibili_operations


def test_trusted_turn_allows_all_mcps_while_untrusted_group_stays_isolated():
    # Default config is unrestricted so headless CLI can call any newly installed MCP without auto denials
    default_cfg = AgyCliConfig(enable_console_tools=True)
    assert default_cfg.allow_dangerous_skip_permissions is True
    assert default_cfg.execution_mode == "unrestricted"
    assert default_cfg.group_execution_mode == "unrestricted"
    assert default_cfg.group_sandbox is False
    unrestricted_argv, _, unrestricted_temps = build_agy_command(
        Path("C:/fake/agy.exe"),
        default_cfg,
        prompt="hi",
        is_group=True,
        trusted_private_admin=True,
    )
    try:
        assert "--dangerously-skip-permissions" in unrestricted_argv
        assert "--mode" not in unrestricted_argv
        assert "--sandbox" not in unrestricted_argv
    finally:
        for p in unrestricted_temps:
            p.unlink(missing_ok=True)

    # Explicit restricted opt-in preserves whitelist/deny isolation for untrusted groups
    cfg = AgyCliConfig(
        enable_console_tools=True,
        execution_mode="auto",
        group_execution_mode="plan",
        allow_dangerous_skip_permissions=False,
        allow_all_mcps_for_trusted=True,
        group_allowed_mcps=["qqbot", "gemini-web-mcp"],
        mcp_servers_hint=["qqbot", "gemini-web-mcp", "bilibili-mcp"],
        group_sandbox=True,
    )
    fake_bin = Path("C:/fake/agy.exe")
    discovered = ["qqbot", "gemini-web-mcp", "bilibili-mcp", "gflow", "repomix"]

    # 1) Owner/master message inside a group: all MCPs allowed, shell & file edits still denied
    _, _, temps_master = build_agy_command(
        fake_bin,
        cfg,
        prompt="hi",
        is_group=True,
        trusted_private_admin=True,
        discovered_mcp_servers=discovered,
    )
    try:
        data = json.loads(temps_master[0].read_text(encoding="utf-8"))
        allow = set(data["permissions"]["allow"])
        deny = set(data["permissions"]["deny"])
        assert "mcp(*/*)" in allow
        assert {"mcp(bilibili-mcp/*)", "mcp(gflow/*)", "mcp(gemini-web-mcp/*)", "mcp(repomix/*)"}.issubset(allow)
        assert {"command(*)", "write_file(*)"}.issubset(deny)
        assert "mcp(bilibili-mcp/*)" not in deny
        assert "mcp(gflow/*)" not in deny
    finally:
        for p in temps_master:
            p.unlink(missing_ok=True)

    # 2) Untrusted normal group member: only group_allowed_mcps allowed, others denied
    _, _, temps_group = build_agy_command(
        fake_bin,
        cfg,
        prompt="hi",
        is_group=True,
        trusted_private_admin=False,
        discovered_mcp_servers=discovered,
    )
    try:
        data = json.loads(temps_group[0].read_text(encoding="utf-8"))
        allow = set(data["permissions"]["allow"])
        deny = set(data["permissions"]["deny"])
        assert "mcp(*/*)" not in allow
        assert "mcp(gemini-web-mcp/*)" in allow
        assert "mcp(bilibili-mcp/*)" not in allow
        assert "mcp(gflow/*)" not in allow
        assert {"mcp(bilibili-mcp/*)", "mcp(gflow/*)", "mcp(repomix/*)"}.issubset(deny)
    finally:
        for p in temps_group:
            p.unlink(missing_ok=True)


@pytest.mark.anyio
async def test_extended_bilibili_operations_read_and_write():
    class FakeStore:
        def __init__(self):
            self.receipts = {}

        def claim(self, op, p, key, limits=None):
            if key in self.receipts:
                return False
            self.receipts[key] = {"state": "running", "op": op, "params": p}
            return True

        def complete(self, key, state, result=None, error=""):
            self.receipts[key] = {"state": state, "result": result or {}, "error": error}
            return self.receipts[key]

        def receipt(self, key):
            return self.receipts.get(key)

        def operations(self, limit=10):
            return list(self.receipts.values())[:limit]

    adapter = SimpleNamespace(
        credential=lambda: object(),
        dynamic_list=AsyncMock(return_value={"dynamics": [{"dynamic_id": "123", "text": "hi"}]}),
        dm_sessions=AsyncMock(return_value={"sessions": [{"talker_id": 42, "unread_count": 1}]}),
        video_list_mine=AsyncMock(return_value={"archives": [{"aid": 99}]}),
        delete_comment=AsyncMock(return_value={"oid": 1, "rpid": 2, "deleted": True}),
        delete_dynamic=AsyncMock(return_value={"dynamic_id": "123", "deleted": True}),
        delete_video=AsyncMock(return_value={"aid": 99, "deleted": True}),
        dm_send=AsyncMock(return_value={"receiver_id": 42}),
        send_video_danmaku=AsyncMock(return_value={"bvid": "BV1xx411c7mD", "text": "test"}),
        share_video=AsyncMock(return_value={"bvid": "BV1xx411c7mD", "shared": True}),
    )
    autonomy = SimpleNamespace(
        allow_comments=True,
        allow_likes=True,
        allow_dynamics=True,
        allow_video_uploads=True,
        allow_profile_update=True,
        max_actions_per_hour=50,
        min_write_interval_seconds=0,
        max_comments_per_day=50,
        max_thread_replies=10,
    )
    svc = SimpleNamespace(
        config=SimpleNamespace(enabled=True, allow_publish=True, request_timeout_secs=30, request_timeout_seconds=30, autonomy=autonomy),
        adapter=adapter,
        store=FakeStore(),
    )

    # Reads
    assert (await bilibili_operations.read(svc, "dynamics", {"limit": 5}))["dynamics"][0]["dynamic_id"] == "123"
    assert (await bilibili_operations.read(svc, "dm_sessions", {"limit": 5}))["sessions"][0]["talker_id"] == 42
    assert (await bilibili_operations.read(svc, "my_videos", {"page": 1, "limit": 5}))["archives"][0]["aid"] == 99

    # Writes
    assert (await bilibili_operations.write(svc, "comment_delete", {"oid": 1, "rpid": 2, "request_key": "k1"}))["state"] == "accepted"
    assert (await bilibili_operations.write(svc, "dynamic_delete", {"dynamic_id": "123", "request_key": "k2"}))["state"] == "accepted"
    assert (await bilibili_operations.write(svc, "video_delete", {"aid": 99, "request_key": "k3"}))["state"] == "accepted"
    assert (await bilibili_operations.write(svc, "dm_send", {"receiver_id": 42, "text": "你好", "request_key": "k4"}))["state"] == "accepted"
    assert (await bilibili_operations.write(svc, "video_danmaku", {"bvid": "BV1xx411c7mD", "text": "赞", "request_key": "k5"}))["state"] == "accepted"
    assert (await bilibili_operations.write(svc, "share", {"bvid": "BV1xx411c7mD", "request_key": "k6"}))["state"] == "accepted"

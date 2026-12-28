"""Regression tests for MCP stdio stability and Bilibili bili_ticket handling."""
from __future__ import annotations

from testing_sandbox import bootstrap_test_module
bootstrap_test_module(__name__, __file__)

import asyncio
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from bilibili_adapter import BilibiliAdapter, _patch_bili_ticket, _ticket_cache
from config import AppConfig
from console_tools.broker import ConsoleBroker
import console_tools.server as mcp_server


class McpBroadcastStabilityTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="qq mcp bili ")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.broker = ConsoleBroker(self.root / "console.sqlite3")
        self.cfg_path = self.root / "config.yaml"
        AppConfig.model_validate({
            "bilibili": {"enabled": True, "host": "127.0.0.1", "port": 18799},
        }).save(str(self.cfg_path))
        self.payload = {
            "namespace": "account",
            "scope": "group:1",
            "session_key": "persona:1",
            "main_agent": True,
            "sender_id": "456",
            "is_master": True,
            "generation": 0,
            "is_group": True,
            "broadcast_config_path": str(self.cfg_path),
            "work_permissions": {"access": "all"},
        }

    def context(self, **changes):
        path = self.broker.issue_context({**self.payload, **changes}, self.root / "contexts")
        return path, ConsoleBroker.from_context(path)[1]

    def test_broadcast_runtime_error_returns_tool_error_and_finish_still_works(self):
        context, _token = self.context()
        with patch("broadcast_host.execute", side_effect=RuntimeError("运营接口未完成，请检查依赖、登录状态和本机连接。")):
            failed = mcp_server.handle({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "qqbot_cli",
                    "arguments": {
                        "action": "broadcast",
                        "operation": "notifications",
                        "context_file": context,
                    },
                },
            })
        self.assertTrue(failed["result"]["isError"])
        body = json.loads(failed["result"]["content"][0]["text"])
        self.assertFalse(body["ok"])
        self.assertEqual(body["code"], "SERVICE_ERROR")
        self.assertIn("运营接口未完成", body["error"])

        finished = mcp_server.handle({
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": "qqbot_cli",
                "arguments": {
                    "action": "finish",
                    "context_file": context,
                },
            },
        })
        self.assertFalse(finished["result"]["isError"])
        finish_body = json.loads(finished["result"]["content"][0]["text"])
        self.assertTrue(finish_body["ok"])
        self.assertEqual(finish_body["state"], "finished")

    def test_handle_catches_sqlite_and_unexpected_exceptions_without_crashing(self):
        context, _token = self.context()
        with patch.object(mcp_server, "execute", side_effect=sqlite3.OperationalError("database is locked")):
            db_resp = mcp_server.handle({
                "jsonrpc": "2.0",
                "id": 10,
                "method": "tools/call",
                "params": {
                    "name": "qqbot_cli",
                    "arguments": {"action": "context", "context_file": context},
                },
            })
        self.assertTrue(db_resp["result"]["isError"])
        db_body = json.loads(db_resp["result"]["content"][0]["text"])
        self.assertEqual(db_body["code"], "CONSOLE_DATABASE_ERROR")

        with patch.object(mcp_server, "execute", side_effect=ZeroDivisionError("boom")):
            internal_resp = mcp_server.handle({
                "jsonrpc": "2.0",
                "id": 11,
                "method": "tools/call",
                "params": {
                    "name": "qqbot_cli",
                    "arguments": {"action": "context", "context_file": context},
                },
            })
        self.assertTrue(internal_resp["result"]["isError"])
        internal_body = json.loads(internal_resp["result"]["content"][0]["text"])
        self.assertEqual(internal_body["code"], "CONSOLE_INTERNAL_ERROR")
        self.assertIn("ZeroDivisionError", internal_body["error"])

    def test_stdio_server_isolates_stdout_and_survives_tool_crash(self):
        context, _token = self.context()
        # 1) Real console_tools.server module subprocess with bad broadcast call then ping + help + finish.
        requests_payload = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}}),
            json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {
                "name": "qqbot_cli", "arguments": {"action": "broadcast", "operation": "notifications", "context_file": context, "params": {"limit": "bad"}}}}),
            json.dumps({"jsonrpc": "2.0", "id": 3, "method": "ping"}),
            json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {
                "name": "qqbot_console_help", "arguments": {"command": "broadcast", "operation": "notifications"}}}),
            json.dumps({"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {
                "name": "qqbot_cli", "arguments": {"action": "finish", "context_file": context}}}),
        ]) + "\n"
        proc = subprocess.run(
            [sys.executable, str(Path(mcp_server.__file__))],
            input=requests_payload,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        lines = [line for line in proc.stdout.splitlines() if line.strip()]
        self.assertEqual(len(lines), 5, proc.stdout)
        parsed = [json.loads(line) for line in lines]
        self.assertEqual([item["id"] for item in parsed], [1, 2, 3, 4, 5])
        self.assertTrue(parsed[1]["result"]["isError"])
        self.assertEqual(parsed[2]["result"], {})
        self.assertFalse(parsed[3]["result"]["isError"])
        self.assertFalse(parsed[4]["result"]["isError"])
        self.assertEqual(json.loads(parsed[4]["result"]["content"][0]["text"])["state"], "finished")

        # 2) Stray print() inside execute + RuntimeError must not pollute MCP stdout or terminate loop.
        wrapper = (
            "import console_tools.server as s\n"
            "orig = s.execute\n"
            "def noisy(action, *a, **kw):\n"
            "  if action == 'context': print('STRAY_STDOUT_NOISE'); raise RuntimeError('broadcast down')\n"
            "  return orig(action, *a, **kw)\n"
            "s.execute = noisy\n"
            "s.main()\n"
        )
        noisy_payload = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 10, "method": "initialize", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "id": 11, "method": "tools/call", "params": {
                "name": "qqbot_cli", "arguments": {"action": "context", "context_file": context}}}),
            json.dumps({"jsonrpc": "2.0", "id": 12, "method": "ping"}),
        ]) + "\n"
        noisy_proc = subprocess.run(
            [sys.executable, "-c", wrapper],
            input=noisy_payload,
            text=True,
            encoding="utf-8",
            capture_output=True,
            timeout=20,
        )
        self.assertEqual(noisy_proc.returncode, 0, noisy_proc.stderr)
        self.assertIn("STRAY_STDOUT_NOISE", noisy_proc.stderr)
        self.assertNotIn("STRAY_STDOUT_NOISE", noisy_proc.stdout)
        noisy_lines = [json.loads(line) for line in noisy_proc.stdout.splitlines() if line.strip()]
        self.assertEqual([item["id"] for item in noisy_lines], [10, 11, 12])
        self.assertTrue(noisy_lines[1]["result"]["isError"])
        self.assertEqual(json.loads(noisy_lines[1]["result"]["content"][0]["text"])["code"], "SERVICE_ERROR")
        self.assertEqual(noisy_lines[2]["result"], {})

    def test_bili_ticket_patch_sends_csrf_and_handles_missing_data_gracefully(self):
        from bilibili_api.utils import network
        _patch_bili_ticket()
        _ticket_cache["value"] = ""
        _ticket_cache["expires"] = 0.0

        seen = []

        class FakeClient:
            def __init__(self, payloads):
                self.payloads = list(payloads)

            async def request(self, **kwargs):
                seen.append(kwargs)
                body = self.payloads.pop(0)
                return SimpleNamespace(json=lambda: body)

        cred = network.Credential(sessdata="fake-sess", bili_jct="fake-csrf")

        with patch.object(network, "get_client", return_value=FakeClient([
            {"code": 0, "data": {"ticket": "ticket-ok"}},
        ])):
            ticket = asyncio.run(network._get_bili_ticket(cred))
        self.assertEqual(ticket, "ticket-ok")
        self.assertEqual(seen[0]["params"]["csrf"], "fake-csrf")

        _ticket_cache["value"] = ""
        _ticket_cache["expires"] = 0.0
        seen.clear()
        with patch.object(network, "get_client", return_value=FakeClient([
            {"code": -111, "message": "-111"},
            {"code": -111, "message": "-111"},
        ])):
            val, exp = asyncio.run(network.get_bili_ticket(cred))
        self.assertEqual((val, exp), ("", "0"))
        self.assertEqual(seen[0]["params"]["csrf"], "fake-csrf")
        self.assertEqual(seen[1]["params"]["csrf"], "")

    def test_adapter_read_methods_handle_none_lists(self):
        cred_file = self.root / "bili.json"
        cred_file.write_text(json.dumps({"sessdata": "s", "bili_jct": "j"}), encoding="utf-8")
        adapter = BilibiliAdapter(cred_file)
        with patch.object(adapter, "fresh_credential", AsyncMock(return_value=object())), \
             patch("bilibili_api.session.get_replies", AsyncMock(return_value={"items": None})), \
             patch("bilibili_api.session.get_at", AsyncMock(return_value=None)), \
             patch("bilibili_api.homepage.get_videos", AsyncMock(return_value={"item": None})), \
             patch("bilibili_api.search.search_by_type", AsyncMock(return_value={"result": None})):
            notif = asyncio.run(adapter.notifications(limit=5))
            feed = asyncio.run(adapter.feed(limit=5))
            searched = asyncio.run(adapter.search("test", limit=5))
        self.assertEqual(notif, {"replies": [], "mentions": []})
        self.assertEqual(feed, {"videos": [], "source": "recommendations"})
        self.assertEqual(searched, {"videos": [], "page": 1, "total": 0})


if __name__ == "__main__":
    unittest.main()

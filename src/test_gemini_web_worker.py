# -*- coding: utf-8 -*-
"""Tests for the ported gemini-web-worker (gemini-web-mcp) integration in QQBot v6."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from config import AppConfig
from gemini_web_worker_config import GeminiWebWorkerConfig
from model_backend import create_ai_client
from model_routing import RouteDecision, resolve_backend_model
from plugin_system import PluginContext, PluginEvent
from plugins import BUILTIN_PLUGIN_CLASSES
from plugins.web_worker_plugin import WebWorkerPlugin
from providers.gemini_web_worker import (
    GeminiWebWorkerBridge,
    GeminiWebWorkerClient,
    validate_subtask_dag,
)


def _start_mock_bridge(token: str = "test-bridge-tok"):
    records = []
    convs = {}

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):
            return

        def _send(self, code: int, obj: dict):
            raw = json.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def _auth(self) -> bool:
            return self.headers.get("X-Bridge-Token") == token

        def _body(self) -> dict:
            length = int(self.headers.get("Content-Length") or "0")
            return json.loads(self.rfile.read(length).decode("utf-8")) if length > 0 else {}

        def do_GET(self):
            if not self._auth():
                return self._send(401, {"ok": False, "error": "unauthorized"})
            if self.path == "/api/health":
                return self._send(
                    200,
                    {
                        "ok": True,
                        "data": {
                            "daemon_running": True,
                            "bridge_url": f"http://127.0.0.1:{self.server.server_port}",
                            "logged_in": True,
                            "live_slots_used": 1,
                            "max_concurrency": 3,
                            "kept_conversations": len(convs),
                            "deleted_conversations": sum(1 for r in records if r[0] == "/api/delete"),
                            "drive_available": True,
                        },
                    },
                )
            if self.path.startswith("/api/conversations"):
                return self._send(200, {"ok": True, "data": list(convs.values())})
            return self._send(404, {"ok": False, "error": "not found"})

        def do_POST(self):
            if not self._auth():
                return self._send(401, {"ok": False, "error": "unauthorized"})
            body = self._body()
            records.append((self.path, body))
            if self.path == "/api/subtasks":
                cid = "conv-1"
                rec = {
                    "conv_id": cid,
                    "title": body.get("title") or "t",
                    "state": "kept_active" if body.get("keep_context") else "deleted",
                    "keep_context": bool(body.get("keep_context")),
                    "latest_response": f"reply:{body.get('prompt', '')}",
                }
                convs[cid] = rec
                return self._send(200, {"ok": True, "data": rec})
            if self.path == "/api/followup":
                cid = body["conv_id"]
                rec = {
                    "conv_id": cid,
                    "state": "kept_active",
                    "keep_context": True,
                    "latest_response": f"followup:{body.get('prompt', '')}",
                }
                convs[cid] = rec
                return self._send(200, {"ok": True, "data": rec})
            if self.path == "/api/policy":
                cid = body["conv_id"]
                convs.setdefault(cid, {"conv_id": cid})["keep_context"] = bool(body["keep_context"])
                return self._send(200, {"ok": True, "data": convs[cid]})
            if self.path == "/api/delete":
                convs.pop(body["conv_id"], None)
                return self._send(200, {"ok": True, "data": {"deleted": True}})
            if self.path == "/api/drive/collect":
                return self._send(
                    200,
                    {
                        "ok": True,
                        "data": {"name": "report.md", "size_bytes": 123, "local_path": "out/report.md"},
                        "preview": "summary text",
                    },
                )
            return self._send(404, {"ok": False, "error": "not found"})

    srv = HTTPServer(("127.0.0.1", 0), Handler)
    thr = threading.Thread(target=srv.serve_forever, daemon=True)
    thr.start()
    return srv, thr, records


def test_dag_validation_orders_and_rejects_cycles():
    order = validate_subtask_dag([
        {"subtask_id": "b", "prompt": "step b", "depends_on": ["a"]},
        {"subtask_id": "a", "prompt": "step a"},
    ])
    assert order == ["a", "b"]
    with pytest.raises(ValueError, match="循环依赖"):
        validate_subtask_dag([
            {"subtask_id": "a", "prompt": "x", "depends_on": ["b"]},
            {"subtask_id": "b", "prompt": "y", "depends_on": ["a"]},
        ])
    with pytest.raises(ValueError, match="不存在"):
        validate_subtask_dag([{"subtask_id": "a", "prompt": "x", "depends_on": ["ghost"]}])


def test_config_factory_and_routing_support_gemini_web_worker(tmp_path: Path):
    cfg = AppConfig()
    cfg.model_backend.backend = "gemini_web_worker"
    client = create_ai_client(cfg, sessions_file=str(tmp_path / "sessions.json"))
    assert isinstance(client, GeminiWebWorkerClient)
    assert client.sessions_file.name == "sessions_webworker.json"

    mode_fast, _ = resolve_backend_model("gemini_web_worker", RouteDecision("simple", "flash_lite", "low", "", "t", False), cfg)
    mode_pro, _ = resolve_backend_model("gemini_web_worker", RouteDecision("esc", "pro", "high", "", "t", True), cfg)
    assert mode_fast == "fast"
    assert mode_pro == "pro"
    assert WebWorkerPlugin in BUILTIN_PLUGIN_CLASSES


def test_bridge_client_and_plugin_roundtrip_with_remote_cleanup(tmp_path: Path):
    srv, thr, records = _start_mock_bridge("tok-123")
    try:
        (tmp_path / "daemon.json").write_text(
            json.dumps({
                "pid": os.getpid(),
                "host": "127.0.0.1",
                "port": srv.server_port,
                "token": "tok-123",
            }),
            encoding="utf-8",
        )
        cfg = GeminiWebWorkerConfig(data_dir=str(tmp_path), auto_start_daemon=False)

        async def _run_client():
            client = GeminiWebWorkerClient(cfg, sessions_file=str(tmp_path / "s.json"))
            ok, msg = await client.probe()
            assert ok and "在线且已登录" in msg
            r1 = await client.chat("group:1", "你好")
            assert "reply:" in r1
            r2 = await client.chat("group:1", "继续")
            assert r2 == "followup:继续"
            client.reset_session("group:1")
            await asyncio.sleep(0.15)
            await client.aclose()

        asyncio.run(_run_client())
        paths = [p for p, _ in records]
        assert "/api/subtasks" in paths
        assert "/api/followup" in paths
        assert "/api/delete" in paths

        plugin = WebWorkerPlugin()
        ctx = PluginContext(data_dir=tmp_path, db_path=tmp_path / "r.db")
        plugin.on_load(ctx, cfg.model_dump())

        member_ev = PluginEvent(scope="group:1", user_id="u1", is_group=True, is_master=False, sender_role="member")
        denied = plugin.on_command("worker", "ask hello", member_ev)
        assert denied is not None and "权限" in denied.reply_text

        status_resp = plugin.on_command("worker", "status", member_ev)
        assert status_resp is not None and "在线" in status_resp.reply_text

        admin_ev = PluginEvent(scope="group:1", user_id="u0", is_group=True, is_master=True, sender_role="owner")
        ask_resp = plugin.on_command("worker", "ask --mode agent --drive force 写个方案", admin_ev)
        assert ask_resp is not None and "已回收/自动清理" in ask_resp.reply_text
        drive_resp = plugin.on_command("worker", "drive GWM-test1", admin_ev)
        assert drive_resp is not None and "report.md" in drive_resp.reply_text
    finally:
        srv.shutdown()
        srv.server_close()
        thr.join(timeout=2)

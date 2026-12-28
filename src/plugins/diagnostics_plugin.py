# -*- coding: utf-8 -*-
"""Built-in Plugin: Low-latency runtime ping & diagnostics (`/ping`, `/diag`)."""
from __future__ import annotations

import time
from typing import Any, Dict, Optional

from plugin_system import BasePlugin, PluginEvent, PluginManifest, PluginResponse


class DiagnosticsPlugin(BasePlugin):
    manifest = PluginManifest(
        plugin_id="runtime_diagnostics",
        name="运行态低延迟诊断",
        version="1.0.0",
        author="QQBot Team",
        description="提供 /ping 与 /diag 轻量级响应延迟和插件健康检查。",
        commands=["ping", "diag"],
        permissions=["memory"],
        default_enabled=True,
        builtin=True,
    )

    def _snapshot(self, event: Optional[PluginEvent] = None) -> Dict[str, Any]:
        t0 = time.perf_counter()
        mem_stats: Dict[str, Any] = {}
        try:
            if self.ctx and self.ctx.memory_v2 is not None:
                mem_stats = self.ctx.memory_v2.overview_stats()
        except Exception:
            mem_stats = {}
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return {
            "ok": True,
            "elapsed_ms": elapsed_ms,
            "namespace": event.namespace if event else (self.ctx.namespace if self.ctx else "default"),
            "scope": event.scope if event else "",
            "memory_entries": mem_stats.get("active_entries", 0) if isinstance(mem_stats, dict) else 0,
        }

    def get_tools(self) -> Dict[str, Dict[str, Any]]:
        return {
            "diagnostics_snapshot": {
                "description": "返回当前运行态轻量级延迟与记忆概况",
                "handler": lambda **_: self._snapshot(),
            }
        }

    def on_command(self, cmd: str, args: str, event: PluginEvent) -> Optional[PluginResponse]:
        if cmd == "ping":
            snap = self._snapshot(event)
            return PluginResponse(True, f"pong ({snap['elapsed_ms']} ms)", True)
        if cmd == "diag":
            snap = self._snapshot(event)
            return PluginResponse(
                True,
                f"QQBot 诊断：响应 {snap['elapsed_ms']} ms | 命名空间 {snap['namespace']} | 活跃记忆 {snap['memory_entries']} 条",
                True,
            )
        return None

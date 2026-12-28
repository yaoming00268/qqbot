# -*- coding: utf-8 -*-
"""QQBot v2.1 Built-in Plugin: Interest Radar & Parallel-Life Thought Bridge (interest_radar_plugin.py).

Commands:
- /radar add <关键词/主题>
- /radar list
- /radar remove <关键词>
- /radar push <关键词> | <见闻摘要>  (bridges discovered item into InnerStateStore.thought_queue!)
"""
from __future__ import annotations

from contextlib import closing
import re
import sqlite3
import time
from typing import Any, Dict, List, Optional

from plugin_system import BasePlugin, PluginContext, PluginEvent, PluginManifest, PluginResponse


class InterestRadarPlugin(BasePlugin):
    manifest = PluginManifest(
        plugin_id="interest_radar",
        name="兴趣雷达与见闻渗入",
        version="2.1.0",
        description="订阅群聊或角色关注的主题关键词，将外部见闻转化为自然念头写入 InnerState thought_queue。",
        commands=["radar"],
        permissions=["storage", "inner_state_write"],
        default_enabled=True,
        builtin=True,
    )

    def on_load(self, ctx: PluginContext, settings: Optional[Dict[str, Any]] = None) -> None:
        super().on_load(ctx, settings)
        self._db_path = ctx.plugin_data_dir("interest_radar") / "radar.sqlite3"
        with closing(self._connect()) as db:
            with db:
                db.execute(
                    """
                    CREATE TABLE IF NOT EXISTS plugin_radar_topics (
                        scope TEXT NOT NULL,
                        topic TEXT NOT NULL,
                        added_by TEXT NOT NULL DEFAULT '',
                        created_at REAL NOT NULL,
                        PRIMARY KEY (scope, topic)
                    )
                    """
                )

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self._db_path), timeout=10)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        return con

    def on_command(self, cmd: str, args: str, event: PluginEvent) -> Optional[PluginResponse]:
        if cmd != "radar":
            return None
        parts = args.split(None, 1)
        sub = parts[0].lower() if parts else "list"
        body = parts[1].strip() if len(parts) > 1 else ""
        now = event.timestamp or time.time()

        if sub == "add":
            if not body:
                return PluginResponse(True, "用法：/radar add <关键词或话题>", True)
            topic = body[:40]
            with closing(self._connect()) as db:
                with db:
                    db.execute(
                        "INSERT OR REPLACE INTO plugin_radar_topics(scope, topic, added_by, created_at) VALUES (?, ?, ?, ?)",
                        (event.scope, topic, event.sender_name or event.user_id, now),
                    )
            return PluginResponse(True, f"📡 已加入兴趣雷达：「{topic}」，后续遇到相关见闻会自动攒进念头队列。", True)

        if sub in ("remove", "del"):
            if not body:
                return PluginResponse(True, "用法：/radar remove <关键词>", True)
            with closing(self._connect()) as db:
                with db:
                    cur = db.execute("DELETE FROM plugin_radar_topics WHERE scope=? AND topic=?", (event.scope, body[:40]))
            if cur.rowcount:
                return PluginResponse(True, f"已从兴趣雷达移除：「{body[:40]}」。", True)
            return PluginResponse(True, f"雷达里没有「{body[:40]}」。", True)

        if sub == "push":
            segs = [s.strip() for s in re.split(r"[|｜]", body, maxsplit=1) if s.strip()]
            if len(segs) < 2:
                return PluginResponse(True, "用法：/radar push <话题标签> | <见闻摘要>", True)
            tag, summary = segs[0][:32], segs[1][:140]
            if self.ctx and self.ctx.inner_state is not None:
                th = self.ctx.inner_state.enqueue_thought(
                    event.namespace,
                    event.scope,
                    summary,
                    hook_tags=[tag],
                    source_ref=f"radar:{tag}",
                    urgency=0.68,
                    ttl_hours=48.0,
                    now=now,
                )
                return PluginResponse(True, f"📡 已将「{tag}」见闻转入自然分享队列（{th['thought_id']}），群里聊到相关词时会顺嘴提起。", True)
            return PluginResponse(True, "内部状态引擎未就绪，暂无法入队。", True)

        # list
        with closing(self._connect()) as db:
            rows = db.execute(
                "SELECT topic, added_by FROM plugin_radar_topics WHERE scope=? ORDER BY created_at DESC LIMIT 20",
                (event.scope,),
            ).fetchall()
        if not rows:
            return PluginResponse(True, "当前兴趣雷达为空，试试 `/radar add 推理番`。", True)
        lines = ["【兴趣雷达关注列表】"] + [f"- {r['topic']}" for r in rows]
        return PluginResponse(True, "\n".join(lines), True)

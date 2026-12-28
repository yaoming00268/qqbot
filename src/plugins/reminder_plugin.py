# -*- coding: utf-8 -*-
"""QQBot v2.1 Built-in Plugin: Reminder & Countdown (reminder_plugin.py).

Commands:
- /remind <10m|2h|1d|YYYY-MM-DD HH:MM> <内容>
- /reminders
- /delremind <id>
- /countdown <事件名> <YYYY-MM-DD>
"""
from __future__ import annotations

from contextlib import closing
from datetime import datetime, timedelta
import re
import sqlite3
import time
from typing import Any, Dict, List, Optional

from plugin_system import BasePlugin, PluginContext, PluginEvent, PluginManifest, PluginResponse


_REL_TIME_RE = re.compile(r"^(\d+)\s*(s|sec|秒|m|min|分|分钟|h|hr|小时|d|day|天)$", re.I)


def _parse_due_time(token: str, now: float) -> Optional[float]:
    raw = str(token or "").strip()
    m = _REL_TIME_RE.match(raw)
    if m:
        amount = int(m.group(1))
        unit = m.group(2).lower()
        mult = 1
        if unit in ("m", "min", "分", "分钟"):
            mult = 60
        elif unit in ("h", "hr", "小时"):
            mult = 3600
        elif unit in ("d", "day", "天"):
            mult = 86400
        return now + amount * mult
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d", "%H:%M"):
        try:
            dt = datetime.strptime(raw, fmt)
            if fmt == "%H:%M":
                cur = datetime.fromtimestamp(now)
                dt = cur.replace(hour=dt.hour, minute=dt.minute, second=0, microsecond=0)
                if dt.timestamp() <= now:
                    dt += timedelta(days=1)
            return dt.timestamp()
        except ValueError:
            continue
    return None


class ReminderPlugin(BasePlugin):
    manifest = PluginManifest(
        plugin_id="reminder",
        name="日程提醒与倒计时",
        version="2.1.0",
        description="支持自然时间提醒、重要日期倒计时，并将里程碑同步至四维记忆库。",
        commands=["remind", "reminders", "delremind", "countdown"],
        permissions=["storage", "memory_write", "idle_tick"],
        default_enabled=True,
        builtin=True,
    )

    def on_load(self, ctx: PluginContext, settings: Optional[Dict[str, Any]] = None) -> None:
        super().on_load(ctx, settings)
        self._db_path = ctx.plugin_data_dir("reminder") / "reminders.sqlite3"
        with closing(self._connect()) as db:
            with db:
                db.execute(
                    """
                    CREATE TABLE IF NOT EXISTS plugin_reminders (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        scope TEXT NOT NULL,
                        user_id TEXT NOT NULL,
                        sender_name TEXT NOT NULL DEFAULT '',
                        content TEXT NOT NULL,
                        due_at REAL NOT NULL,
                        status TEXT NOT NULL DEFAULT 'pending',
                        created_at REAL NOT NULL
                    )
                    """
                )

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self._db_path), timeout=10)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        return con

    def on_command(self, cmd: str, args: str, event: PluginEvent) -> Optional[PluginResponse]:
        now = event.timestamp or time.time()
        if cmd == "remind":
            parts = args.split(None, 1)
            if len(parts) < 2:
                return PluginResponse(True, "用法：/remind <时间(如15m/2h/21:30)> <提醒内容>", True)
            due = _parse_due_time(parts[0], now)
            content = parts[1].strip()
            if due is None:
                # Try two-token datetime: YYYY-MM-DD HH:MM <content>
                parts3 = args.split(None, 2)
                if len(parts3) == 3:
                    due = _parse_due_time(f"{parts3[0]} {parts3[1]}", now)
                    content = parts3[2].strip()
            if due is None or not content:
                return PluginResponse(True, "没看懂时间格式，试试 `/remind 30m 喝水` 或 `/remind 22:00 写周报`。", True)
            with closing(self._connect()) as db:
                with db:
                    cur = db.execute(
                        "INSERT INTO plugin_reminders(scope, user_id, sender_name, content, due_at, status, created_at) VALUES (?, ?, ?, ?, ?, 'pending', ?)",
                        (event.scope, event.user_id, event.sender_name, content[:200], due, now),
                    )
                    rid = cur.lastrowid
            due_str = datetime.fromtimestamp(due).strftime("%Y-%m-%d %H:%M")
            if self.ctx and self.ctx.memory_v2 is not None:
                try:
                    self.ctx.memory_v2.remember(
                        event.namespace,
                        event.scope,
                        f"{event.sender_name or event.user_id} 设定了提醒：{content}（{due_str}）",
                        memory_type="commitment",
                        entity_key=event.user_id or event.sender_name,
                        tags=["提醒", "日程"],
                        importance=0.72,
                        source_ref=f"plugin:reminder:{rid}",
                        now=now,
                    )
                except Exception as exc:
                    logger.debug("MemoryV2 reminder remember skipped: %s", exc)
            return PluginResponse(True, f"记下了（#{rid}）：{due_str} 提醒你「{content}」。", True)

        if cmd == "reminders":
            with closing(self._connect()) as db:
                rows = db.execute(
                    "SELECT * FROM plugin_reminders WHERE scope=? AND status='pending' ORDER BY due_at ASC LIMIT 15",
                    (event.scope,),
                ).fetchall()
            if not rows:
                return PluginResponse(True, "当前还没有待触发的提醒。", True)
            lines = ["【待办提醒】"]
            for r in rows:
                tstr = datetime.fromtimestamp(float(r["due_at"])).strftime("%m-%d %H:%M")
                lines.append(f"#{r['id']} [{tstr}] {r['content']}")
            return PluginResponse(True, "\n".join(lines), True)

        if cmd == "delremind":
            if not args.strip().isdigit():
                return PluginResponse(True, "用法：/delremind <编号>", True)
            rid = int(args.strip())
            with closing(self._connect()) as db:
                with db:
                    cur = db.execute(
                        "UPDATE plugin_reminders SET status='cancelled' WHERE id=? AND scope=? AND status='pending'",
                        (rid, event.scope),
                    )
            if cur.rowcount:
                return PluginResponse(True, f"已取消提醒 #{rid}。", True)
            return PluginResponse(True, f"没找到待触发的提醒 #{rid}。", True)

        if cmd == "countdown":
            parts = args.rsplit(None, 1)
            if len(parts) != 2:
                return PluginResponse(True, "用法：/countdown <事件名> <YYYY-MM-DD>", True)
            title, date_s = parts[0].strip(), parts[1].strip()
            try:
                target = datetime.strptime(date_s, "%Y-%m-%d").date()
            except ValueError:
                return PluginResponse(True, "日期请使用 YYYY-MM-DD 格式，例如 `/countdown 放假 2027-01-01`。", True)
            today = datetime.fromtimestamp(now).date()
            delta = (target - today).days
            if delta > 0:
                msg = f"距离「{title}」（{date_s}）还有 {delta} 天。"
            elif delta == 0:
                msg = f"就是今天！「{title}」到了！"
            else:
                msg = f"「{title}」（{date_s}）已经过去 {-delta} 天了。"
            if self.ctx and self.ctx.memory_v2 is not None:
                try:
                    self.ctx.memory_v2.remember(
                        event.namespace,
                        event.scope,
                        f"重要日期：{title} 在 {date_s}",
                        memory_type="milestone",
                        entity_key=title,
                        attr_key="target_date",
                        tags=["倒计时", title],
                        importance=0.80,
                        source_ref="plugin:reminder:countdown",
                        now=now,
                    )
                except Exception as exc:
                    logger.debug("MemoryV2 countdown remember skipped: %s", exc)
            return PluginResponse(True, msg, True)

        return None

    def on_idle_tick(self, now: float) -> List[Dict[str, Any]]:
        due_items: List[Dict[str, Any]] = []
        with closing(self._connect()) as db:
            with db:
                rows = db.execute(
                    "SELECT * FROM plugin_reminders WHERE status='pending' AND due_at<=? ORDER BY due_at ASC LIMIT 10",
                    (now,),
                ).fetchall()
                for r in rows:
                    db.execute("UPDATE plugin_reminders SET status='fired' WHERE id=?", (r["id"],))
                    who = f"@{r['sender_name']} " if r["sender_name"] else ""
                    due_items.append({
                        "scope": r["scope"],
                        "user_id": r["user_id"],
                        "text": f"⏰ {who}到点啦：{r['content']}",
                        "reminder_id": r["id"],
                    })
        return due_items

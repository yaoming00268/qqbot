# -*- coding: utf-8 -*-
"""QQBot v2.1 Built-in Plugin: Group Quotes & Daily Digest (group_digest_plugin.py).

Commands:
- /quote add <金句内容>
- /quote random
- /quote list
- /digest
"""
from __future__ import annotations

from collections import Counter
from contextlib import closing
import random
import re
import sqlite3
import time
from typing import Any, Dict, List, Optional

from plugin_system import BasePlugin, PluginContext, PluginEvent, PluginManifest, PluginResponse


_WORD_RE = re.compile(r"[a-zA-Z0-9_]{3,20}|[\u4e00-\u9fff]{2,6}")
_STOPWORDS = frozenset({"什么", "这个", "那个", "怎么", "不是", "可以", "就是", "一下", "哈哈", "哈哈哈", "真的", "感觉", "现在", "今天"})


class GroupDigestPlugin(BasePlugin):
    manifest = PluginManifest(
        plugin_id="group_digest",
        name="群聊金句与话题小结",
        version="2.1.0",
        description="自动记录群聊活跃话题，支持收藏/随机抽选群友金句并一键生成群聊小结。",
        commands=["quote", "digest"],
        permissions=["storage", "memory_write", "message_observe"],
        default_enabled=True,
        builtin=True,
    )

    def on_load(self, ctx: PluginContext, settings: Optional[Dict[str, Any]] = None) -> None:
        super().on_load(ctx, settings)
        self._db_path = ctx.plugin_data_dir("group_digest") / "digest.sqlite3"
        with closing(self._connect()) as db:
            with db:
                db.execute(
                    """
                    CREATE TABLE IF NOT EXISTS plugin_quotes (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        scope TEXT NOT NULL,
                        author TEXT NOT NULL,
                        content TEXT NOT NULL,
                        created_at REAL NOT NULL
                    )
                    """
                )
                db.execute(
                    """
                    CREATE TABLE IF NOT EXISTS plugin_chatter_log (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        scope TEXT NOT NULL,
                        sender TEXT NOT NULL,
                        content TEXT NOT NULL,
                        created_at REAL NOT NULL
                    )
                    """
                )

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self._db_path), timeout=10)
        con.row_factory = sqlite3.Row
        con.execute("PRAGMA journal_mode=WAL")
        return con

    def on_message(self, event: PluginEvent) -> Optional[PluginResponse]:
        txt = str(event.text or "").strip()
        if not txt or txt.startswith(("/", "!", "！")):
            return None
        with closing(self._connect()) as db:
            with db:
                db.execute(
                    "INSERT INTO plugin_chatter_log(scope, sender, content, created_at) VALUES (?, ?, ?, ?)",
                    (event.scope, event.sender_name or event.user_id or "群友", txt[:300], event.timestamp or time.time()),
                )
        return None

    def on_command(self, cmd: str, args: str, event: PluginEvent) -> Optional[PluginResponse]:
        now = event.timestamp or time.time()
        if cmd == "quote":
            parts = args.split(None, 1)
            sub = parts[0].lower() if parts else "random"
            body = parts[1].strip() if len(parts) > 1 else ""
            if sub == "add":
                if not body:
                    return PluginResponse(True, "用法：/quote add <金句内容>", True)
                author = event.sender_name or event.user_id or "群友"
                with closing(self._connect()) as db:
                    with db:
                        cur = db.execute(
                            "INSERT INTO plugin_quotes(scope, author, content, created_at) VALUES (?, ?, ?, ?)",
                            (event.scope, author, body[:240], now),
                        )
                        qid = cur.lastrowid
                if self.ctx and self.ctx.memory_v2 is not None:
                    try:
                        self.ctx.memory_v2.remember(
                            event.namespace,
                            event.scope,
                            f"群金句（{author}）：{body[:180]}",
                            memory_type="inside_joke",
                            entity_key=author,
                            tags=["金句", "群梗"],
                            importance=0.75,
                            source_ref=f"plugin:group_digest:quote:{qid}",
                            now=now,
                        )
                    except Exception as exc:
                        logger.debug("MemoryV2 quote remember skipped: %s", exc)
                return PluginResponse(True, f"已收录群金句 #{qid}：「{body[:120]}」", True)

            if sub == "list":
                with closing(self._connect()) as db:
                    rows = db.execute(
                        "SELECT id, author, content FROM plugin_quotes WHERE scope=? ORDER BY id DESC LIMIT 10",
                        (event.scope,),
                    ).fetchall()
                if not rows:
                    return PluginResponse(True, "本群还没收录过金句，试试 `/quote add ...`。", True)
                lines = ["【本群金句录】"] + [f"#{r['id']} {r['author']}：{r['content']}" for r in rows]
                return PluginResponse(True, "\n".join(lines), True)

            with closing(self._connect()) as db:
                rows = db.execute("SELECT id, author, content FROM plugin_quotes WHERE scope=?", (event.scope,)).fetchall()
            if not rows:
                return PluginResponse(True, "金句库还是空的，先用 `/quote add <内容>` 存一条吧。", True)
            pick = random.choice(rows)
            return PluginResponse(True, f"🎲 群金句 #{pick['id']}（{pick['author']}）：「{pick['content']}」", True)

        if cmd == "digest":
            since = now - 86400.0
            with closing(self._connect()) as db:
                rows = db.execute(
                    "SELECT sender, content FROM plugin_chatter_log WHERE scope=? AND created_at>=? ORDER BY id DESC LIMIT 200",
                    (event.scope, since),
                ).fetchall()
                q_cnt = db.execute("SELECT COUNT(*) AS c FROM plugin_quotes WHERE scope=?", (event.scope,)).fetchone()["c"]
            if not rows:
                return PluginResponse(True, "近 24 小时暂无足够的群聊记录可生成小结。", True)
            speakers = Counter(str(r["sender"]) for r in rows)
            words = Counter()
            for r in rows:
                for tok in _WORD_RE.findall(str(r["content"])):
                    if tok not in _STOPWORDS:
                        words[tok] += 1
            top_speakers = "、".join(f"{k}({v}条)" for k, v in speakers.most_common(3))
            top_words = "、".join(k for k, _ in words.most_common(6)) or "日常闲聊"
            msg = (
                f"【近 24h 群聊小结】共记录 {len(rows)} 条发言\n"
                f"- 活跃水友：{top_speakers}\n"
                f"- 高频关键词：{top_words}\n"
                f"- 已收录金句：{q_cnt} 条"
            )
            return PluginResponse(True, msg, True)

        return None

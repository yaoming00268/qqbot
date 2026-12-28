# -*- coding: utf-8 -*-
"""QQBot v2.2 Group Operations Engine (group_ops.py).

Tracks group activity heat, daily check-ins & streaks, 7-day trends, newcomer
welcomes, safe repeat-chain detection, and automated daily operations reports
stored in the unified `identity.sqlite3` database.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from datetime import datetime, timedelta
import json
import logging
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any, Dict, List, Optional
import weakref

logger = logging.getLogger("GroupOps")


_OPS_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS ops_member_activity (
        namespace TEXT NOT NULL,
        scope TEXT NOT NULL,
        user_id TEXT NOT NULL,
        sender_name TEXT NOT NULL DEFAULT '',
        msg_count INTEGER NOT NULL DEFAULT 0,
        active_days INTEGER NOT NULL DEFAULT 0,
        streak_days INTEGER NOT NULL DEFAULT 0,
        total_checkins INTEGER NOT NULL DEFAULT 0,
        last_checkin_date TEXT NOT NULL DEFAULT '',
        last_active_date TEXT NOT NULL DEFAULT '',
        last_active_at REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (namespace, scope, user_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ops_daily_activity (
        namespace TEXT NOT NULL,
        scope TEXT NOT NULL,
        day_str TEXT NOT NULL,
        msg_count INTEGER NOT NULL DEFAULT 0,
        unique_users_json TEXT NOT NULL DEFAULT '[]',
        PRIMARY KEY (namespace, scope, day_str)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ops_daily_users (
        namespace TEXT NOT NULL,
        scope TEXT NOT NULL,
        day_str TEXT NOT NULL,
        user_id TEXT NOT NULL,
        PRIMARY KEY (namespace, scope, day_str, user_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ops_welcome_log (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        namespace TEXT NOT NULL,
        scope TEXT NOT NULL,
        user_id TEXT NOT NULL,
        user_name TEXT NOT NULL DEFAULT '',
        message_sent TEXT NOT NULL,
        created_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ops_group_settings (
        namespace TEXT NOT NULL,
        scope TEXT NOT NULL,
        welcome_enabled INTEGER NOT NULL DEFAULT 1,
        welcome_template TEXT NOT NULL DEFAULT '',
        repeat_chain_enabled INTEGER NOT NULL DEFAULT 0,
        repeat_threshold INTEGER NOT NULL DEFAULT 3,
        updated_at REAL NOT NULL,
        PRIMARY KEY (namespace, scope)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS ops_daily_reports (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        namespace TEXT NOT NULL,
        scope TEXT NOT NULL,
        day_str TEXT NOT NULL,
        report_text TEXT NOT NULL,
        metrics_json TEXT NOT NULL DEFAULT '{}',
        created_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_ops_member_heat ON ops_member_activity(namespace, scope, msg_count DESC)",
    "CREATE INDEX IF NOT EXISTS idx_ops_daily_day ON ops_daily_activity(namespace, scope, day_str DESC)",
    "CREATE INDEX IF NOT EXISTS idx_ops_daily_users_day ON ops_daily_users(namespace, day_str, scope)",
)


def _day_str(ts: Optional[float] = None) -> str:
    dt = datetime.fromtimestamp(time.time() if ts is None else float(ts))
    return dt.strftime("%Y-%m-%d")


def _yesterday_str(ts: Optional[float] = None) -> str:
    dt = datetime.fromtimestamp(time.time() if ts is None else float(ts)) - timedelta(days=1)
    return dt.strftime("%Y-%m-%d")


def _close_sqlite_quietly(conn: sqlite3.Connection) -> None:
    try:
        conn.close()
    except Exception:
        logger.debug("Finalizer sqlite close failed", exc_info=True)


class GroupOpsStore:
    """SQLite WAL group operations store for activity, check-ins, welcomes, and reports."""

    def __init__(self, db_path: str | Path, *, conn: Optional[sqlite3.Connection] = None, read_only: bool = False) -> None:
        self.path = Path(db_path)
        self._external_conn = conn
        self._read_only = bool(read_only)
        self._conn: Optional[sqlite3.Connection] = None
        self._db_lock = threading.RLock()
        self._repeat_lock = threading.Lock()
        self._repeat_state: Dict[str, Dict[str, Any]] = {}
        self._finalizer = None
        if not self._read_only:
            if self._external_conn is None:
                self.path.parent.mkdir(parents=True, exist_ok=True)
                self._conn = self._connect()
                self._finalizer = weakref.finalize(self, _close_sqlite_quietly, self._conn)
            self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.path), timeout=10, check_same_thread=False)
        try:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA busy_timeout=10000")
            con.execute("PRAGMA journal_mode=WAL")
            return con
        except Exception:
            con.close()
            raise

    def __enter__(self) -> "GroupOpsStore":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()

    def close(self) -> None:
        with self._db_lock:
            finalizer = getattr(self, "_finalizer", None)
            if finalizer is not None:
                finalizer.detach()
                self._finalizer = None
            if self._conn is not None:
                try:
                    self._conn.close()
                finally:
                    self._conn = None

    def _get_conn(self) -> sqlite3.Connection:
        if self._external_conn is not None:
            return self._external_conn
        if self._conn is None:
            self._conn = self._connect()
            self._finalizer = weakref.finalize(self, _close_sqlite_quietly, self._conn)
        return self._conn

    @contextmanager
    def _tx(self):
        if self._read_only:
            raise PermissionError("GroupOpsStore opened in read_only mode")
        with self._db_lock:
            db = self._get_conn()
            if self._external_conn is not None:
                yield db
                return
            with db:
                yield db

    @contextmanager
    def _ro(self):
        if self._external_conn is not None:
            yield self._external_conn
            return
        if self._read_only:
            resolved = self.path.resolve()
            if not resolved.is_file():
                yield None
                return
            with closing(sqlite3.connect(resolved.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
                db.row_factory = sqlite3.Row
                yield db
            return
        with self._db_lock:
            yield self._get_conn()

    @staticmethod
    def _has_tables(db: Optional[sqlite3.Connection], *names: str) -> bool:
        if db is None:
            return False
        existing = {str(r[0]) for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        return all(n in existing for n in names)

    def overview_counts(self, *, day_str: str = "") -> Dict[str, int]:
        today = str(day_str or _day_str(time.time()))
        with self._ro() as db:
            dlq_pending = (
                int(db.execute("SELECT COUNT(*) FROM delivery_dlq WHERE status IN ('pending','retry_queued')").fetchone()[0])
                if self._has_tables(db, "delivery_dlq")
                else 0
            )
            today_messages = (
                int(db.execute("SELECT COALESCE(SUM(msg_count),0) FROM ops_daily_activity WHERE day_str=?", (today,)).fetchone()[0])
                if self._has_tables(db, "ops_daily_activity")
                else 0
            )
            today_checkins = (
                int(db.execute("SELECT COUNT(*) FROM ops_member_activity WHERE last_checkin_date=?", (today,)).fetchone()[0])
                if self._has_tables(db, "ops_member_activity")
                else 0
            )
        return {
            "dlq_pending": dlq_pending,
            "today_messages": today_messages,
            "today_checkins": today_checkins,
        }

    def _init_schema(self) -> None:
        with self._tx() as db:
            for stmt in _OPS_SCHEMA:
                db.execute(stmt)
            # Backfill normalized ops_daily_users from legacy unique_users_json once.
            legacy_rows = db.execute(
                "SELECT namespace, scope, day_str, unique_users_json FROM ops_daily_activity "
                "WHERE unique_users_json IS NOT NULL AND unique_users_json != '[]'"
            ).fetchall()
            if legacy_rows:
                batch = []
                for r in legacy_rows:
                    try:
                        users = json.loads(r["unique_users_json"] or "[]")
                    except (ValueError, TypeError):
                        continue
                    if isinstance(users, list):
                        for u in users:
                            uid = str(u or "").strip()
                            if uid:
                                batch.append((str(r["namespace"]), str(r["scope"]), str(r["day_str"]), uid))
                if batch:
                    db.executemany(
                        "INSERT OR IGNORE INTO ops_daily_users(namespace, scope, day_str, user_id) VALUES (?, ?, ?, ?)",
                        batch,
                    )

    # ------------------------------------------------------------------
    # Activity & Check-ins
    # ------------------------------------------------------------------
    def record_message(
        self,
        namespace: str,
        scope: str,
        user_id: str,
        sender_name: str = "",
        *,
        now: Optional[float] = None,
    ) -> None:
        uid = str(user_id or "").strip()
        if not uid:
            return
        ts = time.time() if now is None else float(now)
        today = _day_str(ts)
        name = str(sender_name or uid)[:64]

        with self._tx() as db:
            row = db.execute(
                "SELECT msg_count, active_days, last_active_date, sender_name FROM ops_member_activity WHERE namespace=? AND scope=? AND user_id=?",
                (str(namespace), str(scope), uid),
            ).fetchone()
            if row is None:
                db.execute(
                    """
                    INSERT INTO ops_member_activity(
                        namespace, scope, user_id, sender_name, msg_count, active_days,
                        streak_days, total_checkins, last_checkin_date, last_active_date, last_active_at
                    ) VALUES (?, ?, ?, ?, 1, 1, 0, 0, '', ?, ?)
                    """,
                    (str(namespace), str(scope), uid, name, today, ts),
                )
            else:
                active_days = int(row["active_days"]) + (0 if str(row["last_active_date"]) == today else 1)
                db.execute(
                    """
                    UPDATE ops_member_activity
                    SET sender_name=?, msg_count=msg_count+1, active_days=?, last_active_date=?, last_active_at=?
                    WHERE namespace=? AND scope=? AND user_id=?
                    """,
                    (name or str(row["sender_name"]), active_days, today, ts, str(namespace), str(scope), uid),
                )

            db.execute(
                "INSERT OR IGNORE INTO ops_daily_users(namespace, scope, day_str, user_id) VALUES (?, ?, ?, ?)",
                (str(namespace), str(scope), today, uid),
            )
            db.execute(
                """
                INSERT INTO ops_daily_activity(namespace, scope, day_str, msg_count, unique_users_json)
                VALUES (?, ?, ?, 1, '[]')
                ON CONFLICT(namespace, scope, day_str) DO UPDATE SET msg_count = msg_count + 1
                """,
                (str(namespace), str(scope), today),
            )

    def checkin(
        self,
        namespace: str,
        scope: str,
        user_id: str,
        sender_name: str = "",
        *,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        uid = str(user_id or "").strip()
        if not uid:
            raise ValueError("user_id 不能为空")
        ts = time.time() if now is None else float(now)
        today = _day_str(ts)
        yesterday = _yesterday_str(ts)
        name = str(sender_name or uid)[:64]

        with self._tx() as db:
            row = db.execute(
                "SELECT * FROM ops_member_activity WHERE namespace=? AND scope=? AND user_id=?",
                (str(namespace), str(scope), uid),
            ).fetchone()
            if row is None:
                db.execute(
                    """
                    INSERT INTO ops_member_activity(
                        namespace, scope, user_id, sender_name, msg_count, active_days,
                        streak_days, total_checkins, last_checkin_date, last_active_date, last_active_at
                    ) VALUES (?, ?, ?, ?, 0, 1, 1, 1, ?, ?, ?)
                    """,
                    (str(namespace), str(scope), uid, name, today, today, ts),
                )
                return {
                    "already_checked": False,
                    "user_id": uid,
                    "sender_name": name,
                    "streak_days": 1,
                    "total_checkins": 1,
                    "day_str": today,
                }

            if str(row["last_checkin_date"]) == today:
                return {
                    "already_checked": True,
                    "user_id": uid,
                    "sender_name": name or str(row["sender_name"]),
                    "streak_days": int(row["streak_days"]),
                    "total_checkins": int(row["total_checkins"]),
                    "day_str": today,
                }

            prev_streak = int(row["streak_days"])
            new_streak = (prev_streak + 1) if str(row["last_checkin_date"]) == yesterday else 1
            new_total = int(row["total_checkins"]) + 1
            db.execute(
                """
                UPDATE ops_member_activity
                SET sender_name=?, streak_days=?, total_checkins=?, last_checkin_date=?, last_active_at=?
                WHERE namespace=? AND scope=? AND user_id=?
                """,
                (name or str(row["sender_name"]), new_streak, new_total, today, ts, str(namespace), str(scope), uid),
            )
            return {
                "already_checked": False,
                "user_id": uid,
                "sender_name": name or str(row["sender_name"]),
                "streak_days": new_streak,
                "total_checkins": new_total,
                "day_str": today,
            }

    def leaderboard(self, namespace: str, scope: str, *, limit: int = 10) -> Dict[str, Any]:
        lim = max(1, min(50, int(limit)))
        with self._ro() as db:
            msg_rows = db.execute(
                """
                SELECT user_id, sender_name, msg_count, active_days, streak_days, total_checkins, last_active_date
                FROM ops_member_activity
                WHERE namespace=? AND scope=?
                ORDER BY msg_count DESC, active_days DESC LIMIT ?
                """,
                (str(namespace), str(scope), lim),
            ).fetchall()
            streak_rows = db.execute(
                """
                SELECT user_id, sender_name, streak_days, total_checkins, last_checkin_date
                FROM ops_member_activity
                WHERE namespace=? AND scope=? AND total_checkins > 0
                ORDER BY streak_days DESC, total_checkins DESC LIMIT ?
                """,
                (str(namespace), str(scope), lim),
            ).fetchall()
        return {
            "by_messages": [dict(r) for r in msg_rows],
            "by_streak": [dict(r) for r in streak_rows],
        }

    def activity_overview(self, namespace: str = "", scope: str = "", *, days: int = 7, now: Optional[float] = None) -> Dict[str, Any]:
        ts = time.time() if now is None else float(now)
        today = _day_str(ts)
        day_list = [_day_str(ts - i * 86400.0) for i in range(max(1, int(days)) - 1, -1, -1)]
        clauses = ["1=1"]
        args: List[Any] = []
        if namespace:
            clauses.append("namespace=?")
            args.append(str(namespace))
        if scope:
            clauses.append("scope=?")
            args.append(str(scope))
        where_sql = " AND ".join(clauses)

        with self._ro() as db:
            m_agg = db.execute(
                f"SELECT COUNT(*) AS members, COALESCE(SUM(msg_count),0) AS total_msgs, COALESCE(SUM(total_checkins),0) AS total_checkins FROM ops_member_activity WHERE {where_sql}",
                args,
            ).fetchone()
            today_checkins = db.execute(
                f"SELECT COUNT(*) AS cnt FROM ops_member_activity WHERE {where_sql} AND last_checkin_date=?",
                [*args, today],
            ).fetchone()
            w_cnt = db.execute(
                f"SELECT COUNT(*) AS cnt FROM ops_welcome_log WHERE {where_sql}",
                args,
            ).fetchone()
            d_rows = db.execute(
                f"SELECT day_str, SUM(msg_count) AS msgs FROM ops_daily_activity WHERE {where_sql} AND day_str >= ? GROUP BY day_str",
                [*args, day_list[0]],
            ).fetchall()
            u_rows = db.execute(
                f"SELECT day_str, COUNT(DISTINCT user_id) AS unique_users FROM ops_daily_users WHERE {where_sql} AND day_str >= ? GROUP BY day_str",
                [*args, day_list[0]],
            ).fetchall()

        by_day: Dict[str, Dict[str, int]] = {}
        for r in d_rows:
            d = str(r["day_str"])
            by_day[d] = {"messages": int(r["msgs"] or 0), "unique_users": 0}
        for r in u_rows:
            d = str(r["day_str"])
            entry = by_day.setdefault(d, {"messages": 0, "unique_users": 0})
            entry["unique_users"] = int(r["unique_users"] or 0)

        trend = [
            {
                "day": d,
                "messages": by_day.get(d, {}).get("messages", 0),
                "unique_users": by_day.get(d, {}).get("unique_users", 0),
            }
            for d in day_list
        ]
        today_stats = by_day.get(today, {"messages": 0, "unique_users": 0})
        return {
            "today": today,
            "today_messages": today_stats["messages"],
            "today_unique_users": today_stats["unique_users"],
            "today_checkins": int(today_checkins["cnt"]) if today_checkins else 0,
            "total_members": int(m_agg["members"]) if m_agg else 0,
            "total_messages": int(m_agg["total_msgs"]) if m_agg else 0,
            "total_checkins": int(m_agg["total_checkins"]) if m_agg else 0,
            "total_welcomes": int(w_cnt["cnt"]) if w_cnt else 0,
            "trend": trend,
        }

    # ------------------------------------------------------------------
    # Group Settings, Welcomes & Repeat Chain
    # ------------------------------------------------------------------
    def get_group_settings(self, namespace: str, scope: str) -> Dict[str, Any]:
        with self._ro() as db:
            row = db.execute(
                "SELECT * FROM ops_group_settings WHERE namespace=? AND scope=?",
                (str(namespace), str(scope)),
            ).fetchone()
        if row is None:
            return {
                "namespace": str(namespace),
                "scope": str(scope),
                "welcome_enabled": True,
                "welcome_template": "",
                "repeat_chain_enabled": False,
                "repeat_threshold": 3,
            }
        return {
            "namespace": str(row["namespace"]),
            "scope": str(row["scope"]),
            "welcome_enabled": bool(row["welcome_enabled"]),
            "welcome_template": str(row["welcome_template"] or ""),
            "repeat_chain_enabled": bool(row["repeat_chain_enabled"]),
            "repeat_threshold": int(row["repeat_threshold"] or 3),
        }

    def update_group_settings(
        self,
        namespace: str,
        scope: str,
        *,
        welcome_enabled: Optional[bool] = None,
        welcome_template: Optional[str] = None,
        repeat_chain_enabled: Optional[bool] = None,
        repeat_threshold: Optional[int] = None,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        cur = self.get_group_settings(namespace, scope)
        ts = time.time() if now is None else float(now)
        w_en = cur["welcome_enabled"] if welcome_enabled is None else bool(welcome_enabled)
        w_tpl = cur["welcome_template"] if welcome_template is None else str(welcome_template).strip()[:400]
        r_en = cur["repeat_chain_enabled"] if repeat_chain_enabled is None else bool(repeat_chain_enabled)
        r_th = cur["repeat_threshold"] if repeat_threshold is None else max(2, min(10, int(repeat_threshold)))
        with self._tx() as db:
            db.execute(
                """
                INSERT INTO ops_group_settings(namespace, scope, welcome_enabled, welcome_template, repeat_chain_enabled, repeat_threshold, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(namespace, scope) DO UPDATE SET
                    welcome_enabled=excluded.welcome_enabled,
                    welcome_template=excluded.welcome_template,
                    repeat_chain_enabled=excluded.repeat_chain_enabled,
                    repeat_threshold=excluded.repeat_threshold,
                    updated_at=excluded.updated_at
                """,
                (str(namespace), str(scope), int(w_en), w_tpl, int(r_en), r_th, ts),
            )
        return self.get_group_settings(namespace, scope)

    def record_welcome(
        self,
        namespace: str,
        scope: str,
        user_id: str,
        user_name: str,
        message_sent: str,
        *,
        now: Optional[float] = None,
    ) -> None:
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            db.execute(
                """
                INSERT INTO ops_welcome_log(namespace, scope, user_id, user_name, message_sent, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (str(namespace), str(scope), str(user_id), str(user_name)[:64], str(message_sent)[:400], ts),
            )

    def list_welcomes(self, namespace: str = "", scope: str = "", *, limit: int = 20) -> List[Dict[str, Any]]:
        clauses = ["1=1"]
        args: List[Any] = []
        if namespace:
            clauses.append("namespace=?")
            args.append(str(namespace))
        if scope:
            clauses.append("scope=?")
            args.append(str(scope))
        args.append(max(1, int(limit)))
        with self._ro() as db:
            rows = db.execute(
                f"SELECT * FROM ops_welcome_log WHERE {' AND '.join(clauses)} ORDER BY seq DESC LIMIT ?",
                args,
            ).fetchall()
        return [dict(r) for r in rows]

    def check_repeat_chain(
        self,
        scope: str,
        text: str,
        user_id: str,
        *,
        threshold: int = 3,
        cooldown_sec: float = 60.0,
        now: Optional[float] = None,
    ) -> str:
        """Detect consecutive identical messages from distinct speakers and return text to echo once."""
        clean = str(text or "").strip()
        uid = str(user_id or "").strip()
        if not clean or len(clean) > 80 or clean.startswith(("/", "!", "！", "／")) or not uid:
            return ""
        ts = time.time() if now is None else float(now)
        with self._repeat_lock:
            st = self._repeat_state.get(scope)
            if st is None or st.get("text") != clean:
                self._repeat_state[scope] = {
                    "text": clean,
                    "users": [uid],
                    "last_triggered": st.get("last_triggered", 0.0) if st else 0.0,
                    "triggered_text": "",
                }
                return ""
            if uid not in st["users"]:
                st["users"].append(uid)
            if (
                len(st["users"]) >= max(2, int(threshold))
                and st.get("triggered_text") != clean
                and (ts - float(st.get("last_triggered", 0.0))) >= float(cooldown_sec)
            ):
                st["triggered_text"] = clean
                st["last_triggered"] = ts
                return clean
            return ""

    # ------------------------------------------------------------------
    # Daily Operations Report
    # ------------------------------------------------------------------
    def generate_daily_report(
        self,
        namespace: str,
        scope: str,
        *,
        data_dir: Optional[str | Path] = None,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        ts = time.time() if now is None else float(now)
        today = _day_str(ts)
        ov = self.activity_overview(namespace, scope, days=7, now=ts)
        lb = self.leaderboard(namespace, scope, limit=3)

        top_lines = []
        for idx, m in enumerate(lb["by_messages"][:3], 1):
            label = m.get("sender_name") or m.get("user_id")
            top_lines.append(f"{idx}. {label}（{m.get('msg_count', 0)} 条，活跃 {m.get('active_days', 0)} 天）")

        welcomes = self.list_welcomes(namespace, scope, limit=5)
        recent_welcomes = sum(1 for w in welcomes if _day_str(w.get("created_at")) == today)

        mem_cnt = 0
        dlq_pending = 0
        with self._ro() as db:
            tables = {str(r[0]) for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
            if "mem_v2_entries" in tables:
                r = db.execute(
                    "SELECT COUNT(*) AS cnt FROM mem_v2_entries WHERE namespace=? AND scope=? AND status='active'",
                    (str(namespace), str(scope)),
                ).fetchone()
                mem_cnt = int(r["cnt"]) if r else 0
            if "delivery_dlq" in tables:
                r = db.execute(
                    "SELECT COUNT(*) AS cnt FROM delivery_dlq WHERE namespace=? AND scope=? AND status IN ('pending','retry_queued')",
                    (str(namespace), str(scope)),
                ).fetchone()
                dlq_pending = int(r["cnt"]) if r else 0

        quotes_cnt = 0
        if data_dir is not None:
            qdb = Path(data_dir) / "plugins" / "group_digest" / "digest.sqlite3"
            if qdb.is_file():
                try:
                    with closing(sqlite3.connect(str(qdb), timeout=5)) as qcon:
                        if qcon.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='plugin_quotes'").fetchone():
                            r = qcon.execute("SELECT COUNT(*) FROM plugin_quotes WHERE scope=?", (str(scope),)).fetchone()
                            quotes_cnt = int(r[0]) if r else 0
                except Exception as exc:
                    logger.debug("读取金句库统计失败 (%s): %s", qdb, exc)

        lines = [
            f"【群运营日报 · {today}】({scope})",
            f"- 今日消息：{ov['today_messages']} 条 | 活跃成员：{ov['today_unique_users']} 人 | 今日打卡：{ov['today_checkins']} 人",
            f"- 累计沉淀：成员 {ov['total_members']} 位 | 四维记忆 {mem_cnt} 条 | 金句库 {quotes_cnt} 条 | 今日迎新 {recent_welcomes} 人",
        ]
        if top_lines:
            lines.append("- 活跃榜 Top 3：" + " / ".join(top_lines))
        if dlq_pending > 0:
            lines.append(f"- 弹性投递提醒：当前有 {dlq_pending} 条待补报/死信消息。")
        report_text = "\n".join(lines)

        metrics = {
            "day": today,
            "today_messages": ov["today_messages"],
            "today_unique_users": ov["today_unique_users"],
            "today_checkins": ov["today_checkins"],
            "total_members": ov["total_members"],
            "active_memories": mem_cnt,
            "quotes_count": quotes_cnt,
            "dlq_pending": dlq_pending,
            "recent_welcomes": recent_welcomes,
        }
        with self._tx() as db:
            db.execute(
                "INSERT INTO ops_daily_reports(namespace, scope, day_str, report_text, metrics_json, created_at) VALUES (?, ?, ?, ?, ?, ?)",
                (str(namespace), str(scope), today, report_text, json.dumps(metrics, ensure_ascii=False), ts),
            )
        return {"day_str": today, "report_text": report_text, "metrics": metrics}

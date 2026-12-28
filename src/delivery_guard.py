# -*- coding: utf-8 -*-
"""QQBot v2.2 Unified Outbound Reply Guard & Resilient Delivery DLQ (delivery_guard.py).

Combines two battle-tested patterns from GitHub Antigravity QQBot projects:
1. Outbound Reply Guard (`hakimi/infra/reply_guard.py`):
   - Strip invisible probe / zero-width chars, leaked `<thought>` / `<内心>` tags,
     and trailing silent markers (`[保持安静]`, `[NO_REPLY]`, `[SILENT]`).
   - Shield raw upstream quota/HTTP errors from being leaked verbatim to QQ groups.
2. Three-Stage Resilient Delivery & Unread Flush (`Antigravity-QQ-Bridge-Win` + DLQ):
   - Plain-text fallback converter (`markdown_to_plain_text`) for QQ 40034011 rejections.
   - Persistent `DeliveryDLQStore` on `identity.sqlite3` to store failed deliveries and
     flush them immediately when the user next speaks (`pop_pending_unread`).
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from pathlib import Path
import re
import sqlite3
import time
import uuid
from typing import Any, Dict, List, Optional


_INVISIBLE_CHARS_RE = re.compile(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]")
_MENTION_GUARD_RE = re.compile(r"<\u200b(?=@|qqbot-at-(?:user|everyone)\b)", re.I)
_MENTION_GUARD_PLACEHOLDER = "\x00QQBOT_MENTION_GUARD\x00"
_THOUGHT_TAG_RE = re.compile(r"<(?:thought|内心)>.*?</(?:thought|内心)>", re.S | re.I)
_UNCLOSED_THOUGHT_RE = re.compile(r"<(?:thought|内心)>.*$", re.S | re.I)
_SILENT_MARKER_RE = re.compile(r"(?:\[\s*(?:保持安静|NO_REPLY|SILENT)\s*\])", re.I)
_QUOTA_OR_UPSTREAM_RE = re.compile(
    r"(?is)(?:\b(?:RESOURCE_EXHAUSTED|RATE_LIMIT_EXCEEDED|quota\s+exceeded|too\s+many\s+requests)\b"
    r"|\bHTTP\s*(?:401|403|429|500|502|503|504)\b"
    r"|Bad\s+Gateway|Service\s+Unavailable|Unauthorized"
    r"|Traceback\s+\(most\s+recent\s+call\s+last\))"
)

_DLQ_SCHEMA = (
    """
    CREATE TABLE IF NOT EXISTS delivery_dlq (
        dlq_id TEXT PRIMARY KEY,
        namespace TEXT NOT NULL,
        scope TEXT NOT NULL,
        target_type TEXT NOT NULL DEFAULT 'group',
        target_id TEXT NOT NULL DEFAULT '',
        user_id TEXT NOT NULL DEFAULT '',
        content TEXT NOT NULL,
        plain_fallback TEXT NOT NULL DEFAULT '',
        source TEXT NOT NULL DEFAULT '',
        error_code TEXT NOT NULL DEFAULT '',
        error_message TEXT NOT NULL DEFAULT '',
        status TEXT NOT NULL DEFAULT 'pending',
        retry_count INTEGER NOT NULL DEFAULT 0,
        max_retries INTEGER NOT NULL DEFAULT 3,
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_delivery_dlq_pending ON delivery_dlq(namespace, scope, status, created_at ASC)",
)


def markdown_to_plain_text(text: str) -> str:
    """Downgrade Markdown-formatted text into QQ-safe plain text (for 40034011 fallback)."""
    raw = str(text or "")
    if not raw:
        return ""
    out = re.sub(r"```[a-zA-Z0-9_-]*\n?", "", raw)
    out = out.replace("```", "")
    out = re.sub(r"`([^`]+)`", r"\1", out)
    out = re.sub(r"!\[([^\]]*)\]\([^)]+\)", r"\1", out)
    out = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1 (\2)", out)
    out = re.sub(r"^\s{0,3}#{1,6}\s+", "", out, flags=re.M)
    out = re.sub(r"(\*\*|__)(.*?)\1", r"\2", out)
    out = re.sub(r"(?<!\*)\*(?!\*)(.*?)\*(?!\*)", r"\1", out)
    out = re.sub(r"^\s*>\s?", "", out, flags=re.M)
    return out.strip()


def sanitize_outbound_reply(text: str, *, allow_silent: bool = True, preserve_edges: bool = False) -> Dict[str, Any]:
    """Strip invisible probe chars, leaked thought tags, silent tokens, and detect upstream errors."""
    original = str(text or "")
    # Preserve mention-neutralizing ZWSP markers placed by outgoing.py / main_chat.py.
    guarded_marks: List[str] = []
    def _stash_guard(match: re.Match[str]) -> str:
        guarded_marks.append(match.group(0))
        return f"{_MENTION_GUARD_PLACEHOLDER}{len(guarded_marks) - 1}\x00"
    protected = _MENTION_GUARD_RE.sub(_stash_guard, original)
    cleaned = _INVISIBLE_CHARS_RE.sub("", protected)
    for idx, marker in enumerate(guarded_marks):
        cleaned = cleaned.replace(f"{_MENTION_GUARD_PLACEHOLDER}{idx}\x00", marker)
    cleaned = _THOUGHT_TAG_RE.sub("", cleaned)
    cleaned = _UNCLOSED_THOUGHT_RE.sub("", cleaned)

    had_silent = bool(_SILENT_MARKER_RE.search(cleaned))
    cleaned = _SILENT_MARKER_RE.sub("", cleaned)
    if not preserve_edges:
        cleaned = cleaned.strip()

    is_silent = bool((allow_silent and had_silent and not cleaned.strip()) or (not cleaned.strip() and had_silent))
    is_upstream = False
    error_reason = ""
    if cleaned and _QUOTA_OR_UPSTREAM_RE.search(cleaned):
        is_upstream = True
        error_reason = "upstream_error_or_traceback"

    return {
        "text": cleaned,
        "changed": cleaned != original,
        "is_silent": is_silent,
        "is_upstream_error": is_upstream,
        "error_reason": error_reason,
    }


class DeliveryDLQStore:
    """SQLite WAL dead-letter & unread fallback queue for resilient QQ message delivery."""

    def __init__(self, db_path: str | Path, *, conn: Optional[sqlite3.Connection] = None) -> None:
        self.path = Path(db_path)
        self._external_conn = conn
        if self._external_conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        con = sqlite3.connect(str(self.path), timeout=10)
        try:
            con.row_factory = sqlite3.Row
            con.execute("PRAGMA busy_timeout=10000")
            con.execute("PRAGMA journal_mode=WAL")
            return con
        except Exception:
            con.close()
            raise

    @contextmanager
    def _tx(self):
        if self._external_conn is not None:
            yield self._external_conn
            return
        with closing(self._connect()) as db:
            with db:
                yield db

    @contextmanager
    def _ro(self):
        if self._external_conn is not None:
            yield self._external_conn
            return
        with closing(self._connect()) as db:
            yield db

    def _init_schema(self) -> None:
        with self._tx() as db:
            for stmt in _DLQ_SCHEMA:
                db.execute(stmt)
            # Recover abandoned 'delivering' rows left behind by an unexpected crash/restart.
            now = time.time()
            db.execute(
                "UPDATE delivery_dlq SET status='dead', updated_at=? "
                "WHERE status='delivering' AND retry_count >= max_retries",
                (now,),
            )
            db.execute(
                "UPDATE delivery_dlq SET status='pending', updated_at=? "
                "WHERE status='delivering' AND retry_count < max_retries",
                (now,),
            )

    @staticmethod
    def _row_dict(r: sqlite3.Row) -> Dict[str, Any]:
        return {
            "dlq_id": str(r["dlq_id"]),
            "namespace": str(r["namespace"]),
            "scope": str(r["scope"]),
            "target_type": str(r["target_type"]),
            "target_id": str(r["target_id"]),
            "user_id": str(r["user_id"]),
            "content": str(r["content"]),
            "plain_fallback": str(r["plain_fallback"]),
            "source": str(r["source"]),
            "error_code": str(r["error_code"]),
            "error_message": str(r["error_message"]),
            "status": str(r["status"]),
            "retry_count": int(r["retry_count"]),
            "max_retries": int(r["max_retries"]),
            "created_at": float(r["created_at"]),
            "updated_at": float(r["updated_at"]),
        }

    def enqueue(
        self,
        namespace: str,
        scope: str,
        target_type: str,
        target_id: str,
        content: str,
        *,
        user_id: str = "",
        source: str = "",
        error_code: str = "",
        error_message: str = "",
        max_retries: int = 3,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        clean = str(content or "").strip()
        if not clean:
            raise ValueError("DLQ content 不能为空")
        ts = time.time() if now is None else float(now)
        did = f"dlq_{uuid.uuid4().hex[:12]}"
        plain = markdown_to_plain_text(clean)
        with self._tx() as db:
            db.execute(
                """
                INSERT INTO delivery_dlq(
                    dlq_id, namespace, scope, target_type, target_id, user_id,
                    content, plain_fallback, source, error_code, error_message,
                    status, retry_count, max_retries, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', 0, ?, ?, ?)
                """,
                (
                    did,
                    str(namespace or "default"),
                    str(scope or "global"),
                    str(target_type or "group")[:20],
                    str(target_id or "")[:80],
                    str(user_id or "")[:80],
                    clean[:4000],
                    plain[:4000],
                    str(source or "")[:60],
                    str(error_code or "")[:40],
                    str(error_message or "")[:240],
                    max(1, int(max_retries)),
                    ts,
                    ts,
                ),
            )
            row = db.execute("SELECT * FROM delivery_dlq WHERE dlq_id=?", (did,)).fetchone()
        return self._row_dict(row)

    def list_items(
        self,
        namespace: str = "",
        scope: str = "",
        *,
        status: str = "",
        limit: int = 50,
    ) -> List[Dict[str, Any]]:
        clauses = ["1=1"]
        args: List[Any] = []
        if namespace:
            clauses.append("namespace=?")
            args.append(str(namespace))
        if scope:
            clauses.append("scope=?")
            args.append(str(scope))
        if status:
            clauses.append("status=?")
            args.append(str(status))
        args.append(max(1, int(limit)))
        with self._ro() as db:
            rows = db.execute(
                f"SELECT * FROM delivery_dlq WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT ?",
                args,
            ).fetchall()
        return [self._row_dict(r) for r in rows]

    def pop_pending_unread(
        self,
        namespace: str,
        scope: str,
        *,
        user_id: str = "",
        limit: int = 3,
        now: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """Claim up to `limit` pending/retry items when the user speaks again."""
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            if user_id:
                rows = db.execute(
                    """
                    SELECT * FROM delivery_dlq
                    WHERE namespace=? AND scope=? AND status IN ('pending', 'retry_queued')
                      AND (user_id='' OR user_id=?) AND retry_count < max_retries
                    ORDER BY created_at ASC LIMIT ?
                    """,
                    (str(namespace), str(scope), str(user_id), max(1, int(limit))),
                ).fetchall()
            else:
                rows = db.execute(
                    """
                    SELECT * FROM delivery_dlq
                    WHERE namespace=? AND scope=? AND status IN ('pending', 'retry_queued')
                      AND retry_count < max_retries
                    ORDER BY created_at ASC LIMIT ?
                    """,
                    (str(namespace), str(scope), max(1, int(limit))),
                ).fetchall()
            out: List[Dict[str, Any]] = []
            for r in rows:
                db.execute(
                    "UPDATE delivery_dlq SET status='delivering', retry_count=retry_count+1, updated_at=? WHERE dlq_id=?",
                    (ts, r["dlq_id"]),
                )
                d = self._row_dict(r)
                d["status"] = "delivering"
                d["retry_count"] += 1
                out.append(d)
            return out

    def mark_retry_queued(self, dlq_id: str, *, now: Optional[float] = None) -> bool:
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            cur = db.execute(
                "UPDATE delivery_dlq SET status='retry_queued', updated_at=? WHERE dlq_id=? AND status!='delivered'",
                (ts, str(dlq_id)),
            )
            return cur.rowcount > 0

    def mark_delivered(self, dlq_id: str, *, now: Optional[float] = None) -> bool:
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            cur = db.execute(
                "UPDATE delivery_dlq SET status='delivered', updated_at=? WHERE dlq_id=?",
                (ts, str(dlq_id)),
            )
            return cur.rowcount > 0

    def mark_failed(self, dlq_id: str, error: str = "", *, now: Optional[float] = None) -> bool:
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            row = db.execute("SELECT retry_count, max_retries FROM delivery_dlq WHERE dlq_id=?", (str(dlq_id),)).fetchone()
            if row is None:
                return False
            next_status = "dead" if int(row["retry_count"]) >= int(row["max_retries"]) else "pending"
            cur = db.execute(
                "UPDATE delivery_dlq SET status=?, error_message=?, updated_at=? WHERE dlq_id=?",
                (next_status, str(error or "")[:240], ts, str(dlq_id)),
            )
            return cur.rowcount > 0

    def dismiss(self, dlq_id: str, *, now: Optional[float] = None) -> bool:
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            cur = db.execute(
                "UPDATE delivery_dlq SET status='dismissed', updated_at=? WHERE dlq_id=?",
                (ts, str(dlq_id)),
            )
            return cur.rowcount > 0

    def stats(self, namespace: str = "", scope: str = "") -> Dict[str, int]:
        clauses = ["1=1"]
        args: List[Any] = []
        if namespace:
            clauses.append("namespace=?")
            args.append(str(namespace))
        if scope:
            clauses.append("scope=?")
            args.append(str(scope))
        with self._ro() as db:
            rows = db.execute(
                f"SELECT status, COUNT(*) AS cnt FROM delivery_dlq WHERE {' AND '.join(clauses)} GROUP BY status",
                args,
            ).fetchall()
        counts = {str(r["status"]): int(r["cnt"]) for r in rows}
        return {
            "pending": counts.get("pending", 0) + counts.get("retry_queued", 0),
            "delivered": counts.get("delivered", 0),
            "dead": counts.get("dead", 0),
            "dismissed": counts.get("dismissed", 0),
            "total": sum(counts.values()),
        }

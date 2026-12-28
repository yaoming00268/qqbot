# -*- coding: utf-8 -*-
"""QQBot v2.2 Unified 4D+Wiki Memory Engine (memory_v2.py).

Combines five complementary memory dimensions on the same SQLite WAL database:
1. Episodic Memory: event timelines & FTS5 search from StructuredMemory (`memory_events`).
2. Semantic / Long-Term Fact Memory: importance-weighted, Ebbinghaus-retained facts,
   preferences, commitments, milestones, and inside jokes (`mem_v2_entries`).
3. Relational Graph Memory: multi-hop weighted person/event/topic links (`MemoryGraph`).
4. Subjective Stance Memory: the bot's own taste ledger (`InnerStateStore`).
5. Structured Wiki Knowledge Cards: staged/promoted/rolled-back knowledge snapshots (`mem_v2_wiki_pages`).

Includes deterministic write firewall & anti-feedback guard (`memory_guard.py`),
tombstone anti-resurrection protection, trust-ranked conflict resolution,
session recall deduplication, and 4-phase sleep consolidation.
"""
from __future__ import annotations

from collections import Counter
from contextlib import closing, contextmanager
import hashlib
import json
import logging
import math
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from memory_guard import (
    AntiFeedbackTracker,
    SessionRecallDeduper,
    can_overwrite_trust,
    content_fingerprint,
    evaluate_memory_write,
    is_polluted_memory,
    is_sensitive,
    mark_schema_ready,
    sanitize_prompt_fragment,
    schema_is_ready,
    trust_rank,
)
import memory_v2_wiki as _wiki

logger = logging.getLogger("UnifiedMemoryEngine")


_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS mem_v2_entries (
        namespace TEXT NOT NULL,
        scope TEXT NOT NULL,
        entry_id TEXT NOT NULL,
        memory_type TEXT NOT NULL DEFAULT 'fact',
        entity_key TEXT NOT NULL DEFAULT '',
        attr_key TEXT NOT NULL DEFAULT '',
        content TEXT NOT NULL,
        tags_json TEXT NOT NULL DEFAULT '[]',
        importance REAL NOT NULL DEFAULT 0.6,
        access_count INTEGER NOT NULL DEFAULT 0,
        source_ref TEXT NOT NULL DEFAULT '',
        trust_origin TEXT NOT NULL DEFAULT 'user_explicit',
        status TEXT NOT NULL DEFAULT 'active',
        superseded_by TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL,
        updated_at REAL NOT NULL,
        last_accessed_at REAL NOT NULL,
        PRIMARY KEY (namespace, scope, entry_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mem_v2_consolidation_log (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        namespace TEXT NOT NULL,
        scope TEXT NOT NULL,
        summary TEXT NOT NULL,
        merged_count INTEGER NOT NULL DEFAULT 0,
        conflicts_resolved INTEGER NOT NULL DEFAULT 0,
        created_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mem_v2_tombstones (
        namespace TEXT NOT NULL,
        scope TEXT NOT NULL,
        fingerprint TEXT NOT NULL,
        entity_key TEXT NOT NULL DEFAULT '',
        attr_key TEXT NOT NULL DEFAULT '',
        reason TEXT NOT NULL DEFAULT 'user_forget',
        active INTEGER NOT NULL DEFAULT 1,
        created_at REAL NOT NULL,
        PRIMARY KEY (namespace, scope, fingerprint)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mem_v2_firewall_log (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        namespace TEXT NOT NULL,
        scope TEXT NOT NULL,
        category TEXT NOT NULL,
        reason TEXT NOT NULL,
        trust_origin TEXT NOT NULL DEFAULT '',
        content_preview TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mem_v2_wiki_pages (
        namespace TEXT NOT NULL,
        scope TEXT NOT NULL,
        slug TEXT NOT NULL,
        title TEXT NOT NULL,
        content_md TEXT NOT NULL,
        status TEXT NOT NULL DEFAULT 'staged',
        version INTEGER NOT NULL DEFAULT 1,
        tags_json TEXT NOT NULL DEFAULT '[]',
        source_entries_json TEXT NOT NULL DEFAULT '[]',
        updated_at REAL NOT NULL,
        promoted_at REAL NOT NULL DEFAULT 0,
        PRIMARY KEY (namespace, scope, slug)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mem_v2_wiki_revisions (
        seq INTEGER PRIMARY KEY AUTOINCREMENT,
        namespace TEXT NOT NULL,
        scope TEXT NOT NULL,
        slug TEXT NOT NULL,
        version INTEGER NOT NULL,
        title TEXT NOT NULL,
        content_md TEXT NOT NULL,
        note TEXT NOT NULL DEFAULT '',
        created_at REAL NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_mem_v2_active ON mem_v2_entries(namespace, scope, status, importance DESC)",
    "CREATE INDEX IF NOT EXISTS idx_mem_v2_entity ON mem_v2_entries(namespace, scope, entity_key, attr_key, status)",
    "CREATE INDEX IF NOT EXISTS idx_mem_v2_tomb_entity ON mem_v2_tombstones(namespace, scope, entity_key, attr_key, active)",
    "CREATE INDEX IF NOT EXISTS idx_mem_v2_wiki_status ON mem_v2_wiki_pages(namespace, scope, status, updated_at DESC)",
)


from memory_v2_maintenance import MemoryMaintenanceMixin
from memory_v2_retrieval import MemoryRetrievalMixin
from memory_v2_scoring import (
    VALID_MEMORY_TYPES,
    _bm25_scores,
    _clamp,
    _clean_tags,
    _cosine_similarity,
    _rrf_fuse,
    _tokenize,
    _tokenize_bag,
    char_ngram_embedding,
    openai_embedding_fn,
)


class UnifiedMemoryEngine(MemoryRetrievalMixin, MemoryMaintenanceMixin):
    """Four-dimensional memory engine with Ebbinghaus retention and conflict resolution."""

    def __init__(self, db_path: str | Path, *, conn: Optional[sqlite3.Connection] = None, read_only: bool = False):
        self.path = Path(db_path)
        self._external_conn = conn
        self._read_only = bool(read_only)
        self._recall_deduper = SessionRecallDeduper()
        self._fts_trigram_available = False
        if not self._read_only and self._external_conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        if self._read_only:
            if self._external_conn is not None or schema_is_ready("UnifiedMemoryEngine:fts", self.path):
                self._fts_trigram_available = True
        elif self._external_conn is not None or not schema_is_ready("UnifiedMemoryEngine", self.path):
            self._init_schema()
            if self._external_conn is None:
                mark_schema_ready("UnifiedMemoryEngine", self.path)
                if self._fts_trigram_available:
                    mark_schema_ready("UnifiedMemoryEngine:fts", self.path)
        else:
            self._fts_trigram_available = schema_is_ready("UnifiedMemoryEngine:fts", self.path)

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
        if self._read_only:
            raise PermissionError("UnifiedMemoryEngine opened in read_only mode")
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
        if self._read_only:
            resolved = self.path.resolve()
            if not resolved.is_file():
                yield None
                return
            with closing(sqlite3.connect(resolved.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
                db.row_factory = sqlite3.Row
                yield db
            return
        with closing(self._connect()) as db:
            yield db

    @staticmethod
    def _has_tables(db: Optional[sqlite3.Connection], *names: str) -> bool:
        if db is None:
            return False
        existing = {str(r[0]) for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        return all(n in existing for n in names)

    def _init_schema(self) -> None:
        self._fts_trigram_available = False
        with self._tx() as db:
            for stmt in _SCHEMA_STATEMENTS:
                db.execute(stmt)
            cols = {
                str(r["name"])
                for r in db.execute("PRAGMA table_info(mem_v2_entries)").fetchall()
            }
            if "trust_origin" not in cols:
                db.execute(
                    "ALTER TABLE mem_v2_entries ADD COLUMN trust_origin TEXT NOT NULL DEFAULT 'user_explicit'"
                )
            try:
                db.execute(
                    """
                    CREATE VIRTUAL TABLE IF NOT EXISTS mem_v2_fts USING fts5(
                        namespace UNINDEXED,
                        scope UNINDEXED,
                        entry_id UNINDEXED,
                        search_text,
                        tokenize='trigram'
                    )
                    """
                )
                self._fts_trigram_available = True
                # Backfill any existing active entries missing from mem_v2_fts.
                missing = db.execute(
                    """
                    SELECT e.namespace, e.scope, e.entry_id, e.entity_key, e.attr_key, e.content, e.tags_json
                    FROM mem_v2_entries e
                    WHERE e.status='active'
                      AND NOT EXISTS (
                          SELECT 1 FROM mem_v2_fts f
                          WHERE f.namespace=e.namespace AND f.scope=e.scope AND f.entry_id=e.entry_id
                      )
                    """
                ).fetchall()
                for mr in missing:
                    self._sync_fts_row(
                        db,
                        str(mr["namespace"]),
                        str(mr["scope"]),
                        str(mr["entry_id"]),
                        entity_key=str(mr["entity_key"]),
                        attr_key=str(mr["attr_key"]),
                        content=str(mr["content"]),
                        tags=json.loads(mr["tags_json"] or "[]"),
                    )
            except sqlite3.OperationalError:
                self._fts_trigram_available = False

    def _sync_fts_row(
        self,
        db: sqlite3.Connection,
        namespace: str,
        scope: str,
        entry_id: str,
        *,
        entity_key: str = "",
        attr_key: str = "",
        content: str = "",
        tags: Sequence[str] = (),
        active: bool = True,
    ) -> None:
        if not getattr(self, "_fts_trigram_available", False):
            return
        db.execute(
            "DELETE FROM mem_v2_fts WHERE namespace=? AND scope=? AND entry_id=?",
            (str(namespace), str(scope), str(entry_id)),
        )
        if active:
            blob = " ".join(
                part for part in (entity_key, attr_key, " ".join(str(t) for t in tags), content) if part
            ).strip()
            if blob:
                db.execute(
                    "INSERT INTO mem_v2_fts(namespace, scope, entry_id, search_text) VALUES (?, ?, ?, ?)",
                    (str(namespace), str(scope), str(entry_id), blob),
                )

    def _log_firewall(
        self,
        db: sqlite3.Connection,
        namespace: str,
        scope: str,
        category: str,
        reason: str,
        trust_origin: str,
        preview: str,
        ts: float,
    ) -> None:
        safe_preview = re.sub(r"(?:sk-|AIza|ghp_|Bearer\s+)[A-Za-z0-9._-]{6,}", "[REDACTED]", str(preview or ""))[:140]
        db.execute(
            """
            INSERT INTO mem_v2_firewall_log(namespace, scope, category, reason, trust_origin, content_preview, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (str(namespace), str(scope), str(category)[:40], str(reason)[:240], str(trust_origin)[:40], safe_preview, float(ts)),
        )

    # ------------------------------------------------------------------
    # Write, Firewall, Tombstones & Conflict Resolution
    # ------------------------------------------------------------------
    def remember(
        self,
        namespace: str,
        scope: str,
        content: str,
        *,
        memory_type: str = "fact",
        entity_key: str = "",
        attr_key: str = "",
        tags: Iterable[str] = (),
        importance: float = 0.65,
        source_ref: str = "",
        trust_origin: str = "user_explicit",
        bypass_firewall: bool = False,
        anti_feedback_tracker: Optional[AntiFeedbackTracker] = None,
        recent_bot_outputs: Iterable[str] = (),
        sync_graph: bool = True,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Store a long-term memory entry; runs V3 write firewall, tombstone & trust-rank checks."""
        clean_content = str(content or "").strip()[:500]
        if not clean_content:
            raise ValueError("memory content 不能为空")
        mtype = str(memory_type or "fact").strip().lower()
        if mtype not in VALID_MEMORY_TYPES:
            mtype = "fact"
        ek = str(entity_key or "").strip()[:80]
        ak = str(attr_key or "").strip()[:60]
        imp = _clamp(importance, 0.05, 1.0)
        ts = time.time() if now is None else float(now)
        origin = str(trust_origin or "user_explicit").strip().lower()

        if not bypass_firewall:
            verdict = evaluate_memory_write(
                clean_content,
                trust_origin=origin,
                scope=str(scope),
                recent_bot_outputs=recent_bot_outputs,
                tracker=anti_feedback_tracker,
            )
            origin = verdict["trust_origin"]
            if not verdict["allowed"]:
                with self._tx() as db:
                    self._log_firewall(
                        db,
                        namespace,
                        scope,
                        verdict["category"],
                        verdict["reason"],
                        origin,
                        clean_content,
                        ts,
                    )
                return {
                    "blocked": True,
                    "entry_id": "",
                    "category": verdict["category"],
                    "reason": verdict["reason"],
                    "trust_origin": origin,
                    "updated_at": ts,
                }

        clean_tags = _clean_tags([*list(tags or ()), *([ek] if ek else []), *([ak] if ak else [])])
        eid = "m2_" + hashlib.sha1(f"{namespace}|{scope}|{mtype}|{ek}|{ak}|{clean_content}".encode("utf-8")).hexdigest()[:14]
        fp = content_fingerprint(clean_content, ek, ak)

        superseded_ids: List[str] = []
        with self._tx() as db:
            if not bypass_firewall:
                tomb = db.execute(
                    """
                    SELECT fingerprint, reason FROM mem_v2_tombstones
                    WHERE namespace=? AND scope=? AND active=1
                      AND (fingerprint=? OR (? != '' AND ? != '' AND entity_key=? AND attr_key=?))
                    LIMIT 1
                    """,
                    (str(namespace), str(scope), fp, ek, ak, ek, ak),
                ).fetchone()
                if tomb is not None:
                    reason = f"命中已遗忘墓碑防复活 ({tomb['reason']})"
                    self._log_firewall(db, namespace, scope, "tombstone", reason, origin, clean_content, ts)
                    return {
                        "blocked": True,
                        "entry_id": "",
                        "category": "tombstone",
                        "reason": reason,
                        "trust_origin": origin,
                        "updated_at": ts,
                    }

            # Conflict detection with provenance trust hierarchy check.
            if ek and ak:
                prev_rows = db.execute(
                    """
                    SELECT entry_id, content, trust_origin FROM mem_v2_entries
                    WHERE namespace=? AND scope=? AND entity_key=? AND attr_key=? AND status='active' AND entry_id!=?
                    """,
                    (str(namespace), str(scope), ek, ak, eid),
                ).fetchall()
                for pr in prev_rows:
                    if str(pr["content"]).strip() != clean_content:
                        old_origin = str(pr["trust_origin"] or "user_explicit")
                        if not bypass_firewall and not can_overwrite_trust(origin, old_origin):
                            reason = f"信任等级不足：{origin}({trust_rank(origin)}) 无法覆盖 {old_origin}({trust_rank(old_origin)})"
                            self._log_firewall(db, namespace, scope, "trust_conflict", reason, origin, clean_content, ts)
                            return {
                                "blocked": True,
                                "entry_id": "",
                                "category": "trust_conflict",
                                "reason": reason,
                                "trust_origin": origin,
                                "updated_at": ts,
                            }
                        superseded_ids.append(str(pr["entry_id"]))
                        db.execute(
                            """
                            UPDATE mem_v2_entries
                            SET status='superseded', superseded_by=?, updated_at=?
                            WHERE namespace=? AND scope=? AND entry_id=?
                            """,
                            (eid, ts, str(namespace), str(scope), pr["entry_id"]),
                        )

            db.execute(
                """
                INSERT INTO mem_v2_entries(
                    namespace, scope, entry_id, memory_type, entity_key, attr_key, content,
                    tags_json, importance, access_count, source_ref, trust_origin, status, superseded_by,
                    created_at, updated_at, last_accessed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?, 'active', '', ?, ?, ?)
                ON CONFLICT(namespace, scope, entry_id) DO UPDATE SET
                    importance=MAX(mem_v2_entries.importance, excluded.importance),
                    tags_json=excluded.tags_json,
                    source_ref=CASE WHEN excluded.source_ref!='' THEN excluded.source_ref ELSE mem_v2_entries.source_ref END,
                    trust_origin=CASE
                        WHEN excluded.trust_origin IN ('master', 'studio_edit') THEN excluded.trust_origin
                        ELSE mem_v2_entries.trust_origin
                    END,
                    status='active',
                    superseded_by='',
                    updated_at=excluded.updated_at,
                    last_accessed_at=excluded.last_accessed_at
                """,
                (
                    str(namespace),
                    str(scope),
                    eid,
                    mtype,
                    ek,
                    ak,
                    clean_content,
                    json.dumps(clean_tags, ensure_ascii=False),
                    imp,
                    str(source_ref or "")[:160],
                    origin,
                    ts,
                    ts,
                    ts,
                ),
            )
            self._sync_fts_row(
                db,
                str(namespace),
                str(scope),
                eid,
                entity_key=ek,
                attr_key=ak,
                content=clean_content,
                tags=clean_tags,
                active=True,
            )
            for sid in superseded_ids:
                self._sync_fts_row(db, str(namespace), str(scope), str(sid), active=False)

            if sync_graph:
                try:
                    from memory_graph import MemoryGraph
                    mg = MemoryGraph(self.path, conn=db)
                    mg.upsert_node(
                        str(namespace),
                        str(scope),
                        f"mem:{eid}",
                        kind=mtype,
                        label=(f"{ek}:{ak}" if ek and ak else clean_content[:40]),
                        summary=clean_content,
                        tags=clean_tags,
                        weight=1.0 + imp,
                        now=ts,
                    )
                    if ek:
                        person_node = f"person:{ek}"
                        mg.upsert_node(str(namespace), str(scope), person_node, kind="person", label=ek, now=ts)
                        mg.link(str(namespace), str(scope), person_node, f"mem:{eid}", relation=ak or mtype, weight_delta=1.0 + imp, now=ts)
                except Exception:
                    logger.debug("MemoryGraph sync skipped during remember for %s/%s:%s", namespace, scope, eid, exc_info=True)

        return {
            "blocked": False,
            "entry_id": eid,
            "memory_type": mtype,
            "entity_key": ek,
            "attr_key": ak,
            "content": clean_content,
            "tags": clean_tags,
            "importance": round(imp, 3),
            "trust_origin": origin,
            "superseded_ids": superseded_ids,
            "updated_at": ts,
        }

    def forget_with_tombstone(
        self,
        namespace: str,
        scope: str,
        entry_id: str,
        *,
        reason: str = "user_forget",
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Mark an entry forgotten and record an active tombstone to block future re-injection."""
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            row = db.execute(
                "SELECT * FROM mem_v2_entries WHERE namespace=? AND scope=? AND entry_id=?",
                (str(namespace), str(scope), str(entry_id)),
            ).fetchone()
            if row is None:
                raise ValueError(f"未找到记忆条目: {entry_id}")
            fp = content_fingerprint(str(row["content"]), str(row["entity_key"]), str(row["attr_key"]))
            db.execute(
                "UPDATE mem_v2_entries SET status='forgotten', updated_at=? WHERE namespace=? AND scope=? AND entry_id=?",
                (ts, str(namespace), str(scope), str(entry_id)),
            )
            self._sync_fts_row(db, str(namespace), str(scope), str(entry_id), active=False)
            db.execute(
                """
                INSERT INTO mem_v2_tombstones(namespace, scope, fingerprint, entity_key, attr_key, reason, active, created_at)
                VALUES (?, ?, ?, ?, ?, ?, 1, ?)
                ON CONFLICT(namespace, scope, fingerprint) DO UPDATE SET
                    reason=excluded.reason,
                    active=1,
                    created_at=excluded.created_at
                """,
                (str(namespace), str(scope), fp, str(row["entity_key"]), str(row["attr_key"]), str(reason or "user_forget")[:120], ts),
            )
        return {"entry_id": str(entry_id), "fingerprint": fp, "status": "forgotten", "reason": str(reason)}

    def list_tombstones(
        self,
        namespace: str = "",
        scope: str = "",
        *,
        active_only: bool = True,
        limit: int = 60,
    ) -> List[Dict[str, Any]]:
        clauses = ["1=1"]
        args: List[Any] = []
        if namespace:
            clauses.append("namespace=?")
            args.append(str(namespace))
        if scope:
            clauses.append("scope=?")
            args.append(str(scope))
        if active_only:
            clauses.append("active=1")
        args.append(max(1, int(limit)))
        with self._ro() as db:
            if not self._has_tables(db, "mem_v2_tombstones"):
                return []
            rows = db.execute(
                f"SELECT * FROM mem_v2_tombstones WHERE {' AND '.join(clauses)} ORDER BY created_at DESC LIMIT ?",
                args,
            ).fetchall()
        return [
            {
                "namespace": r["namespace"],
                "scope": r["scope"],
                "fingerprint": r["fingerprint"],
                "entity_key": r["entity_key"],
                "attr_key": r["attr_key"],
                "reason": r["reason"],
                "active": bool(r["active"]),
                "created_at": float(r["created_at"]),
            }
            for r in rows
        ]

    def restore_tombstone(self, namespace: str, scope: str, fingerprint: str) -> bool:
        with self._tx() as db:
            cur = db.execute(
                "UPDATE mem_v2_tombstones SET active=0 WHERE namespace=? AND scope=? AND fingerprint=?",
                (str(namespace), str(scope), str(fingerprint)),
            )
            return cur.rowcount > 0

    def list_firewall_logs(
        self,
        namespace: str = "",
        scope: str = "",
        *,
        limit: int = 60,
    ) -> List[Dict[str, Any]]:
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
            if not self._has_tables(db, "mem_v2_firewall_log"):
                return []
            rows = db.execute(
                f"SELECT * FROM mem_v2_firewall_log WHERE {' AND '.join(clauses)} ORDER BY seq DESC LIMIT ?",
                args,
            ).fetchall()
        return [
            {
                "seq": int(r["seq"]),
                "namespace": r["namespace"],
                "scope": r["scope"],
                "category": r["category"],
                "reason": r["reason"],
                "trust_origin": r["trust_origin"],
                "content_preview": r["content_preview"],
                "created_at": float(r["created_at"]),
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Structured Wiki Knowledge Cards (delegated to memory_v2_wiki.py)
    # ------------------------------------------------------------------
    def stage_wiki_page(
        self,
        namespace: str,
        scope: str,
        slug: str,
        title: str,
        content_md: str,
        *,
        tags: Iterable[str] = (),
        source_entries: Iterable[str] = (),
        note: str = "stage",
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        return _wiki.stage_wiki_page(
            self._tx, _clean_tags, namespace, scope, slug, title, content_md,
            tags=tags, source_entries=source_entries, note=note, now=now,
        )

    def promote_wiki_page(self, namespace: str, scope: str, slug: str, *, now: Optional[float] = None) -> Dict[str, Any]:
        return _wiki.promote_wiki_page(self._tx, namespace, scope, slug, now=now)

    def rollback_wiki_page(
        self,
        namespace: str,
        scope: str,
        slug: str,
        *,
        target_version: Optional[int] = None,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        return _wiki.rollback_wiki_page(
            self._tx, namespace, scope, slug, target_version=target_version, now=now,
        )

    def list_wiki_pages(
        self,
        namespace: str = "",
        scope: str = "",
        *,
        status: str = "",
        limit: int = 80,
    ) -> List[Dict[str, Any]]:
        return _wiki.list_wiki_pages(
            self._ro, self._has_tables, namespace, scope, status=status, limit=limit,
        )

    def export_wiki_markdown(
        self,
        namespace: str,
        scope: str,
        export_dir: str | Path,
        *,
        include_staged: bool = False,
    ) -> List[Path]:
        pages = self.list_wiki_pages(namespace, scope, status="" if include_staged else "active", limit=200)
        return _wiki.export_wiki_markdown(pages, export_dir)

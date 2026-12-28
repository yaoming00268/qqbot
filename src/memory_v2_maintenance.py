# -*- coding: utf-8 -*-
"""Consolidation, sleep-cycle pruning, CRUD inspection, and stats mixin for UnifiedMemoryEngine."""
from __future__ import annotations

from contextlib import closing
import json
import logging
import re
import time
from typing import Any, Dict, List, Optional, Tuple

from memory_guard import content_fingerprint, is_polluted_memory, is_sensitive
from memory_v2_scoring import (
    VALID_MEMORY_TYPES,
    _clamp,
    _clean_tags,
)

logger = logging.getLogger("UnifiedMemoryEngine")


class MemoryMaintenanceMixin:
    """Consolidation, 4-phase sleep cycle, entry administration, and telemetry."""

    # Consolidation & Export
    # ------------------------------------------------------------------
    def consolidate(
        self,
        namespace: str,
        scope: str,
        *,
        archive_low_importance_days: float = 90.0,
        min_importance_keep: float = 0.25,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Deduplicate exact/near-duplicate entries and archive stale low-importance noise."""
        ts = time.time() if now is None else float(now)
        cutoff = ts - max(1.0, archive_low_importance_days) * 86400.0
        merged = 0
        archived = 0

        with self._tx() as db:
            rows = db.execute(
                """
                SELECT * FROM mem_v2_entries
                WHERE namespace=? AND scope=? AND status='active'
                ORDER BY importance DESC, access_count DESC, updated_at DESC
                """,
                (str(namespace), str(scope)),
            ).fetchall()

            seen_norm: Dict[str, str] = {}
            for r in rows:
                norm = re.sub(r"\s+", "", str(r["content"]).lower())
                if norm in seen_norm:
                    db.execute(
                        "UPDATE mem_v2_entries SET status='merged', superseded_by=?, updated_at=? WHERE namespace=? AND scope=? AND entry_id=?",
                        (seen_norm[norm], ts, str(namespace), str(scope), r["entry_id"]),
                    )
                    self._sync_fts_row(db, str(namespace), str(scope), str(r["entry_id"]), active=False)
                    merged += 1
                    continue
                seen_norm[norm] = str(r["entry_id"])

                if (
                    float(r["importance"]) < min_importance_keep
                    and int(r["access_count"]) == 0
                    and float(r["last_accessed_at"]) < cutoff
                ):
                    db.execute(
                        "UPDATE mem_v2_entries SET status='archived', updated_at=? WHERE namespace=? AND scope=? AND entry_id=?",
                        (ts, str(namespace), str(scope), r["entry_id"]),
                    )
                    self._sync_fts_row(db, str(namespace), str(scope), str(r["entry_id"]), active=False)
                    archived += 1

            summary = f"合并重复记忆 {merged} 条，归档低权重陈旧记忆 {archived} 条"
            db.execute(
                """
                INSERT INTO mem_v2_consolidation_log(namespace, scope, summary, merged_count, conflicts_resolved, created_at)
                VALUES (?, ?, ?, ?, 0, ?)
                """,
                (str(namespace), str(scope), summary, merged, ts),
            )

        return {"merged_count": merged, "archived_count": archived, "summary": summary}

    def sleep_consolidate(
        self,
        namespace: str,
        scope: str,
        *,
        archive_low_importance_days: float = 90.0,
        min_importance_keep: float = 0.25,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """4-phase sleep maintenance: (1) purge tombstoned/polluted entries, (2) dedup+archive,
        (3) synthesize high-value memories into a staged Wiki digest card, (4) WAL checkpoint."""
        ts = time.time() if now is None else float(now)
        purged = 0
        with self._tx() as db:
            active_rows = db.execute(
                "SELECT entry_id, entity_key, attr_key, content FROM mem_v2_entries WHERE namespace=? AND scope=? AND status='active'",
                (str(namespace), str(scope)),
            ).fetchall()
            tomb_rows = db.execute(
                "SELECT fingerprint, entity_key, attr_key FROM mem_v2_tombstones WHERE namespace=? AND scope=? AND active=1",
                (str(namespace), str(scope)),
            ).fetchall()
            tomb_fps = {str(r["fingerprint"]) for r in tomb_rows}
            tomb_attrs = {(str(r["entity_key"]), str(r["attr_key"])) for r in tomb_rows if r["entity_key"] and r["attr_key"]}
            for r in active_rows:
                fp = content_fingerprint(str(r["content"]), str(r["entity_key"]), str(r["attr_key"]))
                polluted, _ = is_polluted_memory(str(r["content"]))
                hit_tomb = fp in tomb_fps or (str(r["entity_key"]), str(r["attr_key"])) in tomb_attrs
                if is_sensitive(str(r["content"])) or polluted or hit_tomb:
                    db.execute(
                        "UPDATE mem_v2_entries SET status='forgotten', updated_at=? WHERE namespace=? AND scope=? AND entry_id=?",
                        (ts, str(namespace), str(scope), r["entry_id"]),
                    )
                    self._sync_fts_row(db, str(namespace), str(scope), str(r["entry_id"]), active=False)
                    purged += 1

        base = self.consolidate(
            namespace,
            scope,
            archive_low_importance_days=archive_low_importance_days,
            min_importance_keep=min_importance_keep,
            now=ts,
        )

        # Phase 3: synthesize high-value entries into a staged Wiki summary card
        wiki_slug = ""
        with self._ro() as db:
            top_rows = db.execute(
                """
                SELECT entry_id, memory_type, entity_key, content, importance FROM mem_v2_entries
                WHERE namespace=? AND scope=? AND status='active' AND importance >= 0.7
                ORDER BY importance DESC, access_count DESC, updated_at DESC LIMIT 8
                """,
                (str(namespace), str(scope)),
            ).fetchall()
        if top_rows:
            bullets = []
            src_ids = []
            for r in top_rows:
                prefix = f"[{r['memory_type']}]" + (f" {r['entity_key']}" if r["entity_key"] else "")
                bullets.append(f"- {prefix}: {r['content']}")
                src_ids.append(str(r["entry_id"]))
            scope_slug = re.sub(r"[^a-zA-Z0-9_\-\u4e00-\u9fff]+", "-", str(scope or "global")).strip("-")[:24] or "global"
            wiki_slug = f"digest-{scope_slug}"
            try:
                self.stage_wiki_page(
                    namespace,
                    scope,
                    wiki_slug,
                    f"记忆精华汇总 ({scope})",
                    "\n".join(bullets),
                    tags=("sleep-digest", scope_slug),
                    source_entries=src_ids,
                    note="sleep_consolidate",
                    now=ts,
                )
            except Exception:
                wiki_slug = ""

        # Phase 4: gentle WAL checkpoint when managing external file DB
        if self._external_conn is None and self.path.is_file():
            try:
                with closing(self._connect()) as db:
                    db.execute("PRAGMA wal_checkpoint(PASSIVE)")
            except Exception:
                logger.debug("WAL checkpoint skipped during sleep_consolidate", exc_info=True)

        summary = (
            f"睡眠巩固完成：净化 {purged} 条，合并 {base['merged_count']} 条，归档 {base['archived_count']} 条"
            + (f"，生成待审 Wiki `{wiki_slug}`" if wiki_slug else "")
        )
        with self._tx() as db:
            db.execute(
                """
                INSERT INTO mem_v2_consolidation_log(namespace, scope, summary, merged_count, conflicts_resolved, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (str(namespace), str(scope), summary, base["merged_count"], purged, ts),
            )
        return {
            "purged_count": purged,
            "merged_count": base["merged_count"],
            "archived_count": base["archived_count"],
            "staged_wiki_slug": wiki_slug,
            "summary": summary,
        }

    def stats(self, namespace: str, scope: str) -> Dict[str, Any]:
        with self._ro() as db:
            if not self._has_tables(db, "mem_v2_entries"):
                return {
                    "by_status": {},
                    "active_by_type": {},
                    "wiki_active": 0,
                    "wiki_staged": 0,
                    "tombstones_active": 0,
                    "firewall_blocked": 0,
                }
            counts = db.execute(
                "SELECT status, COUNT(*) AS cnt FROM mem_v2_entries WHERE namespace=? AND scope=? GROUP BY status",
                (str(namespace), str(scope)),
            ).fetchall()
            by_type = db.execute(
                "SELECT memory_type, COUNT(*) AS cnt FROM mem_v2_entries WHERE namespace=? AND scope=? AND status='active' GROUP BY memory_type",
                (str(namespace), str(scope)),
            ).fetchall()
            wiki_counts = (
                db.execute(
                    "SELECT status, COUNT(*) AS cnt FROM mem_v2_wiki_pages WHERE namespace=? AND scope=? GROUP BY status",
                    (str(namespace), str(scope)),
                ).fetchall()
                if self._has_tables(db, "mem_v2_wiki_pages")
                else []
            )
            tomb_cnt = (
                db.execute(
                    "SELECT COUNT(*) AS cnt FROM mem_v2_tombstones WHERE namespace=? AND scope=? AND active=1",
                    (str(namespace), str(scope)),
                ).fetchone()
                if self._has_tables(db, "mem_v2_tombstones")
                else None
            )
            fw_cnt = (
                db.execute(
                    "SELECT COUNT(*) AS cnt FROM mem_v2_firewall_log WHERE namespace=? AND scope=?",
                    (str(namespace), str(scope)),
                ).fetchone()
                if self._has_tables(db, "mem_v2_firewall_log")
                else None
            )
        wiki_map = {str(r["status"]): int(r["cnt"]) for r in wiki_counts}
        return {
            "by_status": {str(r["status"]): int(r["cnt"]) for r in counts},
            "active_by_type": {str(r["memory_type"]): int(r["cnt"]) for r in by_type},
            "wiki_active": wiki_map.get("active", 0),
            "wiki_staged": wiki_map.get("staged", 0),
            "tombstones_active": int(tomb_cnt["cnt"]) if tomb_cnt else 0,
            "firewall_blocked": int(fw_cnt["cnt"]) if fw_cnt else 0,
        }

    # ------------------------------------------------------------------
    # Public Studio / Admin Query & Mutation API (read-only safe)
    # ------------------------------------------------------------------
    def list_entries(
        self,
        namespace: str = "",
        scope: str = "",
        *,
        memory_type: str = "",
        query: str = "",
        status: str = "active",
        limit: int = 100,
    ) -> List[Dict[str, Any]]:
        ns = str(namespace or "").strip()
        sc = str(scope or "").strip()
        mtype = str(memory_type or "").strip().lower()
        q = str(query or "").strip()
        st = str(status or "active").strip()
        lim = max(1, min(500, int(limit)))
        with self._ro() as db:
            if not self._has_tables(db, "mem_v2_entries"):
                return []
            clauses: List[str] = ["status=?"]
            args: List[Any] = [st]
            if ns:
                clauses.append("namespace=?")
                args.append(ns)
            if sc:
                clauses.append("scope=?")
                args.append(sc)
            if mtype:
                clauses.append("memory_type=?")
                args.append(mtype)
            if q:
                clauses.append("(instr(lower(content), lower(?))>0 OR instr(lower(entity_key), lower(?))>0 OR instr(lower(attr_key), lower(?))>0 OR instr(lower(tags_json), lower(?))>0)")
                args.extend([q, q, q, q])
            rows = db.execute(
                f"SELECT * FROM mem_v2_entries WHERE {' AND '.join(clauses)} ORDER BY importance DESC, updated_at DESC LIMIT ?",
                (*args, lim),
            ).fetchall()
        return [
            {
                "namespace": r["namespace"],
                "scope": r["scope"],
                "entry_id": r["entry_id"],
                "memory_type": r["memory_type"],
                "entity_key": r["entity_key"],
                "attr_key": r["attr_key"],
                "content": r["content"],
                "tags": json.loads(r["tags_json"] or "[]"),
                "importance": round(float(r["importance"]), 3),
                "access_count": int(r["access_count"]),
                "source_ref": r["source_ref"],
                "trust_origin": str(r["trust_origin"] or "user_explicit") if "trust_origin" in r.keys() else "user_explicit",
                "status": r["status"],
                "created_at": float(r["created_at"]),
                "updated_at": float(r["updated_at"]),
            }
            for r in rows
        ]

    def update_entry(
        self,
        namespace: str,
        scope: str,
        entry_id: str,
        *,
        memory_type: Optional[str] = None,
        entity_key: Optional[str] = None,
        attr_key: Optional[str] = None,
        content: Optional[str] = None,
        tags: Optional[List[str]] = None,
        importance: Optional[float] = None,
        status: Optional[str] = None,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        ns, sc, eid = str(namespace), str(scope), str(entry_id).strip()
        if not eid:
            raise ValueError("entry_id 不能为空")
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            existing = db.execute(
                "SELECT * FROM mem_v2_entries WHERE namespace=? AND scope=? AND entry_id=?",
                (ns, sc, eid),
            ).fetchone()
            if existing is None:
                return {"updated": False, "id": eid, "entry_id": eid, "entry": None}
            new_content = (
                str(existing["content"])
                if content is None
                else str(content).strip()[:400]
            )
            if not new_content:
                raise ValueError("记忆内容不能为空")
            new_mtype = str(memory_type or existing["memory_type"]).strip().lower()
            if new_mtype not in VALID_MEMORY_TYPES:
                raise ValueError(f"无效记忆类型: {new_mtype}")
            new_entity = (
                str(existing["entity_key"])
                if entity_key is None
                else str(entity_key).strip()[:80]
            )
            new_attr = (
                str(existing["attr_key"])
                if attr_key is None
                else str(attr_key).strip()[:80]
            )
            new_tags = (
                _clean_tags(tags)
                if tags is not None
                else json.loads(existing["tags_json"] or "[]")
            )
            new_imp = (
                float(existing["importance"])
                if importance is None
                else _clamp(float(importance), 0.05, 1.0)
            )
            new_status = str(status or existing["status"]).strip().lower()
            if new_status not in ("active", "archived", "merged", "superseded", "forgotten"):
                raise ValueError("无效条目状态")
            cur = db.execute(
                """
                UPDATE mem_v2_entries
                SET memory_type=?, entity_key=?, attr_key=?, content=?, tags_json=?, importance=?, status=?, updated_at=?
                WHERE namespace=? AND scope=? AND entry_id=?
                """,
                (
                    new_mtype,
                    new_entity,
                    new_attr,
                    new_content,
                    json.dumps(new_tags, ensure_ascii=False),
                    new_imp,
                    new_status,
                    ts,
                    ns,
                    sc,
                    eid,
                ),
            )
            self._sync_fts_row(
                db,
                ns,
                sc,
                eid,
                entity_key=new_entity,
                attr_key=new_attr,
                content=new_content,
                tags=new_tags,
                active=(new_status == "active"),
            )
            return {
                "updated": cur.rowcount > 0,
                "id": eid,
                "entry_id": eid,
                "entry": {
                    "namespace": ns,
                    "scope": sc,
                    "entry_id": eid,
                    "memory_type": new_mtype,
                    "entity_key": new_entity,
                    "attr_key": new_attr,
                    "content": new_content,
                    "tags": new_tags,
                    "importance": round(new_imp, 3),
                    "status": new_status,
                    "updated_at": ts,
                },
            }

    def delete_entry(self, namespace: str, scope: str, entry_id: str) -> bool:
        ns, sc, eid = str(namespace), str(scope), str(entry_id)
        with self._tx() as db:
            cur = db.execute(
                "DELETE FROM mem_v2_entries WHERE namespace=? AND scope=? AND entry_id=?",
                (ns, sc, eid),
            )
            self._sync_fts_row(db, ns, sc, eid, active=False)
            return bool(cur.rowcount)

    def archive_entry(self, namespace: str, scope: str, entry_id: str, *, now: Optional[float] = None) -> bool:
        ns, sc, eid = str(namespace), str(scope), str(entry_id)
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            cur = db.execute(
                "UPDATE mem_v2_entries SET status='archived', updated_at=? WHERE namespace=? AND scope=? AND entry_id=?",
                (ts, ns, sc, eid),
            )
            self._sync_fts_row(db, ns, sc, eid, active=False)
            return bool(cur.rowcount)

    def list_consolidation_logs(self, *, limit: int = 30) -> List[Dict[str, Any]]:
        with self._ro() as db:
            if not self._has_tables(db, "mem_v2_consolidation_log"):
                return []
            rows = db.execute(
                "SELECT * FROM mem_v2_consolidation_log ORDER BY seq DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [dict(r) for r in rows]

    def list_scopes(self, *, limit: int = 50) -> List[Tuple[str, str]]:
        with self._ro() as db:
            if not self._has_tables(db, "mem_v2_entries"):
                return []
            rows = db.execute(
                "SELECT DISTINCT namespace, scope FROM mem_v2_entries WHERE status='active' LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
        return [(str(r[0]), str(r[1])) for r in rows]

    def overview_stats(self, namespace: str = "", scope: str = "") -> Dict[str, Any]:
        ns = str(namespace or "").strip()
        sc = str(scope or "").strip()
        with self._ro() as db:
            if not self._has_tables(db, "mem_v2_entries"):
                return {
                    "active_total": 0,
                    "active_by_type": {},
                    "wiki_active": 0,
                    "wiki_staged": 0,
                    "firewall_blocked": 0,
                    "tombstones_active": 0,
                    "webchat_sourced": 0,
                }
            clauses = ["status='active'"]
            args: List[Any] = []
            if ns:
                clauses.append("namespace=?")
                args.append(ns)
            if sc:
                clauses.append("scope=?")
                args.append(sc)
            where = " AND ".join(clauses)
            rows = db.execute(f"SELECT memory_type, COUNT(*) AS cnt FROM mem_v2_entries WHERE {where} GROUP BY memory_type", tuple(args)).fetchall()
            by_type = {str(r["memory_type"]): int(r["cnt"]) for r in rows}
            active_total = sum(by_type.values())
            wiki_active = int(db.execute("SELECT COUNT(*) FROM mem_v2_wiki_pages WHERE status='active'").fetchone()[0]) if self._has_tables(db, "mem_v2_wiki_pages") else 0
            wiki_staged = int(db.execute("SELECT COUNT(*) FROM mem_v2_wiki_pages WHERE status='staged'").fetchone()[0]) if self._has_tables(db, "mem_v2_wiki_pages") else 0
            fw = int(db.execute("SELECT COUNT(*) FROM mem_v2_firewall_log").fetchone()[0]) if self._has_tables(db, "mem_v2_firewall_log") else 0
            tombs = int(db.execute("SELECT COUNT(*) FROM mem_v2_tombstones WHERE active=1").fetchone()[0]) if self._has_tables(db, "mem_v2_tombstones") else 0
            webchat = int(db.execute("SELECT COUNT(*) FROM mem_v2_entries WHERE source_ref LIKE 'webchat:%' AND status='active'").fetchone()[0])
            return {
                "active_total": active_total,
                "active_by_type": by_type,
                "wiki_active": wiki_active,
                "wiki_staged": wiki_staged,
                "firewall_blocked": fw,
                "tombstones_active": tombs,
                "webchat_sourced": webchat,
            }

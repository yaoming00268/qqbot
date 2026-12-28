"""Structured, revisioned event books and evidence-backed archive reconciliation."""
from __future__ import annotations

from contextlib import closing, contextmanager
import ast
import hashlib
import json
import math
from pathlib import Path
import re
import sqlite3
import time
from datetime import datetime, timedelta, timezone
import logging

from console_tools.files import ConsoleFileError


from memory_normalizer import (
    _CJK_RUN_RE,
    _WORD_RE,
    _HASH_TAG_RE,
    _QUOTED_TERM_RE,
    _CLAUSE_SPLIT_RE,
    _CONJ_SPLIT_RE,
    _NARRATIVE_PIVOT_RE,
    _MEDIA_NOUN_SPLIT_RE,
    _DOMAIN_HEADS,
    _split_domain_head,
    _PREFIX_STRIP_RE,
    _SUFFIX_STRIP_RE,
    _TAG_STOPWORDS,
    _clean_short_candidate,
    _extract_concise_tags_from_phrase,
    compact_query_tags,
    _fts_tokens,
    _fts_query_terms,
    _build_fts_match,
    encoded,
    _DICT_TRAITS_RE,
    _GENERIC_PORTRAIT_PREFIX_RE,
    _REL_LEADIN_RE,
    _TRANSIENT_FACT_RE,
    _HIGH_SIGNAL_FACT_RE,
    _GENERIC_RELATIONSHIP_RE,
    _SIGNAL_CATEGORY_RES,
    _CORE_STOP_PHRASES,
    _REL_ROLE_FAMILIES,
    _contact_fact_signal_score,
    _compact_contact_timeline,
    extract_portrait_text,
    _contact_item_tokens,
    _extract_named_entities,
    _strip_fact_leadin,
    _relationship_role_family,
    _clean_contact_entry,
    _clause_is_redundant,
    compact_contact_items,
    compact_contact_profile,
    strings,
    timestamp,
    known_date,
    normalize_sections,
)

_STRUCTURED_SCHEMA_STATEMENTS = (
    "CREATE TABLE IF NOT EXISTS memory_events(owner TEXT,scope TEXT,id TEXT,data TEXT,"
    "revision INTEGER,deleted INTEGER DEFAULT 0,updated REAL,PRIMARY KEY(owner,scope,id))",
    "CREATE INDEX IF NOT EXISTS event_scope ON memory_events(owner,scope,deleted,updated)",
    "CREATE TABLE IF NOT EXISTS event_history(seq INTEGER PRIMARY KEY AUTOINCREMENT,owner TEXT,"
    "scope TEXT,id TEXT,revision INTEGER,data TEXT,reason TEXT,source_id TEXT,updated REAL)",
    "CREATE TABLE IF NOT EXISTS archive_projections(owner TEXT,scope TEXT,id TEXT,updated REAL,"
    "PRIMARY KEY(owner,scope,id))",
    "CREATE TABLE IF NOT EXISTS memory_reviews(owner TEXT,scope TEXT,archive_id TEXT,"
    "decision TEXT,preset_revision INTEGER,reason TEXT,updated REAL,PRIMARY KEY(owner,scope,archive_id))",
    "CREATE TABLE IF NOT EXISTS memory_links("
    "owner TEXT, scope TEXT, src_type TEXT, src_id TEXT,"
    "dst_type TEXT, dst_id TEXT, relation TEXT, weight REAL DEFAULT 1.0, updated REAL,"
    "PRIMARY KEY(owner, scope, src_type, src_id, dst_type, dst_id, relation))",
    "CREATE INDEX IF NOT EXISTS memory_links_src ON memory_links(owner, scope, src_type, src_id)",
    "CREATE INDEX IF NOT EXISTS memory_links_dst ON memory_links(owner, scope, dst_type, dst_id)",
)


class StructuredMemory:
    @staticmethod
    def _begin_immediate(db):
        if not db.in_transaction:
            db.execute("BEGIN IMMEDIATE")

    @contextmanager
    def _ro_connect(self):
        db_path = self._memory_graph_db_path()
        if not db_path:
            yield None
            return
        resolved = Path(db_path).resolve()
        if not resolved.is_file():
            yield None
            return
        with closing(sqlite3.connect(resolved.as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
            db.row_factory = sqlite3.Row
            yield db

    @staticmethod
    def _has_tables(db, *names):
        if db is None:
            return False
        existing = {str(r[0]) for r in db.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        return all(n in existing for n in names)

    @staticmethod
    def _fts_available(db):
        try:
            row = db.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='memory_events_fts'"
            ).fetchone()
            return bool(row)
        except sqlite3.Error:
            return False

    @staticmethod
    def _sync_event_fts(db, owner, scope, event_id, value, deleted):
        if not StructuredMemory._fts_available(db):
            return
        db.execute(
            "DELETE FROM memory_events_fts WHERE owner=? AND scope=? AND id=?",
            (owner, scope, event_id),
        )
        if deleted:
            return
        title = str(value.get("title", "") or "")
        summary = str(value.get("summary", "") or "")
        tags = " ".join(str(t) for t in value.get("tags", []) if t)
        people = " ".join(str(p) for p in value.get("people", []) if p)
        tokens = _fts_tokens(" ".join(part for part in (title, summary, tags, people) if part))
        db.execute(
            "INSERT INTO memory_events_fts(owner, scope, id, title, summary, tags, people, search_tokens) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (owner, scope, event_id, title, summary, tags, people, tokens),
        )

    @staticmethod
    def _sync_event_links(db, owner, scope, event_id, value, deleted, now):
        db.execute(
            "DELETE FROM memory_links WHERE owner=? AND scope=? AND dst_type='event' AND dst_id=? AND relation='participated'",
            (owner, scope, event_id),
        )
        if deleted:
            return
        for person in value.get("people", []) or []:
            uid = str(person or "").strip()
            if uid:
                db.execute(
                    "INSERT INTO memory_links(owner,scope,src_type,src_id,dst_type,dst_id,relation,weight,updated) "
                    "VALUES(?,?,'person',?,'event',?,'participated',1.0,?) "
                    "ON CONFLICT(owner,scope,src_type,src_id,dst_type,dst_id,relation) DO UPDATE SET updated=excluded.updated",
                    (owner, scope, uid, event_id, now),
                )

    @staticmethod
    def prepare_structured(db):
        for stmt in _STRUCTURED_SCHEMA_STATEMENTS:
            db.execute(stmt)
        try:
            db.execute(
                "CREATE VIRTUAL TABLE IF NOT EXISTS memory_events_fts USING fts5("
                "owner UNINDEXED, scope UNINDEXED, id UNINDEXED, "
                "title, summary, tags, people, search_tokens, tokenize='unicode61')"
            )
        except sqlite3.OperationalError:
            logging.getLogger("StructuredMemory").debug("FTS5 virtual table init skipped", exc_info=True)
        StructuredMemory.sync_and_compact_structured(db)

    @staticmethod
    def sync_and_compact_structured(db):
        try:
            if StructuredMemory._fts_available(db):
                # Backfill existing non-deleted events that are not yet indexed in FTS5.
                missing = db.execute(
                    "SELECT e.owner, e.scope, e.id, e.data, e.updated FROM memory_events e "
                    "WHERE e.deleted=0 AND NOT EXISTS ("
                    "  SELECT 1 FROM memory_events_fts f WHERE f.owner=e.owner AND f.scope=e.scope AND f.id=e.id"
                    ")"
                ).fetchall()
                for row in missing:
                    try:
                        value = json.loads(row["data"] if isinstance(row, sqlite3.Row) else row[3])
                    except (ValueError, TypeError):
                        continue
                    owner = row["owner"] if isinstance(row, sqlite3.Row) else row[0]
                    scope = row["scope"] if isinstance(row, sqlite3.Row) else row[1]
                    eid = row["id"] if isinstance(row, sqlite3.Row) else row[2]
                    updated = row["updated"] if isinstance(row, sqlite3.Row) else row[4]
                    StructuredMemory._sync_event_fts(db, owner, scope, eid, value, False)
                    StructuredMemory._sync_event_links(db, owner, scope, eid, value, False, updated or time.time())
            # Retroactively compact any existing overly long sentence-like tags (> 8 chars)
            all_events = db.execute(
                "SELECT owner, scope, id, data, deleted FROM memory_events WHERE deleted=0"
            ).fetchall()
            for row in all_events:
                try:
                    value = json.loads(row["data"] if isinstance(row, sqlite3.Row) else row[3])
                except (ValueError, TypeError):
                    continue
                raw_tags = value.get("tags")
                if not isinstance(raw_tags, list) or not any(isinstance(t, str) and (len(t) > 8 or "，" in t or "（" in t or "(" in t or "“" in t) for t in raw_tags):
                    continue
                owner = row["owner"] if isinstance(row, sqlite3.Row) else row[0]
                scope = row["scope"] if isinstance(row, sqlite3.Row) else row[1]
                eid = row["id"] if isinstance(row, sqlite3.Row) else row[2]
                compacted = compact_query_tags(
                    raw_tags,
                    fallback_text=str(value.get("title", "") or value.get("summary", "")),
                    limit=10,
                    max_len=8,
                )
                if compacted and compacted != raw_tags:
                    value["tags"] = compacted
                    db.execute(
                        "UPDATE memory_events SET data=? WHERE owner=? AND scope=? AND id=?",
                        (encoded(value), owner, scope, eid),
                    )
                    StructuredMemory._sync_event_fts(db, owner, scope, eid, value, False)
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='contacts'").fetchone():
                all_contacts = db.execute(
                    "SELECT owner, scope, user_id, profile FROM contacts WHERE deleted=0"
                ).fetchall()
                for row in all_contacts:
                    try:
                        value = json.loads(row["profile"] if isinstance(row, sqlite3.Row) else row[3])
                    except (ValueError, TypeError):
                        continue
                    raw_tags = value.get("tags")
                    if not isinstance(raw_tags, list) or not any(isinstance(t, str) and (len(t) > 8 or "，" in t or "（" in t) for t in raw_tags):
                        continue
                    owner = row["owner"] if isinstance(row, sqlite3.Row) else row[0]
                    scope = row["scope"] if isinstance(row, sqlite3.Row) else row[1]
                    uid = row["user_id"] if isinstance(row, sqlite3.Row) else row[2]
                    compacted = compact_query_tags(raw_tags, limit=12, max_len=8)
                    if compacted != raw_tags:
                        value["tags"] = compacted
                        db.execute(
                            "UPDATE contacts SET profile=? WHERE owner=? AND scope=? AND user_id=?",
                            (encoded(value), owner, scope, uid),
                        )
        except sqlite3.OperationalError:
            logging.getLogger("StructuredMemory").debug("FTS5 backfill skipped on structured DB", exc_info=True)

    def link_memory(self, owner, scope, src_type, src_id, dst_type, dst_id, relation, weight=1.0):
        """Record or update a directional memory graph link within the same (owner, scope)."""
        src_type, src_id = str(src_type or "").strip()[:40], str(src_id or "").strip()[:120]
        dst_type, dst_id = str(dst_type or "").strip()[:40], str(dst_id or "").strip()[:120]
        relation = str(relation or "").strip()[:60]
        if not all((src_type, src_id, dst_type, dst_id, relation)):
            raise ValueError("记忆关联节点与关系不能为空。")
        now = time.time()
        with self.connect() as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT INTO memory_links(owner,scope,src_type,src_id,dst_type,dst_id,relation,weight,updated) "
                "VALUES(?,?,?,?,?,?,?,?,?) "
                "ON CONFLICT(owner,scope,src_type,src_id,dst_type,dst_id,relation) "
                "DO UPDATE SET weight=excluded.weight, updated=excluded.updated",
                (owner, scope, src_type, src_id, dst_type, dst_id, relation, float(weight), now),
            )
        return {"src_type": src_type, "src_id": src_id, "dst_type": dst_type, "dst_id": dst_id,
                "relation": relation, "weight": float(weight), "updated": now}

    def related_links(self, owner, scope, src_type, src_id, *, relation="", limit=20):
        """Query outgoing and incoming graph links for a memory entity."""
        with self.connect() as db:
            rows = db.execute(
                "SELECT src_type, src_id, dst_type, dst_id, relation, weight, updated FROM memory_links "
                "WHERE owner=? AND scope=? "
                "AND ((src_type=? AND src_id=?) OR (dst_type=? AND dst_id=?)) "
                "AND (?='' OR relation=?) "
                "ORDER BY weight DESC, updated DESC LIMIT ?",
                (owner, scope, src_type, src_id, src_type, src_id, relation, relation, max(1, int(limit))),
            ).fetchall()
        return [dict(row) for row in rows]

    def search_memory(self, owner, scope, query, *, user_id="", tag="", limit=5, half_life_days=30.0, snippet_chars=240):
        """Hybrid ranked recall: BM25 (FTS5) + concise #tag boost + exponential time decay + memory_links graph boost."""
        raw_query = str(query or "").strip()
        inline_hash_tags = [m.group(1).strip() for m in _HASH_TAG_RE.finditer(raw_query)]
        explicit_tags = list(dict.fromkeys([
            *(t.strip().lstrip("#") for t in re.split(r"[,，、;|｜\s]+", str(tag or "").strip()) if t.strip().lstrip("#")),
            *inline_hash_tags,
        ]))
        clean_query = _HASH_TAG_RE.sub(lambda m: " " + m.group(1) + " ", raw_query).strip()
        query_keywords = compact_query_tags(
            [s.strip().lstrip("#") for s in re.split(r"[,，、;|｜\s]+", clean_query) if s.strip()],
            fallback_text=clean_query,
            limit=8,
            max_len=10,
        )
        terms = _fts_query_terms(" ".join([clean_query, *explicit_tags]))
        match_expr = _build_fts_match(terms)
        now = time.time()
        tau = max(86400.0, float(half_life_days) * 86400.0)
        scored = {}

        with self.connect() as db:
            has_filter = bool(user_id or explicit_tags)
            fetch_limit = max(200, int(limit) * 20) if has_filter else max(20, int(limit) * 6)
            # 1. Single indexed FTS5 MATCH query when available
            if match_expr and self._fts_available(db):
                try:
                    fts_rows = db.execute(
                        "SELECT e.id, e.data, e.revision, e.updated, bm25(memory_events_fts) AS rank "
                        "FROM memory_events_fts "
                        "JOIN memory_events e ON e.owner=memory_events_fts.owner AND e.scope=memory_events_fts.scope AND e.id=memory_events_fts.id "
                        "WHERE memory_events_fts.owner=? AND memory_events_fts.scope=? AND e.deleted=0 AND memory_events_fts MATCH ? "
                        "ORDER BY rank LIMIT ?",
                        (owner, scope, match_expr, fetch_limit),
                    ).fetchall()
                    for row in fts_rows:
                        # SQLite bm25() returns negative values where more negative = better match.
                        bm25_pos = max(0.0, -float(row["rank"]))
                        bm25_norm = bm25_pos / (1.0 + bm25_pos)
                        scored[row["id"]] = (row, bm25_norm)
                except sqlite3.OperationalError:
                    logging.getLogger("StructuredMemory").debug("FTS5 search_memory fallback triggered", exc_info=True)

            # 2. Fallback substring or tag recall if FTS5 yielded nothing
            if not scored and (raw_query or explicit_tags):
                probe_terms = [k.lower() for k in ([*explicit_tags, *query_keywords] or [raw_query]) if k]
                sub_rows = db.execute(
                    "SELECT id, data, revision, updated FROM memory_events "
                    "WHERE owner=? AND scope=? AND deleted=0 "
                    "ORDER BY updated DESC LIMIT ?",
                    (owner, scope, max(fetch_limit, 120)),
                ).fetchall()
                for row in sub_rows:
                    data_lower = str(row["data"] or "").lower()
                    if any(pt in data_lower for pt in probe_terms):
                        scored[row["id"]] = (row, 0.55)

            # 3. Graph boost from memory_links (person participation & task-turn causality)
            person_linked_ids = set()
            linked_event_weights = {}
            if user_id:
                for row in db.execute(
                    "SELECT dst_id, SUM(weight) AS w FROM memory_links "
                    "WHERE owner=? AND scope=? AND src_type='person' AND src_id=? AND dst_type='event' "
                    "GROUP BY dst_id",
                    (owner, scope, str(user_id)),
                ).fetchall():
                    person_linked_ids.add(row["dst_id"])
                    linked_event_weights[row["dst_id"]] = float(row["w"] or 1.0)
            for row in db.execute(
                "SELECT dst_id, SUM(weight) AS w FROM memory_links "
                "WHERE owner=? AND scope=? AND dst_type='event' AND relation='spawned_task' "
                "GROUP BY dst_id",
                (owner, scope),
            ).fetchall():
                linked_event_weights[row["dst_id"]] = linked_event_weights.get(row["dst_id"], 0.0) + 0.5 * float(row["w"] or 1.0)

            results = []
            for eid, (row, bm25_score) in scored.items():
                value = {**json.loads(row["data"]), "id": row["id"], "revision": row["revision"]}
                if user_id and user_id not in value.get("people", []) and eid not in person_linked_ids:
                    continue
                raw_tags = [str(t).strip() for t in value.get("tags", []) if str(t).strip()]
                event_tags = compact_query_tags(
                    raw_tags,
                    fallback_text=str(value.get("title", "") or value.get("summary", "")),
                    limit=10,
                    max_len=8,
                ) or raw_tags
                event_tags_lower = [t.lower() for t in event_tags]
                raw_tags_lower = [t.lower() for t in raw_tags]
                if explicit_tags:
                    if not any(
                        any(et.lower() == ev_t or et.lower() in ev_t or ev_t in et.lower() for ev_t in (*event_tags_lower, *raw_tags_lower))
                        for et in explicit_tags
                    ):
                        continue
                title = str(value.get("title", "")).strip()
                summary = str(value.get("summary", "")).strip()
                haystack = " ".join((
                    title,
                    summary,
                    " ".join(event_tags),
                    " ".join(str(p) for p in value.get("people", [])),
                )).lower()
                if terms:
                    matched_terms = sum(1 for t in terms if t in haystack)
                    coverage = matched_terms / len(terms)
                else:
                    coverage = 0.0
                # Direct tag hit bonus: reward reusable concise query tags matching the query keywords
                tag_bonus = 0.0
                probe_keys = [k.lower() for k in [*explicit_tags, *query_keywords] if k]
                if probe_keys and event_tags_lower:
                    exact_hits = sum(1 for pk in probe_keys if pk in event_tags_lower)
                    partial_hits = sum(1 for pk in probe_keys if any(pk in ev_t or ev_t in pk for ev_t in event_tags_lower))
                    if exact_hits:
                        tag_bonus = min(0.35, 0.22 * exact_hits)
                    elif partial_hits:
                        tag_bonus = min(0.20, 0.12 * partial_hits)
                # Combine BM25 with explicit term coverage + tag match bonus
                relevance = min(1.0, 0.45 * bm25_score + 0.45 * coverage + tag_bonus)
                updated = float(row["updated"] or now)
                age_seconds = max(0.0, now - updated)
                time_decay = math.exp(-age_seconds / tau)
                graph_raw = linked_event_weights.get(eid, 0.0)
                if user_id and user_id in value.get("people", []):
                    graph_raw += 0.5
                graph_boost = graph_raw / (1.0 + graph_raw) if graph_raw > 0 else 0.0
                final_score = round(0.60 * relevance + 0.25 * time_decay + 0.15 * graph_boost, 4)
                combined = f"{title}：{summary}" if title and summary and title not in summary else (summary or title)
                tag_prefix = ("[" + " ".join(f"#{t}" for t in event_tags[:4]) + "] ") if event_tags else ""
                results.append({
                    **value,
                    "tags": event_tags,
                    "score": final_score,
                    "snippet": (tag_prefix + combined)[:max(40, int(snippet_chars))],
                })
            results.sort(key=lambda item: (item["score"], timestamp(item.get("started_at", "")), item["id"]), reverse=True)
            top = results[:max(1, int(limit))]
            for item in top:
                link_rows = db.execute(
                    "SELECT src_type, src_id, dst_type, dst_id, relation, weight, updated FROM memory_links "
                    "WHERE owner=? AND scope=? "
                    "AND ((src_type='event' AND src_id=?) OR (dst_type='event' AND dst_id=?)) "
                    "ORDER BY weight DESC, updated DESC LIMIT 6",
                    (owner, scope, item["id"], item["id"]),
                ).fetchall()
                item["links"] = [dict(lr) for lr in link_rows]
            return {"events": top, "terms": terms, "query_tags": query_keywords, "total": len(results)}

    def event(self, owner, scope, event_id):
        with self.connect() as db:
            row = db.execute("SELECT * FROM memory_events WHERE owner=? AND scope=? AND id=?", (owner, scope, event_id)).fetchone()
        return {**json.loads(row["data"]), "id": row["id"], "revision": row["revision"], "deleted": bool(row["deleted"])} if row else {"id": event_id, "revision": 0, "state": "missing"}

    def events(self, owner, scope, *, query="", user_id="", tag="", since="", until="", offset=0, limit=20):
        since, until = timestamp(since), timestamp(until, end_of_day=True)
        raw_query = str(query or "").strip()
        inline_hash_tags = [m.group(1).strip().lower() for m in _HASH_TAG_RE.finditer(raw_query)]
        explicit_tags = list(dict.fromkeys([
            *(t.strip().lstrip("#").lower() for t in re.split(r"[,，、;|｜\s]+", str(tag or "").strip()) if t.strip().lstrip("#")),
            *inline_hash_tags,
        ]))
        query_tokens = [
            tok.lstrip("#").lower()
            for tok in re.split(r"[,，、;|｜\s]+", raw_query)
            if tok.lstrip("#").strip()
        ]
        with self.connect() as db:
            rows = db.execute("SELECT * FROM memory_events WHERE owner=? AND scope=? AND deleted=0",
                              (owner, scope)).fetchall()
        result = []
        for row in rows:
            value = {**json.loads(row["data"]), "id": row["id"], "revision": row["revision"]}
            raw_tags = [str(t).strip() for t in value.get("tags", []) if str(t).strip()]
            compacted_tags = compact_query_tags(
                raw_tags,
                fallback_text=str(value.get("title", "") or value.get("summary", "")),
                limit=10,
                max_len=8,
            ) or raw_tags
            value["tags"] = compacted_tags
            if query_tokens:
                searchable = (json.dumps(value, ensure_ascii=False) + " " + " ".join(raw_tags)).lower()
                if not all(tok in searchable for tok in query_tokens):
                    continue
            stamp = timestamp(value.get("started_at", ""))
            ev_tags = [t.lower() for t in (*compacted_tags, *raw_tags)]
            if user_id and user_id not in value.get("people", []):
                continue
            if explicit_tags and not any(any(et == ev_t or et in ev_t or ev_t in et for ev_t in ev_tags) for et in explicit_tags):
                continue
            if since and stamp < since or until and stamp > until:
                continue
            result.append(value)
        result.sort(key=lambda item: (timestamp(item.get("started_at", "")), item["id"]), reverse=True)
        return {"events": result[offset:offset + limit], "next_offset": offset + limit if len(result) > offset + limit else None}

    def edit_event(self, owner, scope, event_id, revision, reason, source_id, *, delete=False, **changes):
        for field in ("started_at", "ended_at"):
            if changes.get(field):
                timestamp(changes[field])  # Reject invalid dates before mutating memory.
        if "tags" in changes:
            changes["tags"] = compact_query_tags(
                changes["tags"],
                fallback_text=str(changes.get("title", "") or changes.get("summary", "")),
                limit=10,
                max_len=8,
            )
        event_id = event_id or hashlib.sha256(encoded([owner, scope, changes.get("started_at", ""), changes.get("title", "")]).encode()).hexdigest()[:24]
        with self.connect() as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM memory_events WHERE owner=? AND scope=? AND id=?", (owner, scope, event_id)).fetchone()
            current = row["revision"] if row else 0
            value = {**(json.loads(row["data"]) if row else {}), **changes}
            if row and current == revision + 1 and bool(row["deleted"]) == delete and json.loads(row["data"]) == value:
                return {**value, "id": event_id, "revision": current, "deleted": delete}
            if current != revision:
                raise ConsoleFileError("REVISION_CONFLICT", "事件已变化，请先 events show 获取最新 revision。")
            if row and bool(row["deleted"]) == delete and json.loads(row["data"]) == value:
                return {**value, "id": event_id, "revision": current, "deleted": delete}
            if not delete and not str(value.get("title", "")).strip():
                raise ValueError("事件需要明确标题。")
            now = time.time()
            db.execute("INSERT INTO memory_events VALUES(?,?,?,?,?,?,?) ON CONFLICT(owner,scope,id) DO UPDATE SET "
                "data=excluded.data,revision=excluded.revision,deleted=excluded.deleted,updated=excluded.updated",
                (owner, scope, event_id, encoded(value), current + 1, int(delete), now))
            self._sync_event_fts(db, owner, scope, event_id, value, bool(delete))
            self._sync_event_links(db, owner, scope, event_id, value, bool(delete), now)
            db.execute("INSERT INTO event_history(owner,scope,id,revision,data,reason,source_id,updated) VALUES(?,?,?,?,?,?,?,?)",
                (owner, scope, event_id, current + 1, encoded({**value, "deleted": delete}), reason, source_id, now))
        return self.event(owner, scope, event_id)

    def event_history(self, owner, scope, event_id, limit=20):
        with self.connect() as db:
            rows = db.execute("SELECT revision,data,reason,source_id,updated FROM event_history WHERE owner=? AND scope=? AND id=? ORDER BY seq DESC LIMIT ?",
                              (owner, scope, event_id, limit)).fetchall()
        return {"history": [{**dict(row), "data": json.loads(row["data"])} for row in rows]}

    def ingest_archive(self, owner, scope, archive_id, payload):
        """Idempotently project complete archives; preserve explicit tombstones."""
        with self.connect() as db:
            self._begin_immediate(db)
            if db.execute("SELECT 1 FROM archive_projections WHERE owner=? AND scope=? AND id=?", (owner, scope, archive_id)).fetchone():
                return
            self._project_archive(owner, scope, archive_id, payload)
            db.execute("INSERT OR IGNORE INTO archive_projections VALUES(?,?,?,?)", (owner, scope, archive_id, time.time()))

    def recover_projections(self):
        """Backfill legacy archives and retry interrupted projections on open."""
        with self.connect() as db:
            rows = db.execute("SELECT a.* FROM identity_archives a LEFT JOIN archive_projections p "
                "ON a.owner=p.owner AND a.scope=p.scope AND a.id=p.id WHERE p.id IS NULL ORDER BY a.updated").fetchall()
        for row in rows:
            try:
                self.ingest_archive(row["owner"], row["scope"], row["id"], json.loads(row["payload"]))
            except (ValueError, OSError) as error:
                logging.getLogger("StructuredMemory").warning("归档投影保留待恢复：%s (%s)", row["id"], type(error).__name__)

    def _project_archive(self, owner, scope, archive_id, payload):
        sections = normalize_sections(payload)
        participants = payload.get("participants", {})
        participants = {str(key): value for key, value in participants.items()} if isinstance(participants, dict) else {}
        known = set(participants) if isinstance(participants, dict) else set()
        known.update(str(row["user_id"]) for row in sections["people"] if self.get(owner, scope, row["user_id"]).get("state") != "missing")
        for user_id, person in participants.items() if isinstance(participants, dict) else []:
            if not isinstance(person, dict) or person.get("role") != "assistant":
                self.observe(owner, scope, str(user_id), (person.get("nickname") if isinstance(person, dict) else person) or str(user_id))
        started = known_date(payload.get("session_start") or payload.get("started_at") or "")
        ended = known_date(payload.get("session_end") or payload.get("ended_at") or started)
        if not sections["events"]:
            descriptions = strings(payload.get("notable_events"), limit=30, width=3000)
            if not descriptions and payload.get("summary"):
                descriptions = [str(payload["summary"])[:3000]]
            sections["events"] = [{"title": text[:100], "summary": text, "started_at": started, "ended_at": ended,
                "tags": compact_query_tags(payload.get("key_topics"), fallback_text=text, limit=8, max_len=8),
                "people": [str(user) for user, person in participants.items() if not isinstance(person, dict) or person.get("role") != "assistant"], "status": "historical", "evidence": []} for text in descriptions]
        for event in sections["events"]:
            explicit_id = event.get("id", "")
            event_id = explicit_id or hashlib.sha256(encoded([owner, scope, event.get("started_at") or started, event["title"]]).encode()).hexdigest()[:24]
            current = self.event(owner, scope, event_id)
            if current.get("deleted"):
                continue
            deletion = event.get("operation") == "delete"
            if deletion and current.get("state") == "missing":
                continue
            value = {key: event[key] for key in ("title", "summary", "status", "tags", "evidence") if key in event}
            value["tags"] = compact_query_tags(value.get("tags"), fallback_text=value.get("title", "") or value.get("summary", ""), limit=10, max_len=8)
            value.update(started_at=event.get("started_at") or started, ended_at=event.get("ended_at") or ended,
                         people=[user for user in event.get("people", []) if user in known])
            value["sources"] = list(dict.fromkeys([*current.get("sources", []), archive_id]))[-40:]
            self.edit_event(owner, scope, event_id, current["revision"], "归档核对事件", archive_id, delete=deletion, **value)
            if not deletion and archive_id:
                self.link_memory(owner, scope, "archive", str(archive_id), "event", event_id, "archived_in", weight=1.0)
        portraits = payload.get("member_portraits", {})
        if isinstance(portraits, dict):
            represented = {row["user_id"] for row in sections["people"]}
            for user, text in portraits.items():
                uid = str(user)
                if uid in known and uid not in represented:
                    clean_portrait = extract_portrait_text(text)
                    if clean_portrait:
                        sections["people"].append({"user_id": uid, "facts": [clean_portrait], "tags": []})
        for person in sections["people"]:
            user = person["user_id"]
            current = self.get(owner, scope, user)
            if user not in known or current.get("deleted"):
                continue
            if isinstance(participants.get(user), dict) and participants[user].get("role") == "assistant":
                continue
            merged_profile = {
                key: current.get(key)
                for key in ("preferred_name", "aliases", "notes", "habits", "facts", "preferences", "relationships", "tags", "timeline")
                if current.get(key) not in (None, "", [])
            }
            for field in ("facts", "preferences", "relationships", "tags"):
                old = current.get(field, []) if isinstance(current.get(field), list) else []
                removed = set(person.get("remove_" + field, []))
                merged_profile[field] = [*(item for item in old if item not in removed), *person.get(field, [])]
            if "preferred_name" in person:
                merged_profile["preferred_name"] = person["preferred_name"]
            compacted = compact_contact_profile(merged_profile)
            changes = {
                field: compacted.get(field, [])
                for field in ("facts", "preferences", "relationships", "tags")
            }
            if "preferred_name" in compacted:
                changes["preferred_name"] = compacted["preferred_name"]
            for opt_field in ("notes", "habits", "aliases"):
                if opt_field in compacted and compacted[opt_field] != current.get(opt_field):
                    changes[opt_field] = compacted[opt_field]
            evidence = {"archive_id": archive_id, "at": ended or started, "evidence": person.get("evidence", [])}
            changes["timeline"] = [*(item for item in current.get("timeline", []) if item.get("archive_id") != archive_id), evidence][-30:]
            if person.get("operation") == "delete" or any(current.get(field) != value for field, value in changes.items()):
                self.edit_contact(owner, scope, user, current["revision"], "归档核对人物资料", archive_id,
                    delete=person.get("operation") == "delete", **changes)
        self._sync_memory_graph(owner, scope, {**payload, "events": sections["events"], "people": sections["people"]})

    def compact_contacts(self, *, owner: str = "", scope: str = "") -> dict:
        """Compact existing stored contact records in-place to remove dict-reprs, duplicates, and transient noise."""
        updated_count = 0
        bytes_before = 0
        bytes_after = 0
        with self.connect() as db:
            sql = "SELECT owner, scope, user_id, profile, revision FROM contacts WHERE deleted=0"
            params = []
            if owner:
                sql += " AND owner=?"
                params.append(owner)
            if scope:
                sql += " AND scope=?"
                params.append(scope)
            rows = db.execute(sql, tuple(params)).fetchall()
        for row in rows:
            raw_json = row["profile"] or "{}"
            try:
                profile = json.loads(raw_json)
            except (ValueError, TypeError):
                continue
            if not isinstance(profile, dict) or not profile:
                continue
            bytes_before += len(raw_json)
            compacted = compact_contact_profile(profile)
            new_json = encoded(compacted)
            bytes_after += len(new_json)
            if compacted != profile:
                self.edit_contact(
                    row["owner"],
                    row["scope"],
                    row["user_id"],
                    row["revision"],
                    "通讯录精简去重优化",
                    "compact_contacts",
                    **compacted,
                )
                updated_count += 1
        return {
            "checked": len(rows),
            "updated": updated_count,
            "bytes_before": bytes_before,
            "bytes_after": bytes_after,
        }

    def review_archive(self, owner, scope, archive_id, decision, revision, reason):
        if decision not in ("keep", "update") or not str(reason).strip():
            raise ValueError("复盘需明确 keep/update，并提供具体依据。")
        with self.connect() as db:
            if not db.in_transaction:
                db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT payload FROM identity_archives WHERE id=? AND owner=? AND scope=?", (archive_id, owner, scope)).fetchone()
            if not row:
                raise PermissionError("归档不属于当前人物和会话。")
            payload = json.loads(row[0])
            current = db.execute("SELECT revision FROM presets WHERE owner=?", (owner,)).fetchone()
            current_revision = current[0] if current else 0
            if revision != current_revision:
                raise ConsoleFileError("REVISION_CONFLICT", "成长预设已变化，请重新 preset show 后提交复盘。")
            if decision == "update" and current_revision <= payload.get("preset_revision", 0):
                raise ValueError("update 需要先通过 preset update 落实有依据的改变。")
            db.execute("INSERT INTO memory_reviews VALUES(?,?,?,?,?,?,?) ON CONFLICT(owner,scope,archive_id) DO UPDATE SET "
                "decision=excluded.decision,preset_revision=excluded.preset_revision,reason=excluded.reason,updated=excluded.updated",
                (owner, scope, archive_id, decision, revision, reason, time.time()))
        return {"archive_id": archive_id, "state": "reviewed", "decision": decision, "preset_revision": revision}

    def reviewed(self, owner, scope):
        with self.connect() as db:
            return {row[0] for row in db.execute("SELECT archive_id FROM memory_reviews WHERE owner=? AND scope=?", (owner, scope))}

    def memory_index(self, owner, scope, user_id=""):
        with self.connect() as db:
            counts = {"events": db.execute("SELECT COUNT(*) FROM memory_events WHERE owner=? AND scope=? AND deleted=0", (owner, scope)).fetchone()[0],
                      "people": db.execute("SELECT COUNT(*) FROM contacts WHERE owner=? AND scope=? AND deleted=0", (owner, scope)).fetchone()[0]}
        recent = self.events(owner, scope, user_id=user_id, limit=4)["events"]
        return {**counts, "recent_events": [{key: row.get(key) for key in ("id", "title", "started_at", "status", "tags", "people")} for row in recent],
                "query": "events list(query,user_id,tag,since,until) 查事件与时间线；contacts list/show 查人物事实、偏好、关系与来源。"}


    def _memory_graph_db_path(self):
        return getattr(self, "path", None) or getattr(self, "db_path", None)

    def _sync_memory_graph(self, owner, scope, payload):
        """Mirror archive digest into the SQLite WAL undirected MemoryGraph on the same DB file."""
        db_path = self._memory_graph_db_path()
        if not db_path or not isinstance(payload, dict):
            return
        try:
            from memory_graph import MemoryGraph
            active_conn = getattr(getattr(self, "_connections", None), "active", None)
            MemoryGraph(db_path, conn=active_conn).ingest_digest(str(owner), str(scope), payload)
        except Exception:
            logging.getLogger(__name__).debug("MemoryGraph sync skipped for %s/%s", owner, scope, exc_info=True)

    def query_memory_graph(self, owner, scope, *, tags=(), max_items=8, max_chars=900):
        """Bounded tag recall from the unified SQLite MemoryGraph."""
        db_path = self._memory_graph_db_path()
        if not db_path:
            return {"items": [], "context": "", "truncated": False, "chars": 0}
        from memory_graph import MemoryGraph
        active_conn = getattr(getattr(self, "_connections", None), "active", None)
        return MemoryGraph(db_path, conn=active_conn).query_by_tags(
            str(owner), str(scope), tags=tags, max_items=max_items, max_chars=max_chars
        )

    def memory_graph_relationships(self, owner, scope, user_id, *, max_peers=6, max_chars=420):
        """Return symmetric person relationship summary from MemoryGraph."""
        db_path = self._memory_graph_db_path()
        if not db_path:
            return ""
        from memory_graph import MemoryGraph
        active_conn = getattr(getattr(self, "_connections", None), "active", None)
        return MemoryGraph(db_path, conn=active_conn).person_relationship_summary(
            str(owner), str(scope), str(user_id), max_peers=max_peers, max_chars=max_chars
        )


    def inner_state(self):
        """Return an InnerStateStore sharing the same SQLite DB and active transaction connection."""
        db_path = self._memory_graph_db_path()
        if not db_path:
            return None
        from inner_state import InnerStateStore
        active_conn = getattr(getattr(self, "_connections", None), "active", None)
        return InnerStateStore(db_path, conn=active_conn)

    def unified_memory(self):
        """Return a QQBot v2.1 UnifiedMemoryEngine sharing the same SQLite DB and active connection."""
        db_path = self._memory_graph_db_path()
        if not db_path:
            return None
        from memory_v2 import UnifiedMemoryEngine
        active_conn = getattr(getattr(self, "_connections", None), "active", None)
        return UnifiedMemoryEngine(db_path, conn=active_conn)

    def recall_unified_memory(self, owner, scope, query, *, user_id="", tags=(), limit_per_dim=4, max_chars=900):
        """4D fused recall (semantic + episodic + graph + stances) backed by UnifiedMemoryEngine."""
        engine = self.unified_memory()
        if engine is None:
            return {"semantic": [], "episodic": [], "graph_items": [], "relationship_summary": "", "stances": [], "prompt_block": ""}
        return engine.recall_unified(
            str(owner), str(scope), str(query or ""),
            user_id=str(user_id or ""), tags=tags, limit_per_dim=limit_per_dim, max_chars=max_chars,
        )

    # ------------------------------------------------------------------
    # Public Studio / Admin Read-Only Query API (never creates empty DB)
    # ------------------------------------------------------------------
    def list_events_admin(self, owner: str = "", scope: str = "", *, query: str = "", limit: int = 300):
        ow = str(owner or "").strip()
        sc = str(scope or "").strip()
        q = str(query or "").strip()
        lim = max(1, min(500, int(limit)))
        with self._ro_connect() as db:
            if not self._has_tables(db, "memory_events"):
                return []
            clauses = ["deleted=0"]
            args = []
            if ow:
                clauses.append("owner=?")
                args.append(ow)
            if sc:
                clauses.append("scope=?")
                args.append(sc)
            if q:
                clauses.append("(instr(lower(id), lower(?))>0 OR instr(lower(data), lower(?))>0)")
                args.extend([q, q])
            rows = db.execute(
                f"SELECT owner, scope, id, data, revision, updated FROM memory_events WHERE {' AND '.join(clauses)} ORDER BY updated DESC LIMIT ?",
                (*args, lim),
            ).fetchall()
        out = []
        for r in rows:
            try:
                data = json.loads(r["data"] or "{}")
            except (ValueError, TypeError):
                data = {}
            out.append({
                "owner": r["owner"],
                "scope": r["scope"],
                "id": r["id"],
                "revision": int(r["revision"]),
                "updated": float(r["updated"]),
                "data": data,
            })
        return out

    def table_records(self, table: str, *, order: str = "rowid", limit: int = 100):
        with self._ro_connect() as db:
            if not self._has_tables(db, table):
                return []
            valid_cols = {"rowid", "_rowid_", "oid"} | {
                row[1] for row in db.execute(f'PRAGMA table_info("{table}")').fetchall()
            }
            if order not in valid_cols:
                raise ValueError(f"Invalid order column: {order!r}")
            return [
                dict(row)
                for row in db.execute(
                    f'SELECT * FROM "{table}" ORDER BY "{order}" DESC LIMIT ?',
                    (max(1, min(500, int(limit))),),
                ).fetchall()
            ]

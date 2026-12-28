"""Undirected weighted memory graph & contact relationship graph with bounded tag recall.

Zero external dependencies (pure stdlib + SQLite WAL). Backward-compatible with existing
memory_digest JSON schemas via `ingest_digest()`.
"""
from __future__ import annotations

from contextlib import closing, contextmanager
import json
import math
from pathlib import Path
import sqlite3
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

from memory_guard import mark_schema_ready, schema_is_ready


_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS mg_nodes (
        namespace TEXT NOT NULL,
        scope TEXT NOT NULL,
        node_id TEXT NOT NULL,
        kind TEXT NOT NULL,
        label TEXT NOT NULL,
        summary TEXT DEFAULT '',
        tags_json TEXT DEFAULT '[]',
        meta_json TEXT DEFAULT '{}',
        weight REAL DEFAULT 1.0,
        updated_at REAL NOT NULL,
        PRIMARY KEY (namespace, scope, node_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mg_edges (
        namespace TEXT NOT NULL,
        scope TEXT NOT NULL,
        u TEXT NOT NULL,
        v TEXT NOT NULL,
        relation TEXT NOT NULL DEFAULT 'related',
        weight REAL NOT NULL DEFAULT 1.0,
        updated_at REAL NOT NULL,
        PRIMARY KEY (namespace, scope, u, v, relation)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS mg_node_tags (
        namespace TEXT NOT NULL,
        scope TEXT NOT NULL,
        tag TEXT NOT NULL,
        node_id TEXT NOT NULL,
        weight REAL NOT NULL DEFAULT 1.0,
        PRIMARY KEY (namespace, scope, tag, node_id)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_mg_edges_u ON mg_edges(namespace, scope, u)",
    "CREATE INDEX IF NOT EXISTS idx_mg_edges_v ON mg_edges(namespace, scope, v)",
    "CREATE INDEX IF NOT EXISTS idx_mg_tags ON mg_node_tags(namespace, scope, tag)",
)


class MemoryGraph:
    """Persistent undirected weighted graph for episodic memories, tags, and person relationships."""

    def __init__(self, db_path: str | Path, *, conn: Optional[sqlite3.Connection] = None, read_only: bool = False):
        self.path = Path(db_path)
        self._external_conn = conn
        self._read_only = bool(read_only)
        if not self._read_only and self._external_conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self._read_only and (self._external_conn is not None or not schema_is_ready("MemoryGraph", self.path)):
            self._init_schema()
            if self._external_conn is None:
                mark_schema_ready("MemoryGraph", self.path)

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
            raise PermissionError("MemoryGraph opened in read_only mode")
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
        with self._tx() as db:
            for stmt in _SCHEMA_STATEMENTS:
                db.execute(stmt)

    @staticmethod
    def _canonical_pair(a: str, b: str) -> Tuple[str, str]:
        return (a, b) if a <= b else (b, a)

    @staticmethod
    def _clean_tags(tags: Iterable[str]) -> List[str]:
        out: List[str] = []
        seen = set()
        for raw in tags or ():
            t = str(raw or "").strip().lstrip("#")[:32]
            if t and t.lower() not in seen:
                seen.add(t.lower())
                out.append(t)
        return out[:16]

    def upsert_node(
        self,
        namespace: str,
        scope: str,
        node_id: str,
        *,
        kind: str,
        label: str,
        summary: str = "",
        tags: Iterable[str] = (),
        metadata: Optional[Dict[str, Any]] = None,
        weight: float = 1.0,
        now: Optional[float] = None,
    ) -> None:
        ts = time.time() if now is None else float(now)
        clean_tags = self._clean_tags(tags)
        with self._tx() as db:
            db.execute(
                """
                INSERT INTO mg_nodes(namespace, scope, node_id, kind, label, summary, tags_json, meta_json, weight, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(namespace, scope, node_id) DO UPDATE SET
                    kind=excluded.kind,
                    label=excluded.label,
                    summary=CASE WHEN excluded.summary != '' THEN excluded.summary ELSE mg_nodes.summary END,
                    tags_json=excluded.tags_json,
                    meta_json=excluded.meta_json,
                    weight=MIN(20.0, MAX(mg_nodes.weight, excluded.weight) + 0.15),
                    updated_at=excluded.updated_at
                """,
                (
                    namespace,
                    scope,
                    node_id,
                    kind,
                    label[:120],
                    summary[:600],
                    json.dumps(clean_tags, ensure_ascii=False),
                    json.dumps(metadata or {}, ensure_ascii=False),
                    float(weight),
                    ts,
                ),
            )
            db.execute(
                "DELETE FROM mg_node_tags WHERE namespace=? AND scope=? AND node_id=?",
                (namespace, scope, node_id),
            )
            for tag in clean_tags:
                db.execute(
                    "INSERT OR REPLACE INTO mg_node_tags(namespace, scope, tag, node_id, weight) VALUES (?, ?, ?, ?, ?)",
                    (namespace, scope, tag.lower(), node_id, float(weight)),
                )

    def link(
        self,
        namespace: str,
        scope: str,
        a: str,
        b: str,
        *,
        relation: str = "related",
        weight_delta: float = 1.0,
        now: Optional[float] = None,
    ) -> None:
        """Create or reinforce an undirected weighted edge (u <= v)."""
        if not a or not b or a == b:
            return
        u, v = self._canonical_pair(str(a), str(b))
        ts = time.time() if now is None else float(now)
        with self._tx() as db:
            db.execute(
                """
                INSERT INTO mg_edges(namespace, scope, u, v, relation, weight, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(namespace, scope, u, v, relation) DO UPDATE SET
                    weight=MIN(50.0, mg_edges.weight + excluded.weight),
                    updated_at=excluded.updated_at
                """,
                (namespace, scope, u, v, relation[:48], max(0.1, float(weight_delta)), ts),
            )

    def record_person_relation(
        self,
        namespace: str,
        scope: str,
        user_a: str,
        user_b: str,
        *,
        name_a: str = "",
        name_b: str = "",
        relation: str = "interacted",
        weight_delta: float = 1.0,
        now: Optional[float] = None,
    ) -> None:
        na, nb = f"person:{user_a}", f"person:{user_b}"
        self.upsert_node(namespace, scope, na, kind="person", label=name_a or str(user_a), now=now)
        self.upsert_node(namespace, scope, nb, kind="person", label=name_b or str(user_b), now=now)
        self.link(namespace, scope, na, nb, relation=relation, weight_delta=weight_delta, now=now)

    def traverse(
        self,
        namespace: str,
        scope: str,
        seed_ids: Iterable[str],
        *,
        depth: int = 2,
        limit: int = 12,
        half_life_days: float = 30.0,
        now: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """Multi-hop time-decayed undirected weighted graph traversal."""
        ts = time.time() if now is None else float(now)
        decay_lambda = math.log(2.0) / max(1.0, half_life_days * 86400.0)
        frontier: Dict[str, float] = {str(s): 1.0 for s in seed_ids if s}
        scores: Dict[str, float] = dict(frontier)
        with self._ro() as db:
            if not self._has_tables(db, "mg_nodes", "mg_edges"):
                return []
            for hop in range(max(1, int(depth))):
                if not frontier:
                    break
                next_frontier: Dict[str, float] = {}
                hop_damp = 0.65 ** (hop + 1)
                for node_id, base_score in frontier.items():
                    rows = db.execute(
                        """
                        SELECT u, v, relation, weight, updated_at FROM mg_edges
                        WHERE namespace=? AND scope=? AND (u=? OR v=?)
                        """,
                        (namespace, scope, node_id, node_id),
                    ).fetchall()
                    for row in rows:
                        nbr = row["v"] if row["u"] == node_id else row["u"]
                        age = max(0.0, ts - float(row["updated_at"]))
                        eff_w = float(row["weight"]) * math.exp(-decay_lambda * age)
                        contrib = base_score * hop_damp * math.log1p(eff_w)
                        if contrib > 0.01:
                            scores[nbr] = scores.get(nbr, 0.0) + contrib
                            next_frontier[nbr] = max(next_frontier.get(nbr, 0.0), contrib)
                frontier = next_frontier

            if not scores:
                return []
            ordered = sorted(scores.items(), key=lambda x: -x[1])[:limit]
            out: List[Dict[str, Any]] = []
            for nid, sc in ordered:
                row = db.execute(
                    "SELECT * FROM mg_nodes WHERE namespace=? AND scope=? AND node_id=?",
                    (namespace, scope, nid),
                ).fetchone()
                if row:
                    out.append(
                        {
                            "node_id": row["node_id"],
                            "kind": row["kind"],
                            "label": row["label"],
                            "summary": row["summary"],
                            "tags": json.loads(row["tags_json"] or "[]"),
                            "score": round(sc, 4),
                        }
                    )
            return out

    def query_by_tags(
        self,
        namespace: str,
        scope: str,
        tags: Iterable[str],
        *,
        max_items: int = 8,
        max_chars: int = 900,
        expand_hops: int = 1,
    ) -> Dict[str, Any]:
        """Bounded tag-indexed recall with optional 1-hop undirected graph expansion."""
        clean = [t.lower() for t in self._clean_tags(tags)]
        if not clean:
            return {"items": [], "context": ""}
        seeds: List[str] = []
        with self._ro() as db:
            if not self._has_tables(db, "mg_node_tags"):
                return {"items": [], "context": ""}
            placeholders = ",".join("?" for _ in clean)
            rows = db.execute(
                f"""
                SELECT node_id, SUM(weight) AS total_w
                FROM mg_node_tags
                WHERE namespace=? AND scope=? AND tag IN ({placeholders})
                GROUP BY node_id
                ORDER BY total_w DESC
                LIMIT ?
                """,
                (namespace, scope, *clean, max_items * 2),
            ).fetchall()
            seeds = [r["node_id"] for r in rows]
        if not seeds:
            return {"items": [], "context": ""}
        items = self.traverse(namespace, scope, seeds, depth=max(1, expand_hops), limit=max_items)
        lines: List[str] = []
        used = 0
        kept: List[Dict[str, Any]] = []
        for item in items:
            tag_str = ("#" + " #".join(item["tags"][:4])) if item["tags"] else ""
            line = f"- [{item['kind']}] {item['label']}: {item['summary'][:140]} {tag_str}".strip()
            if used + len(line) + 1 > max_chars:
                break
            lines.append(line)
            kept.append(item)
            used += len(line) + 1
        return {"items": kept, "context": "\n".join(lines)}

    def person_relationship_summary(
        self,
        namespace: str,
        scope: str,
        user_id: str,
        *,
        max_peers: int = 6,
        max_chars: int = 420,
    ) -> str:
        """Return a compact, strictly bounded relationship summary for a contact."""
        pid = f"person:{user_id}"
        with self._ro() as db:
            if not self._has_tables(db, "mg_edges", "mg_nodes"):
                return ""
            rows = db.execute(
                """
                SELECT u, v, relation, weight FROM mg_edges
                WHERE namespace=? AND scope=? AND (u=? OR v=?)
                ORDER BY weight DESC LIMIT ?
                """,
                (namespace, scope, pid, pid, max_peers * 2),
            ).fetchall()
            parts: List[str] = []
            for r in rows:
                peer = r["v"] if r["u"] == pid else r["u"]
                if not peer.startswith("person:"):
                    continue
                node = db.execute(
                    "SELECT label, summary FROM mg_nodes WHERE namespace=? AND scope=? AND node_id=?",
                    (namespace, scope, peer),
                ).fetchone()
                label = node["label"] if node else peer.removeprefix("person:")
                parts.append(f"{label}({r['relation']}, 亲密度{r['weight']:.1f})")
                if len(parts) >= max_peers:
                    break
        text = "、".join(parts)
        return text[:max_chars]

    def ingest_digest(self, namespace: str, scope: str, digest: Dict[str, Any]) -> None:
        """Project a normalized memory_digest dict into the undirected weighted graph."""
        if not isinstance(digest, dict):
            return
        now = time.time()
        topics = self._clean_tags(digest.get("key_topics") or [])
        for ev in digest.get("events") or []:
            if not isinstance(ev, dict):
                continue
            eid = f"event:{ev.get('id') or ev.get('title', '')[:24]}"
            ev_tags = self._clean_tags([*(ev.get("tags") or []), *topics[:3]])
            self.upsert_node(
                namespace,
                scope,
                eid,
                kind="event",
                label=str(ev.get("title") or eid),
                summary=str(ev.get("summary") or ""),
                tags=ev_tags,
                now=now,
            )
            people = [str(p) for p in (ev.get("people") or []) if p]
            for p in people:
                pid = f"person:{p}"
                self.upsert_node(namespace, scope, pid, kind="person", label=p, tags=ev_tags[:3], now=now)
                self.link(namespace, scope, eid, pid, relation="participant", weight_delta=1.2, now=now)
            for i in range(len(people)):
                for j in range(i + 1, len(people)):
                    self.record_person_relation(
                        namespace, scope, people[i], people[j], relation="co_event", weight_delta=1.0, now=now
                    )
        for person in digest.get("people") or []:
            if not isinstance(person, dict) or not person.get("user_id"):
                continue
            uid = str(person["user_id"])
            pid = f"person:{uid}"
            summary = "；".join(str(x) for x in (person.get("facts") or [])[:3])
            self.upsert_node(
                namespace,
                scope,
                pid,
                kind="person",
                label=str(person.get("preferred_name") or uid),
                summary=summary,
                tags=person.get("tags") or [],
                now=now,
            )

    # ------------------------------------------------------------------
    # Public Studio / Admin Query & Mutation API (read-only safe)
    # ------------------------------------------------------------------
    def stats(self) -> Dict[str, int]:
        with self._ro() as db:
            if not self._has_tables(db, "mg_nodes", "mg_edges", "mg_node_tags"):
                return {"nodes": 0, "edges": 0, "tags": 0}
            nodes = int(db.execute("SELECT COUNT(*) FROM mg_nodes").fetchone()[0])
            edges = int(db.execute("SELECT COUNT(*) FROM mg_edges").fetchone()[0])
            tags = int(db.execute("SELECT COUNT(DISTINCT tag) FROM mg_node_tags").fetchone()[0])
            return {"nodes": nodes, "edges": edges, "tags": tags}

    def list_scopes(self, *, limit: int = 50) -> List[Tuple[str, str]]:
        with self._ro() as db:
            if not self._has_tables(db, "mg_nodes"):
                return []
            rows = db.execute(
                "SELECT DISTINCT namespace, scope FROM mg_nodes LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
            return [(str(r[0]), str(r[1])) for r in rows]

    def snapshot(
        self,
        namespace: str = "",
        scope: str = "",
        *,
        query: str = "",
        kind: str = "",
        node_limit: int = 120,
        edge_limit: int = 240,
    ) -> Dict[str, Any]:
        ns = str(namespace or "").strip()
        sc = str(scope or "").strip()
        q = str(query or "").strip()
        kd = str(kind or "").strip()
        n_lim = max(1, min(500, int(node_limit)))
        e_lim = max(1, min(1000, int(edge_limit)))
        with self._ro() as db:
            if not self._has_tables(db, "mg_nodes", "mg_edges", "mg_node_tags"):
                return {"nodes": [], "edges": [], "tags": [], "stats": {"nodes": 0, "edges": 0, "tags": 0}}
            clauses: List[str] = []
            args: List[Any] = []
            if ns:
                clauses.append("namespace=?")
                args.append(ns)
            if sc:
                clauses.append("scope=?")
                args.append(sc)
            if kd:
                clauses.append("kind=?")
                args.append(kd)
            if q:
                clauses.append("(instr(lower(node_id), lower(?))>0 OR instr(lower(label), lower(?))>0 OR instr(lower(summary), lower(?))>0 OR instr(lower(tags_json), lower(?))>0)")
                args.extend([q, q, q, q])
            where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
            node_rows = db.execute(
                f"SELECT * FROM mg_nodes {where} ORDER BY weight DESC, updated_at DESC LIMIT ?",
                (*args, n_lim),
            ).fetchall()
            nodes = [
                {
                    "namespace": r["namespace"],
                    "scope": r["scope"],
                    "node_id": r["node_id"],
                    "kind": r["kind"],
                    "label": r["label"],
                    "summary": r["summary"],
                    "tags": json.loads(r["tags_json"] or "[]"),
                    "meta": json.loads(r["meta_json"] or "{}"),
                    "weight": round(float(r["weight"]), 3),
                    "updated_at": float(r["updated_at"]),
                }
                for r in node_rows
            ]
            e_clauses: List[str] = []
            e_args: List[Any] = []
            if ns:
                e_clauses.append("namespace=?")
                e_args.append(ns)
            if sc:
                e_clauses.append("scope=?")
                e_args.append(sc)
            e_where = ("WHERE " + " AND ".join(e_clauses)) if e_clauses else ""
            edge_rows = db.execute(
                f"SELECT * FROM mg_edges {e_where} ORDER BY weight DESC, updated_at DESC LIMIT ?",
                (*e_args, e_lim),
            ).fetchall()
            edges = [
                {
                    "namespace": r["namespace"],
                    "scope": r["scope"],
                    "u": r["u"],
                    "v": r["v"],
                    "relation": r["relation"],
                    "weight": round(float(r["weight"]), 3),
                    "updated_at": float(r["updated_at"]),
                }
                for r in edge_rows
            ]
            tag_rows = db.execute(
                f"SELECT tag, COUNT(*) AS cnt, SUM(weight) AS total_w FROM mg_node_tags {e_where} GROUP BY tag ORDER BY total_w DESC LIMIT 40",
                tuple(e_args),
            ).fetchall()
            tags = [{"tag": r["tag"], "count": int(r["cnt"]), "weight": round(float(r["total_w"]), 2)} for r in tag_rows]
            return {
                "nodes": nodes,
                "edges": edges,
                "tags": tags,
                "stats": {
                    "nodes": int(db.execute("SELECT COUNT(*) FROM mg_nodes").fetchone()[0]),
                    "edges": int(db.execute("SELECT COUNT(*) FROM mg_edges").fetchone()[0]),
                    "tags": int(db.execute("SELECT COUNT(DISTINCT tag) FROM mg_node_tags").fetchone()[0]),
                },
            }

    def unlink(self, namespace: str, scope: str, a: str, b: str, *, relation: str = "") -> int:
        u, v = self._canonical_pair(str(a), str(b))
        rel = str(relation or "").strip()
        with self._tx() as db:
            if rel:
                cur = db.execute(
                    "DELETE FROM mg_edges WHERE namespace=? AND scope=? AND ((u=? AND v=?) OR (u=? AND v=?)) AND relation=?",
                    (str(namespace), str(scope), u, v, v, u, rel),
                )
            else:
                cur = db.execute(
                    "DELETE FROM mg_edges WHERE namespace=? AND scope=? AND ((u=? AND v=?) OR (u=? AND v=?))",
                    (str(namespace), str(scope), u, v, v, u),
                )
            return int(cur.rowcount or 0)

    def delete_node(self, namespace: str, scope: str, node_id: str) -> bool:
        ns, sc, nid = str(namespace), str(scope), str(node_id)
        with self._tx() as db:
            cur = db.execute("DELETE FROM mg_nodes WHERE namespace=? AND scope=? AND node_id=?", (ns, sc, nid))
            db.execute("DELETE FROM mg_node_tags WHERE namespace=? AND scope=? AND node_id=?", (ns, sc, nid))
            db.execute("DELETE FROM mg_edges WHERE namespace=? AND scope=? AND (u=? OR v=?)", (ns, sc, nid, nid))
            return bool(cur.rowcount)

    def cleanup_person_node(self, scope: str, user_id: str, *, namespace: str = "") -> None:
        nid = f"person:{user_id}"
        sc = str(scope)
        with self._tx() as db:
            if namespace:
                ns = str(namespace)
                db.execute("DELETE FROM mg_node_tags WHERE namespace=? AND scope=? AND node_id=?", (ns, sc, nid))
                db.execute("DELETE FROM mg_edges WHERE namespace=? AND scope=? AND (u=? OR v=?)", (ns, sc, nid, nid))
                db.execute("DELETE FROM mg_nodes WHERE namespace=? AND scope=? AND node_id=?", (ns, sc, nid))
            else:
                db.execute("DELETE FROM mg_node_tags WHERE scope=? AND node_id=?", (sc, nid))
                db.execute("DELETE FROM mg_edges WHERE scope=? AND (u=? OR v=?)", (sc, nid, nid))
                db.execute("DELETE FROM mg_nodes WHERE scope=? AND node_id=?", (sc, nid))

    def person_edge_counts(self, scope: str = "") -> Dict[Tuple[str, str], int]:
        sc = str(scope or "").strip()
        with self._ro() as db:
            if not self._has_tables(db, "mg_edges"):
                return {}
            if sc:
                rows = db.execute(
                    "SELECT scope, u, v FROM mg_edges WHERE scope=? AND (u LIKE 'person:%' OR v LIKE 'person:%')",
                    (sc,),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT scope, u, v FROM mg_edges WHERE u LIKE 'person:%' OR v LIKE 'person:%'"
                ).fetchall()
        counts: Dict[Tuple[str, str], int] = {}
        for r in rows:
            r_sc = str(r["scope"])
            for node in (str(r["u"]), str(r["v"])):
                if node.startswith("person:"):
                    uid = node.removeprefix("person:")
                    counts[(r_sc, uid)] = counts.get((r_sc, uid), 0) + 1
        return counts

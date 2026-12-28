# -*- coding: utf-8 -*-
"""Semantic, wiki, and unified multi-dimensional recall mixin for UnifiedMemoryEngine."""
from __future__ import annotations

import json
import logging
import math
import re
import sqlite3
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

from memory_guard import sanitize_prompt_fragment
from memory_v2_scoring import (
    _bm25_scores,
    _clamp,
    _clean_tags,
    _cosine_similarity,
    _rrf_fuse,
    _tokenize,
    _tokenize_bag,
    char_ngram_embedding,
)
import memory_v2_wiki as _wiki

logger = logging.getLogger("UnifiedMemoryEngine")


class MemoryRetrievalMixin:
    """Ebbinghaus-weighted semantic, FTS5, graph, wiki, and inner-state recall."""


    # ------------------------------------------------------------------
    # Ebbinghaus Retention Scoring & 4D Fusion Recall
    # ------------------------------------------------------------------
    @staticmethod
    def _retention_score(
        relevance: float,
        importance: float,
        age_seconds: float,
        access_count: int,
        base_half_life_days: float = 30.0,
    ) -> float:
        eff_half_life_sec = max(1.0, base_half_life_days * 86400.0) * (1.0 + 0.35 * math.log1p(max(0, access_count)))
        decay = math.exp(-math.log(2.0) * max(0.0, age_seconds) / eff_half_life_sec)
        return relevance * (0.4 + 0.6 * _clamp(importance, 0.05, 1.0)) * decay

    def recall_semantic(
        self,
        namespace: str,
        scope: str,
        query: str = "",
        *,
        entity_key: str = "",
        memory_types: Iterable[str] = (),
        limit: int = 8,
        touch_access: bool = True,
        base_half_life_days: float = 30.0,
        embedding_fn: Optional[Callable[[str], Sequence[float]]] = None,
        use_hybrid: bool = True,
        now: Optional[float] = None,
    ) -> List[Dict[str, Any]]:
        """Query semantic/long-term memories via Hybrid RAG (BM25 + SQLite trigram + bigram + optional embedding + RRF) with Ebbinghaus retention."""
        ts = time.time() if now is None else float(now)
        q_tokens = _tokenize(query)
        q_raw = str(query or "").strip().lower()
        type_set = {str(t).strip().lower() for t in (memory_types or ()) if str(t).strip()}

        use_tx = bool(touch_access) and not self._read_only
        ctx_mgr = self._tx() if use_tx else self._ro()
        with ctx_mgr as db:
            if not self._has_tables(db, "mem_v2_entries"):
                return []
            rows = db.execute(
                """
                SELECT * FROM mem_v2_entries
                WHERE namespace=? AND scope=? AND status='active'
                ORDER BY importance DESC, updated_at DESC LIMIT 256
                """,
                (str(namespace), str(scope)),
            ).fetchall()

            candidates: List[sqlite3.Row] = []
            for r in rows:
                if type_set and str(r["memory_type"]) not in type_set:
                    continue
                if entity_key and str(r["entity_key"]) != str(entity_key):
                    continue
                candidates.append(r)

            trigram_hits: List[str] = []
            if use_hybrid and q_raw and len(q_raw) >= 3 and getattr(self, "_fts_trigram_available", False):
                parts = [p for p in re.split(r"[\s,，;；/、]+", q_raw) if len(p) >= 3]
                terms = list(dict.fromkeys([q_raw, *parts]))[:8]
                safe_q = " OR ".join('"' + t.replace('"', '""') + '"' for t in terms)
                try:
                    fts_rows = db.execute(
                        """
                        SELECT entry_id FROM mem_v2_fts
                        WHERE namespace=? AND scope=? AND mem_v2_fts MATCH ?
                        ORDER BY bm25(mem_v2_fts) LIMIT 64
                        """,
                        (str(namespace), str(scope), safe_q),
                    ).fetchall()
                    fts_ids = [str(fr["entry_id"]) for fr in fts_rows]
                    seen_ids = {str(r["entry_id"]) for r in candidates}
                    all_row_ids = {str(r["entry_id"]) for r in rows}
                    missing_ids = [eid for eid in fts_ids if eid not in all_row_ids]
                    if missing_ids:
                        placeholders = ",".join("?" for _ in missing_ids)
                        extra_rows = db.execute(
                            f"""
                            SELECT * FROM mem_v2_entries
                            WHERE namespace=? AND scope=? AND status='active' AND entry_id IN ({placeholders})
                            """,
                            (str(namespace), str(scope), *missing_ids),
                        ).fetchall()
                        for er in extra_rows:
                            if type_set and str(er["memory_type"]) not in type_set:
                                continue
                            if entity_key and str(er["entity_key"]) != str(entity_key):
                                continue
                            eid = str(er["entry_id"])
                            if eid not in seen_ids:
                                candidates.append(er)
                                seen_ids.add(eid)
                    trigram_hits = [eid for eid in fts_ids if eid in seen_ids]
                except sqlite3.OperationalError:
                    trigram_hits = []

            lexical_scores: Dict[str, float] = {}
            docs_tokens: List[List[str]] = []
            for r in candidates:
                content_l = str(r["content"]).lower()
                ek_l = str(r["entity_key"]).lower()
                ak_l = str(r["attr_key"]).lower()
                tags_l = [str(t).lower() for t in json.loads(r["tags_json"] or "[]")]
                docs_tokens.append(_tokenize_bag(f"{ek_l} {ak_l} {' '.join(tags_l)} {content_l}"))

                rel = 0.0
                if not q_raw:
                    rel = 1.0
                else:
                    if q_raw in content_l:
                        rel += 3.0
                    for tok in q_tokens:
                        if tok in tags_l:
                            rel += 1.8
                        elif tok in ek_l or tok in ak_l:
                            rel += 1.5
                        elif tok in content_l:
                            rel += 1.0
                if rel > 0.0:
                    lexical_scores[str(r["entry_id"])] = rel

            bm25_scores: Dict[str, float] = {}
            if use_hybrid and q_raw and candidates:
                q_bag = _tokenize_bag(q_raw)
                raw_bm25 = _bm25_scores(q_bag, docs_tokens)
                for r, bs in zip(candidates, raw_bm25):
                    if bs > 0.0:
                        bm25_scores[str(r["entry_id"])] = bs

            embed_scores: Dict[str, float] = {}
            active_embed_fn = embedding_fn
            embed_threshold = 0.15
            if active_embed_fn is None and use_hybrid and q_raw and 0 < len(candidates) <= 250:
                active_embed_fn = char_ngram_embedding
                embed_threshold = 0.28
            if use_hybrid and q_raw and callable(active_embed_fn) and candidates:
                try:
                    q_vec = active_embed_fn(q_raw)
                    for r in candidates:
                        c_vec = active_embed_fn(str(r["content"]))
                        sim = _cosine_similarity(q_vec, c_vec)
                        if sim > embed_threshold:
                            embed_scores[str(r["entry_id"])] = sim
                except Exception:
                    logger.debug("embedding_fn failed during recall_semantic", exc_info=True)
                    embed_scores = {}

            fused_rrf: Dict[str, float] = {}
            if use_hybrid and q_raw:
                rankings: List[List[str]] = []
                if lexical_scores:
                    rankings.append([k for k, _ in sorted(lexical_scores.items(), key=lambda p: -p[1])])
                if bm25_scores:
                    rankings.append([k for k, _ in sorted(bm25_scores.items(), key=lambda p: -p[1])])
                if trigram_hits:
                    rankings.append(trigram_hits)
                if embed_scores:
                    rankings.append([k for k, _ in sorted(embed_scores.items(), key=lambda p: -p[1])])
                fused_rrf = _rrf_fuse(rankings, k=60.0) if rankings else {}

            scored: List[Tuple[float, sqlite3.Row]] = []
            trigram_set = set(trigram_hits)
            for r in candidates:
                eid = str(r["entry_id"])
                if not q_raw:
                    rel = 1.0
                else:
                    base_rel = lexical_scores.get(eid, 0.0) + 0.65 * bm25_scores.get(eid, 0.0)
                    if eid in trigram_set:
                        base_rel += 1.2
                    if eid in embed_scores:
                        base_rel += 2.0 * embed_scores[eid]
                    if eid in fused_rrf:
                        base_rel += 12.0 * fused_rrf[eid]
                    if base_rel <= 0.0:
                        continue
                    rel = base_rel
                age = max(0.0, ts - float(r["last_accessed_at"] or r["updated_at"]))
                score = self._retention_score(
                    rel,
                    float(r["importance"]),
                    age,
                    int(r["access_count"]),
                    base_half_life_days=base_half_life_days,
                )
                scored.append((score, r))

            scored.sort(key=lambda pair: -pair[0])
            top = scored[: max(1, int(limit))]
            out: List[Dict[str, Any]] = []
            for sc, r in top:
                new_access = int(r["access_count"])
                if touch_access and not self._read_only:
                    new_access += 1
                    db.execute(
                        "UPDATE mem_v2_entries SET access_count=?, last_accessed_at=? WHERE namespace=? AND scope=? AND entry_id=?",
                        (new_access, ts, str(namespace), str(scope), r["entry_id"]),
                    )
                out.append({
                    "entry_id": r["entry_id"],
                    "memory_type": r["memory_type"],
                    "entity_key": r["entity_key"],
                    "attr_key": r["attr_key"],
                    "content": r["content"],
                    "tags": json.loads(r["tags_json"] or "[]"),
                    "importance": round(float(r["importance"]), 3),
                    "access_count": new_access,
                    "source_ref": r["source_ref"],
                    "score": round(sc, 4),
                    "trust_origin": str(r["trust_origin"] or "user_explicit") if "trust_origin" in r.keys() else "user_explicit",
                    "updated_at": float(r["updated_at"]),
                })
            return out

    def recall_wiki(
        self,
        namespace: str,
        scope: str,
        query: str = "",
        *,
        limit: int = 3,
    ) -> List[Dict[str, Any]]:
        """Query promoted (active) Wiki knowledge cards matching `query`."""
        return _wiki.recall_wiki(
            self._ro, self._has_tables, _tokenize, namespace, scope, query, limit=limit,
        )

    def recall_unified(
        self,
        namespace: str,
        scope: str,
        query: str,
        *,
        user_id: str = "",
        tags: Iterable[str] = (),
        limit_per_dim: int = 4,
        max_chars: int = 900,
        session_id: str = "",
        dedup_window_seconds: float = 120.0,
        include_wiki: bool = True,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """5D fused recall: semantic + episodic + relational graph + subjective stances + Wiki."""
        ts = time.time() if now is None else float(now)
        all_tags = _clean_tags([*list(tags or ()), *_tokenize(query)], limit=10)

        # 1. Semantic / Long-term facts (fetch slightly more when session dedup is active)
        raw_semantic = self.recall_semantic(
            namespace,
            scope,
            query,
            limit=limit_per_dim * 2 if session_id else limit_per_dim,
            touch_access=not self._read_only,
            now=ts,
        )
        dedup_skipped = 0
        semantic: List[Dict[str, Any]] = []
        if session_id:
            for item in raw_semantic:
                if self._recall_deduper.is_recently_recalled(
                    session_id, item["entry_id"], window_seconds=dedup_window_seconds, now=ts
                ):
                    dedup_skipped += 1
                    continue
                semantic.append(item)
                if len(semantic) >= limit_per_dim:
                    break
            if semantic:
                self._recall_deduper.mark_recalled(session_id, [it["entry_id"] for it in semantic], now=ts)
        else:
            semantic = raw_semantic[:limit_per_dim]

        # 2. Episodic events from existing StructuredMemory table if present
        episodic: List[Dict[str, Any]] = []
        with self._ro() as db:
            if self._has_tables(db, "memory_events"):
                rows = db.execute(
                    "SELECT id, data, updated FROM memory_events WHERE owner=? AND scope=? AND deleted=0 ORDER BY updated DESC LIMIT 40",
                    (str(namespace), str(scope)),
                ).fetchall()
                q_toks = _tokenize(query)
                for r in rows:
                    try:
                        val = json.loads(r["data"] or "{}")
                    except ValueError:
                        continue
                    blob = f"{val.get('title', '')} {val.get('summary', '')} {' '.join(val.get('tags') or [])}".lower()
                    if q_toks and not any(tok in blob for tok in q_toks):
                        continue
                    episodic.append({
                        "event_id": r["id"],
                        "title": str(val.get("title") or r["id"])[:60],
                        "summary": str(val.get("summary") or "")[:160],
                        "updated": float(r["updated"]),
                    })
                    if len(episodic) >= limit_per_dim:
                        break

        # 3. Relational Graph via MemoryGraph (reusing same DB)
        graph_items: List[Dict[str, Any]] = []
        rel_summary = ""
        try:
            from memory_graph import MemoryGraph
            mg = MemoryGraph(self.path, conn=self._external_conn, read_only=True)
            if all_tags:
                res = mg.query_by_tags(str(namespace), str(scope), all_tags, max_items=limit_per_dim, max_chars=360)
                graph_items = res.get("items") or []
            if user_id:
                rel_summary = mg.person_relationship_summary(str(namespace), str(scope), str(user_id), max_peers=5, max_chars=220)
        except Exception:
            logger.debug("MemoryGraph recall skipped in recall_unified", exc_info=True)

        # 4. Subjective Stances via InnerStateStore
        stances: List[Dict[str, Any]] = []
        try:
            from inner_state import InnerStateStore
            iss = InnerStateStore(self.path, conn=self._external_conn, read_only=True)
            stances = iss.recall_stances(str(namespace), str(scope), query, tags=all_tags, limit=2, max_chars=120)
        except Exception:
            logger.debug("InnerStateStore recall skipped in recall_unified", exc_info=True)

        # 5. Structured Wiki Cards
        wiki_cards: List[Dict[str, Any]] = []
        if include_wiki:
            wiki_cards = self.recall_wiki(namespace, scope, query, limit=min(3, limit_per_dim))

        # Format strictly bounded & sanitized prompt block (untrusted memory data framing)
        lines: List[str] = []
        used = 0

        def _append_line(line: str) -> bool:
            nonlocal used
            if used + len(line) + 1 > max_chars:
                return False
            lines.append(line)
            used += len(line) + 1
            return True

        if wiki_cards:
            _append_line("【知识 Wiki】")
            for w in wiki_cards:
                title_s = sanitize_prompt_fragment(w["title"], max_len=60)
                snippet = sanitize_prompt_fragment(w["content_md"], max_len=110)
                _append_line(f"- {title_s}: {snippet}")

        if semantic:
            _append_line("【长期记忆】")
            for item in semantic:
                prefix = f"[{item['memory_type']}]"
                if item["entity_key"]:
                    prefix += f" {sanitize_prompt_fragment(item['entity_key'], max_len=40)}"
                _append_line(f"- {prefix}: {sanitize_prompt_fragment(item['content'], max_len=120)}")

        if episodic:
            _append_line("【情景经历】")
            for ev in episodic:
                _append_line(f"- {sanitize_prompt_fragment(ev['title'], max_len=60)}: {sanitize_prompt_fragment(ev['summary'], max_len=100)}")

        if rel_summary:
            _append_line(f"【人物关系】{sanitize_prompt_fragment(rel_summary, max_len=200)}")

        if stances:
            _append_line("【我的偏好立场】")
            for st in stances:
                _append_line(f"- {sanitize_prompt_fragment(st['topic'], max_len=40)}: {sanitize_prompt_fragment(st['stance_text'], max_len=80)}")

        return {
            "semantic": semantic,
            "episodic": episodic,
            "graph_items": graph_items,
            "relationship_summary": rel_summary,
            "stances": stances,
            "wiki": wiki_cards,
            "dedup_skipped": dedup_skipped,
            "prompt_block": "\n".join(lines),
        }

    # ------------------------------------------------------------------

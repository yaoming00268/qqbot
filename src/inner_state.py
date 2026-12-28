# -*- coding: utf-8 -*-
"""QQBot v2.1 Inner State Engine (inner_state.py).

Provides continuous subjectivity for a human-like companion bot:
1. MoodState: time-decayed emotional valence, arousal, and circadian energy inertia.
2. StanceLedger (Taste Ledger): evidence-backed personal opinions/preferences synced to MemoryGraph.
3. ThoughtQueue: expiring half-formed thoughts from background exploration/life for natural sharing.

Zero external dependencies (pure stdlib + SQLite WAL). Shares `identity.sqlite3` safely
via optional `conn=active_conn` reuse and single-statement schema init (never `executescript()`).
"""
from __future__ import annotations

from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import datetime
import hashlib
import json
import logging
import math
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Dict, Iterable, List, Optional, Tuple

from memory_guard import mark_schema_ready, sanitize_prompt_fragment, schema_is_ready

logger = logging.getLogger("InnerStateStore")


_SCHEMA_STATEMENTS = (
    """
    CREATE TABLE IF NOT EXISTS inner_mood_state (
        namespace TEXT NOT NULL,
        scope TEXT NOT NULL,
        valence REAL NOT NULL DEFAULT 0.1,
        arousal REAL NOT NULL DEFAULT 0.35,
        energy REAL NOT NULL DEFAULT 0.78,
        dominant_tag TEXT NOT NULL DEFAULT '平静',
        recent_spam_count INTEGER NOT NULL DEFAULT 0,
        updated_at REAL NOT NULL,
        PRIMARY KEY (namespace, scope)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS inner_stances (
        namespace TEXT NOT NULL,
        scope TEXT NOT NULL,
        topic TEXT NOT NULL,
        stance_text TEXT NOT NULL,
        polarity REAL NOT NULL DEFAULT 0.0,
        confidence REAL NOT NULL DEFAULT 0.6,
        evidence_ref TEXT NOT NULL DEFAULT '',
        tags_json TEXT NOT NULL DEFAULT '[]',
        shift_history_json TEXT NOT NULL DEFAULT '[]',
        updated_at REAL NOT NULL,
        PRIMARY KEY (namespace, scope, topic)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS inner_thoughts (
        namespace TEXT NOT NULL,
        scope TEXT NOT NULL,
        thought_id TEXT NOT NULL,
        hook_tags_json TEXT NOT NULL DEFAULT '[]',
        draft_thought TEXT NOT NULL,
        source_ref TEXT NOT NULL DEFAULT '',
        urgency REAL NOT NULL DEFAULT 0.5,
        status TEXT NOT NULL DEFAULT 'pending',
        created_at REAL NOT NULL,
        expires_at REAL NOT NULL,
        consumed_at REAL DEFAULT NULL,
        PRIMARY KEY (namespace, scope, thought_id)
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS inner_proactive_log (
        namespace TEXT NOT NULL,
        scope TEXT NOT NULL,
        day_key TEXT NOT NULL,
        sent_count INTEGER NOT NULL DEFAULT 0,
        last_sent_at REAL NOT NULL DEFAULT 0.0,
        PRIMARY KEY (namespace, scope, day_key)
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_inner_stances_ns ON inner_stances(namespace, scope, confidence DESC)",
    "CREATE INDEX IF NOT EXISTS idx_inner_thoughts_pending ON inner_thoughts(namespace, scope, status, expires_at)",
)

# Safety guardrails from bot.html: mood inertia can feel tired/annoyed, never abusive.
VALENCE_MIN = -0.75
VALENCE_MAX = 0.95
AROUSAL_MIN = 0.05
AROUSAL_MAX = 0.95
ENERGY_MIN = 0.15
ENERGY_MAX = 1.0

DEFAULT_MOOD_HALF_LIFE_SECONDS = 45.0 * 60.0  # 45 minutes
DEFAULT_BASELINE_VALENCE = 0.10
DEFAULT_BASELINE_AROUSAL = 0.35


@dataclass
class MoodSnapshot:
    valence: float = DEFAULT_BASELINE_VALENCE
    arousal: float = DEFAULT_BASELINE_AROUSAL
    energy: float = 0.78
    dominant_tag: str = "平静"
    recent_spam_count: int = 0
    updated_at: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "valence": round(self.valence, 3),
            "arousal": round(self.arousal, 3),
            "energy": round(self.energy, 3),
            "dominant_tag": self.dominant_tag,
            "recent_spam_count": int(self.recent_spam_count),
            "updated_at": float(self.updated_at),
        }

    def to_prompt_line(self, max_chars: int = 35) -> str:
        """Natural language mood line (<= 35 chars), never exposing raw floats."""
        if self.energy < 0.35:
            energy_desc = "有点困、不太想打长字"
        elif self.energy < 0.60:
            energy_desc = "精力一般、适合短句"
        elif self.energy > 0.85:
            energy_desc = "精神挺足"
        else:
            energy_desc = "状态平稳"

        if self.valence >= 0.45:
            mood_desc = "心情不错"
        elif self.valence <= -0.35:
            mood_desc = "有点无语/微烦"
        elif self.arousal >= 0.68:
            mood_desc = "兴致正高"
        else:
            mood_desc = self.dominant_tag or "平静"

        line = f"此刻{mood_desc}，{energy_desc}"
        return line[:max_chars]


def _clamp(value: float, low: float, high: float) -> float:
    return max(low, min(high, float(value)))


def _circadian_energy_baseline(ts: float) -> float:
    """Natural human-like circadian energy curve by local hour of day."""
    hour = datetime.fromtimestamp(ts).hour
    if 0 <= hour < 6:
        return 0.30
    if 6 <= hour < 9:
        return 0.62
    if 9 <= hour < 12:
        return 0.86
    if 12 <= hour < 15:
        return 0.72
    if 15 <= hour < 21:
        return 0.84
    if 21 <= hour < 23:
        return 0.66
    return 0.45


def _infer_dominant_tag(valence: float, arousal: float, energy: float) -> str:
    if energy < 0.32:
        return "犯困"
    if valence >= 0.55 and arousal >= 0.55:
        return "很开心"
    if valence >= 0.35:
        return "轻松愉快"
    if valence <= -0.45 and arousal >= 0.55:
        return "有点上头"
    if valence <= -0.30:
        return "略微烦躁"
    if arousal >= 0.68:
        return "兴致很高"
    return "平静"


def _clean_tags(tags: Iterable[str], limit: int = 12) -> List[str]:
    out: List[str] = []
    seen = set()
    for raw in tags or ():
        t = str(raw or "").strip().lstrip("#")[:32]
        if t and t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out[:limit]


def _extract_query_tokens(text: str) -> List[str]:
    text = str(text or "").strip().lower()
    if not text:
        return []
    out: List[str] = []
    for seg in re.findall(r"[a-z0-9_]{2,24}|[\u4e00-\u9fff]{2,}", text):
        if seg.isascii():
            out.append(seg)
        else:
            if len(seg) <= 8:
                out.append(seg)
            for i in range(len(seg) - 1):
                out.append(seg[i : i + 2])
    return list(dict.fromkeys(out))[:48]


class InnerStateStore:
    """Persistent subjective inner-state engine backed by SQLite WAL."""

    def __init__(self, db_path: str | Path, *, conn: Optional[sqlite3.Connection] = None, read_only: bool = False):
        self.path = Path(db_path)
        self._external_conn = conn
        self._read_only = bool(read_only)
        if not self._read_only and self._external_conn is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        if not self._read_only and (self._external_conn is not None or not schema_is_ready("InnerStateStore", self.path)):
            self._init_schema()
            if self._external_conn is None:
                mark_schema_ready("InnerStateStore", self.path)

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
            raise PermissionError("InnerStateStore opened in read_only mode")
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

    # ------------------------------------------------------------------
    # Pillar 1A: Mood & Energy Inertia
    # ------------------------------------------------------------------
    def get_mood(
        self,
        namespace: str,
        scope: str,
        *,
        now: Optional[float] = None,
        half_life_seconds: float = DEFAULT_MOOD_HALF_LIFE_SECONDS,
    ) -> MoodSnapshot:
        """Read mood state and apply exponential time decay toward circadian baseline."""
        ts = time.time() if now is None else float(now)
        base_energy = _circadian_energy_baseline(ts)
        with self._ro() as db:
            if not self._has_tables(db, "inner_mood_state"):
                row = None
            else:
                row = db.execute(
                    "SELECT * FROM inner_mood_state WHERE namespace=? AND scope=?",
                    (str(namespace), str(scope)),
                ).fetchone()
        if not row:
            tag = _infer_dominant_tag(DEFAULT_BASELINE_VALENCE, DEFAULT_BASELINE_AROUSAL, base_energy)
            return MoodSnapshot(
                valence=DEFAULT_BASELINE_VALENCE,
                arousal=DEFAULT_BASELINE_AROUSAL,
                energy=base_energy,
                dominant_tag=tag,
                recent_spam_count=0,
                updated_at=ts,
            )

        elapsed = max(0.0, ts - float(row["updated_at"]))
        hl = max(60.0, float(half_life_seconds))
        decay = math.exp(-math.log(2.0) * elapsed / hl)
        energy_decay = math.exp(-math.log(2.0) * elapsed / (hl * 1.5))

        valence = DEFAULT_BASELINE_VALENCE + (float(row["valence"]) - DEFAULT_BASELINE_VALENCE) * decay
        arousal = DEFAULT_BASELINE_AROUSAL + (float(row["arousal"]) - DEFAULT_BASELINE_AROUSAL) * decay
        energy = base_energy + (float(row["energy"]) - base_energy) * energy_decay
        spam = int(row["recent_spam_count"]) if elapsed < 300.0 else 0
        tag = _infer_dominant_tag(valence, arousal, energy) if elapsed > 300.0 else str(row["dominant_tag"] or "平静")
        return MoodSnapshot(
            valence=_clamp(valence, VALENCE_MIN, VALENCE_MAX),
            arousal=_clamp(arousal, AROUSAL_MIN, AROUSAL_MAX),
            energy=_clamp(energy, ENERGY_MIN, ENERGY_MAX),
            dominant_tag=tag,
            recent_spam_count=spam,
            updated_at=ts,
        )

    def update_mood(
        self,
        namespace: str,
        scope: str,
        *,
        valence_delta: float = 0.0,
        arousal_delta: float = 0.0,
        energy_delta: float = 0.0,
        dominant_tag: Optional[str] = None,
        spam_increment: int = 0,
        now: Optional[float] = None,
    ) -> MoodSnapshot:
        """Apply an incremental emotional/energy impulse onto the decayed current state."""
        ts = time.time() if now is None else float(now)
        cur = self.get_mood(namespace, scope, now=ts)
        new_spam = max(0, cur.recent_spam_count + int(spam_increment))
        spam_energy_penalty = -0.05 * min(4, new_spam) if spam_increment > 0 else 0.0

        valence = _clamp(cur.valence + float(valence_delta), VALENCE_MIN, VALENCE_MAX)
        arousal = _clamp(cur.arousal + float(arousal_delta), AROUSAL_MIN, AROUSAL_MAX)
        energy = _clamp(cur.energy + float(energy_delta) + spam_energy_penalty, ENERGY_MIN, ENERGY_MAX)
        tag = str(dominant_tag).strip()[:20] if dominant_tag else _infer_dominant_tag(valence, arousal, energy)

        with self._tx() as db:
            db.execute(
                """
                INSERT INTO inner_mood_state(namespace, scope, valence, arousal, energy, dominant_tag, recent_spam_count, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(namespace, scope) DO UPDATE SET
                    valence=excluded.valence,
                    arousal=excluded.arousal,
                    energy=excluded.energy,
                    dominant_tag=excluded.dominant_tag,
                    recent_spam_count=excluded.recent_spam_count,
                    updated_at=excluded.updated_at
                """,
                (str(namespace), str(scope), valence, arousal, energy, tag, new_spam, ts),
            )
        return MoodSnapshot(
            valence=valence,
            arousal=arousal,
            energy=energy,
            dominant_tag=tag,
            recent_spam_count=new_spam,
            updated_at=ts,
        )

    def observe_message_sentiment(
        self,
        namespace: str,
        scope: str,
        text: str,
        *,
        is_spam: bool = False,
        now: Optional[float] = None,
    ) -> MoodSnapshot:
        """Lightweight heuristic mood nudge from incoming group/private chatter."""
        raw = str(text or "").strip()
        v_delta, a_delta, e_delta = 0.0, 0.0, -0.015
        if re.search(r"哈哈|笑死|草|太棒|厉害|喜欢|感谢|谢谢|牛逼|好耶|爱了", raw):
            v_delta += 0.14
            a_delta += 0.10
            e_delta += 0.02
        elif re.search(r"无语|离谱|气死|烦死了|崩溃|恶心|垃圾|傻逼|吵死", raw):
            v_delta -= 0.12
            a_delta += 0.12
            e_delta -= 0.03
        elif re.search(r"难过|委屈|好累|熬夜|压力|叹气|emo", raw, re.I):
            v_delta -= 0.06
            a_delta -= 0.04
        return self.update_mood(
            namespace,
            scope,
            valence_delta=v_delta,
            arousal_delta=a_delta,
            energy_delta=e_delta,
            spam_increment=1 if is_spam else 0,
            now=now,
        )

    # ------------------------------------------------------------------
    # Pillar 1B: Taste / Stance Ledger
    # ------------------------------------------------------------------
    def record_stance(
        self,
        namespace: str,
        scope: str,
        topic: str,
        stance_text: str,
        *,
        polarity: float = 0.0,
        confidence: float = 0.65,
        evidence_ref: str = "",
        tags: Iterable[str] = (),
        sync_graph: bool = True,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Record or reinforce a subjective stance. Requires evidence_ref to prevent hallucination."""
        clean_topic = str(topic or "").strip()[:60]
        clean_stance = str(stance_text or "").strip()[:240]
        clean_evidence = str(evidence_ref or "").strip()[:160]
        if not clean_topic or not clean_stance:
            raise ValueError("topic 和 stance_text 不能为空")
        if not clean_evidence:
            raise ValueError("stance_ledger 必须提供 evidence_ref 来源依据，禁止无中生有编造经历")

        ts = time.time() if now is None else float(now)
        clean_tags = _clean_tags([clean_topic, *list(tags or ())])
        pol = _clamp(polarity, -1.0, 1.0)
        conf = _clamp(confidence, 0.1, 1.0)

        shift_history: List[Dict[str, Any]] = []
        with self._tx() as db:
            existing = db.execute(
                "SELECT * FROM inner_stances WHERE namespace=? AND scope=? AND topic=?",
                (str(namespace), str(scope), clean_topic),
            ).fetchone()
            if existing:
                old_pol = float(existing["polarity"])
                old_conf = float(existing["confidence"])
                old_stance = str(existing["stance_text"])
                try:
                    shift_history = json.loads(existing["shift_history_json"] or "[]")
                except ValueError:
                    shift_history = []
                # Same direction -> reinforce confidence; opposite -> record opinion shift
                if (old_pol >= 0 and pol >= 0) or (old_pol < 0 and pol < 0):
                    conf = _clamp(max(old_conf, conf) + 0.08, 0.1, 1.0)
                elif old_stance != clean_stance:
                    shift_history.append({
                        "prev_stance": old_stance[:120],
                        "prev_polarity": round(old_pol, 2),
                        "shifted_at": ts,
                        "evidence_ref": clean_evidence,
                    })
                    shift_history = shift_history[-5:]

            db.execute(
                """
                INSERT INTO inner_stances(
                    namespace, scope, topic, stance_text, polarity, confidence,
                    evidence_ref, tags_json, shift_history_json, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(namespace, scope, topic) DO UPDATE SET
                    stance_text=excluded.stance_text,
                    polarity=excluded.polarity,
                    confidence=excluded.confidence,
                    evidence_ref=excluded.evidence_ref,
                    tags_json=excluded.tags_json,
                    shift_history_json=excluded.shift_history_json,
                    updated_at=excluded.updated_at
                """,
                (
                    str(namespace),
                    str(scope),
                    clean_topic,
                    clean_stance,
                    pol,
                    conf,
                    clean_evidence,
                    json.dumps(clean_tags, ensure_ascii=False),
                    json.dumps(shift_history, ensure_ascii=False),
                    ts,
                ),
            )
            if sync_graph:
                try:
                    from memory_graph import MemoryGraph
                    mg = MemoryGraph(self.path, conn=db)
                    mg.upsert_node(
                        str(namespace),
                        str(scope),
                        f"stance:{clean_topic}",
                        kind="stance",
                        label=clean_topic,
                        summary=clean_stance,
                        tags=clean_tags,
                        metadata={"polarity": pol, "confidence": conf, "evidence_ref": clean_evidence},
                        weight=1.0 + conf,
                        now=ts,
                    )
                except Exception:
                    logger.debug("MemoryGraph stance sync skipped for %s/%s:%s", namespace, scope, clean_topic, exc_info=True)

        return {
            "topic": clean_topic,
            "stance_text": clean_stance,
            "polarity": round(pol, 3),
            "confidence": round(conf, 3),
            "evidence_ref": clean_evidence,
            "tags": clean_tags,
            "shift_count": len(shift_history),
            "updated_at": ts,
        }

    def recall_stances(
        self,
        namespace: str,
        scope: str,
        query_text: str = "",
        *,
        tags: Iterable[str] = (),
        limit: int = 2,
        max_chars: int = 60,
    ) -> List[Dict[str, Any]]:
        """Recall top-N stances matching current conversation topics/tags."""
        query_tokens = set(_extract_query_tokens(query_text))
        for t in _clean_tags(tags):
            query_tokens.add(t.lower())

        with self._ro() as db:
            if not self._has_tables(db, "inner_stances"):
                return []
            rows = db.execute(
                "SELECT * FROM inner_stances WHERE namespace=? AND scope=? ORDER BY confidence DESC, updated_at DESC LIMIT 64",
                (str(namespace), str(scope)),
            ).fetchall()

        scored: List[Tuple[float, Dict[str, Any]]] = []
        raw_q = str(query_text or "").lower()
        for r in rows:
            topic_l = str(r["topic"]).lower()
            stance_l = str(r["stance_text"]).lower()
            row_tags = [str(x).lower() for x in json.loads(r["tags_json"] or "[]")]
            hit = 0.0
            if raw_q and topic_l in raw_q:
                hit += 3.0
            for tok in query_tokens:
                if tok in topic_l:
                    hit += 2.0
                elif tok in row_tags:
                    hit += 1.6
                elif tok in stance_l:
                    hit += 0.8
            if query_tokens and hit <= 0.0:
                continue
            score = (hit if query_tokens else 1.0) * (0.5 + 0.5 * float(r["confidence"]))
            scored.append((
                score,
                {
                    "topic": r["topic"],
                    "stance_text": r["stance_text"],
                    "polarity": round(float(r["polarity"]), 3),
                    "confidence": round(float(r["confidence"]), 3),
                    "evidence_ref": r["evidence_ref"],
                    "tags": json.loads(r["tags_json"] or "[]"),
                    "score": round(score, 3),
                },
            ))

        scored.sort(key=lambda pair: -pair[0])
        out: List[Dict[str, Any]] = []
        used = 0
        for _, item in scored:
            if len(out) >= max(1, int(limit)):
                break
            entry_len = len(item["topic"]) + len(item["stance_text"]) + 4
            if out and used + entry_len > max_chars:
                break
            out.append(item)
            used += entry_len
        return out

    def list_stances(self, namespace: str, scope: str, *, limit: int = 30) -> List[Dict[str, Any]]:
        with self._ro() as db:
            if not self._has_tables(db, "inner_stances"):
                return []
            rows = db.execute(
                "SELECT * FROM inner_stances WHERE namespace=? AND scope=? ORDER BY confidence DESC, updated_at DESC LIMIT ?",
                (str(namespace), str(scope), max(1, int(limit))),
            ).fetchall()
        return [
            {
                "topic": r["topic"],
                "stance_text": r["stance_text"],
                "polarity": round(float(r["polarity"]), 3),
                "confidence": round(float(r["confidence"]), 3),
                "evidence_ref": r["evidence_ref"],
                "tags": json.loads(r["tags_json"] or "[]"),
                "updated_at": float(r["updated_at"]),
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Pillar 4: Background Parallel Life Thought Queue
    # ------------------------------------------------------------------
    def enqueue_thought(
        self,
        namespace: str,
        scope: str,
        draft_thought: str,
        *,
        hook_tags: Iterable[str] = (),
        source_ref: str = "",
        urgency: float = 0.5,
        ttl_hours: float = 48.0,
        now: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Add a half-formed thought from exploration/life to share casually later."""
        text = str(draft_thought or "").strip()[:160]
        if not text:
            raise ValueError("draft_thought 不能为空")
        ts = time.time() if now is None else float(now)
        ttl_sec = _clamp(ttl_hours, 1.0, 168.0) * 3600.0
        expires = ts + ttl_sec
        clean_tags = _clean_tags(hook_tags)
        if not clean_tags:
            clean_tags = _clean_tags(_extract_query_tokens(text), limit=6)
        tid = "th_" + hashlib.sha1(f"{namespace}|{scope}|{text}|{int(ts)}".encode("utf-8")).hexdigest()[:12]

        with self._tx() as db:
            db.execute(
                """
                INSERT OR REPLACE INTO inner_thoughts(
                    namespace, scope, thought_id, hook_tags_json, draft_thought,
                    source_ref, urgency, status, created_at, expires_at, consumed_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?, NULL)
                """,
                (
                    str(namespace),
                    str(scope),
                    tid,
                    json.dumps(clean_tags, ensure_ascii=False),
                    text,
                    str(source_ref or "")[:160],
                    _clamp(urgency, 0.0, 1.0),
                    ts,
                    expires,
                ),
            )
        return {
            "thought_id": tid,
            "hook_tags": clean_tags,
            "draft_thought": text,
            "source_ref": str(source_ref or ""),
            "urgency": round(_clamp(urgency, 0.0, 1.0), 3),
            "status": "pending",
            "created_at": ts,
            "expires_at": expires,
        }

    def match_resonance_thought(
        self,
        namespace: str,
        scope: str,
        message_text: str,
        *,
        consume: bool = True,
        now: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """Check if incoming chatter hits any pending thought hook_tags for natural casual sharing."""
        ts = time.time() if now is None else float(now)
        raw_l = str(message_text or "").lower()
        if not raw_l:
            return None

        with self._tx() as db:
            db.execute(
                "UPDATE inner_thoughts SET status='expired' WHERE namespace=? AND scope=? AND status='pending' AND expires_at<=?",
                (str(namespace), str(scope), ts),
            )
            rows = db.execute(
                """
                SELECT * FROM inner_thoughts
                WHERE namespace=? AND scope=? AND status='pending' AND expires_at>?
                ORDER BY urgency DESC, created_at DESC LIMIT 32
                """,
                (str(namespace), str(scope), ts),
            ).fetchall()

            best_row = None
            best_score = 0.0
            for r in rows:
                tags = [str(t).lower() for t in json.loads(r["hook_tags_json"] or "[]")]
                hits = sum(1 for t in tags if t and t in raw_l)
                if hits > 0:
                    sc = hits + float(r["urgency"])
                    if sc > best_score:
                        best_score = sc
                        best_row = r
            if best_row is None:
                return None

            if consume:
                db.execute(
                    "UPDATE inner_thoughts SET status='consumed', consumed_at=? WHERE namespace=? AND scope=? AND thought_id=?",
                    (ts, str(namespace), str(scope), best_row["thought_id"]),
                )
            return {
                "thought_id": best_row["thought_id"],
                "hook_tags": json.loads(best_row["hook_tags_json"] or "[]"),
                "draft_thought": best_row["draft_thought"],
                "source_ref": best_row["source_ref"],
                "urgency": float(best_row["urgency"]),
                "status": "consumed" if consume else "pending",
            }

    def pop_proactive_thought(
        self,
        namespace: str,
        scope: str,
        *,
        daily_cap: int = 2,
        quiet_hours: Tuple[int, int] = (0, 7),
        now: Optional[float] = None,
    ) -> Optional[Dict[str, Any]]:
        """Pop one high-urgency pending thought for cold-start proactive chat with daily & quiet-hour guardrails."""
        ts = time.time() if now is None else float(now)
        dt = datetime.fromtimestamp(ts)
        q_start, q_end = quiet_hours
        if q_start <= q_end:
            if q_start <= dt.hour < q_end:
                return None
        else:
            if dt.hour >= q_start or dt.hour < q_end:
                return None

        day_key = dt.strftime("%Y-%m-%d")
        with self._tx() as db:
            log = db.execute(
                "SELECT sent_count FROM inner_proactive_log WHERE namespace=? AND scope=? AND day_key=?",
                (str(namespace), str(scope), day_key),
            ).fetchone()
            sent_today = int(log["sent_count"]) if log else 0
            if sent_today >= max(0, int(daily_cap)):
                return None

            db.execute(
                "UPDATE inner_thoughts SET status='expired' WHERE namespace=? AND scope=? AND status='pending' AND expires_at<=?",
                (str(namespace), str(scope), ts),
            )
            row = db.execute(
                """
                SELECT * FROM inner_thoughts
                WHERE namespace=? AND scope=? AND status='pending' AND expires_at>?
                ORDER BY urgency DESC, created_at ASC LIMIT 1
                """,
                (str(namespace), str(scope), ts),
            ).fetchone()
            if not row:
                return None

            db.execute(
                "UPDATE inner_thoughts SET status='consumed', consumed_at=? WHERE namespace=? AND scope=? AND thought_id=?",
                (ts, str(namespace), str(scope), row["thought_id"]),
            )
            db.execute(
                """
                INSERT INTO inner_proactive_log(namespace, scope, day_key, sent_count, last_sent_at)
                VALUES (?, ?, ?, 1, ?)
                ON CONFLICT(namespace, scope, day_key) DO UPDATE SET
                    sent_count=inner_proactive_log.sent_count + 1,
                    last_sent_at=excluded.last_sent_at
                """,
                (str(namespace), str(scope), day_key, ts),
            )
            return {
                "thought_id": row["thought_id"],
                "hook_tags": json.loads(row["hook_tags_json"] or "[]"),
                "draft_thought": row["draft_thought"],
                "source_ref": row["source_ref"],
                "urgency": float(row["urgency"]),
                "sent_today": sent_today + 1,
            }

    def list_thoughts(self, namespace: str, scope: str, *, status: str = "pending", limit: int = 20) -> List[Dict[str, Any]]:
        with self._ro() as db:
            if not self._has_tables(db, "inner_thoughts"):
                return []
            if status:
                rows = db.execute(
                    "SELECT * FROM inner_thoughts WHERE namespace=? AND scope=? AND status=? ORDER BY urgency DESC, created_at DESC LIMIT ?",
                    (str(namespace), str(scope), str(status), max(1, int(limit))),
                ).fetchall()
            else:
                rows = db.execute(
                    "SELECT * FROM inner_thoughts WHERE namespace=? AND scope=? ORDER BY created_at DESC LIMIT ?",
                    (str(namespace), str(scope), max(1, int(limit))),
                ).fetchall()
        return [
            {
                "thought_id": r["thought_id"],
                "hook_tags": json.loads(r["hook_tags_json"] or "[]"),
                "draft_thought": r["draft_thought"],
                "source_ref": r["source_ref"],
                "urgency": round(float(r["urgency"]), 3),
                "status": r["status"],
                "created_at": float(r["created_at"]),
                "expires_at": float(r["expires_at"]),
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # Public Studio / Admin Query & Mutation API (read-only safe)
    # ------------------------------------------------------------------
    def delete_stance(self, namespace: str, scope: str, topic: str) -> bool:
        clean_topic = str(topic or "").strip()
        if not clean_topic:
            return False
        with self._tx() as db:
            cur = db.execute(
                "DELETE FROM inner_stances WHERE namespace=? AND scope=? AND topic=?",
                (str(namespace), str(scope), clean_topic),
            )
            return bool(cur.rowcount)

    def set_thought_status(
        self,
        namespace: str,
        scope: str,
        thought_id: str,
        status: str,
        *,
        now: Optional[float] = None,
    ) -> bool:
        tid = str(thought_id or "").strip()
        st = str(status or "").strip() or "consumed"
        ts = time.time() if now is None else float(now)
        if not tid:
            return False
        with self._tx() as db:
            cur = db.execute(
                "UPDATE inner_thoughts SET status=?, consumed_at=? WHERE namespace=? AND scope=? AND thought_id=?",
                (st, ts if st == "consumed" else None, str(namespace), str(scope), tid),
            )
            return bool(cur.rowcount)

    def set_mood(
        self,
        namespace: str,
        scope: str,
        *,
        valence: float = DEFAULT_BASELINE_VALENCE,
        arousal: float = DEFAULT_BASELINE_AROUSAL,
        energy: Optional[float] = None,
        dominant_tag: str = "",
        recent_spam_count: int = 0,
        now: Optional[float] = None,
    ) -> MoodSnapshot:
        ts = time.time() if now is None else float(now)
        v = _clamp(float(valence), VALENCE_MIN, VALENCE_MAX)
        a = _clamp(float(arousal), AROUSAL_MIN, AROUSAL_MAX)
        e = _clamp(float(energy if energy is not None else _circadian_energy_baseline(ts)), ENERGY_MIN, ENERGY_MAX)
        tag = str(dominant_tag or "").strip()[:20] or _infer_dominant_tag(v, a, e)
        spam = max(0, int(recent_spam_count))
        with self._tx() as db:
            db.execute(
                """
                INSERT INTO inner_mood_state(namespace, scope, valence, arousal, energy, dominant_tag, recent_spam_count, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(namespace, scope) DO UPDATE SET
                    valence=excluded.valence,
                    arousal=excluded.arousal,
                    energy=excluded.energy,
                    dominant_tag=excluded.dominant_tag,
                    recent_spam_count=excluded.recent_spam_count,
                    updated_at=excluded.updated_at
                """,
                (str(namespace), str(scope), v, a, e, tag, spam, ts),
            )
        return MoodSnapshot(valence=v, arousal=a, energy=e, dominant_tag=tag, recent_spam_count=spam, updated_at=ts)

    def overview_counts(self, namespace: str = "", scope: str = "") -> Dict[str, int]:
        with self._ro() as db:
            if not self._has_tables(db, "inner_stances", "inner_thoughts"):
                return {"stances": 0, "thoughts_pending": 0}
            ns = str(namespace or "").strip()
            sc = str(scope or "").strip()
            if ns and sc:
                st_cnt = int(db.execute("SELECT COUNT(*) FROM inner_stances WHERE namespace=? AND scope=?", (ns, sc)).fetchone()[0])
                th_cnt = int(db.execute("SELECT COUNT(*) FROM inner_thoughts WHERE namespace=? AND scope=? AND status='pending'", (ns, sc)).fetchone()[0])
            else:
                st_cnt = int(db.execute("SELECT COUNT(*) FROM inner_stances").fetchone()[0])
                th_cnt = int(db.execute("SELECT COUNT(*) FROM inner_thoughts WHERE status='pending'").fetchone()[0])
            return {"stances": st_cnt, "thoughts_pending": th_cnt}

    def list_scopes(self, *, limit: int = 50) -> List[Tuple[str, str]]:
        with self._ro() as db:
            seen: List[Tuple[str, str]] = []
            seen_set = set()
            for tbl in ("inner_mood_state", "inner_stances", "inner_thoughts"):
                if not self._has_tables(db, tbl):
                    continue
                rows = db.execute(
                    f'SELECT DISTINCT namespace, scope FROM "{tbl}" LIMIT ?',
                    (max(1, int(limit)),),
                ).fetchall()
                for r in rows:
                    pair = (str(r[0]), str(r[1]))
                    if pair not in seen_set:
                        seen_set.add(pair)
                        seen.append(pair)
            return seen[: max(1, int(limit))]

    # ------------------------------------------------------------------
    # Compact <= 120-char Prompt Snapshot Builder
    # ------------------------------------------------------------------
    def build_prompt_snapshot(
        self,
        namespace: str,
        scope: str,
        message_text: str = "",
        *,
        consume_thought: bool = False,
        max_chars: int = 120,
        now: Optional[float] = None,
    ) -> str:
        """Return a strictly bounded <=120 char natural inner-state snapshot for Prompt injection."""
        mood = self.get_mood(namespace, scope, now=now)
        parts: List[str] = [mood.to_prompt_line(max_chars=35)]

        stances = self.recall_stances(namespace, scope, message_text, limit=2, max_chars=58)
        if stances:
            s_items = []
            for s in stances:
                t_clean = sanitize_prompt_fragment(s["topic"], max_len=16)
                st_clean = sanitize_prompt_fragment(s["stance_text"], max_len=22)
                if t_clean and st_clean:
                    s_items.append(f"{t_clean}:{st_clean}")
            if s_items:
                parts.append(f"偏好({'；'.join(s_items)})")

        thought = self.match_resonance_thought(namespace, scope, message_text, consume=consume_thought, now=now)
        if thought:
            th_clean = sanitize_prompt_fragment(thought["draft_thought"], max_len=36)
            if th_clean:
                parts.append(f"顺嘴念头:{th_clean}")

        joined = "｜".join(parts)
        return joined[:max_chars]

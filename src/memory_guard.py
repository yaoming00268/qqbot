# -*- coding: utf-8 -*-
"""QQBot v2.2 Deterministic Memory Write Firewall, Anti-Feedback & Recall Deduper.

Pure Python standard library implementation inspired by modern QQ-Agent memory
engines (hakimi Memory Engine V3 / dsh-qq-bot):
1. Sensitive secret / PII detection (API keys, Bearer/JWT tokens, private keys,
   passwords, mainland ID cards, phone numbers).
2. Prompt / control / upstream error pollution filtering.
3. Provenance trust hierarchy (`master` > `studio_edit` > `user_explicit` >
   `archive_extract` > `webchat_auto` > `ambient`).
4. Anti-feedback echo tracker to prevent bot replies from contaminating user memory.
5. Session-scoped recall deduper to avoid repeating identical memories every turn.
"""
from __future__ import annotations

from collections import OrderedDict, deque
import hashlib
from pathlib import Path
import re
import threading
import time
from typing import Any, Deque, Dict, Iterable, List, Optional, Tuple


_SCHEMA_CACHE_LOCK = threading.Lock()
_SCHEMA_CACHE: OrderedDict[Tuple[str, str], Tuple[int, int, int]] = OrderedDict()


def _db_file_stamp(path: Path) -> Optional[Tuple[int, int, int]]:
    try:
        st = Path(path).stat()
    except OSError:
        return None
    if st.st_size <= 0:
        return None
    return (int(st.st_dev), int(st.st_ino), int(getattr(st, "st_ctime_ns", 0)))


def schema_is_ready(namespace_key: str, db_path: str | Path) -> bool:
    raw = str(db_path or "")
    if not raw or raw == ":memory:" or raw.startswith("file::memory:"):
        return False
    resolved = Path(db_path).resolve()
    stamp = _db_file_stamp(resolved)
    if stamp is None:
        return False
    cache_key = (str(namespace_key), str(resolved))
    with _SCHEMA_CACHE_LOCK:
        if _SCHEMA_CACHE.get(cache_key) == stamp:
            _SCHEMA_CACHE.move_to_end(cache_key)
            return True
    return False


def mark_schema_ready(namespace_key: str, db_path: str | Path) -> None:
    raw = str(db_path or "")
    if not raw or raw == ":memory:" or raw.startswith("file::memory:"):
        return
    resolved = Path(db_path).resolve()
    stamp = _db_file_stamp(resolved)
    if stamp is None:
        return
    cache_key = (str(namespace_key), str(resolved))
    with _SCHEMA_CACHE_LOCK:
        _SCHEMA_CACHE[cache_key] = stamp
        _SCHEMA_CACHE.move_to_end(cache_key)
        while len(_SCHEMA_CACHE) > 256:
            _SCHEMA_CACHE.popitem(last=False)


def sanitize_prompt_fragment(text: Any, *, max_len: int = 0) -> str:
    """Sanitize untrusted memory/user text before injecting into an LLM prompt."""
    s = str(text or "")
    if not s:
        return ""
    s = re.sub(r"[\r\n\t]+", " ", s).strip()
    # Strip internal control / prompt-boundary markers
    s = re.sub(r"</?(?:thought|内心|system|instructions)\b[^>]*>", " ", s, flags=re.I)
    s = re.sub(r"\[\[(?:QQ|AGENT|SKILL|WEBCHAT):[^\]]*\]\]", " ", s, flags=re.I)
    for pat in _CONTROL_OR_PROMPT_PATTERNS:
        s = pat.sub(" ", s)
    # Redact credentials/secrets so they are never echoed back into prompts
    for _label, pat in _SENSITIVE_PATTERNS:
        s = pat.sub("[REDACTED]", s)
    s = re.sub(r"\s{2,}", " ", s).strip()
    if max_len > 0 and len(s) > max_len:
        s = s[:max_len]
    return s


TRUST_RANKS: Dict[str, int] = {
    "master": 100,
    "studio_edit": 90,
    "user_explicit": 80,
    "archive_extract": 60,
    "webchat_auto": 55,
    "ambient": 40,
}

_SENSITIVE_PATTERNS: Tuple[Tuple[str, re.Pattern[str]], ...] = (
    ("api_key", re.compile(r"\b(?:sk-[A-Za-z0-9_-]{16,}|AIza[0-9A-Za-z_-]{20,}|ghp_[A-Za-z0-9]{20,}|gho_[A-Za-z0-9]{20,}|xox[baprs]-[A-Za-z0-9-]{12,})")),
    ("bearer_jwt", re.compile(r"(?:\bBearer\s+[A-Za-z0-9._-]{16,}|eyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{8,})")),
    ("private_key", re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA )?PRIVATE KEY-----")),
    ("secret_assign", re.compile(r"(?i)\b(?:password|passwd|secret|access_token|refresh_token|api_key|app_secret)\s*[:=]\s*['\"]?[^\s'\";,]{6,}")),
    ("cn_id_card", re.compile(r"(?<!\d)[1-9]\d{5}(?:19|20)\d{2}(?:0[1-9]|1[0-2])(?:0[1-9]|[12]\d|3[01])\d{3}[0-9Xx](?!\d)")),
    ("cn_phone", re.compile(r"(?<!\d)1[3-9]\d{9}(?!\d)")),
)

_CONTROL_OR_PROMPT_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"<(?:thought|内心|system|instructions)>", re.I),
    re.compile(r"\[\[(?:QQ|AGENT|SKILL|WEBCHAT):", re.I),
    re.compile(r"(?:\[保持安静\]|\[NO_REPLY\]|\[SILENT\]|【潜台词·)", re.I),
    re.compile(r"(?:【内部状态】|【回复节奏】|【潜台词协议】|【长期记忆】|【情景经历】)"),
)

_UPSTREAM_ERROR_PATTERNS: Tuple[re.Pattern[str], ...] = (
    re.compile(r"(?i)\b(?:RESOURCE_EXHAUSTED|RATE_LIMIT_EXCEEDED|quota exceeded|too many requests|429)\b"),
    re.compile(r"(?i)\b(?:HTTP\s*(?:401|403|429|500|502|503|504)|Bad Gateway|Service Unavailable|Unauthorized)\b"),
    re.compile(r"(?:配额耗尽|请求过于频繁|接口调用失败|模型响应超时|上游服务异常|连接被拒绝)"),
)


def normalize_memory_text(text: str) -> str:
    """Normalize text for fingerprinting and echo comparison."""
    s = str(text or "").strip().lower()
    s = re.sub(r"[\s\u3000]+", "", s)
    s = re.sub(r"[，。！？、；：\"'“”‘’()（）\[\]【】,.!?;:<>`~_-]+", "", s)
    return s


def content_fingerprint(text: str, entity_key: str = "", attr_key: str = "") -> str:
    """Compute stable SHA-1 fingerprint for tombstone / deduplication checks."""
    norm = normalize_memory_text(text)
    ek = str(entity_key or "").strip().lower()
    ak = str(attr_key or "").strip().lower()
    raw = f"{ek}|{ak}|{norm}".encode("utf-8")
    return hashlib.sha1(raw).hexdigest()[:20]


def trust_rank(origin: Any) -> int:
    key = str(origin or "user_explicit").strip().lower()
    return TRUST_RANKS.get(key, 50)


def can_overwrite_trust(new_origin: Any, existing_origin: Any) -> bool:
    """Return True if `new_origin` has sufficient trust to supersede `existing_origin`."""
    return trust_rank(new_origin) >= trust_rank(existing_origin)


def find_sensitive_matches(text: str) -> List[str]:
    """Return list of matched sensitive data categories in `text`."""
    raw = str(text or "")
    if not raw:
        return []
    hits: List[str] = []
    for label, pat in _SENSITIVE_PATTERNS:
        if pat.search(raw):
            hits.append(label)
    return hits


def is_sensitive(text: str) -> bool:
    return bool(find_sensitive_matches(text))


def _has_short_block_repetition(text: str) -> bool:
    s = normalize_memory_text(text)
    if len(s) < 18:
        return False
    for unit_len in range(4, 13):
        unit = s[:unit_len]
        if unit and s.count(unit) >= 4 and len(unit) * s.count(unit) >= len(s) * 0.7:
            return True
    return False


def is_polluted_memory(text: str) -> Tuple[bool, str]:
    """Check whether `text` contains prompt templates, control tags, upstream errors, or loop noise."""
    raw = str(text or "").strip()
    if not raw:
        return True, "empty_content"
    for pat in _CONTROL_OR_PROMPT_PATTERNS:
        if pat.search(raw):
            return True, "control_or_prompt_leak"
    for pat in _UPSTREAM_ERROR_PATTERNS:
        if pat.search(raw):
            return True, "upstream_error_text"
    if _has_short_block_repetition(raw):
        return True, "repetition_noise"
    return False, ""


def _char_bigrams(norm: str) -> set[str]:
    if len(norm) < 2:
        return {norm} if norm else set()
    return {norm[i : i + 2] for i in range(len(norm) - 1)}


def _is_echo_pair(bot_text: str, candidate_text: str) -> bool:
    bn = normalize_memory_text(bot_text)
    cn = normalize_memory_text(candidate_text)
    if not bn or not cn or len(cn) < 6:
        return False
    if cn == bn or (len(cn) >= 10 and (cn in bn or bn in cn)):
        return True
    bg_b = _char_bigrams(bn)
    bg_c = _char_bigrams(cn)
    if not bg_b or not bg_c:
        return False
    jaccard = len(bg_b & bg_c) / max(1, len(bg_b | bg_c))
    return jaccard >= 0.78


class AntiFeedbackTracker:
    """Thread-safe bounded cache of recent bot outputs per scope to block echo memories."""

    def __init__(self, *, max_scopes: int = 256, max_per_scope: int = 16) -> None:
        self._lock = threading.Lock()
        self._max_scopes = max(8, int(max_scopes))
        self._max_per_scope = max(2, int(max_per_scope))
        self._recent: OrderedDict[str, Deque[str]] = OrderedDict()

    def record_bot_reply(self, scope: str, text: str) -> None:
        clean = str(text or "").strip()
        if len(clean) < 6:
            return
        key = str(scope or "global")
        with self._lock:
            buf = self._recent.get(key)
            if buf is None:
                buf = deque(maxlen=self._max_per_scope)
                self._recent[key] = buf
            else:
                self._recent.move_to_end(key)
            buf.append(clean[:500])
            while len(self._recent) > self._max_scopes:
                self._recent.popitem(last=False)

    def recent_outputs(self, scope: str) -> List[str]:
        key = str(scope or "global")
        with self._lock:
            return list(self._recent.get(key, ()))

    def is_bot_echo(self, scope: str, candidate_text: str, extra_outputs: Iterable[str] = ()) -> bool:
        for out in self.recent_outputs(scope):
            if _is_echo_pair(out, candidate_text):
                return True
        for out in extra_outputs or ():
            if _is_echo_pair(str(out or ""), candidate_text):
                return True
        return False


def evaluate_memory_write(
    content: str,
    *,
    trust_origin: str = "user_explicit",
    scope: str = "",
    recent_bot_outputs: Iterable[str] = (),
    tracker: Optional[AntiFeedbackTracker] = None,
) -> Dict[str, Any]:
    """Deterministically gate a candidate memory before persistence."""
    origin = str(trust_origin or "user_explicit").strip().lower()
    if origin not in TRUST_RANKS:
        origin = "user_explicit"
    rank = trust_rank(origin)

    sensitive_hits = find_sensitive_matches(content)
    if sensitive_hits:
        return {
            "allowed": False,
            "category": "sensitive",
            "reason": f"检测到敏感凭证或隐私信息 ({', '.join(sensitive_hits)})",
            "trust_origin": origin,
            "trust_rank": rank,
        }

    polluted, poll_reason = is_polluted_memory(content)
    if polluted:
        return {
            "allowed": False,
            "category": "pollution",
            "reason": f"命中记忆污染过滤规则 ({poll_reason})",
            "trust_origin": origin,
            "trust_rank": rank,
        }

    # Explicit master / studio edits are never blocked as bot echo; auto-extracted entries are checked.
    if rank < TRUST_RANKS["studio_edit"]:
        echo = False
        if tracker is not None:
            echo = tracker.is_bot_echo(scope, content, extra_outputs=recent_bot_outputs)
        else:
            echo = any(_is_echo_pair(str(x or ""), content) for x in (recent_bot_outputs or ()))
        if echo:
            return {
                "allowed": False,
                "category": "anti_feedback",
                "reason": "命中防回音护栏：内容与机器人近期输出高度重合",
                "trust_origin": origin,
                "trust_rank": rank,
            }

    return {
        "allowed": True,
        "category": "ok",
        "reason": "",
        "trust_origin": origin,
        "trust_rank": rank,
    }


class SessionRecallDeduper:
    """Thread-safe bounded session deduper to avoid repeating identical memories in adjacent turns."""

    def __init__(self, *, max_sessions: int = 512, max_entries_per_session: int = 128) -> None:
        self._lock = threading.Lock()
        self._max_sessions = max(16, int(max_sessions))
        self._max_entries = max(16, int(max_entries_per_session))
        self._seen: OrderedDict[str, OrderedDict[str, float]] = OrderedDict()

    def is_recently_recalled(
        self,
        session_id: str,
        entry_id: str,
        *,
        window_seconds: float = 120.0,
        now: Optional[float] = None,
    ) -> bool:
        sid = str(session_id or "").strip()
        eid = str(entry_id or "").strip()
        if not sid or not eid or window_seconds <= 0:
            return False
        ts = time.time() if now is None else float(now)
        with self._lock:
            sess = self._seen.get(sid)
            if not sess:
                return False
            last_ts = sess.get(eid)
            if last_ts is None:
                return False
            return (ts - last_ts) < float(window_seconds)

    def mark_recalled(self, session_id: str, entry_ids: Iterable[str], *, now: Optional[float] = None) -> None:
        sid = str(session_id or "").strip()
        if not sid:
            return
        ts = time.time() if now is None else float(now)
        with self._lock:
            sess = self._seen.get(sid)
            if sess is None:
                sess = OrderedDict()
                self._seen[sid] = sess
            else:
                self._seen.move_to_end(sid)
            for eid in entry_ids or ():
                key = str(eid or "").strip()
                if not key:
                    continue
                sess[key] = ts
                sess.move_to_end(key)
            while len(sess) > self._max_entries:
                sess.popitem(last=False)
            while len(self._seen) > self._max_sessions:
                self._seen.popitem(last=False)

    def clear(self, session_id: Optional[str] = None) -> None:
        with self._lock:
            if session_id is None:
                self._seen.clear()
            else:
                self._seen.pop(str(session_id), None)

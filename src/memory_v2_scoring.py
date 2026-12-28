# -*- coding: utf-8 -*-
"""Tokenization, BM25, RRF fusion, and lightweight embeddings for UnifiedMemoryEngine."""
from __future__ import annotations

from collections import Counter
import hashlib
import math
import re
from typing import Callable, Dict, Iterable, List, Optional, Sequence, Tuple

VALID_MEMORY_TYPES = frozenset({"fact", "preference", "commitment", "milestone", "inside_joke", "episode"})


def _clamp(val: float, low: float, high: float) -> float:
    return max(low, min(high, float(val)))


def _clean_tags(tags: Iterable[str], limit: int = 12) -> List[str]:
    out: List[str] = []
    seen = set()
    for raw in tags or ():
        t = str(raw or "").strip().lstrip("#")[:32]
        if t and t.lower() not in seen:
            seen.add(t.lower())
            out.append(t)
    return out[:limit]


def _tokenize(text: str) -> List[str]:
    text = str(text or "").strip().lower()
    if not text:
        return []
    out: List[str] = []
    for seg in re.findall(r"[a-z0-9_]{2,24}|[\u4e00-\u9fff]{1,}", text):
        if seg.isascii():
            out.append(seg)
        else:
            if 2 <= len(seg) <= 8:
                out.append(seg)
            elif len(seg) == 1:
                out.append(seg)
            for i in range(len(seg) - 1):
                out.append(seg[i : i + 2])
    return list(dict.fromkeys(out))[:64]


def _tokenize_bag(text: str) -> List[str]:
    """Tokenize preserving term frequencies for BM25 scoring (ASCII words + CJK bigrams)."""
    text = str(text or "").strip().lower()
    if not text:
        return []
    out: List[str] = []
    for seg in re.findall(r"[a-z0-9_]{2,24}|[\u4e00-\u9fff]{1,}", text):
        if seg.isascii():
            out.append(seg)
        else:
            if len(seg) == 1:
                out.append(seg)
            else:
                if len(seg) <= 8:
                    out.append(seg)
                for i in range(len(seg) - 1):
                    out.append(seg[i : i + 2])
    return out


def _bm25_scores(
    query_tokens: Sequence[str],
    docs_tokens: Sequence[Sequence[str]],
    *,
    k1: float = 1.5,
    b: float = 0.75,
) -> List[float]:
    """Compute Okapi BM25 scores for a batch of tokenized documents."""
    n_docs = len(docs_tokens)
    if n_docs == 0 or not query_tokens:
        return [0.0] * n_docs
    q_unique = list(dict.fromkeys(query_tokens))
    doc_lens = [len(d) for d in docs_tokens]
    avgdl = sum(doc_lens) / max(1, n_docs)
    tfs = [Counter(d) for d in docs_tokens]
    dfs = {tok: sum(1 for tf in tfs if tf.get(tok, 0) > 0) for tok in q_unique}
    scores: List[float] = []
    for idx, tf in enumerate(tfs):
        dl = doc_lens[idx]
        denom_norm = k1 * (1.0 - b + b * (dl / max(1e-6, avgdl)))
        s = 0.0
        for tok in q_unique:
            f = tf.get(tok, 0)
            if f <= 0:
                continue
            df = dfs[tok]
            idf = math.log(1.0 + (n_docs - df + 0.5) / (df + 0.5))
            s += idf * (f * (k1 + 1.0)) / (f + denom_norm)
        scores.append(s)
    return scores


def _rrf_fuse(rankings: Sequence[Sequence[str]], *, k: float = 60.0) -> Dict[str, float]:
    """Reciprocal Rank Fusion across heterogeneous ranked candidate ID lists."""
    fused: Dict[str, float] = {}
    for ranked in rankings:
        seen = set()
        for rank, cid in enumerate(ranked, start=1):
            if cid in seen:
                continue
            seen.add(cid)
            fused[cid] = fused.get(cid, 0.0) + 1.0 / (k + rank)
    return fused


def _cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(float(x) * float(y) for x, y in zip(a, b))
    na = math.sqrt(sum(float(x) * float(x) for x in a))
    nb = math.sqrt(sum(float(y) * float(y) for y in b))
    if na <= 0.0 or nb <= 0.0:
        return 0.0
    return dot / (na * nb)


def char_ngram_embedding(text: str, *, dim: int = 128) -> List[float]:
    """Deterministic zero-dependency L2-normalized hashed char/word n-gram embedding for local Hybrid RAG."""
    size = max(16, int(dim))
    vec = [0.0] * size
    norm = str(text or "").strip().lower()
    if not norm:
        return vec
    compact = re.sub(r"\s+", " ", norm)
    features = list(_tokenize_bag(compact))
    raw_no_ws = compact.replace(" ", "")
    for n in (2, 3):
        for i in range(max(0, len(raw_no_ws) - n + 1)):
            features.append(f"{n}:{raw_no_ws[i : i + n]}")
    for feat in features:
        digest = hashlib.blake2b(feat.encode("utf-8"), digest_size=8).digest()
        idx = int.from_bytes(digest[:4], "little") % size
        sign = 1.0 if (digest[4] & 1) == 0 else -1.0
        vec[idx] += sign
    mag = math.sqrt(sum(v * v for v in vec))
    if mag > 0.0:
        inv = 1.0 / mag
        vec = [v * inv for v in vec]
    return vec


def openai_embedding_fn(
    *,
    base_url: str = "https://api.openai.com/v1",
    model: str = "text-embedding-3-small",
    api_key_env: str = "OPENAI_API_KEY",
    timeout: float = 10.0,
) -> Callable[[str], List[float]]:
    """Create an optional synchronous embedding callable backed by any OpenAI-compatible /embeddings endpoint."""
    import os
    import requests

    endpoint = base_url.rstrip("/") + "/embeddings"

    def _embed(text: str) -> List[float]:
        headers = {"Content-Type": "application/json"}
        api_key = os.environ.get(api_key_env, "").strip()
        if api_key:
            headers["Authorization"] = f"Bearer {api_key}"
        resp = requests.post(endpoint, headers=headers, json={"model": model, "input": str(text)}, timeout=timeout)
        resp.raise_for_status()
        data = resp.json()
        return [float(x) for x in data["data"][0]["embedding"]]

    return _embed


# -*- coding: utf-8 -*-
"""Structured Wiki Knowledge Card operations extracted from memory_v2.py."""
from __future__ import annotations

import json
from pathlib import Path
import re
import sqlite3
import time
from typing import Any, Callable, Dict, Iterable, List, Optional, Tuple

from memory_guard import is_polluted_memory, is_sensitive


def stage_wiki_page(
    tx_factory: Callable[[], Any],
    clean_tags_fn: Callable[[Iterable[str]], List[str]],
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
    """Create or update a staged Wiki knowledge card and append revision history."""
    clean_slug = re.sub(r"[^a-zA-Z0-9_\-\u4e00-\u9fff]+", "-", str(slug or "").strip()).strip("-")[:64]
    clean_title = str(title or "").strip()[:120]
    clean_body = str(content_md or "").strip()[:4000]
    if not clean_slug or not clean_title or not clean_body:
        raise ValueError("Wiki slug、title 与 content_md 不能为空")
    if is_sensitive(clean_body):
        raise ValueError("Wiki 内容命中敏感信息过滤，已拒绝写入")
    polluted, poll_reason = is_polluted_memory(clean_body)
    if polluted:
        raise ValueError(f"Wiki 内容命中污染过滤 ({poll_reason})")

    ts = time.time() if now is None else float(now)
    clean_tags = clean_tags_fn(tags)
    src_list = [str(x)[:40] for x in (source_entries or ()) if str(x).strip()][:30]
    with tx_factory() as db:
        prev = db.execute(
            "SELECT version FROM mem_v2_wiki_pages WHERE namespace=? AND scope=? AND slug=?",
            (str(namespace), str(scope), clean_slug),
        ).fetchone()
        next_ver = (int(prev["version"]) + 1) if prev is not None else 1
        db.execute(
            """
            INSERT INTO mem_v2_wiki_pages(
                namespace, scope, slug, title, content_md, status, version,
                tags_json, source_entries_json, updated_at, promoted_at
            )
            VALUES (?, ?, ?, ?, ?, 'staged', ?, ?, ?, ?, 0)
            ON CONFLICT(namespace, scope, slug) DO UPDATE SET
                title=excluded.title,
                content_md=excluded.content_md,
                status='staged',
                version=excluded.version,
                tags_json=excluded.tags_json,
                source_entries_json=excluded.source_entries_json,
                updated_at=excluded.updated_at
            """,
            (
                str(namespace),
                str(scope),
                clean_slug,
                clean_title,
                clean_body,
                next_ver,
                json.dumps(clean_tags, ensure_ascii=False),
                json.dumps(src_list, ensure_ascii=False),
                ts,
            ),
        )
        db.execute(
            """
            INSERT INTO mem_v2_wiki_revisions(namespace, scope, slug, version, title, content_md, note, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (str(namespace), str(scope), clean_slug, next_ver, clean_title, clean_body, str(note or "stage")[:120], ts),
        )
    return {
        "namespace": str(namespace),
        "scope": str(scope),
        "slug": clean_slug,
        "title": clean_title,
        "content_md": clean_body,
        "status": "staged",
        "version": next_ver,
        "tags": clean_tags,
        "updated_at": ts,
    }


def promote_wiki_page(
    tx_factory: Callable[[], Any],
    namespace: str,
    scope: str,
    slug: str,
    *,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    ts = time.time() if now is None else float(now)
    with tx_factory() as db:
        row = db.execute(
            "SELECT * FROM mem_v2_wiki_pages WHERE namespace=? AND scope=? AND slug=?",
            (str(namespace), str(scope), str(slug)),
        ).fetchone()
        if row is None:
            raise ValueError(f"未找到 Wiki 词条: {slug}")
        db.execute(
            "UPDATE mem_v2_wiki_pages SET status='active', promoted_at=?, updated_at=? WHERE namespace=? AND scope=? AND slug=?",
            (ts, ts, str(namespace), str(scope), str(slug)),
        )
    return {
        "slug": str(slug),
        "title": str(row["title"]),
        "status": "active",
        "version": int(row["version"]),
        "promoted_at": ts,
    }


def rollback_wiki_page(
    tx_factory: Callable[[], Any],
    namespace: str,
    scope: str,
    slug: str,
    *,
    target_version: Optional[int] = None,
    now: Optional[float] = None,
) -> Dict[str, Any]:
    ts = time.time() if now is None else float(now)
    with tx_factory() as db:
        cur = db.execute(
            "SELECT version, status FROM mem_v2_wiki_pages WHERE namespace=? AND scope=? AND slug=?",
            (str(namespace), str(scope), str(slug)),
        ).fetchone()
        if cur is None:
            raise ValueError(f"未找到 Wiki 词条: {slug}")
        cur_ver = int(cur["version"])
        if target_version is None:
            rev = db.execute(
                """
                SELECT * FROM mem_v2_wiki_revisions
                WHERE namespace=? AND scope=? AND slug=? AND version < ?
                ORDER BY version DESC LIMIT 1
                """,
                (str(namespace), str(scope), str(slug), cur_ver),
            ).fetchone()
        else:
            rev = db.execute(
                """
                SELECT * FROM mem_v2_wiki_revisions
                WHERE namespace=? AND scope=? AND slug=? AND version=?
                LIMIT 1
                """,
                (str(namespace), str(scope), str(slug), int(target_version)),
            ).fetchone()
        if rev is None:
            raise ValueError("没有可回滚的历史版本")
        new_ver = cur_ver + 1
        db.execute(
            """
            UPDATE mem_v2_wiki_pages
            SET title=?, content_md=?, version=?, updated_at=?
            WHERE namespace=? AND scope=? AND slug=?
            """,
            (rev["title"], rev["content_md"], new_ver, ts, str(namespace), str(scope), str(slug)),
        )
        db.execute(
            """
            INSERT INTO mem_v2_wiki_revisions(namespace, scope, slug, version, title, content_md, note, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (str(namespace), str(scope), str(slug), new_ver, rev["title"], rev["content_md"], f"rollback_from_v{rev['version']}", ts),
        )
    return {
        "slug": str(slug),
        "title": str(rev["title"]),
        "content_md": str(rev["content_md"]),
        "restored_from_version": int(rev["version"]),
        "version": new_ver,
        "status": str(cur["status"]),
    }


def list_wiki_pages(
    ro_factory: Callable[[], Any],
    has_tables_fn: Callable[..., bool],
    namespace: str = "",
    scope: str = "",
    *,
    status: str = "",
    limit: int = 80,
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
    with ro_factory() as db:
        if not has_tables_fn(db, "mem_v2_wiki_pages"):
            return []
        rows = db.execute(
            f"SELECT * FROM mem_v2_wiki_pages WHERE {' AND '.join(clauses)} ORDER BY updated_at DESC LIMIT ?",
            args,
        ).fetchall()
    return [
        {
            "namespace": r["namespace"],
            "scope": r["scope"],
            "slug": r["slug"],
            "title": r["title"],
            "content_md": r["content_md"],
            "status": r["status"],
            "version": int(r["version"]),
            "tags": json.loads(r["tags_json"] or "[]"),
            "source_entries": json.loads(r["source_entries_json"] or "[]"),
            "updated_at": float(r["updated_at"]),
            "promoted_at": float(r["promoted_at"] or 0),
        }
        for r in rows
    ]


def export_wiki_markdown(
    pages: List[Dict[str, Any]],
    export_dir: str | Path,
) -> List[Path]:
    out_dir = Path(export_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    written: List[Path] = []
    for p in pages:
        safe_name = re.sub(r"[^a-zA-Z0-9_\-\u4e00-\u9fff]+", "_", p["slug"]) or "card"
        target = out_dir / f"{safe_name}.md"
        tags_line = " ".join(f"#{t}" for t in (p["tags"] or []))
        body = (
            f"# {p['title']}\n\n"
            f"- slug: `{p['slug']}` | version: `v{p['version']}` | status: `{p['status']}`\n"
            + (f"- tags: {tags_line}\n" if tags_line else "")
            + f"\n{p['content_md']}\n"
        )
        target.write_text(body, encoding="utf-8")
        written.append(target)
    return written


def recall_wiki(
    ro_factory: Callable[[], Any],
    has_tables_fn: Callable[..., bool],
    tokenize_fn: Callable[[str], List[str]],
    namespace: str,
    scope: str,
    query: str = "",
    *,
    limit: int = 3,
) -> List[Dict[str, Any]]:
    """Query promoted (active) Wiki knowledge cards matching `query`."""
    q_raw = str(query or "").strip().lower()
    q_tokens = tokenize_fn(query)
    with ro_factory() as db:
        if not has_tables_fn(db, "mem_v2_wiki_pages"):
            return []
        rows = db.execute(
            """
            SELECT * FROM mem_v2_wiki_pages
            WHERE namespace=? AND scope=? AND status='active'
            ORDER BY promoted_at DESC, updated_at DESC LIMIT 64
            """,
            (str(namespace), str(scope)),
        ).fetchall()
    scored: List[Tuple[float, sqlite3.Row]] = []
    for r in rows:
        title_l = str(r["title"]).lower()
        body_l = str(r["content_md"]).lower()
        tags_l = [str(t).lower() for t in json.loads(r["tags_json"] or "[]")]
        rel = 0.0 if q_raw else 1.0
        if q_raw:
            if q_raw in title_l:
                rel += 4.0
            if q_raw in body_l:
                rel += 2.0
            for tok in q_tokens:
                if tok in tags_l or tok in title_l:
                    rel += 1.5
                elif tok in body_l:
                    rel += 0.8
        if rel > 0:
            scored.append((rel, r))
    scored.sort(key=lambda pair: -pair[0])
    return [
        {
            "slug": str(r["slug"]),
            "title": str(r["title"]),
            "content_md": str(r["content_md"]),
            "version": int(r["version"]),
            "tags": json.loads(r["tags_json"] or "[]"),
            "score": round(sc, 3),
        }
        for sc, r in scored[: max(1, int(limit))]
    ]

"""Shared low-level I/O, SQLite lifecycle, and async task helpers (stdlib only)."""
from __future__ import annotations

import asyncio
from contextlib import closing, contextmanager
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import uuid


def sha256_bytes(data: bytes) -> str:
    """Return hex SHA-256 digest of a byte buffer."""
    return hashlib.sha256(data).hexdigest()


def sha256_file(path, *, chunk_size: int = 1024 * 1024) -> str:
    """Stream a file in fixed chunks and return its hex SHA-256 digest."""
    target = Path(path)
    digest = hashlib.sha256()
    size = max(1024, int(chunk_size))
    with target.open("rb") as handle:
        while True:
            chunk = handle.read(size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def atomic_write_text(path, content: str, *, encoding: str = "utf-8") -> Path:
    """Atomically write text via a unique sibling temp file and os.replace."""
    target = Path(path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(f"{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        temporary.write_text(content, encoding=encoding)
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)
    return target


def atomic_json(path, value, *, allow_nan: bool = True, ensure_ascii: bool = False, indent: int = 2):
    """Atomically write JSON via a unique sibling temp file and os.replace."""
    atomic_write_text(
        path,
        json.dumps(value, ensure_ascii=ensure_ascii, indent=indent, allow_nan=allow_nan),
        encoding="utf-8",
    )


@contextmanager
def open_sqlite(
    path,
    *,
    timeout: float = 10.0,
    readonly: bool = False,
    wal: bool = False,
    busy_timeout_ms: int | None = None,
    isolation_level: str | None = "",
):
    """Open a SQLite connection and guarantee it is closed on exit."""
    target = Path(path)
    if readonly:
        uri = target.resolve().as_uri() + "?mode=ro"
        conn = sqlite3.connect(uri, uri=True, timeout=timeout, isolation_level=isolation_level)
    else:
        target.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(target), timeout=timeout, isolation_level=isolation_level)
    with closing(conn) as db:
        if busy_timeout_ms is not None:
            db.execute(f"PRAGMA busy_timeout={int(busy_timeout_ms)}")
        if wal and not readonly:
            db.execute("PRAGMA journal_mode=WAL")
        yield db


def spawn_tracked_task(coro, *, registry: set, logger=None, name: str | None = None):
    """Schedule an asyncio task while keeping a strong reference and logging unhandled errors."""
    task = asyncio.create_task(coro, name=name) if name else asyncio.create_task(coro)
    registry.add(task)

    def _on_done(done_task: asyncio.Task):
        registry.discard(done_task)
        if done_task.cancelled():
            return
        try:
            exc = done_task.exception()
        except Exception:
            return
        if exc is not None and logger is not None:
            logger.error("Background task %s failed: %s", done_task.get_name(), exc, exc_info=exc)

    task.add_done_callback(_on_done)
    return task

# -*- coding: utf-8 -*-
"""Archive queue persistence and branch/probe cleanup helpers for Antigravity & DSH."""
from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import shutil
import time
from typing import Any, Dict, Optional

from antigravity_errors import UserSession, is_cleanup_session, is_probe_session
from infra_io import atomic_json

logger = logging.getLogger("AntigravityClient")


def load_archive_queue(sessions_file: str | Path) -> Dict[str, Any]:
    path = Path(sessions_file).with_suffix(".archives.json")
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def save_archive_queue(sessions_file: str | Path, queue: Dict[str, Any]) -> None:
    path = Path(sessions_file).with_suffix(".archives.json")
    atomic_json(path, queue)


def queue_session_archive(
    sessions_file: str | Path,
    sessions: Dict[str, Any],
    session_key: str,
    archive_path: str,
    *,
    expected_id: str | None = None,
) -> Optional[Dict[str, Any]]:
    """Record ownership and durable evidence without a backend round trip."""
    archive = Path(archive_path).resolve(strict=True)
    if not archive.is_file() or not archive.stat().st_size:
        return None
    payload = json.loads(archive.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not payload:
        return None
    if not is_cleanup_session(session_key):
        return None
    session = sessions.get(session_key)
    if not session or not session.conversation_id or session.lock.locked():
        return None
    cid = session.conversation_id
    if expected_id is not None and cid != expected_id:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", cid):
        return None
    record = {
        "session_key": session_key,
        "conversation_id": cid,
        "last_active": session.last_active,
        "archive": str(archive),
        "attempts": 0,
        "next_attempt": 0,
    }
    queue = load_archive_queue(sessions_file)
    existing = queue.get(cid)
    if (
        isinstance(existing, dict)
        and existing.get("session_key") == session_key
        and existing.get("last_active") == session.last_active
    ):
        return existing
    queue[cid] = record
    save_archive_queue(sessions_file, queue)
    return record


def queue_work_cleanup(
    sessions_file: str | Path,
    sessions: Dict[str, Any],
    agent_key: str,
    archive_path: str,
    *,
    completed_at: float | None = None,
) -> int:
    """Queue only this completed job's unique branch and owned leaf sessions."""
    if not isinstance(agent_key, str) or not agent_key.startswith("__work__:task:"):
        return 0
    keys = [agent_key, "__vision__:" + agent_key, "__native__:" + agent_key]
    prefix = "__vision__:" + agent_key + ":view:"
    keys.extend(key for key in list(sessions) if key.startswith(prefix))
    targets = []
    for key in keys:
        session = sessions.get(key)
        if (
            not session
            or not session.conversation_id
            or session.lock.locked()
            or completed_at is not None and session.last_active > completed_at
        ):
            continue
        targets.append((key, session.conversation_id))
    if not targets:
        return 0
    source = Path(archive_path).resolve(strict=True)
    payload = json.loads(source.read_text(encoding="utf-8"))
    if not isinstance(payload, dict) or not payload:
        return 0
    identity = hashlib.sha256(agent_key.encode()).hexdigest()[:24]
    archive = Path(sessions_file).parent / "work_archives" / Path(sessions_file).stem / identity / "result.json"
    atomic_json(archive, payload)
    count = 0
    for key, cid in targets:
        if queue_session_archive(sessions_file, sessions, key, str(archive), expected_id=cid):
            count += 1
    return count


def queue_probe_cleanup(
    sessions_file: str | Path,
    sessions: Dict[str, Any],
    save_sessions_cb,
    outcome: str = "startup",
) -> int:
    """Retire the one-use probe, retaining its CID until backend deletion succeeds."""
    fixed = sessions.get("__system_probe__")
    if fixed and fixed.conversation_id and not fixed.lock.locked():
        cid = fixed.conversation_id
        if re.fullmatch(r"[A-Za-z0-9_-]{8,100}", cid):
            retired_key = "__system_probe__:" + cid
            fixed.session_key = retired_key
            sessions[retired_key] = fixed
            sessions["__system_probe__"] = UserSession("__system_probe__", model=fixed.model)
            save_sessions_cb()
    count = 0
    for key, session in list(sessions.items()):
        cid = session.conversation_id
        if (
            not is_probe_session(key)
            or not cid
            or session.lock.locked()
            or not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", cid)
        ):
            continue
        path = Path(sessions_file).parent / "probe_archives" / (cid + ".json")
        if not path.is_file():
            atomic_json(
                path,
                {
                    "probe": True,
                    "outcome": outcome,
                    "session_key": key,
                    "conversation_id": cid,
                    "archived_at": time.time(),
                },
                indent=None,
            )
        if queue_session_archive(sessions_file, sessions, key, str(path), expected_id=cid):
            count += 1
    return count


def read_archive_json(archive: Path) -> Any:
    return json.loads(archive.read_text(encoding="utf-8"))


def copy_trace_gzip(source: Path, directory: Path, cid: str) -> None:
    dest = directory / (cid + ".jsonl.gz")
    temp = dest.with_suffix(".tmp")
    try:
        with source.open("rb") as inp, gzip.open(temp, "wb") as out:
            shutil.copyfileobj(inp, out)
        os.replace(temp, dest)
    finally:
        temp.unlink(missing_ok=True)

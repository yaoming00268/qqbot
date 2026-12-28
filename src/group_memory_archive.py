# -*- coding: utf-8 -*-
"""Archive manifest, metadata verification, and safe restore helpers for group_memory.py."""
from __future__ import annotations

import gzip
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import tempfile
import zlib
from typing import Optional

logger = logging.getLogger("GroupMemory")


def memory_file_reference(storage_dir: str | Path, path: Path, role: str) -> Optional[dict]:
    """Return metadata for a real file inside storage_dir only."""
    root = Path(storage_dir).resolve()
    try:
        resolved = path.resolve(strict=True)
        if not resolved.is_relative_to(root):
            return None
        lexical = path.absolute()
        for component in (lexical, *lexical.parents):
            if component == root:
                break
            if component.is_symlink() or getattr(component, "is_junction", lambda: False)():
                return None
        stat = resolved.stat()
        if not resolved.is_file():
            return None
    except (OSError, RuntimeError, ValueError):
        return None
    signature = (str(resolved), stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns, stat.st_ino)
    version = hashlib.sha256(json.dumps(signature, ensure_ascii=False).encode("utf-8")).hexdigest()[:16]
    return {"role": role, "path": resolved.as_posix(), "version": version, "size": stat.st_size}


def memory_file_owner(path: Path) -> Optional[str]:
    """Read only the small identity header, never memory summaries or bodies."""
    try:
        with path.open("r", encoding="utf-8-sig") as stream:
            prefix = ""
            decoder = json.JSONDecoder()
            for _ in range(2048):
                char = stream.read(1)
                if not char:
                    return None
                prefix += char
                match = re.match(r'^\s*\{\s*"group_openid"\s*:\s*', prefix)
                if not match:
                    continue
                value_text = prefix[match.end():]
                if not value_text:
                    continue
                try:
                    owner, end = decoder.raw_decode(value_text)
                except ValueError:
                    continue
                if isinstance(owner, str):
                    return owner
                if isinstance(owner, int) and not isinstance(owner, bool) and value_text[end:].strip().startswith((",", "}")):
                    return str(owner)
    except (OSError, UnicodeError, ValueError):
        return None
    return None


def safe_memory_destination(storage_dir: str | Path, path: Path) -> bool:
    """Check missing destinations too, before creating files below storage."""
    root = Path(storage_dir).resolve()
    lexical = path.absolute()
    if not lexical.is_relative_to(root):
        return False
    for component in (lexical, *lexical.parents):
        if component == root:
            return True
        if component.is_symlink() or getattr(component, "is_junction", lambda: False)():
            return False
    return False


def small_archive_metadata(manager, path: Path):
    """Read bounded receipts, retaining parsed metadata only while unchanged."""
    reference = manager._memory_file_reference(path, "archive")
    if not reference or reference["size"] > manager.MAX_ARCHIVE_METADATA_BYTES:
        return None, reference
    key = reference["path"]
    cached = manager._conversation_metadata_cache.get(key)
    if cached and cached[0] == reference["version"]:
        return cached[1], reference
    payload = None
    try:
        with path.open("r", encoding="utf-8") as stream:
            raw = stream.read(manager.MAX_ARCHIVE_METADATA_BYTES + 1)
        if len(raw) <= manager.MAX_ARCHIVE_METADATA_BYTES:
            value = json.loads(raw)
            if isinstance(value, dict):
                payload = value
    except (OSError, UnicodeError, ValueError) as exc:
        logger.debug("Skipping unreadable archive metadata %s: %s", path, exc)
    manager._conversation_metadata_cache[key] = (reference["version"], payload)
    return payload, reference


def restore_archived_conversation(manager, metadata_path: Path, metadata_ref: dict,
                                  source: Path, package: Path, cid: str):
    """Restore one verified legacy transcript once, without loading its body."""
    source_ref = manager._memory_file_reference(source, "archive_messages")
    if not source_ref or source_ref["size"] > manager.MAX_ARCHIVED_CONVERSATION_BYTES:
        return None
    output = package / f"conversation_{cid}.jsonl"
    receipt = package / f"conversation_{cid}.restored.json"
    if not manager._safe_memory_destination(output) or not manager._safe_memory_destination(receipt):
        return None
    cache_key = (str(output), source_ref["version"], metadata_ref["version"])
    output_ref = manager._memory_file_reference(output, "archive_messages")
    cached = manager._restored_conversation_cache.get(cache_key)
    if output_ref and output_ref["size"] <= manager.MAX_ARCHIVED_CONVERSATION_BYTES and cached == output_ref["version"]:
        return output_ref
    saved, _ = manager._small_archive_metadata(receipt)
    if (output_ref and output_ref["size"] <= manager.MAX_ARCHIVED_CONVERSATION_BYTES
            and saved and saved.get("source_version") == source_ref["version"]
            and saved.get("metadata_version") == metadata_ref["version"]
            and saved.get("output_version") == output_ref["version"]):
        manager._restored_conversation_cache[cache_key] = output_ref["version"]
        return output_ref
    pending = []
    try:
        package.mkdir(parents=True, exist_ok=True)
        if not manager._safe_memory_destination(output) or not manager._safe_memory_destination(receipt):
            return None
        with tempfile.NamedTemporaryFile(mode="wb", prefix=f".{cid}-", suffix=".tmp",
                                         dir=package, delete=False) as stream:
            temporary = Path(stream.name)
            pending.append(temporary)
            size = 0
            with gzip.open(source, "rb") as compressed:
                while True:
                    chunk = compressed.read(min(64 * 1024, manager.MAX_ARCHIVED_CONVERSATION_BYTES - size + 1))
                    if not chunk:
                        break
                    size += len(chunk)
                    if size > manager.MAX_ARCHIVED_CONVERSATION_BYTES:
                        raise ValueError("archived conversation exceeds restore limit")
                    stream.write(chunk)
            if not size:
                raise ValueError("archived conversation is empty")
            stream.flush()
            os.fsync(stream.fileno())
        fresh_source = manager._memory_file_reference(source, "archive_messages")
        fresh_metadata = manager._memory_file_reference(metadata_path, "archive")
        if (not fresh_source or fresh_source["version"] != source_ref["version"]
                or not fresh_metadata or fresh_metadata["version"] != metadata_ref["version"]
                or not manager._safe_memory_destination(output)
                or not manager._safe_memory_destination(receipt)):
            raise OSError("archived conversation changed during restore")
        os.replace(temporary, output)
        output_ref = manager._memory_file_reference(output, "archive_messages")
        if not output_ref:
            return None
        payload = {"source_version": source_ref["version"], "metadata_version": metadata_ref["version"],
                   "output_version": output_ref["version"]}
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", prefix=f".{cid}-", suffix=".tmp",
                                         dir=package, delete=False) as stream:
            temporary_receipt = Path(stream.name)
            pending.append(temporary_receipt)
            json.dump(payload, stream)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_receipt, receipt)
        manager._restored_conversation_cache[cache_key] = output_ref["version"]
        return output_ref
    except (OSError, EOFError, ValueError, zlib.error) as error:
        logger.warning("历史会话 %s 原文暂不可恢复: %s", cid, type(error).__name__)
        return None
    finally:
        for temporary in pending:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as exc:
                logger.debug("Cleanup temp archive restore file %s failed: %s", temporary, exc)


def archived_conversation_files(manager, group_id: str, archives: list) -> dict:
    """Match only selected group archives to bot-owned deletion receipts."""
    root = Path(manager.storage_dir).resolve()
    selected = {path.resolve(): path for path, _ in archives}
    restored = {}
    for metadata_path in (root / "conversations").glob("*.json"):
        cid = metadata_path.stem
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", cid):
            continue
        payload, metadata_ref = manager._small_archive_metadata(metadata_path)
        if (not payload or payload.get("conversation_id") != cid
                or payload.get("session_key") not in (f"onebot_group_{group_id}", f"group_{group_id}")):
            continue
        try:
            recorded = Path(payload.get("archive", ""))
            archive = selected.get(recorded.resolve(strict=True)) if recorded.is_absolute() else None
        except (OSError, RuntimeError, TypeError, ValueError):
            continue
        if archive is None:
            continue
        stamp = archive.stem[len("group_" + group_id + "_"):]
        package = root / "packages" / ("group_" + group_id) / stamp
        reference = manager._restore_archived_conversation(
            metadata_path, metadata_ref,
            metadata_path.with_name(cid + ".jsonl.gz"), package, cid,
        )
        if reference:
            restored.setdefault(archive.resolve(), []).append(reference)
    return restored


def build_memory_file_manifest(manager, group_openid: str, history_count: int = 3) -> dict:
    """List this group's saved memory files without reading their contents."""
    group_id = manager._file_context_group_id(group_openid)
    root = Path(manager.storage_dir).resolve()
    files = []
    current = root / f"group_{group_id}.json"
    current_ref = manager._memory_file_reference(current, "current")
    if current_ref and manager._memory_file_owner(current) == group_id:
        files.append(current_ref)
    summary_path = root / f"group_{group_id}.summary.json"
    summary_ref = manager._memory_file_reference(summary_path, "archive_summary")
    if summary_ref and manager._memory_file_owner(summary_path) == group_id:
        files.append(summary_ref)

    count = max(0, int(history_count))
    archive_re = re.compile(rf"^group_{re.escape(group_id)}_(\d{{8}}_\d{{6}})(?:_[0-9a-fA-F]+)?\.json$")
    candidates = []
    if count and root.is_dir():
        for path in root.glob(f"group_{group_id}_*.json"):
            match = archive_re.fullmatch(path.name)
            if not match:
                continue
            try:
                candidates.append((match[1], path.stat().st_mtime_ns, path.name, path))
            except OSError:
                continue
    candidates.sort(key=lambda row: row[:3], reverse=True)
    archives = []
    seen_runs = set()
    for _, _, _, path in candidates:
        reference = manager._memory_file_reference(path, "archive")
        if reference and manager._memory_file_owner(path) == group_id:
            try:
                with path.open("r", encoding="utf-8-sig") as stream:
                    match = re.search(r'"run_id"\s*:\s*"([0-9a-f]{32})"', stream.read(4096))
            except OSError:
                continue
            run_id = match[1] if match else ""
            if run_id and run_id in seen_runs:
                continue
            if run_id:
                seen_runs.add(run_id)
            archives.append((path, reference))
            if len(archives) >= count:
                break
    restored = manager._archived_conversation_files(group_id, archives) if archives else {}
    for path, reference in archives:
        files.append(reference)
        has_run_raw = False
        try:
            with path.open("r", encoding="utf-8-sig") as stream:
                match = re.search(r'"run_id"\s*:\s*"([0-9a-f]{32})"', stream.read(4096))
            if match:
                raw = manager.run_memory.reference(group_id, match[1]).with_suffix(".messages.jsonl")
                raw_ref = manager._memory_file_reference(raw, "archive_messages")
                if raw_ref:
                    files.append(raw_ref)
                    has_run_raw = True
        except OSError as exc:
            logger.debug("Skipping archive raw messages check for %s: %s", path, exc)
        stamp = path.stem[len("group_" + group_id + "_"):]
        package = root / "packages" / ("group_" + group_id) / stamp
        for name, role in (("agent_summary.json", "archive_summary"), ("messages.jsonl", "archive_messages")):
            if has_run_raw:
                continue
            package_ref = manager._memory_file_reference(package / name, role)
            if package_ref:
                files.append(package_ref)
        files.extend(restored.get(path.resolve(), []))
    signature = {
        "group_openid": group_id,
        "files": files,
        "clear_version": manager._clear_version,
        "group_version": manager._group_versions.get(group_id, 0),
    }
    fingerprint = hashlib.sha256(json.dumps(signature, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()[:20]
    return {"group_openid": group_id, "fingerprint": fingerprint, "files": files}

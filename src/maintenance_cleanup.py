# -*- coding: utf-8 -*-
"""Workspace data/ retention audit, SQLite maintenance, and safe cleanup CLI (dry-run by default)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sqlite3
import time
from typing import Any, Dict, List


def _dir_stats(path: Path) -> Dict[str, Any]:
    if not path.exists():
        return {"exists": False, "files": 0, "bytes": 0}
    files = 0
    total = 0
    for item in path.rglob("*"):
        if item.is_file():
            files += 1
            try:
                total += item.stat().st_size
            except OSError:
                pass
    return {"exists": True, "files": files, "bytes": total, "mb": round(total / (1024 * 1024), 2)}


def audit_workspace(home: Path, *, stale_days: int = 30) -> Dict[str, Any]:
    root = Path(home).resolve()
    data = root / "data"
    cutoff = time.time() - stale_days * 86400

    sqlite_files: List[Dict[str, Any]] = []
    zero_byte_orphans: List[str] = []
    if data.exists():
        for db in sorted(data.rglob("*")):
            if not db.is_file():
                continue
            if db.suffix.lower() not in (".sqlite", ".sqlite3", ".db"):
                continue
            try:
                sz = db.stat().st_size
            except OSError:
                continue
            rel = str(db.relative_to(root))
            sqlite_files.append({"path": rel, "bytes": sz, "mb": round(sz / (1024 * 1024), 2)})
            if sz == 0 and not any(part in ("EBWebView", "GPUPersistentCache", "DawnGraphiteCache") for part in db.parts):
                zero_byte_orphans.append(rel)

    sqlite_files.sort(key=lambda x: -x["bytes"])
    stale_cache_files: List[str] = []
    for sub in ("cache", "sandbox"):
        sub_dir = data / sub
        if not sub_dir.exists():
            continue
        for item in sub_dir.rglob("*"):
            if item.is_file():
                try:
                    if item.stat().st_mtime < cutoff:
                        stale_cache_files.append(str(item.relative_to(root)))
                except OSError:
                    pass

    active_runtime = ""
    active_file = root / "runtime/active-runtime.txt"
    if active_file.is_file():
        active_runtime = active_file.read_text(encoding="utf-8", errors="replace").strip()

    releases = []
    rel_dir = root / "runtime/releases"
    if rel_dir.is_dir():
        for child in sorted(rel_dir.iterdir()):
            if child.is_dir():
                st = _dir_stats(child)
                is_active = bool(active_runtime and child.name in active_runtime)
                releases.append({"name": child.name, "active": is_active, "mb": st.get("mb", 0.0)})

    return {
        "home": str(root),
        "active_runtime": active_runtime,
        "directories": {
            "data": _dir_stats(data),
            "cache": _dir_stats(data / "cache"),
            "sandbox": _dir_stats(data / "sandbox"),
            "voice": _dir_stats(data / "voice"),
            "logs": _dir_stats(data / "logs"),
        },
        "sqlite_count": len(sqlite_files),
        "top_sqlite": sqlite_files[:10],
        "zero_byte_sqlite_orphans": zero_byte_orphans,
        "stale_cache_or_sandbox_files": len(stale_cache_files),
        "stale_sample": stale_cache_files[:20],
        "releases": releases,
    }


def maintain_sqlite(db_path: Path, *, vacuum: bool = False) -> Dict[str, Any]:
    path = Path(db_path)
    if not path.is_file():
        return {"path": str(path), "ok": False, "error": "missing"}
    before = path.stat().st_size
    conn = sqlite3.connect(str(path), timeout=5.0, isolation_level=None)
    try:
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        if vacuum:
            conn.execute("VACUUM")
    finally:
        conn.close()
    after = path.stat().st_size
    return {"path": str(path), "ok": True, "before_bytes": before, "after_bytes": after, "reclaimed_bytes": max(0, before - after)}


def run_cleanup(
    home: Path,
    *,
    apply: bool = False,
    remove_zero_byte_orphans: bool = False,
    vacuum_console: bool = False,
    prune_cache_days: int = 0,
    prune_sandbox_days: int = 0,
    force_live_db: bool = False,
) -> Dict[str, Any]:
    root = Path(home).resolve()
    stale_days = max(1, min(d for d in (prune_cache_days, prune_sandbox_days, 30) if d > 0))
    report = audit_workspace(root, stale_days=stale_days)
    actions: Dict[str, Any] = {
        "apply": apply,
        "removed_orphans": [],
        "sqlite_maintenance": [],
        "pruned_cache": 0,
        "pruned_sandbox": 0,
    }
    if not apply:
        return {"audit": report, "actions": actions}

    if remove_zero_byte_orphans:
        for rel in report["zero_byte_sqlite_orphans"]:
            target = (root / rel).resolve()
            if root in target.parents and target.is_file() and target.stat().st_size == 0:
                target.unlink()
                actions["removed_orphans"].append(rel)

    console_db = root / "data/main_chat/console.sqlite3"
    if vacuum_console and console_db.is_file():
        from process_lifecycle import read_core_pid
        live_core = read_core_pid(root)
        if live_core and not force_live_db:
            actions["sqlite_maintenance"].append({
                "path": str(console_db),
                "ok": False,
                "error": f"core_running (pid={live_core['pid']})",
            })
        else:
            actions["sqlite_maintenance"].append(maintain_sqlite(console_db, vacuum=True))

    for sub_name, days, counter_key in (
        ("cache", prune_cache_days, "pruned_cache"),
        ("sandbox", prune_sandbox_days, "pruned_sandbox"),
    ):
        if days <= 0:
            continue
        cutoff = time.time() - days * 86400
        sub_dir = (root / "data" / sub_name).resolve()
        if sub_dir.is_dir() and root in sub_dir.parents:
            for item in list(sub_dir.rglob("*")):
                if item.is_symlink() or not item.is_file():
                    continue
                try:
                    resolved = item.resolve()
                    if sub_dir not in resolved.parents:
                        continue
                    if item.stat().st_mtime < cutoff:
                        item.unlink()
                        actions[counter_key] += 1
                except OSError:
                    pass

    return {"audit": report, "actions": actions}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="QQBot data/ retention audit and safe maintenance")
    parser.add_argument("--home", default=".", help="QQBot workspace root")
    parser.add_argument("--stale-days", type=int, default=30)
    parser.add_argument("--apply", action="store_true", help="Actually execute requested mutations")
    parser.add_argument("--remove-zero-byte-orphans", action="store_true")
    parser.add_argument("--vacuum-console", action="store_true")
    parser.add_argument("--prune-cache-days", type=int, default=0)
    parser.add_argument("--prune-sandbox-days", type=int, default=0)
    parser.add_argument("--force-live-db", action="store_true")
    args = parser.parse_args(argv)
    if args.apply:
        result = run_cleanup(
            Path(args.home),
            apply=True,
            remove_zero_byte_orphans=args.remove_zero_byte_orphans,
            vacuum_console=args.vacuum_console,
            prune_cache_days=args.prune_cache_days,
            prune_sandbox_days=args.prune_sandbox_days,
            force_live_db=args.force_live_db,
        )
    else:
        result = audit_workspace(Path(args.home), stale_days=args.stale_days)
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Shared SQLite schema & store operations for WebChat bindings/sessions."""
from __future__ import annotations

from contextlib import closing
import hashlib
import json
import logging
import os
from pathlib import Path
import sqlite3
import time

from web_gemini_agent.urls import GEMINI_APP_URL, is_gemini_gem_url, normalize_gemini_url

logger = logging.getLogger("WebChatStore")


def ensure_webchat_tables(con: sqlite3.Connection, *, create_turns: bool = False) -> None:
    """Create and migrate core WebChat tables idempotently."""
    if create_turns:
        con.execute(
            "CREATE TABLE IF NOT EXISTS webchat_turns "
            "(namespace TEXT, id TEXT, source TEXT, scope TEXT, data TEXT, "
            "PRIMARY KEY(namespace,id), UNIQUE(namespace,source))"
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS webchat_delivery_idx "
            "ON webchat_turns(namespace, json_extract(data, '$.delivery'))"
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS webchat_action_idx "
            "ON webchat_turns(namespace, json_extract(data, '$.action'))"
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS webchat_receipt_idx "
            "ON webchat_turns(namespace, json_extract(data, '$.receipt_delivery'))"
        )
        con.execute(
            "CREATE INDEX IF NOT EXISTS webchat_pending_idx "
            "ON webchat_turns(namespace, json_extract(data, '$.reply'), json_extract(data, '$.expires'))"
        )
    con.execute(
        "CREATE TABLE IF NOT EXISTS webchat_epochs "
        "(namespace TEXT, scope TEXT, epoch INTEGER, PRIMARY KEY(namespace,scope))"
    )
    con.execute(
        'CREATE TABLE IF NOT EXISTS webchat_bindings '
        '(namespace TEXT, scope TEXT, url TEXT UNIQUE, version INTEGER, identity TEXT, '
        'google_account TEXT DEFAULT "", profile_alias TEXT DEFAULT "", PRIMARY KEY(namespace,scope))'
    )
    con.execute(
        'CREATE TABLE IF NOT EXISTS webchat_url_sessions '
        '(namespace TEXT, scope TEXT, channel TEXT, url TEXT, title TEXT, updated_at REAL, '
        'profile_alias TEXT DEFAULT "", google_account TEXT DEFAULT "", PRIMARY KEY(namespace,scope,channel))'
    )
    con.execute(
        "CREATE TABLE IF NOT EXISTS webchat_reinject "
        "(namespace TEXT, scope TEXT, mode TEXT, updated_at REAL, PRIMARY KEY(namespace,scope))"
    )
    b_cols = [r[1] for r in con.execute("PRAGMA table_info(webchat_bindings)")]
    if "identity" not in b_cols:
        con.execute("ALTER TABLE webchat_bindings ADD COLUMN identity TEXT")
    if "google_account" not in b_cols:
        con.execute('ALTER TABLE webchat_bindings ADD COLUMN google_account TEXT DEFAULT ""')
    if "profile_alias" not in b_cols:
        con.execute('ALTER TABLE webchat_bindings ADD COLUMN profile_alias TEXT DEFAULT ""')
    u_cols = [r[1] for r in con.execute("PRAGMA table_info(webchat_url_sessions)")]
    if "profile_alias" not in u_cols:
        con.execute('ALTER TABLE webchat_url_sessions ADD COLUMN profile_alias TEXT DEFAULT ""')
    if "google_account" not in u_cols:
        con.execute('ALTER TABLE webchat_url_sessions ADD COLUMN google_account TEXT DEFAULT ""')


def _default_save_turn(con: sqlite3.Connection, namespace: str, turn: dict) -> None:
    con.execute(
        "UPDATE webchat_turns SET data=? WHERE namespace=? AND id=?",
        (json.dumps(turn, ensure_ascii=False), namespace, turn["turn_id"]),
    )


def db_list_urls(
    con: sqlite3.Connection,
    namespace: str,
    scope_filter: str = "",
    *,
    include_namespace: bool = False,
) -> list[dict]:
    """List channel URL sessions and chat bindings for a single namespace."""
    if scope_filter:
        chan_rows = con.execute(
            'SELECT scope, channel, url, title, updated_at, COALESCE(profile_alias,""), COALESCE(google_account,"") '
            "FROM webchat_url_sessions WHERE namespace=? AND scope=? ORDER BY updated_at DESC",
            (namespace, scope_filter),
        ).fetchall()
        chat_rows = con.execute(
            'SELECT scope, url, COALESCE(profile_alias,""), COALESCE(google_account,"") '
            "FROM webchat_bindings WHERE namespace=? AND scope=?",
            (namespace, scope_filter),
        ).fetchall()
    else:
        chan_rows = con.execute(
            'SELECT scope, channel, url, title, updated_at, COALESCE(profile_alias,""), COALESCE(google_account,"") '
            "FROM webchat_url_sessions WHERE namespace=? ORDER BY updated_at DESC LIMIT 200",
            (namespace,),
        ).fetchall()
        chat_rows = con.execute(
            'SELECT scope, url, COALESCE(profile_alias,""), COALESCE(google_account,"") '
            "FROM webchat_bindings WHERE namespace=?",
            (namespace,),
        ).fetchall()
    items, seen = [], set()
    for sc, ch, u, title, ts, prof, gacct in chan_rows:
        seen.add((sc, ch))
        row = {
            "scope": sc,
            "channel": ch,
            "conversation_url": u,
            "title": title or "",
            "updated_at": ts or 0.0,
            "profile_alias": prof or "",
            "google_account": gacct or "",
        }
        if include_namespace:
            row["namespace"] = namespace
        items.append(row)
    for sc, u, prof, gacct in chat_rows:
        if "\0" not in sc and (sc, "chat") not in seen:
            row = {
                "scope": sc,
                "channel": "chat",
                "conversation_url": u,
                "title": "",
                "updated_at": 0.0,
                "profile_alias": prof or "",
                "google_account": gacct or "",
            }
            if include_namespace:
                row["namespace"] = namespace
            items.append(row)
    return items


def db_switch_account(
    con: sqlite3.Connection,
    namespace: str,
    *,
    new_profile: str = "",
    prev_profile: str = "",
    clear_urls: bool = True,
    has_turns: bool = True,
    save_turn=None,
    cancel_turn=None,
) -> None:
    """Shared transactional switch-account state update for online and offline callers."""
    saver = save_turn or (lambda turn: _default_save_turn(con, namespace, turn))
    if clear_urls:
        if has_turns:
            con.execute(
                "INSERT INTO webchat_epochs SELECT ?,scope,1 FROM webchat_turns WHERE namespace=? "
                "GROUP BY scope ON CONFLICT(namespace,scope) DO UPDATE SET epoch=epoch+1",
                (namespace, namespace),
            )
        if new_profile:
            con.execute(
                "DELETE FROM webchat_url_sessions WHERE namespace=? AND COALESCE(profile_alias,'') IN ('', ?)",
                (namespace, new_profile),
            )
        else:
            con.execute("DELETE FROM webchat_url_sessions WHERE namespace=?", (namespace,))
        con.execute("DELETE FROM webchat_bindings WHERE namespace=?", (namespace,))
    elif new_profile:
        legacy_owner = (
            prev_profile
            if (prev_profile and prev_profile != new_profile)
            else ("default" if new_profile != "default" else "")
        )
        if legacy_owner:
            con.execute(
                "UPDATE webchat_url_sessions SET profile_alias=? WHERE namespace=? AND COALESCE(profile_alias,'')=''",
                (legacy_owner, namespace),
            )
        for b_scope, b_ident, b_prof in con.execute(
            'SELECT scope, COALESCE(identity,""), COALESCE(profile_alias,"") '
            "FROM webchat_bindings WHERE namespace=?",
            (namespace,),
        ).fetchall():
            eff_prof = b_prof
            if not eff_prof and b_ident and b_ident != "__manual__":
                try:
                    parsed_id = json.loads(b_ident)
                    if isinstance(parsed_id, list) and len(parsed_id) >= 4:
                        eff_prof = str(parsed_id[3] or "")
                except Exception as exc:
                    logger.debug("Ignoring malformed binding identity during switch-account: %s", exc)
                    eff_prof = ""
            if not eff_prof and legacy_owner:
                eff_prof = legacy_owner
            if eff_prof != new_profile:
                con.execute(
                    "DELETE FROM webchat_bindings WHERE namespace=? AND scope=?",
                    (namespace, b_scope),
                )
    if has_turns:
        for (raw_row,) in con.execute(
            "SELECT data FROM webchat_turns WHERE namespace=? AND json_extract(data,'$.reply')='pending'",
            (namespace,),
        ).fetchall():
            t = json.loads(raw_row)
            if t.get("handoff") == "cancelled" or t.get("page_send") == "attempted":
                continue
            if new_profile and t.get("profile_alias") and t.get("profile_alias") != new_profile:
                if cancel_turn is not None:
                    cancel_turn(t)
                else:
                    t.update(handoff="cancelled", pause_reason="", verified=False)
                saver(t)
            elif clear_urls:
                t.update(
                    handoff="queued",
                    page_send="",
                    page_attempt="",
                    prompt="",
                    pause_reason="",
                    conversation_url="",
                    verified=False,
                )
                saver(t)


def db_reinject_preset(
    con: sqlite3.Connection,
    namespace: str,
    *,
    scope_arg: str = "",
    mode: str = "inplace",
    has_turns: bool = True,
    save_turn=None,
) -> list[str]:
    """Shared transactional reinject-preset state update."""
    if scope_arg:
        scopes = [scope_arg]
    else:
        found = set()
        for (sc,) in con.execute("SELECT DISTINCT scope FROM webchat_bindings WHERE namespace=?", (namespace,)):
            if sc and "\0" not in sc:
                found.add(sc)
        for (sc,) in con.execute("SELECT DISTINCT scope FROM webchat_url_sessions WHERE namespace=?", (namespace,)):
            if sc and "\0" not in sc:
                found.add(sc)
        if has_turns:
            for (sc,) in con.execute(
                "SELECT DISTINCT scope FROM webchat_turns WHERE namespace=? AND COALESCE(json_extract(data,'$.ephemeral'),0)=0",
                (namespace,),
            ):
                if sc and "\0" not in sc and not sc.endswith(":memory_archive"):
                    found.add(sc)
        scopes = sorted(found)
    now_ts = time.time()
    for sc in (scopes or ["*"]):
        con.execute(
            "INSERT INTO webchat_reinject(namespace,scope,mode,updated_at) VALUES(?,?,?,?) "
            "ON CONFLICT(namespace,scope) DO UPDATE SET mode=excluded.mode, updated_at=excluded.updated_at",
            (namespace, sc, mode, now_ts),
        )
    if mode == "new_chat":
        if scope_arg:
            con.execute(
                "INSERT INTO webchat_epochs VALUES (?,?,1) ON CONFLICT(namespace,scope) DO UPDATE SET epoch=epoch+1",
                (namespace, scope_arg),
            )
            con.execute("DELETE FROM webchat_bindings WHERE namespace=? AND scope=?", (namespace, scope_arg))
            con.execute(
                "DELETE FROM webchat_url_sessions WHERE namespace=? AND scope=? AND channel='chat'",
                (namespace, scope_arg),
            )
        else:
            if has_turns:
                con.execute(
                    "INSERT INTO webchat_epochs SELECT ?,scope,1 FROM webchat_turns WHERE namespace=? "
                    "GROUP BY scope ON CONFLICT(namespace,scope) DO UPDATE SET epoch=epoch+1",
                    (namespace, namespace),
                )
            con.execute("DELETE FROM webchat_bindings WHERE namespace=? AND instr(scope, char(0))=0", (namespace,))
            con.execute("DELETE FROM webchat_url_sessions WHERE namespace=? AND channel='chat'", (namespace,))
    if has_turns:
        saver = save_turn or (lambda turn: _default_save_turn(con, namespace, turn))
        for (raw_row,) in con.execute(
            "SELECT data FROM webchat_turns WHERE namespace=? AND json_extract(data,'$.reply')='pending'",
            (namespace,),
        ).fetchall():
            t = json.loads(raw_row)
            if scope_arg and t.get("scope") != scope_arg:
                continue
            if t.get("turn_kind", "chat") == "task" or t.get("private_result"):
                continue
            if t.get("handoff") not in ("queued", "prepared") or t.get("page_send") == "attempted":
                continue
            t.update(handoff="queued", page_send="", page_attempt="", prompt="", pause_reason="", verified=False)
            if mode == "new_chat":
                t["conversation_url"] = ""
            saver(t)
    return scopes


def db_unbind_scope(
    con: sqlite3.Connection,
    namespace: str,
    *,
    scope_arg: str = "",
    clear_all: bool = False,
    fallback_app: bool = False,
    has_turns: bool = True,
    save_turn=None,
    on_bad_gem=None,
) -> None:
    """Shared transactional unbind-scope state update."""
    if scope_arg:
        con.execute(
            "INSERT INTO webchat_epochs VALUES (?,?,1) ON CONFLICT(namespace,scope) DO UPDATE SET epoch=epoch+1",
            (namespace, scope_arg),
        )
        con.execute("DELETE FROM webchat_bindings WHERE namespace=? AND scope=?", (namespace, scope_arg))
        if clear_all:
            con.execute(
                "DELETE FROM webchat_bindings WHERE namespace=? AND scope LIKE ?",
                (namespace, scope_arg + "\0%"),
            )
            con.execute("DELETE FROM webchat_url_sessions WHERE namespace=? AND scope=?", (namespace, scope_arg))
        else:
            con.execute(
                "DELETE FROM webchat_url_sessions WHERE namespace=? AND scope=? AND channel='chat'",
                (namespace, scope_arg),
            )
        if fallback_app:
            con.execute(
                "INSERT INTO webchat_reinject(namespace,scope,mode,updated_at) VALUES(?,?,?,?) "
                "ON CONFLICT(namespace,scope) DO UPDATE SET mode=excluded.mode, updated_at=excluded.updated_at",
                (namespace, scope_arg, "new_chat", time.time()),
            )
    else:
        if has_turns:
            con.execute(
                "INSERT INTO webchat_epochs SELECT ?,scope,1 FROM webchat_turns WHERE namespace=? "
                "GROUP BY scope ON CONFLICT(namespace,scope) DO UPDATE SET epoch=epoch+1",
                (namespace, namespace),
            )
        if clear_all:
            con.execute("DELETE FROM webchat_bindings WHERE namespace=?", (namespace,))
            con.execute("DELETE FROM webchat_url_sessions WHERE namespace=?", (namespace,))
        else:
            con.execute("DELETE FROM webchat_bindings WHERE namespace=? AND instr(scope, char(0))=0", (namespace,))
            con.execute("DELETE FROM webchat_url_sessions WHERE namespace=? AND channel='chat'", (namespace,))
    if has_turns:
        saver = save_turn or (lambda turn: _default_save_turn(con, namespace, turn))
        for (raw_row,) in con.execute(
            "SELECT data FROM webchat_turns WHERE namespace=? AND json_extract(data,'$.reply')='pending'",
            (namespace,),
        ).fetchall():
            t = json.loads(raw_row)
            if scope_arg and t.get("scope") != scope_arg:
                continue
            if t.get("page_send") == "attempted" or t.get("handoff") == "cancelled":
                continue
            if not clear_all and (t.get("turn_kind", "chat") == "task" or t.get("private_result")):
                continue
            t.update(
                handoff="queued",
                page_send="",
                page_attempt="",
                prompt="",
                pause_reason="",
                conversation_url="",
                verified=False,
            )
            if fallback_app:
                bad_gem = normalize_gemini_url(t.get("start_url", "")) or str(t.get("start_url", "") or "")
                if is_gemini_gem_url(bad_gem) and on_bad_gem is not None:
                    on_bad_gem(str(t.get("profile_alias") or ""), bad_gem)
                t["start_url"] = ""
                t["gem_intro"] = ""
            saver(t)


def offline_webchat_db_op(
    db_path,
    operation: str,
    namespace: str = "",
    configured_accounts=None,
    **params,
) -> dict:
    """Operate directly on runtime.sqlite3 when the bot process is stopped."""
    target = Path(db_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(str(target), timeout=10, isolation_level=None)) as con:
        try:
            con.execute("PRAGMA busy_timeout=10000")
            con.execute("BEGIN IMMEDIATE")
            ensure_webchat_tables(con)

            has_turns_tbl = bool(
                con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='webchat_turns'").fetchone()
            )
            known_ns = set()
            if namespace:
                known_ns.add(namespace)
            else:
                for tbl in ("webchat_bindings", "webchat_url_sessions", "webchat_reinject"):
                    for (ns_val,) in con.execute(f"SELECT DISTINCT namespace FROM {tbl}"):
                        if ns_val:
                            known_ns.add(ns_val)
                if has_turns_tbl:
                    for (ns_val,) in con.execute("SELECT DISTINCT namespace FROM webchat_turns"):
                        if ns_val:
                            known_ns.add(ns_val)
                for ns_val in (configured_accounts or {}).keys():
                    if ns_val:
                        known_ns.add(ns_val)
                if not known_ns:
                    known_ns.add("onebot:account_1")
            target_ns = sorted(known_ns)

            if operation == "list-urls":
                scope_filter = str(params.get("scope") or "").strip()
                items = []
                for ns_val in target_ns:
                    items.extend(db_list_urls(con, ns_val, scope_filter, include_namespace=True))
                con.execute("COMMIT")
                return {"ok": True, "urls": items, "offline": True}

            if operation == "switch-account":
                new_profile = str(params.get("profile_alias") or "").strip()[:64]
                prev_profile = str(params.get("prev_profile") or "").strip()[:64]
                new_google = str(params.get("google_account") or "").strip()[:160]
                clear_urls = bool(params.get("clear_urls", True))
                for ns_val in target_ns:
                    db_switch_account(
                        con,
                        ns_val,
                        new_profile=new_profile,
                        prev_profile=prev_profile,
                        clear_urls=clear_urls,
                        has_turns=has_turns_tbl,
                    )
                con.execute("COMMIT")
                return {
                    "ok": True,
                    "profile_alias": new_profile,
                    "google_account": new_google,
                    "clear_urls": clear_urls,
                    "offline": True,
                }

            if operation == "reinject-preset":
                scope_arg = str(params.get("scope") or "").strip()
                mode = str(params.get("mode") or "inplace").strip().lower()
                if mode not in ("inplace", "new_chat"):
                    con.execute("ROLLBACK")
                    return {"ok": False, "error": "invalid_request"}
                all_scopes = []
                for ns_val in target_ns:
                    all_scopes.extend(
                        db_reinject_preset(
                            con,
                            ns_val,
                            scope_arg=scope_arg,
                            mode=mode,
                            has_turns=has_turns_tbl,
                        )
                    )
                con.execute("COMMIT")
                return {"ok": True, "mode": mode, "scopes": sorted(set(all_scopes)), "offline": True}

            if operation == "unbind-scope":
                scope_arg = str(params.get("scope") or "").strip()
                clear_all = bool(params.get("clear_all_channels", False))
                for ns_val in target_ns:
                    db_unbind_scope(
                        con,
                        ns_val,
                        scope_arg=scope_arg,
                        clear_all=clear_all,
                        has_turns=has_turns_tbl,
                    )
                con.execute("COMMIT")
                return {"ok": True, "scope": scope_arg, "clear_all_channels": clear_all, "offline": True}

            con.execute("ROLLBACK")
            return {"ok": False, "error": "runtime_unavailable"}
        except Exception:
            try:
                con.execute("ROLLBACK")
            except Exception as exc:
                logger.debug("SQLite rollback failed during offline_webchat_db_op: %s", exc)
            raise


def housekeep_turns_db(
    con: sqlite3.Connection,
    namespace: str,
    *,
    max_age_seconds: float = 7 * 86400.0,
    keep_recent: int = 200,
) -> int:
    """Prune old terminal webchat_turns and checkpoint WAL to keep runtime.sqlite3 compact."""
    cutoff = time.time() - max(3600.0, float(max_age_seconds))
    removed = 0
    rows = con.execute(
        "SELECT rowid, data FROM webchat_turns WHERE namespace=? ORDER BY rowid DESC",
        (namespace,),
    ).fetchall()
    to_delete = []
    for idx, (rid, raw) in enumerate(rows):
        if idx < keep_recent:
            continue
        try:
            t = json.loads(raw)
        except Exception:
            to_delete.append((rid,))
            continue
        terminal = (
            t.get("handoff") == "cancelled"
            or t.get("delivery") in ("accepted", "failed")
            or t.get("reply") in ("accepted", "failed", "skipped", "task_dispatched")
        )
        created = float(t.get("created_at") or 0.0)
        if terminal and created > 0 and created < cutoff:
            to_delete.append((rid,))
    if to_delete:
        con.executemany("DELETE FROM webchat_turns WHERE rowid=?", to_delete)
        removed = len(to_delete)
    try:
        con.execute("PRAGMA wal_checkpoint(PASSIVE)")
    except Exception as exc:
        logger.debug("WAL checkpoint skipped during housekeep: %s", exc)
    return removed


def clean_turn_attachments(attachments) -> list[dict]:
    """Deduplicate and normalize inbound attachment descriptors for a WebChat turn."""
    if not isinstance(attachments, list) or not attachments:
        return []
    clean_atts = []
    seen_att_paths = set()
    seen_att_hashes = set()
    for item in attachments[:6]:
        if isinstance(item, dict) and str(item.get("path") or "").strip():
            raw_att_path = str(item["path"]).strip()
            p_att = Path(raw_att_path).expanduser()
            try:
                resolved_att = str(p_att.resolve())
            except OSError:
                resolved_att = raw_att_path
            norm_att = os.path.normcase(resolved_att)
            if norm_att in seen_att_paths:
                continue
            file_hash = ""
            try:
                if p_att.is_file() and 0 < p_att.stat().st_size <= 20 * 1024 * 1024:
                    file_hash = hashlib.sha256(p_att.read_bytes()).hexdigest()
            except OSError:
                file_hash = ""
            if file_hash and file_hash in seen_att_hashes:
                continue
            seen_att_paths.add(norm_att)
            if file_hash:
                seen_att_hashes.add(file_hash)
            clean_atts.append({
                "path": resolved_att,
                "name": str(item.get("name") or p_att.name)[:180],
                "mime": str(item.get("mime") or "")[:80],
                "kind": str(item.get("kind") or "file")[:20],
            })
    return clean_atts


def coalesce_queued_turn_db(
    con: sqlite3.Connection,
    namespace: str,
    scope: str,
    requester: str,
    extra_text: str,
    *,
    window_seconds: float = 1.5,
    new_source_id: str = "",
    extra_context: str = "",
    max_text_bytes: int = 65536,
):
    """Merge a rapid follow-up message into a queued, un-prepared turn inside an active transaction."""
    now = time.time()
    rows = con.execute(
        "SELECT data FROM webchat_turns WHERE namespace=? AND scope=? "
        "AND json_extract(data,'$.reply')='pending' AND json_extract(data,'$.handoff')='queued' "
        "ORDER BY rowid DESC LIMIT 1",
        (namespace, str(scope)),
    ).fetchall()
    if not rows:
        return None
    turn = json.loads(rows[0][0])
    if (
        turn.get("turn_kind", "chat") != "chat"
        or turn.get("private_result")
        or turn.get("page_send")
        or str(turn.get("requester", "")) != str(requester)
    ):
        return None
    not_before = float(turn.get("not_before") or 0.0)
    if not_before <= now:
        return None
    combined = str(turn.get("text", "")).rstrip() + "\n" + str(extra_text).strip()
    if len(combined.encode("utf-8")) > max_text_bytes:
        return None
    turn["text"] = combined
    turn["not_before"] = now + float(window_seconds)
    merged = list(turn.get("coalesced_sources") or [])
    if new_source_id:
        merged.append(str(new_source_id))
        turn["coalesced_sources"] = merged[-20:]
    if extra_context:
        ctx_joined = "\n".join(p for p in (str(turn.get("context", "")).strip(), str(extra_context).strip()) if p)
        turn["context"] = ctx_joined.encode("utf-8")[:8192].decode("utf-8", errors="ignore")
    _default_save_turn(con, namespace, turn)
    return turn


def create_task_turn_db(
    con: sqlite3.Connection,
    namespace: str,
    parent_turn: dict,
    instruction: str,
    title: str = "",
    *,
    web_tool: str = "",
    web_mode: str = "task",
    channel: str = "task",
) -> dict:
    """Atomically create a child task turn that runs in a brand-new or channel-bound conversation."""
    target = parent_turn.get("target")
    source_parts = [str(parent_turn["scope"]), str(parent_turn["source_id"])]
    if isinstance(target, dict) and target.get("self_id"):
        source_parts.append(str(target["self_id"]))
    source_parts.extend(["task", str(parent_turn["turn_id"])])
    source = json.dumps(source_parts, ensure_ascii=False)
    turn_id = hashlib.sha256((namespace + "\0" + source).encode()).hexdigest()
    row = con.execute("SELECT data FROM webchat_turns WHERE namespace=? AND id=?", (namespace, turn_id)).fetchone()
    if row:
        return json.loads(row[0])
    ttl_remaining = max(21600.0, float(parent_turn.get("expires", time.time() + 1800)) - time.time())
    task_limit = int(parent_turn.get("task_reply_limit") or 0)
    child = dict(
        turn_id=turn_id,
        scope=parent_turn["scope"],
        session_key=parent_turn["session_key"],
        generation=parent_turn["generation"],
        source_id=parent_turn["source_id"],
        requester=parent_turn["requester"],
        account_alias=parent_turn["account_alias"],
        profile_alias=parent_turn["profile_alias"],
        preset_version=parent_turn["preset_version"],
        preset=parent_turn["preset"],
        text=instruction,
        context="",
        target=target,
        lookup_bvid="",
        allow_summary=bool(parent_turn.get("allow_summary", False)),
        allow_skip=False,
        expires=time.time() + min(ttl_remaining, 86400.0),
        handoff="queued",
        reply="pending",
        delivery="not_started",
        action="none",
        receipt_delivery="not_started",
        verified=False,
        conversation_url="",
        start_url=GEMINI_APP_URL,
        prompt="",
        pause_reason="",
        delivery_id=turn_id + ":reply",
        action_id=turn_id + ":action",
        receipt_delivery_id=turn_id + ":lookup",
        turn_kind="task",
        web_mode=web_mode if web_mode in ("chat", "task") else "task",
        channel=str(channel or "task")[:64],
        parent_turn_id=parent_turn["turn_id"],
        parent_text=str(parent_turn.get("text", ""))[:1000],
        task_instruction=instruction,
        task_title=str(title or "")[:200],
        voice_emotions=[],
        voice_character="",
        summary_epoch=parent_turn.get("summary_epoch", 0),
    )
    if web_tool:
        child["web_tool"] = str(web_tool).strip()[:48]
    if task_limit:
        child["reply_limit"] = task_limit
    con.execute(
        "INSERT INTO webchat_turns VALUES (?,?,?,?,?)",
        (namespace, turn_id, source, str(parent_turn["scope"]), json.dumps(child, ensure_ascii=False)),
    )
    return child


def invalidate_turns_db(
    con: sqlite3.Connection,
    namespace: str,
    scope,
    *,
    cancel_turn,
    on_clear_scope,
) -> None:
    """Invalidate bindings, epochs, and pending turns for a scope (or entire namespace)."""
    if scope is None:
        on_clear_scope(None)
        con.execute(
            "INSERT INTO webchat_epochs SELECT ?,scope,1 FROM webchat_turns WHERE namespace=? "
            "GROUP BY scope ON CONFLICT(namespace,scope) DO UPDATE SET epoch=epoch+1",
            (namespace, namespace),
        )
        con.execute("DELETE FROM webchat_bindings WHERE namespace=?", (namespace,))
        con.execute("DELETE FROM webchat_url_sessions WHERE namespace=? AND channel='chat'", (namespace,))
    else:
        on_clear_scope(str(scope))
        con.execute(
            "INSERT INTO webchat_epochs VALUES (?,?,1) ON CONFLICT(namespace,scope) DO UPDATE SET epoch=epoch+1",
            (namespace, str(scope)),
        )
        con.execute("DELETE FROM webchat_bindings WHERE namespace=? AND scope=?", (namespace, str(scope)))
        con.execute("DELETE FROM webchat_url_sessions WHERE namespace=? AND scope=? AND channel='chat'", (namespace, str(scope)))
    for row in con.execute("SELECT data FROM webchat_turns WHERE namespace=?", (namespace,)).fetchall():
        turn = json.loads(row[0])
        if scope is not None and turn["scope"] != scope:
            continue
        cancel_turn(turn)
        _default_save_turn(con, namespace, turn)


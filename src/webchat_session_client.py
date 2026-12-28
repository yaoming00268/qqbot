"""Local webchat session state, legacy MemoryGraph migration, and read-only UI query helpers."""
from __future__ import annotations

import asyncio
from contextlib import closing
import json
import logging
from pathlib import Path
import sqlite3
import time
from typing import Any, Dict, List, Tuple

from antigravity_errors import UserSession

logger = logging.getLogger("WebChat")


class LocalSessionClient:
    local_only = True

    def __init__(self, system_prompt, sessions_file):
        self.system_prompt = system_prompt
        self.sessions_file = str(Path(sessions_file).with_name(Path(sessions_file).stem + "_manual.json"))
        self._sessions = {}
        self._web_oracle = None
        self._allow_web_oracle = False
        self._memory_archiver = None
        self._allow_memory_archive = False
        try:
            rows = json.loads(Path(self.sessions_file).read_text(encoding="utf-8"))
            for key, entry in rows.items():
                if isinstance(entry, dict):
                    sess = UserSession(session_key=key, generation=int(entry.get("generation", 0)))
                    chat_url = str(entry.get("conversation_url", "") or "")
                    if chat_url:
                        sess.conversation_id = chat_url
                    urls = entry.get("urls")
                    if isinstance(urls, dict):
                        sess.chat_state["conversation_urls"] = {str(k): str(v) for k, v in urls.items() if v}
                    self._sessions[key] = sess
                else:
                    self._sessions[key] = UserSession(session_key=key, generation=int(entry))
        except (OSError, ValueError, TypeError) as exc:
            logger.debug("No existing local webchat sessions loaded from %s: %s", self.sessions_file, exc)

    def set_web_oracle(self, oracle, *, allow_oracle=False):
        self._web_oracle = oracle
        self._allow_web_oracle = allow_oracle if callable(allow_oracle) else bool(allow_oracle)

    def set_memory_archiver(self, archiver, *, allow_archive=True):
        self._memory_archiver = archiver
        self._allow_memory_archive = allow_archive if callable(allow_archive) else bool(allow_archive)

    @property
    def supports_memory_archive(self) -> bool:
        if self._memory_archiver is None:
            return False
        return bool(self._allow_memory_archive()) if callable(self._allow_memory_archive) else bool(self._allow_memory_archive)

    def get_or_create_session(self, key):
        if key not in self._sessions:
            self._sessions[key] = UserSession(session_key=key)
            self._save_sessions()
        return self._sessions[key]

    def set_conversation_url(self, key, url, *, channel="chat", profile_alias=""):
        """Persist a Gemini conversation URL (replacing local conversation_id for web sessions)."""
        session = self.get_or_create_session(key)
        clean_url = str(url or "").strip()
        chan = str(channel or "chat")
        scoped_chan = f"{chan}@{profile_alias}" if profile_alias else chan
        urls = session.chat_state.setdefault("conversation_urls", {})
        if clean_url:
            urls[scoped_chan] = clean_url
            urls[chan] = clean_url
            if chan == "chat":
                session.conversation_id = clean_url
        else:
            urls.pop(scoped_chan, None)
            urls.pop(chan, None)
            if chan == "chat":
                session.conversation_id = None
        self._save_sessions()

    def get_conversation_url(self, key, *, channel="chat", profile_alias=""):
        session = self._sessions.get(key)
        if not session:
            return ""
        urls = session.chat_state.get("conversation_urls") or {}
        chan = str(channel or "chat")
        if profile_alias:
            scoped_chan = f"{chan}@{profile_alias}"
            if scoped_chan in urls:
                return str(urls[scoped_chan] or "")
            return ""
        if chan in urls:
            return str(urls[chan] or "")
        if chan == "chat" and session.conversation_id:
            return str(session.conversation_id)
        return ""

    def _save_sessions(self):
        path = Path(self.sessions_file)
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".tmp")
        data = {}
        for k, s in self._sessions.items():
            urls = s.chat_state.get("conversation_urls") or {}
            if urls or s.conversation_id:
                data[k] = {
                    "generation": s.generation,
                    "conversation_url": str(s.conversation_id or urls.get("chat") or ""),
                    "urls": dict(urls),
                }
            else:
                data[k] = s.generation
        temp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        temp.replace(path)

    def reset_session(self, key):
        session = self.get_or_create_session(key)
        session.generation += 1
        session.conversation_id = None
        session.invalidated.set()
        session.invalidated = asyncio.Event()
        session.chat_state.clear()
        self._save_sessions()
        return True

    def reset_all_sessions(self):
        for key in list(self._sessions):
            self.reset_session(key)

    async def chat(self, *args, **kwargs):
        session_key = str(args[0]) if args else str(kwargs.get("session_key", ""))
        if session_key.startswith("group_summary_") and self._memory_archiver is not None and self.supports_memory_archive:
            return await self._memory_archiver(*args, **kwargs)
        explicit_oracle = bool(kwargs.pop("allow_web_oracle", False))
        allowed = bool(self._allow_web_oracle()) if callable(self._allow_web_oracle) else bool(self._allow_web_oracle)
        if self._web_oracle is not None and (allowed or explicit_oracle):
            return await self._web_oracle(*args, **kwargs)
        raise RuntimeError("Gemini 网页对话无法运行此后台 Agent 任务。")

    async def aclose(self):
        pass


def _migrate_legacy_memory_graph(legacy_path: Path, identity_path: Path) -> int:
    """Idempotently copy legacy standalone memory_graph.sqlite3 nodes/edges into identity.sqlite3."""
    if not legacy_path.is_file():
        return 0
    identity_path.parent.mkdir(parents=True, exist_ok=True)
    migrated = 0
    try:
        src = sqlite3.connect(str(legacy_path), timeout=5)
        src.row_factory = sqlite3.Row
    except Exception:
        return 0
    try:
        tables = {str(r[0]) for r in src.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
        if "mg_nodes" not in tables:
            return 0
        from memory_graph import MemoryGraph
        mg = MemoryGraph(identity_path)
        with mg._ro() as dst:
            existing_nodes = {
                (str(r["namespace"]), str(r["scope"]), str(r["node_id"]))
                for r in dst.execute("SELECT namespace, scope, node_id FROM mg_nodes").fetchall()
            }
            existing_edges = {
                (str(r["namespace"]), str(r["scope"]), str(r["u"]), str(r["v"]), str(r["relation"]))
                for r in dst.execute("SELECT namespace, scope, u, v, relation FROM mg_edges").fetchall()
            }
        for r in src.execute("SELECT * FROM mg_nodes").fetchall():
            key = (str(r["namespace"]), str(r["scope"]), str(r["node_id"]))
            if key in existing_nodes:
                continue
            try:
                mg.upsert_node(
                    key[0], key[1], key[2],
                    kind=str(r["kind"] or "concept"), label=str(r["label"] or ""),
                    summary=str(r["summary"] or ""),
                    tags=json.loads(r["tags_json"] or "[]"),
                    weight=float(r["weight"] or 1.0),
                    now=float(r["updated_at"] or time.time()),
                )
                existing_nodes.add(key)
                migrated += 1
            except Exception as exc:
                logger.warning("迁移旧 MemoryGraph 节点失败 (%s): %s", key, exc)
        if "mg_edges" in tables:
            for e in src.execute("SELECT * FROM mg_edges").fetchall():
                ns_e, sc_e = str(e["namespace"]), str(e["scope"])
                u_e, v_e = str(e["u"]), str(e["v"])
                rel_e = str(e["relation"] or "related")
                ekey = (ns_e, sc_e, u_e, v_e, rel_e)
                if ekey in existing_edges:
                    continue
                try:
                    mg.link(
                        ns_e, sc_e, u_e, v_e,
                        relation=rel_e,
                        weight_delta=float(e["weight"] or 1.0),
                        now=float(e["updated_at"] or time.time()),
                    )
                    existing_edges.add(ekey)
                except Exception as exc:
                    logger.warning("迁移旧 MemoryGraph 边失败 (%s): %s", ekey, exc)
    finally:
        src.close()
    return migrated


class WebChatIntegration:
    """Read-only-safe query facade for Studio UI over runtime webchat tables."""

    @staticmethod
    def list_profile_hints(db_path: str | Path) -> List[Dict[str, str]]:
        resolved = Path(db_path).resolve()
        if not resolved.is_file():
            return []
        hints: List[Dict[str, str]] = []
        try:
            with closing(sqlite3.connect(resolved.as_uri() + "?mode=ro", uri=True, timeout=5)) as con:
                tables = {str(r[0]) for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                for tbl in ("webchat_urls", "webchat_turns"):
                    if tbl not in tables:
                        continue
                    cols = {str(r[1]) for r in con.execute(f"PRAGMA table_info({tbl})").fetchall()}
                    if "profile_alias" not in cols:
                        continue
                    sel_g = "COALESCE(google_account,'')" if "google_account" in cols else "''"
                    sel_u = "COALESCE(conversation_url,'')" if "conversation_url" in cols else "''"
                    for prof, gacct, url in con.execute(f"SELECT COALESCE(profile_alias,''), {sel_g}, {sel_u} FROM {tbl}"):
                        hints.append({
                            "profile_alias": str(prof or "").strip(),
                            "google_account": str(gacct or "").strip(),
                            "conversation_url": str(url or "").strip(),
                        })
        except (sqlite3.Error, OSError) as exc:
            logger.debug("Read-only webchat profile hint scan skipped for %s: %s", resolved, exc)
        return hints

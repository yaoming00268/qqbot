# -*- coding: utf-8 -*-
"""Long-run stability regression tests for GUI + Core backend."""
from __future__ import annotations

import asyncio
import json
import logging
from pathlib import Path
import sqlite3
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

SRC_DIR = Path(__file__).resolve().parent
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


class TestStabilityGuardAndDiagnostics(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name).resolve()

    def tearDown(self):
        self._tmp.cleanup()

    def test_safe_stream_handler_swallows_broken_pipe(self):
        from stability_guard import SafeStreamHandler

        class BrokenStream:
            def write(self, _s):
                raise BrokenPipeError("pipe closed")
            def flush(self):
                raise BrokenPipeError("pipe closed")

        h = SafeStreamHandler(BrokenStream())
        rec = logging.LogRecord("test", logging.INFO, __file__, 1, "hello", (), None)
        # Must not raise
        h.emit(rec)

    def test_asyncio_exception_handler_and_bounded_prune(self):
        from stability_guard import attach_asyncio_exception_handler, prune_dict_fifo, prune_set_cap

        log_dir = self.home / "logs"

        async def scenario():
            loop = asyncio.get_running_loop()
            attach_asyncio_exception_handler(loop, log_dir=log_dir, label="unit")
            loop.call_exception_handler({"message": "bg failure", "exception": RuntimeError("boom")})

        asyncio.run(scenario())
        crash_log = log_dir / "core_crash.log"
        self.assertTrue(crash_log.is_file())
        self.assertIn("boom", crash_log.read_text(encoding="utf-8"))

        d = {f"k{i}": i for i in range(10)}
        prune_dict_fifo(d, 4)
        self.assertEqual(list(d.keys()), ["k6", "k7", "k8", "k9"])

        s = set(range(20))
        prune_set_cap(s, 10)
        self.assertLessEqual(len(s), 10)


class TestDatabaseAndRuntimeLoopResilience(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name).resolve()

    def tearDown(self):
        self._tmp.cleanup()

    def test_webchat_runtime_idle_poll_avoids_immediate_write_lock_and_survives_errors(self):
        from web_gemini_agent.manual import WebChatRuntime

        db_path = self.home / "runtime.sqlite3"
        rt = WebChatRuntime(db_path, "onebot:test", validate=lambda _t: True, deliver=lambda *_a: None)
        try:
            async def run_test():
                # 1. Idle poll must not execute BEGIN IMMEDIATE
                sql_log = []
                orig_db = rt._db

                class TracingConn:
                    def __init__(self, inner):
                        self._inner = inner
                    def execute(self, sql, *args):
                        sql_log.append(str(sql))
                        return self._inner.execute(sql, *args)
                    def __getattr__(self, name):
                        return getattr(self._inner, name)

                from contextlib import contextmanager
                @contextmanager
                def traced_db():
                    with orig_db() as c:
                        yield TracingConn(c)

                rt._db = traced_db
                busy = await rt._poll()
                self.assertFalse(busy)
                self.assertFalse(any("BEGIN IMMEDIATE" in s for s in sql_log))
                rt._db = orig_db

                # 2. run() survives transient sqlite3.OperationalError without dropping sidecar
                calls = {"n": 0}
                async def flaky_poll():
                    calls["n"] += 1
                    if calls["n"] == 1:
                        raise sqlite3.OperationalError("database is locked")
                    if calls["n"] >= 3:
                        raise asyncio.CancelledError()
                    return False

                rt._poll = flaky_poll
                with patch("web_gemini_agent.manual.asyncio.sleep", return_value=None):
                    try:
                        await rt.run()
                    except asyncio.CancelledError:
                        pass
                self.assertGreaterEqual(calls["n"], 3)

            asyncio.run(run_test())

            # 3. _housekeep prunes old terminal turns and preserves recent/active turns
            now = time.time()
            old_ts = now - 14 * 86400
            with rt._db() as db:
                for idx in range(210):
                    t = {
                        "turn_id": f"t_{idx}",
                        "scope": "s1",
                        "handoff": "cancelled",
                        "delivery": "accepted",
                        "reply": "accepted",
                        "created_at": old_ts + idx,
                    }
                    db.execute(
                        "INSERT INTO webchat_turns VALUES (?, ?, ?, ?, ?)",
                        ("onebot:test", f"t_{idx}", f"src_{idx}", "s1", json.dumps(t)),
                    )
            removed = rt._housekeep(max_age_seconds=7 * 86400, keep_recent=200)
            self.assertEqual(removed, 10)
        finally:
            rt.close()

    def test_console_broker_wal_and_runtime_store_prune(self):
        from console_tools.broker import ConsoleBroker
        from conversation_runtime import RuntimeStore

        broker = ConsoleBroker(self.home / "console.sqlite3")
        with broker.connect() as db:
            jm = db.execute("PRAGMA journal_mode").fetchone()[0]
            bt = db.execute("PRAGMA busy_timeout").fetchone()[0]
            self.assertEqual(str(jm).lower(), "wal")
            self.assertGreaterEqual(int(bt), 10000)
            db.execute("INSERT INTO contexts VALUES ('tok_exp', 'ns', 's1', '{}', ?)", (time.time() - 7200,))
            db.execute("INSERT INTO outgoing VALUES ('o1', 'tok_exp', 'k1', '{}', 'accepted', '{}', 1, 1)")
        counts = broker.prune_stale(max_age_seconds=3600)
        self.assertGreaterEqual(counts["contexts"], 1)
        self.assertGreaterEqual(counts["outgoing"], 1)

        store = RuntimeStore(self.home / "runtime.sqlite3", "ns")
        try:
            old = time.time() - 10 * 86400
            for i in range(60):
                store.db.execute(
                    "INSERT INTO outbox VALUES (?, 'ns', 's1', 'send', '{}', 'accepted', '', ?)",
                    (f"ob_{i}", old + i),
                )
            store.db.commit()
            res = store.prune_stale(max_age_seconds=3600, keep_recent=10)
            self.assertEqual(res["outbox"], 50)
        finally:
            store.close()


class TestClientAndStudioHardening(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name).resolve()

    def tearDown(self):
        self._tmp.cleanup()

    def test_onebot_client_throttles_sync_and_bounds_caches(self):
        from config import AppConfig
        from onebot_client import OneBotClient
        from persona_manager import PersonaManager

        cfg = AppConfig()
        cfg.bot.runtime_database_path = str(self.home / "data" / "runtime.sqlite3")
        ai = SimpleNamespace(system_prompt="")
        personas = PersonaManager(str(self.home / "personas.yaml"))
        ob = OneBotClient(cfg, ai, personas)

        with patch("voice_live.reload_config", return_value=False) as reload_mock:
            ob.sync_system_prompt()
            ob.sync_system_prompt()
            ob.sync_system_prompt()
            # First call in __init__, subsequent throttled within 1.5s
            self.assertLessEqual(reload_mock.call_count, 1)

        for i in range(180):
            ob._cache_recent_message(f"msg_{i}", {"id": i})
        self.assertLessEqual(len(ob._recent_messages_cache), 120)

        for g in range(250):
            ob._cache_member_name(f"g_{g}", "u1", "name")
        self.assertLessEqual(len(ob._group_members_cache), 200)




if __name__ == "__main__":
    unittest.main()

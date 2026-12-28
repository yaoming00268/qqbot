"""Regression tests for v5.0.0 architecture refactoring, security hardening, and MemoryGraph unification."""
from __future__ import annotations

import ast
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

SRC = Path(__file__).resolve().parent
SOURCE_SRC = Path(os.environ.get("QQBOT_TEST_SOURCE_ROOT") or SRC)
SOURCE_ROOT = SOURCE_SRC.parent
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))


class TestV5ArchitectureRefactor(unittest.TestCase):
    def test_version_single_source_wired_into_main_and_rust_studio(self):
        from version import APP_VERSION, STUDIO_VERSION

        main_src = (SRC / "main.py").read_text(encoding="utf-8")
        self.assertIn("from version import APP_VERSION", main_src)
        self.assertIn("banner.format(version=APP_VERSION)", main_src)

        core_lib = (SOURCE_ROOT / "crates" / "qqbot-core" / "src" / "lib.rs").read_text(encoding="utf-8")
        workspace_cargo = (SOURCE_ROOT / "Cargo.toml").read_text(encoding="utf-8")
        self.assertIn(f'version = "{APP_VERSION}"', workspace_cargo)
        self.assertIn('APP_VERSION: &str = env!("CARGO_PKG_VERSION")', core_lib)
        self.assertIn(f'STUDIO_VERSION: &str = "{STUDIO_VERSION}"', core_lib)
        studio_snapshot = (SOURCE_ROOT / "crates" / "qqbot-studio" / "src" / "backend" / "snapshot.rs").read_text(encoding="utf-8")
        self.assertIn("APP_VERSION, STUDIO_VERSION", studio_snapshot)
        self.assertEqual(APP_VERSION, "6.0.0")
        self.assertEqual(STUDIO_VERSION, "6.0")

    def test_rust_storage_read_table_preview_enforces_table_and_column_allowlist(self):
        storage_rs = (SOURCE_ROOT / "crates" / "qqbot-core" / "src" / "storage.rs").read_text(encoding="utf-8")
        self.assertIn("SELECT COUNT(*) FROM sqlite_master WHERE type='table' AND name=?1", storage_rs)
        self.assertIn(r'PRAGMA table_info(\"{safe_tbl}\")', storage_rs)
        self.assertIn("cols.iter().any(|c| c == col)", storage_rs)

    def test_vm_guest_agent_rejects_empty_credentials_on_startup(self):
        agent_src = (SOURCE_SRC / "vm_guest" / "agent.py").read_text(encoding="utf-8")
        self.assertIn('hmac.compare_digest(self.headers.get("Authorization", ""), "Bearer " + config["token"])', agent_src)
        self.assertIn("guest.json must define non-empty token and vm_id", agent_src)

    def test_memory_normalizer_extracted_and_reexported_by_structured_memory(self):
        import memory_normalizer
        import structured_memory

        for sym in (
            "compact_query_tags",
            "compact_contact_items",
            "compact_contact_profile",
            "extract_portrait_text",
            "normalize_sections",
            "known_date",
            "strings",
        ):
            self.assertTrue(hasattr(memory_normalizer, sym), f"memory_normalizer missing {sym}")
            self.assertIs(getattr(structured_memory, sym), getattr(memory_normalizer, sym))

        tags = structured_memory.compact_query_tags(["#架构重构", "Python 模块拆分"], limit=5)
        self.assertTrue(len(tags) >= 1)

    def test_structured_memory_projects_into_unified_memory_graph_same_db(self):
        from memory_graph import MemoryGraph
        from structured_memory import StructuredMemory

        class _Harness(StructuredMemory):
            def __init__(self, db_path: Path):
                self.path = db_path
                self._observed = {}
                self._contacts = {}
                self._events = {}
                self._links = []

            def observe(self, owner, scope, user_id, nickname):
                self._observed[str(user_id)] = nickname

            def get(self, owner, scope, user_id):
                return self._contacts.get(str(user_id), {"state": "missing", "revision": 0})

            def event(self, owner, scope, event_id):
                return self._events.get(event_id, {"state": "missing", "revision": 0})

            def edit_event(self, owner, scope, event_id, rev, reason, source_id, delete=False, **value):
                self._events[event_id] = {"state": "active", "revision": rev + 1, **value}

            def link_memory(self, owner, scope, src_type, src_id, dst_type, dst_id, relation, weight=1.0):
                self._links.append((src_type, src_id, dst_type, dst_id, relation))

            def edit_contact(self, owner, scope, user_id, rev, reason, source_id, delete=False, **changes):
                self._contacts[str(user_id)] = {"state": "active", "revision": rev + 1, **changes}

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "runtime_memory.db"
            harness = _Harness(db_path)
            payload = {
                "summary": "讨论了 Rust CLI 与图记忆集成方案",
                "key_topics": ["RustCLI", "图记忆"],
                "notable_events": ["决定将 MemoryGraph 接入主通道"],
                "participants": {
                    "10001": {"nickname": "小雪", "role": "user"},
                    "10002": {"nickname": "阿明", "role": "user"},
                },
                "member_portraits": {"10001": "熟悉 Rust 音频处理"},
            }
            harness._project_archive("bot_a", "group:999", "arch_001", payload)

            # Verify graph tables were populated in the exact same SQLite file (no sidecar path created)
            self.assertEqual([p.name for p in Path(td).iterdir() if p.suffix == ".db"], ["runtime_memory.db"])
            res = harness.query_memory_graph("bot_a", "group:999", tags=["图记忆"], max_items=5, max_chars=400)
            self.assertGreaterEqual(len(res["items"]), 1)
            self.assertLessEqual(len(res.get("context", "")), 400)

            mg = MemoryGraph(db_path)
            mg.record_person_relation("bot_a", "group:999", "10001", "10002", relation="collab", weight_delta=2.0)
            rels = harness.memory_graph_relationships("bot_a", "group:999", "10001")
            self.assertIn("10002", str(rels))

    def test_web_gemini_manual_decomposition_preserves_command_dispatch(self):
        from web_gemini_agent.manual import WebChatRuntime

        # Verify manual.py was decomposed and delegates to cmd_session / cmd_prepare / cmd_reply
        manual_src = (SRC / "web_gemini_agent" / "manual.py").read_text(encoding="utf-8")
        self.assertLess(len(manual_src.splitlines()), 1100)
        for mod_name in ("cmd_session", "cmd_prepare", "cmd_reply"):
            self.assertTrue((SRC / "web_gemini_agent" / f"{mod_name}.py").is_file())
            self.assertIn(f"web_gemini_agent.{mod_name}", manual_src)

        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "webchat.db"
            rt = WebChatRuntime(db_path, namespace="test-ns", validate=lambda *a, **k: (True, ""), deliver=lambda *a, **k: {"ok": True})
            try:
                ping = rt._command("ping", {})
                self.assertTrue(ping["ok"])

                lst = rt._command("list", {})
                self.assertTrue(lst["ok"])
                self.assertEqual(lst["turns"], [])

                urls = rt._command("list-urls", {})
                self.assertTrue(urls["ok"])
            finally:
                rt.close()

    def test_native_rust_studio_replaces_legacy_ui_directory(self):
        self.assertFalse((SRC / "ui").exists())
        studio_src = SOURCE_ROOT / "crates" / "qqbot-studio" / "src"
        for name in (
            "main.rs",
            "backend/mod.rs",
            "backend/daemon.rs",
            "backend/snapshot.rs",
            "backend/yaml.rs",
            "views/mod.rs",
            "views/dashboard.rs",
            "views/config.rs",
            "views/logs.rs",
            "views/maintenance.rs",
            "theme.rs",
            "fonts.rs",
        ):
            self.assertTrue((studio_src / name).is_file(), f"Missing native Rust studio module: {name}")

    def test_readme_cleaned_of_legacy_qt_and_hardcoded_drive_paths(self):
        readme = (SOURCE_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertNotIn("G:/qqbot/", readme)
        self.assertNotIn("g:/qqbot/", readme.lower())
        self.assertNotIn("ui/main_window.py", readme)
        self.assertNotIn("main_window.py", readme)


if __name__ == "__main__":
    unittest.main()

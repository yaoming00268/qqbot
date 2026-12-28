# -*- coding: utf-8 -*-
"""Comprehensive test suite for QQBot v2.2 (Memory V3, Delivery Guard/DLQ, Group Ops, WebChat & Studio)."""
from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
import re
import sys
import tempfile
import unittest

SRC_DIR = Path(__file__).resolve().parent
if str(SRC_DIR) not in sys.path:
    sys.path.insert(0, str(SRC_DIR))


class TestMemoryGuardAndV3(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name).resolve()
        self.db_path = self.home / "data" / "main_chat" / "identity.sqlite3"

    def tearDown(self):
        self._tmp.cleanup()

    def test_firewall_sensitive_pollution_echo_and_trust_hierarchy(self):
        from memory_guard import AntiFeedbackTracker, can_overwrite_trust, evaluate_memory_write
        from memory_v2 import UnifiedMemoryEngine

        tracker = AntiFeedbackTracker()
        tracker.record_bot_reply("g1", "今晚的月色真不错，我在写 Rust 代码呢。")

        # 1. Sensitive credentials blocked
        s_res = evaluate_memory_write("我的 API key 是 sk-1234567890abcdef123456")
        self.assertFalse(s_res["allowed"])
        self.assertEqual(s_res["category"], "sensitive")

        # 2. Prompt / upstream error pollution blocked
        p_res = evaluate_memory_write("HTTP 429 RESOURCE_EXHAUSTED quota exceeded")
        self.assertFalse(p_res["allowed"])
        self.assertEqual(p_res["category"], "pollution")

        c_res = evaluate_memory_write("【内部状态】精力充沛 [NO_REPLY]")
        self.assertFalse(c_res["allowed"])
        self.assertEqual(c_res["category"], "pollution")

        # 3. Anti-feedback echo blocked for ambient/webchat_auto
        e_res = evaluate_memory_write(
            "今晚的月色真不错，我在写 Rust 代码呢",
            trust_origin="webchat_auto",
            scope="g1",
            tracker=tracker,
        )
        self.assertFalse(e_res["allowed"])
        self.assertEqual(e_res["category"], "anti_feedback")

        # 4. Trust rank protection in UnifiedMemoryEngine
        self.assertFalse(can_overwrite_trust("ambient", "master"))
        self.assertTrue(can_overwrite_trust("master", "user_explicit"))

        mem = UnifiedMemoryEngine(self.db_path)
        blocked = mem.remember("ns", "g1", "password=supersecretvalue123", trust_origin="user_explicit")
        self.assertTrue(blocked["blocked"])
        self.assertEqual(blocked["category"], "sensitive")

        ok = mem.remember("ns", "g1", "主人喜欢喝冰美式", entity_key="master", attr_key="drink", trust_origin="master")
        self.assertFalse(ok["blocked"])

        low_override = mem.remember("ns", "g1", "主人喜欢喝热牛奶", entity_key="master", attr_key="drink", trust_origin="ambient")
        self.assertTrue(low_override["blocked"])
        self.assertEqual(low_override["category"], "trust_conflict")

        logs = mem.list_firewall_logs("ns", "g1")
        self.assertGreaterEqual(len(logs), 2)

    def test_tombstones_wiki_dedup_and_sleep_consolidation(self):
        from memory_v2 import UnifiedMemoryEngine

        mem = UnifiedMemoryEngine(self.db_path)
        r1 = mem.remember("ns", "g1", "群友阿明不喜欢吃香菜", entity_key="u1", attr_key="dislike", importance=0.85)
        self.assertFalse(r1["blocked"])

        # Forget with tombstone -> blocks resurrection
        tomb = mem.forget_with_tombstone("ns", "g1", r1["entry_id"], reason="user_requested")
        self.assertEqual(tomb["status"], "forgotten")
        re_add = mem.remember("ns", "g1", "群友阿明不喜欢吃香菜", entity_key="u1", attr_key="dislike")
        self.assertTrue(re_add["blocked"])
        self.assertEqual(re_add["category"], "tombstone")

        # Restore tombstone allows re-remembering
        self.assertTrue(mem.restore_tombstone("ns", "g1", tomb["fingerprint"]))
        r2 = mem.remember("ns", "g1", "群友阿明不喜欢吃香菜", entity_key="u1", attr_key="dislike", importance=0.85)
        self.assertFalse(r2["blocked"])

        # Wiki stage -> promote -> stage v2 -> rollback -> export md
        w1 = mem.stage_wiki_page("ns", "g1", "group-lore", "本群黑话词典", "- 冰美式：加班提神饮品", tags=["词典", "群规"])
        self.assertEqual(w1["version"], 1)
        self.assertEqual(w1["status"], "staged")
        prom = mem.promote_wiki_page("ns", "g1", "group-lore")
        self.assertEqual(prom["status"], "active")

        w2 = mem.stage_wiki_page("ns", "g1", "group-lore", "本群黑话词典 v2", "- 临时改版内容", tags=["词典"])
        self.assertEqual(w2["version"], 2)
        rb = mem.rollback_wiki_page("ns", "g1", "group-lore", target_version=1)
        self.assertEqual(rb["restored_from_version"], 1)
        self.assertIn("冰美式", rb["content_md"])
        mem.promote_wiki_page("ns", "g1", "group-lore")

        md_files = mem.export_wiki_markdown("ns", "g1", self.home / "wiki_md")
        self.assertEqual(len(md_files), 1)
        self.assertIn("冰美式", md_files[0].read_text(encoding="utf-8"))

        # 5D recall includes Wiki + session dedup skips immediate repeat
        rec1 = mem.recall_unified("ns", "g1", "香菜 冰美式", session_id="sess_1", dedup_window_seconds=120.0)
        self.assertTrue(rec1["semantic"])
        self.assertTrue(rec1["wiki"])
        self.assertIn("【知识 Wiki】", rec1["prompt_block"])

        rec2 = mem.recall_unified("ns", "g1", "香菜 冰美式", session_id="sess_1", dedup_window_seconds=120.0)
        self.assertEqual(len(rec2["semantic"]), 0)
        self.assertGreaterEqual(rec2["dedup_skipped"], 1)

        # 4-phase sleep consolidation synthesizes staged wiki digest
        slp = mem.sleep_consolidate("ns", "g1")
        self.assertTrue(slp["staged_wiki_slug"].startswith("digest-"))
        st = mem.stats("ns", "g1")
        self.assertGreaterEqual(st["wiki_active"], 1)
        self.assertGreaterEqual(st["wiki_staged"], 1)


class TestDeliveryGuardAndGroupOps(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.home = Path(self._tmp.name).resolve()
        self.db_path = self.home / "data" / "main_chat" / "identity.sqlite3"

    def test_reply_guard_markdown_fallback_and_dlq(self):
        from delivery_guard import DeliveryDLQStore, markdown_to_plain_text, sanitize_outbound_reply

        g1 = sanitize_outbound_reply("\u200b<thought>内心独白</thought>你好呀[保持安静]")
        self.assertEqual(g1["text"], "你好呀")
        self.assertFalse(g1["is_silent"])
        self.assertFalse(g1["is_upstream_error"])

        g_silent = sanitize_outbound_reply("[NO_REPLY]")
        self.assertTrue(g_silent["is_silent"])
        self.assertEqual(g_silent["text"], "")

        g_err = sanitize_outbound_reply("Error 429 RESOURCE_EXHAUSTED: quota exceeded")
        self.assertTrue(g_err["is_upstream_error"])

        plain = markdown_to_plain_text("## 标题\n**加粗** [链接](https://example.com) `code`")
        self.assertNotIn("##", plain)
        self.assertNotIn("**", plain)
        self.assertIn("链接 (https://example.com)", plain)

        dlq = DeliveryDLQStore(self.db_path)
        item = dlq.enqueue(
            "official:1", "official:1:group:g1", "group", "g1",
            "**补报内容**", user_id="u1", source="official_group", error_code="40034011",
        )
        self.assertEqual(dlq.stats("official:1", "official:1:group:g1")["pending"], 1)

        popped = dlq.pop_pending_unread("official:1", "official:1:group:g1", user_id="u1")
        self.assertEqual(len(popped), 1)
        self.assertEqual(popped[0]["plain_fallback"], "补报内容")
        self.assertTrue(dlq.mark_delivered(item["dlq_id"]))
        self.assertEqual(dlq.stats("official:1", "official:1:group:g1")["delivered"], 1)

    def test_group_ops_store_and_plugin_end_to_end(self):
        from group_ops import GroupOpsStore
        from plugin_system import PluginEvent, PluginManager

        ops = GroupOpsStore(self.db_path)
        self.addCleanup(ops.close)
        day1 = datetime(2026, 12, 16, 10, 0, 0).timestamp()
        day2 = datetime(2026, 12, 17, 10, 0, 0).timestamp()

        c1 = ops.checkin("ns", "g1", "u1", "小雪", now=day1)
        self.assertFalse(c1["already_checked"])
        self.assertEqual(c1["streak_days"], 1)

        c2 = ops.checkin("ns", "g1", "u1", "小雪", now=day2)
        self.assertFalse(c2["already_checked"])
        self.assertEqual(c2["streak_days"], 2)

        c_dup = ops.checkin("ns", "g1", "u1", "小雪", now=day2 + 60)
        self.assertTrue(c_dup["already_checked"])
        self.assertEqual(c_dup["streak_days"], 2)

        # PluginManager with 8 builtin plugins including group_ops, gemini_web_worker, runtime_diagnostics & prompt_inspector
        mgr = PluginManager(self.home / "data", db_path=self.db_path)
        self.addCleanup(mgr.shutdown)
        loaded = mgr.load_builtin_plugins()
        self.assertIn("group_ops", loaded)
        self.assertIn("runtime_diagnostics", loaded)
        self.assertIn("prompt_inspector", loaded)
        self.assertEqual(len(loaded), 8)

        # Enable repeat-chain in group settings and test 3 distinct speakers
        ops.update_group_settings("ns", "g1", repeat_chain_enabled=True, repeat_threshold=3, welcome_template="欢迎 {user_name}！")
        r1 = mgr.dispatch_message(PluginEvent(scope="g1", user_id="u1", sender_name="A", text="早安", namespace="ns"))
        r2 = mgr.dispatch_message(PluginEvent(scope="g1", user_id="u2", sender_name="B", text="早安", namespace="ns"))
        r3 = mgr.dispatch_message(PluginEvent(scope="g1", user_id="u3", sender_name="C", text="早安", namespace="ns"))
        self.assertIsNone(r1)
        self.assertIsNone(r2)
        self.assertTrue(r3 and r3.handled and r3.reply_text == "早安")

        # Group join welcome
        w_resp = mgr.dispatch_group_join(PluginEvent(scope="g1", user_id="u9", sender_name="新群友", namespace="ns"))
        self.assertTrue(w_resp and w_resp.handled and "欢迎 新群友" in w_resp.reply_text)

        # Commands /打卡 /活跃榜 /运营日报
        cmd_rank = mgr.dispatch_message(PluginEvent(scope="g1", user_id="u1", sender_name="A", text="/活跃榜", namespace="ns"))
        self.assertTrue(cmd_rank and cmd_rank.handled and "本群活跃与打卡榜" in cmd_rank.reply_text)
        cmd_rep = mgr.dispatch_message(PluginEvent(scope="g1", user_id="u1", sender_name="A", text="/运营日报", namespace="ns"))
        self.assertTrue(cmd_rep and cmd_rep.handled and "群运营日报" in cmd_rep.reply_text)


class TestWebChatUnificationAndStudioV22(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name).resolve()

    def tearDown(self):
        self._tmp.cleanup()

    def test_legacy_memory_graph_migration_and_webchat_unified_db(self):
        from memory_graph import MemoryGraph
        from webchat_integration import _migrate_legacy_memory_graph

        legacy_db = self.home / "data" / "memory_graph.sqlite3"
        identity_db = self.home / "data" / "main_chat" / "identity.sqlite3"

        old_mg = MemoryGraph(legacy_db)
        old_mg.upsert_node("default", "g1", "person:u1", kind="person", label="阿明")
        old_mg.upsert_node("default", "g1", "topic:rust", kind="topic", label="Rust")
        old_mg.link("default", "g1", "person:u1", "topic:rust", relation="likes", weight_delta=2.0)

        migrated_first = _migrate_legacy_memory_graph(legacy_db, identity_db)
        self.assertEqual(migrated_first, 2)
        migrated_second = _migrate_legacy_memory_graph(legacy_db, identity_db)
        self.assertEqual(migrated_second, 0)

        new_mg = MemoryGraph(identity_db)
        trav = new_mg.traverse("default", "g1", ["person:u1"], depth=2)
        node_ids = {n["node_id"] for n in trav}
        self.assertIn("person:u1", node_ids)
        self.assertIn("topic:rust", node_ids)
        snap = new_mg.snapshot("default", "g1")
        self.assertEqual(len(snap["nodes"]), 2)
        self.assertEqual(len(snap["edges"]), 1)


if __name__ == "__main__":
    unittest.main()

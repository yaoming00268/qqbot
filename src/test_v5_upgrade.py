"""Comprehensive v5.0.0 upgrade tests:
- Companion text + @mention delivery on voice bubbles
- WebChatQueue round-robin fairness, coalescing, priority lane & lease recovery
- MemoryGraph undirected weighted traversal, person relationship graph & bounded tag recall
- SlangGlossary tagged search & bounded prompt formatting
- Comprehensive voice/tag/non-robotic Skill instructions & unified v5.0.0 version
"""
from __future__ import annotations

import os
from pathlib import Path
import tempfile
import unittest

SRC = Path(__file__).resolve().parent


class TestV5Upgrade(unittest.TestCase):
    def test_unified_version_consistency(self):
        from version import APP_VERSION, STUDIO_VERSION

        self.assertEqual(APP_VERSION, "6.0.0")
        self.assertEqual(STUDIO_VERSION, "6.0")
        source_root = Path(os.environ.get("QQBOT_TEST_SOURCE_ROOT") or SRC)
        workspace_cargo = (source_root.parent / "Cargo.toml").read_text(encoding="utf-8")
        self.assertIn(f'version = "{APP_VERSION}"', workspace_cargo)
        cli_cargo = (source_root / "rust_cli" / "Cargo.toml").read_text(encoding="utf-8")
        self.assertIn("version.workspace = true", cli_cargo)
        studio_cargo = (source_root.parent / "crates" / "qqbot-studio" / "Cargo.toml").read_text(encoding="utf-8")
        self.assertIn("version.workspace = true", studio_cargo)
        core_lib = (source_root.parent / "crates" / "qqbot-core" / "src" / "lib.rs").read_text(encoding="utf-8")
        self.assertIn(f'STUDIO_VERSION: &str = "{STUDIO_VERSION}"', core_lib)

    def test_webchat_queue_fair_round_robin_coalescing_priority_and_lease(self):
        from web_gemini_agent.queue import WebChatQueue

        q = WebChatQueue(coalesce_seconds=1.0, lease_seconds=30.0)
        # Scope A bursts two normal messages -> coalesced into one turn
        q.enqueue("t1", "group:A", sender_id="100", sender_name="甲", text="在吗", now=10.0)
        merged = q.enqueue("t2", "group:A", sender_id="101", sender_name="乙", text="快来看", now=10.5)
        self.assertEqual(merged.merged_count, 2)
        self.assertIn("快来看", merged.text)

        # Scope B has a priority @mention -> pops before Scope A normal turn
        q.enqueue("t3", "group:B", sender_id="200", sender_name="主人", text="查一下", priority=True, now=10.6)
        first = q.pop_next(now=10.6)
        self.assertIsNotNone(first)
        self.assertEqual(first.scope, "group:B")

        # While Scope B is in-flight, Scope A is NOT blocked once ready_at passes!
        second = q.pop_next(now=12.0)
        self.assertIsNotNone(second)
        self.assertEqual(second.scope, "group:A")

        # Lease expiration frees stalled Scope B automatically
        released = q.release_expired_leases(now=45.0)
        self.assertIn("group:B", released)

    def test_memory_graph_undirected_weighted_and_contact_relationships(self):
        from memory_graph import MemoryGraph

        with tempfile.TemporaryDirectory() as td:
            mg = MemoryGraph(Path(td) / "mem.sqlite3")
            mg.ingest_digest(
                "onebot:acc1",
                "group:1",
                {
                    "key_topics": ["早八", "语音"],
                    "events": [
                        {
                            "id": "ev1",
                            "title": "叫醒服务约定",
                            "summary": "奈々子让樱吹雪叫群友起床",
                            "people": ["1000000001", "5295"],
                            "tags": ["叫醒", "早八"],
                        }
                    ],
                    "people": [
                        {
                            "user_id": "1000000001",
                            "preferred_name": "雪村奈々子",
                            "facts": ["经常赶早八"],
                            "tags": ["早八", "主人"],
                        },
                        {
                            "user_id": "5295",
                            "preferred_name": "我有点小无奈啊",
                            "facts": ["爱赖床"],
                            "tags": ["赖床"],
                        },
                    ],
                },
            )
            # Undirected tag query with strict char bound
            recalled = mg.query_by_tags("onebot:acc1", "group:1", ["叫醒"], max_items=5, max_chars=400)
            self.assertTrue(len(recalled["items"]) >= 2)
            self.assertLessEqual(len(recalled["context"]), 400)
            self.assertIn("叫醒服务约定", recalled["context"])

            # Symmetric person relationship lookup from either side
            rel_a = mg.person_relationship_summary("onebot:acc1", "group:1", "1000000001")
            rel_b = mg.person_relationship_summary("onebot:acc1", "group:1", "5295")
            self.assertIn("我有点小无奈啊", rel_a)
            self.assertIn("雪村奈々子", rel_b)

    def test_slang_glossary_tagged_search_and_bounded_context(self):
        from slang_glossary import SlangGlossary

        with tempfile.TemporaryDirectory() as td:
            g = SlangGlossary(Path(td) / "slang.md")
            g.save_entry("直球", meaning="直接表达好感不拐弯抹角", tags=["恋爱", "日常"])
            g.save_entry("早八", meaning="早上八点的第一节课", tags=["校园", "日常"])
            hits = g.search_by_tags(["校园"])
            self.assertEqual([e.term for e in hits], ["早八"])
            ctx = g.format_bounded_context(tags=["日常"], max_items=2, max_chars=200)
            self.assertIn("直球", ctx)
            self.assertLessEqual(len(ctx), 200)

    def test_voice_bubble_companion_text_and_at_mention_resolution(self):
        from webchat_integration import QQWebChat

        segs = QQWebChat._build_mention_segments(
            "@群友_5295 太阳晒屁股啦！",
            member_map={"5295": "123455295", "我有点小无奈啊": "123455295"},
        )
        self.assertEqual(segs[0], {"type": "at", "data": {"qq": "123455295"}})
        self.assertIn("太阳晒屁股啦", segs[1]["data"]["text"])

        # Direct numeric @QQ also converts to OneBot at segment
        segs2 = QQWebChat._build_mention_segments("喂 @1000000001 起床啦")
        self.assertTrue(any(s.get("type") == "at" and s["data"]["qq"] == "1000000001" for s in segs2))

    def test_skill_builder_comprehensive_voice_tags_and_non_robotic_rules(self):
        import web_gemini_agent.skill_builder as sb

        fn = next(getattr(sb, n) for n in dir(sb) if n.startswith("build_") and "protocol" in n)
        skill = fn(voice_language="ja")
        inst = skill["instructions"]
        self.assertIn("[speed:1.15]", inst)
        self.assertIn("[emotion:shy]", inst)
        self.assertIn("伴随文字", inst)
        self.assertIn("说话节奏与日常感受", inst)
        self.assertIn("随性自然的话量", inst)
        self.assertIn("<thought>", inst)
        self.assertIn("[静默]", inst)


if __name__ == "__main__":
    unittest.main()

# -*- coding: utf-8 -*-
"""Comprehensive isolated unit & integration tests for QQBot v2.1."""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
import sqlite3
import tempfile
import time
import unittest

import inner_state
import memory_v2
import plugin_system
import prompt_builder
import reply_policy
import version
from web_gemini_agent.tag_parser import detect_incomplete_tail, parse_tagged_reply, strip_inner_thought

SRC = Path(__file__).resolve().parent


class TestQQBotV21InnerState(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "identity.sqlite3"
        self.store = inner_state.InnerStateStore(self.db_path)

    def tearDown(self):
        self._tmp.cleanup()

    def test_mood_decay_and_safety_clamping(self):
        t0 = datetime(2026, 11, 23, 14, 0, 0).timestamp()
        m1 = self.store.update_mood("ns1", "g1", valence_delta=-5.0, arousal_delta=0.4, energy_delta=-0.2, spam_increment=3, now=t0)
        self.assertGreaterEqual(m1.valence, inner_state.VALENCE_MIN)
        self.assertLess(m1.energy, 0.72)

        # After 90 minutes (2 half-lives), mood decays significantly toward baseline
        m2 = self.store.get_mood("ns1", "g1", now=t0 + 90 * 60)
        self.assertGreater(m2.valence, m1.valence)
        line = m2.to_prompt_line()
        self.assertLessEqual(len(line), 35)
        self.assertNotIn("0.", line)  # Never expose raw float numbers

    def test_stance_ledger_evidence_guard_and_graph_sync(self):
        with self.assertRaises(ValueError):
            self.store.record_stance("ns1", "g1", "悬疑推理", "喜欢反转", evidence_ref="")

        rec = self.store.record_stance(
            "ns1", "g1", "悬疑推理", "偏爱伏笔反转，讨厌机械降神",
            polarity=0.7, confidence=0.7, evidence_ref="galgame:ep3", tags=["推理", "剧情"],
        )
        self.assertEqual(rec["topic"], "悬疑推理")

        # Opinion shift recorded when polarity flips
        shifted = self.store.record_stance(
            "ns1", "g1", "悬疑推理", "最近看了一部神作开始接受开放结局",
            polarity=-0.2, confidence=0.65, evidence_ref="chat:msg_99",
        )
        self.assertEqual(shifted["shift_count"], 1)

        recalled = self.store.recall_stances("ns1", "g1", "这部悬疑推理番结局怎么样")
        self.assertEqual(len(recalled), 1)
        self.assertEqual(recalled[0]["topic"], "悬疑推理")

        # Verify synced into MemoryGraph on the same SQLite file
        from memory_graph import MemoryGraph
        mg = MemoryGraph(self.db_path)
        res = mg.query_by_tags("ns1", "g1", ["悬疑推理"])
        self.assertTrue(any(item["kind"] == "stance" for item in res["items"]))

    def test_thought_queue_resonance_and_proactive_caps(self):
        day_noon = datetime(2026, 11, 23, 13, 0, 0).timestamp()
        night_2am = datetime(2026, 11, 23, 2, 0, 0).timestamp()

        self.store.enqueue_thought("ns1", "g1", "刚才在贴吧看到一个超离谱的推理争论", hook_tags=["推理", "贴吧"], source_ref="exploration:tieba", urgency=0.8, now=day_noon)
        self.store.enqueue_thought("ns1", "g1", "推到第三章发现线索对不上了", hook_tags=["galgame"], source_ref="galgame:ch3", urgency=0.7, now=day_noon)
        self.store.enqueue_thought("ns1", "g1", "第三条测试念头", hook_tags=["测试"], source_ref="exp:3", urgency=0.6, now=day_noon)

        # Quiet hours block proactive pop
        self.assertIsNone(self.store.pop_proactive_thought("ns1", "g1", daily_cap=2, quiet_hours=(0, 7), now=night_2am))

        # Resonance match consumes the matching thought
        hit = self.store.match_resonance_thought("ns1", "g1", "今天逛贴吧笑死我了", consume=True, now=day_noon + 60)
        self.assertIsNotNone(hit)
        self.assertIn("贴吧", hit["draft_thought"])

        # Daily cap=1 allows only 1 proactive pop per day
        p1 = self.store.pop_proactive_thought("ns1", "g1", daily_cap=1, quiet_hours=(0, 7), now=day_noon + 120)
        self.assertIsNotNone(p1)
        p2 = self.store.pop_proactive_thought("ns1", "g1", daily_cap=1, quiet_hours=(0, 7), now=day_noon + 180)
        self.assertIsNone(p2)

        snap = self.store.build_prompt_snapshot("ns1", "g1", "聊点啥", now=day_noon + 240)
        self.assertLessEqual(len(snap), 120)


class TestQQBotV21ExpressionAndRhythm(unittest.TestCase):
    def test_thought_stripping_and_streaming_incomplete(self):
        raw = "<thought>两点了还在写代码，损他两句</thought>都两点了你还没睡啊[end]是不是又卡在弱智bug上了[end]"
        parsed = parse_tagged_reply(raw)
        self.assertEqual(parsed.inner_thought, "两点了还在写代码，损他两句")
        self.assertEqual([b.text for b in parsed.bubbles], ["都两点了你还没睡啊", "是不是又卡在弱智bug上了"])
        self.assertNotIn("<thought>", parsed.clean_text)

        # Code blocks with <thought> must remain untouched
        code_raw = "给你看示例：\n```xml\n<thought>demo</thought>\n```"
        cleaned, thought = strip_inner_thought(code_raw)
        self.assertIn("<thought>demo</thought>", cleaned)
        self.assertEqual(thought, "")

        # Streaming incomplete detection
        self.assertTrue(detect_incomplete_tail("<thought>正在思考怎么回"))
        self.assertFalse(detect_incomplete_tail("<thought>想好了</thought>哈哈"))

    def test_asymmetric_rhythm_and_anti_cliche(self):
        low_mood = inner_state.MoodSnapshot(energy=0.28, arousal=0.25)
        micro = reply_policy.plan_reply_rhythm("哈哈哈哈", mood=low_mood)
        self.assertEqual(micro.tier, "micro")
        self.assertTrue(micro.prefer_sticker_or_skip)

        cmd = reply_policy.plan_reply_rhythm("/code 帮我写个脚本", mood=low_mood)
        self.assertTrue(cmd.exempt_from_compression)
        self.assertEqual(cmd.tier, "deep")

        delays = reply_policy.compute_bubble_delays(["等等", "我刚刚想到一个离谱的事"], energy=0.35)
        self.assertEqual(delays[0], 0.0)
        self.assertGreaterEqual(delays[1], 1.2)
        self.assertLessEqual(delays[1], 3.5)

        cliches = reply_policy.detect_ai_cliche("首先，作为AI我建议你多喝温水，希望这能帮到你。")
        self.assertGreaterEqual(len(cliches), 3)

        sys_prompt = prompt_builder.compose_system_prompt(
            "你是测试角色。",
            inner_state_snapshot="此刻轻松愉快，状态平稳",
            rhythm_hint="日常闲聊控制在15-60字",
            enable_inner_thought=True,
            include_skills=False,
        )
        self.assertIn("【内部状态】", sys_prompt)
        self.assertIn("<thought>", sys_prompt)


class TestQQBotV21UnifiedMemory(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "identity.sqlite3"
        self.mem = memory_v2.UnifiedMemoryEngine(self.db_path)
        self.inner = inner_state.InnerStateStore(self.db_path)

    def tearDown(self):
        self._tmp.cleanup()

    def test_conflict_resolution_and_4d_fusion_recall(self):
        m1 = self.mem.remember("ns1", "g1", "小明目前住在上海", memory_type="fact", entity_key="小明", attr_key="city", importance=0.8)
        m2 = self.mem.remember("ns1", "g1", "小明已经搬去杭州工作了", memory_type="fact", entity_key="小明", attr_key="city", importance=0.85)
        self.assertIn(m1["entry_id"], m2["superseded_ids"])

        self.inner.record_stance("ns1", "g1", "杭州", "西湖边晚上散步挺舒服的", polarity=0.8, evidence_ref="chat:1")
        res = self.mem.recall_unified("ns1", "g1", "小明现在在杭州吗", user_id="小明")
        self.assertTrue(any("杭州" in item["content"] for item in res["semantic"]))
        self.assertFalse(any("上海" in item["content"] for item in res["semantic"]))
        self.assertTrue(any(st["topic"] == "杭州" for st in res["stances"]))
        self.assertIn("【长期记忆】", res["prompt_block"])
        self.assertIn("【我的偏好立场】", res["prompt_block"])

    def test_consolidation_dedup(self):
        self.mem.remember("ns1", "g1", "喜欢吃拉面", memory_type="preference", importance=0.7)
        self.mem.remember("ns1", "g1", "喜欢 吃 拉面", memory_type="preference", importance=0.5)
        report = self.mem.consolidate("ns1", "g1")
        self.assertEqual(report["merged_count"], 1)


class TestQQBotV21PluginSystem(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.ext_dir = self.root / "ext_plugins"
        self.ext_dir.mkdir(parents=True, exist_ok=True)
        self.mgr = plugin_system.PluginManager(self.root / "data", external_plugins_dir=self.ext_dir)
        self.mgr.load_builtin_plugins()

    def tearDown(self):
        self.mgr.shutdown()
        self._tmp.cleanup()

    def test_builtin_plugins_end_to_end(self):
        now = datetime(2026, 11, 23, 15, 0, 0).timestamp()
        ev = lambda text: plugin_system.PluginEvent(scope="g1", user_id="u1", sender_name="测试君", text=text, timestamp=now)

        # 1. Reminder plugin + idle tick firing
        r1 = self.mgr.dispatch_message(ev("/remind 10m 开会"))
        self.assertTrue(r1 and r1.handled and "开会" in r1.reply_text)
        due = self.mgr.tick_idle(now + 601)
        self.assertEqual(len(due), 1)
        self.assertIn("开会", due[0]["text"])

        # 2. Group digest & quotes
        self.mgr.dispatch_message(ev("今天写代码太爽了，代码架构真干净"))
        r_q = self.mgr.dispatch_message(ev("/quote add 能跑的代码不要动"))
        self.assertTrue(r_q and r_q.handled and "能跑的代码不要动" in r_q.reply_text)
        r_d = self.mgr.dispatch_message(ev("/digest"))
        self.assertTrue(r_d and r_d.handled and "群聊小结" in r_d.reply_text)

        # 3. Fun toolbox (roll / choose / fortune / poll + vote)
        self.assertTrue(self.mgr.dispatch_message(ev("/roll 2d6+3")).handled)
        self.assertTrue(self.mgr.dispatch_message(ev("/choose 拉面 烤肉")).handled)
        self.assertTrue(self.mgr.dispatch_message(ev("/fortune")).handled)
        self.assertTrue(self.mgr.dispatch_message(ev("/poll 晚上吃啥 | 火锅 | 烧烤")).handled)
        r_v = self.mgr.dispatch_message(ev("/vote 1"))
        self.assertTrue(r_v.handled and "1 票" in r_v.reply_text)

        # 4. Interest radar -> InnerState thought_queue bridge
        self.assertTrue(self.mgr.dispatch_message(ev("/radar add 推理番")).handled)
        r_push = self.mgr.dispatch_message(ev("/radar push 推理番 | 某推理新番第七集神反转"))
        self.assertTrue(r_push.handled and "自然分享队列" in r_push.reply_text)
        hit = self.mgr.inner_state.match_resonance_thought("default", "g1", "最近有好看的推理番吗", now=now + 10)
        self.assertIsNotNone(hit)
        self.assertIn("第七集", hit["draft_thought"])

    def test_external_plugin_discovery_and_fault_isolation(self):
        ext_file = self.ext_dir / "echo_ext.py"
        ext_file.write_text(
            "from plugin_system import BasePlugin, PluginManifest, PluginResponse\n"
            "class EchoExt(BasePlugin):\n"
            "    manifest = PluginManifest(plugin_id='echo_ext', name='测试扩展', commands=['echo21', 'boom21'])\n"
            "    def on_command(self, cmd, args, event):\n"
            "        if cmd == 'boom21': raise RuntimeError('intentional crash')\n"
            "        return PluginResponse(True, f'ECHO:{args}', True)\n",
            encoding="utf-8",
        )
        found = self.mgr.discover_external_plugins()
        self.assertIn("echo_ext", found)
        ev_ok = plugin_system.PluginEvent(scope="g1", text="/echo21 hello v2.1")
        self.assertEqual(self.mgr.dispatch_message(ev_ok).reply_text, "ECHO:hello v2.1")

        # Fault isolation: crashing plugin must not raise unhandled exception
        ev_boom = plugin_system.PluginEvent(scope="g1", text="/boom21")
        resp = self.mgr.dispatch_message(ev_boom)
        self.assertTrue(resp.handled)
        self.assertIn("执行失败", resp.reply_text)

        # Enable/disable persistence
        self.mgr.set_enabled("echo_ext", False)
        self.assertIsNone(self.mgr.dispatch_message(ev_ok))

    def test_version_codename(self):
        self.assertEqual(version.CODENAME, "qqbot-rs 6.0")
        self.assertEqual(version.RELEASE_SERIES, "v6")


class TestQQBotV21IntegrationsAndEdgeCases(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name).resolve()

    def tearDown(self):
        self._tmp.cleanup()

    def test_config_backward_compatibility_and_v21_defaults(self):
        from config import AppConfig
        cfg_path = self.home / "config.yaml"
        cfg_path.write_text("bot:\n  command_prefix: '/'\n", encoding="utf-8")
        cfg = AppConfig.load(str(cfg_path))
        self.assertTrue(cfg.humanization.enabled)
        self.assertEqual(cfg.humanization.mood_half_life_minutes, 45.0)
        self.assertTrue(cfg.memory_v2.enabled)
        self.assertTrue(cfg.plugins.enabled)
        self.assertTrue(cfg.plugins.load_builtin)

    def test_structured_memory_exploration_and_proactive_bridges(self):
        import exploration
        import proactive_chat
        from bot_identity import IdentityStore

        db_path = self.home / "data" / "identity.sqlite3"
        store = IdentityStore(db_path)
        iss = store.inner_state()
        self.assertIsNotNone(iss)
        umem = store.unified_memory()
        self.assertIsNotNone(umem)

        umem.remember("ns1", "g1", "群主喜欢用 Rust 写 CLI", memory_type="preference", entity_key="群主", attr_key="lang")
        recalled = store.recall_unified_memory("ns1", "g1", "Rust CLI")
        self.assertTrue(any("Rust" in x["content"] for x in recalled["semantic"]))

        day_noon = datetime(2026, 11, 23, 13, 0, 0).timestamp()
        th = exploration.enqueue_exploration_thought(
            db_path, "ns1", "g1", "刚才翻到 Rust 2024 edition 的异步特性",
            hook_tags=["Rust", "异步"], source_ref="exploration:rust", urgency=0.9,
        )
        self.assertTrue(th["thought_id"].startswith("th_"))
        # Pop proactive hint during active day hours (patch time or verify non-empty outside quiet hours)
        from unittest.mock import patch
        with patch("inner_state.time.time", return_value=day_noon + 10):
            hint = proactive_chat.pop_proactive_thought_hint(db_path, "ns1", "g1", daily_cap=2, quiet_hours=(0, 7))
        self.assertIn("刚冒出来的想分享念头", hint)
        self.assertIn("Rust", hint)


    def test_thought_parser_edge_cases(self):
        # Empty & whitespace
        p_empty = parse_tagged_reply("")
        self.assertEqual(p_empty.clean_text, "")
        self.assertEqual(p_empty.inner_thought, "")

        # Chinese <内心> and 【潜台词·...】 variants
        cleaned, thought = strip_inner_thought("<内心>先观察一下</内心>收到啦【潜台词·别太啰嗦】")
        self.assertEqual(cleaned, "收到啦")
        self.assertIn("先观察一下", thought)
        self.assertIn("别太啰嗦", thought)

        # Inline code & ~~~ fenced blocks must not be stripped
        inline_raw = "可以用 `<thought>内部思考</thought>` 标签\n~~~xml\n<thought>keep</thought>\n~~~"
        inline_clean, inline_thought = strip_inner_thought(inline_raw)
        self.assertIn("`<thought>内部思考</thought>`", inline_clean)
        self.assertIn("<thought>keep</thought>", inline_clean)
        self.assertEqual(inline_thought, "")

        # Legacy V1 tag path preserves inner_thought
        from web_gemini_agent.tag_parser import parse_web_reply
        v1 = parse_web_reply('<thought>私密思考</thought>好的[[QQBOT:1 {"action":"reply.text","args":{}}]]', multi_tag=False)
        self.assertEqual(v1.clean_text, "好的")
        self.assertEqual(v1.inner_thought, "私密思考")

    def test_v21_runtime_live_wiring_and_security(self):
        from types import SimpleNamespace
        from config import AppConfig
        import v21_runtime

        cfg = AppConfig()
        cfg.bot.runtime_database_path = str(self.home / "data" / "runtime.sqlite3")
        client = SimpleNamespace(app_config=cfg, _image_scope=lambda cid, is_group=True: f"onebot:1:{'group' if is_group else 'private'}:{cid}")
        rt = v21_runtime.for_client(client)
        self.assertIsNotNone(rt)
        self.assertEqual(rt.db_path, (self.home / "data" / "main_chat" / "identity.sqlite3").resolve())

        # Non-master cannot toggle plugins in group chat
        deny = rt.on_inbound_message("onebot:1", "onebot:1:group:g1", "u2", "路人", "/plugins disable reminder", is_group=True, is_master=False)
        self.assertTrue(deny and deny.handled and "仅主人" in deny.reply_text)

        # Master can list and built-in commands like /roll work end-to-end
        roll = rt.on_inbound_message("onebot:1", "onebot:1:group:g1", "u2", "群友", "/roll 2d6+1", is_group=True, is_master=False)
        self.assertTrue(roll and roll.handled and "2d6 +1" in roll.reply_text)

        # Prompt enhancements inject inner state, rhythm, 4D memory, plugins, and inner thought
        rt.memory_v2.remember("onebot:1", "onebot:1:group:g1", "群友喜欢看悬疑推理", memory_type="preference", entity_key="u2")
        enh = rt.prompt_enhancements("onebot:1", "onebot:1:group:g1", "推荐一部悬疑推理番", user_id="u2")
        self.assertTrue(enh["inner_state_snapshot"])
        self.assertTrue(enh["rhythm_hint"])
        self.assertIn("悬疑推理", enh["memory_v2_block"])
        self.assertIn("插件", enh["plugin_prompt_docs"])
        self.assertTrue(enh["enable_inner_thought"])

        # compose_chat_system_prompt forwards v2.1 blocks and parse_ai_decision_and_reply strips <thought>
        sys_prompt = prompt_builder.compose_chat_system_prompt("人设", cfg.bot, **enh)
        self.assertIn("【内部状态】", sys_prompt)
        self.assertIn("<thought>", sys_prompt)
        dec = prompt_builder.parse_ai_decision_and_reply('{"should_reply": true, "reply": "<thought>暗中吐槽</thought>收到啦"}', default_should_reply=True)
        self.assertEqual(dec.reply_text, "收到啦")
        self.assertNotIn("<thought>", dec.reply_text)
        dec_only_thought = prompt_builder.parse_ai_decision_and_reply("<thought>只有内心戏</thought>", default_should_reply=True)
        self.assertFalse(dec_only_thought.should_reply)


    def test_webskill_v21_protocol_rhythm_memory_and_archiver(self):
        from config import AppConfig
        from web_gemini_agent.skill_builder import (
            build_memory_archive_skill,
            build_startup_skill_reminder,
            build_web_protocol_skill,
            format_memory_archive_prompt,
        )

        cfg = AppConfig()
        cfg.webchat.protocol_mode = "natural"
        skill_nat = build_web_protocol_skill(
            cfg.webchat,
            cfg.bot,
            voice_emotions=["happy", "shy"],
            voice_character="popukar",
            voice_language="ja",
            humanization_config=cfg.humanization,
            memory_v2_config=cfg.memory_v2,
            plugins_config=cfg.plugins,
        )
        self.assertNotIn("QQBOT", skill_nat["instructions"])
        self.assertIn("<thought>", skill_nat["instructions"])
        self.assertIn("偏好", skill_nat["instructions"])
        self.assertIn("stickers", skill_nat["instructions"])
        self.assertIn("[speed:1.15]", skill_nat["instructions"])
        self.assertIn("[speed:]", skill_nat["instructions"])

        cfg.webchat.protocol_mode = "compact"
        skill_cmp = build_web_protocol_skill(
            cfg.webchat, cfg.bot,
            humanization_config=cfg.humanization,
            memory_v2_config=cfg.memory_v2,
            plugins_config=cfg.plugins,
        )
        self.assertNotIn("QQBOT", skill_cmp["instructions"])
        self.assertIn("[end]", skill_cmp["instructions"])

        cfg.humanization.enable_inner_thought = False
        skill_no_thought = build_web_protocol_skill(
            cfg.webchat, cfg.bot,
            humanization_config=cfg.humanization,
            memory_v2_config=cfg.memory_v2,
            plugins_config=cfg.plugins,
        )
        self.assertNotIn("两阶段内心潜台词", skill_no_thought["instructions"])

        cfg.humanization.enable_inner_thought = True
        cfg.webchat.protocol_mode = "legacy"
        skill_leg = build_web_protocol_skill(
            cfg.webchat, cfg.bot,
            humanization_config=cfg.humanization,
            memory_v2_config=cfg.memory_v2,
            plugins_config=cfg.plugins,
        )
        self.assertIn("QQBOT", skill_leg["instructions"])

        rem = build_startup_skill_reminder(
            cfg.webchat, cfg.bot, allow_skip=True,
            humanization_config=cfg.humanization,
            memory_v2_config=cfg.memory_v2,
            plugins_config=cfg.plugins,
        )
        self.assertIn("[speed:数字]", rem)
        self.assertIn("<thought>", rem)

        arch = build_memory_archive_skill()
        self.assertIn("严禁输出 `<thought>`", arch["instructions"])
        arch_prompt = format_memory_archive_prompt('{"records": []}')
        self.assertIn("@qqbot-memory-archiver", arch_prompt)
        self.assertIn("Canvas", arch_prompt)
        self.assertIn("代码块", arch_prompt)
        self.assertIn("<thought>", arch_prompt)

        skill_md = (SRC / "skills" / "web-protocol" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("<thought>", skill_md)
        self.assertIn("[speed:数字]", skill_md)
        self.assertIn("MemoryGraph", skill_md)

    def test_agentskill_v21_main_api_manager_and_slang_docs(self):
        from skills.manager import default_skill_manager

        main_md = (SRC / "console_tools" / "MAIN.md").read_text(encoding="utf-8")
        self.assertIn("<thought>", main_md)
        self.assertIn("[speed:", main_md)
        self.assertIn("MemoryGraph", main_md)
        self.assertIn("fun_toolbox", main_md)

        api_md = (SRC / "console_tools" / "API.md").read_text(encoding="utf-8")
        self.assertIn("[speed:数字]", api_md)
        self.assertIn("MemoryGraph", api_md)
        self.assertIn("mem_v2_entries", api_md)

        prompt_skills = default_skill_manager.format_prompt_skills()
        self.assertIn("记忆与通讯录", prompt_skills)
        self.assertIn("/roll /choose", prompt_skills)

        slang_md = (SRC / "skills" / "group-slang" / "SKILL.md").read_text(encoding="utf-8")
        self.assertNotIn("G:/qqbot/", slang_md)
        self.assertIn("data/slang_glossary.md", slang_md)

        readme_md = (SRC / "skills" / "README.md").read_text(encoding="utf-8")
        self.assertNotIn("G:/qqbot/", readme_md)
        self.assertNotIn("Gemini 3.8", readme_md)
        self.assertIn("generate_image", readme_md)



if __name__ == "__main__":
    unittest.main()

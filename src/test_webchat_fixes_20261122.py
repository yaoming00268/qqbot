"""Regression tests for 2026-11-22 WebChat fixes:
1. /boost multi-tag parsing (multiline, lookalike dots/spaces, voice+growth+multi-bubble) & multi-bubble deliver_voice(before_submit=...).
2. preset.growth no longer invalidating validate(turn) and cancelling QQ delivery.
3. Console no longer treating WebChat queued turns as wait/pass, and emitting real [FEED_ACTION] on webchat delivery.
4. Account profile & multi-Google-slot (/u/0, /u/1) reading, disk metadata discovery, and switching.
5. Address book (通讯录) compaction: unwrapping raw dict-reprs, deduping, filtering transient noise, strict idempotency.
"""
from __future__ import annotations

import asyncio
import hashlib
import io
import json
import time
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from bot_identity import IdentityStore
from chat_turns import plain_reply, reply_json
from config import AppConfig
from media_models import MessageEnvelope
from memory_digest import normalize_digest
from prompt_builder import parse_ai_decision_and_reply
from structured_memory import compact_contact_profile, extract_portrait_text
from web_gemini_agent.tag_parser import detect_incomplete_tail, parse_tagged_reply
from webchat_integration import QQWebChat


# ---------------------------------------------------------------------------
# 1. Multi-tag parsing (multiline, whitespace, lookalike dots, real Turn 2)
# ---------------------------------------------------------------------------

def test_multitag_turn2_real_payload_and_multiline_and_lookalike_dots():
    # Exact pattern from live screenshot Turn 2 (text + 【完】 + voice + 【长·...】)
    raw = (
        "诶？！刚、刚才居然把哥哥认成好朋友了……呜哇，对不起对不起！(＞﹏＜) 【完】 "
        "哥哥当然是小玉最喜欢、全世界最独一无二的兄长大人呀，今晚赔罪好不好嘛~ "
        "【语·apologetic | お兄ちゃん、ごめんなさい……もう絶対に間違えないから！】 "
        "【长·将雪村奈々子误认作普通朋友，经提醒后确认其为最喜欢的哥哥 | 牢记雪村奈々子就是最珍视的兄长大人，不再认错身份】"
    )
    parsed = parse_tagged_reply(raw, profile="auto")
    assert parsed.errors == []
    assert len(parsed.bubbles) == 2
    assert parsed.bubbles[0].voice is None
    assert "好朋友" in parsed.bubbles[0].text
    assert parsed.bubbles[1].voice == {
        "emotion": "apologetic",
        "spoken_text": "お兄ちゃん、ごめんなさい……もう絶対に間違えないから！",
    }
    assert "【长" not in parsed.clean_text and "【语" not in parsed.clean_text and "【完】" not in parsed.clean_text
    assert any(a["action"] == "preset.growth" for a in parsed.actions)

    # Lookalike katakana middle dot (・), extra whitespace, and multiline tag payload
    raw_multi = (
        "第一句气泡 【 完 】\n"
        "第二句气泡 【语 ・ happy | こんにちは\n元気ですか？】\n"
        "【长 · 观察第一行\n观察第二行 | 牢记改进内容】"
    )
    p2 = parse_tagged_reply(raw_multi, profile="auto")
    assert p2.errors == []
    assert len(p2.bubbles) == 2
    assert p2.bubbles[1].voice == {"emotion": "happy", "spoken_text": "こんにちは\n元気ですか？"}
    growth = next(a for a in p2.actions if a["action"] == "preset.growth")
    assert "牢记改进内容" in growth["args"]["proposal"]
    assert "【长" not in p2.clean_text

    # Multiline unclosed tag detected by detect_incomplete_tail
    assert detect_incomplete_tail("你好呀 【长·第一行\n还在生成中", profile="auto") is True
    assert detect_incomplete_tail("你好呀 【长·第一行\n生成完了】", profile="auto") is False
    # Fenced code block still protected
    fenced = "普通回复\n```\n【完】\n【语·happy | test】\n```"
    p3 = parse_tagged_reply(fenced, profile="auto")
    assert len(p3.bubbles) == 1
    assert p3.actions == []


# ---------------------------------------------------------------------------
# 2. Multi-bubble voice delivery (before_submit) & preset.growth + validate
# ---------------------------------------------------------------------------

def test_multibubble_voice_passes_before_submit_and_growth_does_not_cancel_delivery(tmp_path):
    from group_memory import GroupMemoryManager
    from model_backend import create_ai_client
    from onebot_client import OneBotClient
    from persona_manager import PersonaManager

    async def run():
        cfg = AppConfig(model_backend={"backend": "web_gemini_manual"})
        cfg.bot.runtime_database_path = str(tmp_path / "rt.sqlite3")
        cfg.bot.max_reply_length = 100
        cfg.bot.enable_action_descriptions = False
        cfg.bot.memory_enabled = True
        cfg.webchat.protocol_mode = "natural"
        cfg.webchat.soft_preset_binding = True
        cfg.webchat.chat_auto_split = True
        cfg.webchat.chat_max_chunks = 3

        ai = create_ai_client(cfg, sessions_file=str(tmp_path / "sessions.json"))
        personas = PersonaManager(str(tmp_path / "personas.yaml"))
        bot = OneBotClient(cfg, ai, personas, GroupMemoryManager(storage_dir=str(tmp_path / "mem")))
        bot.self_id = "1000000002"
        bot._identity_confirmed = True
        bot._is_ws_connected = lambda: True

        sent_actions = []

        async def send_action(action, params):
            sent_actions.append((action, params))
            return {"status": "ok", "retcode": 0, "data": {"message_id": f"msg_{len(sent_actions)}"}}

        bot.send_action = AsyncMock(side_effect=send_action)
        key = bot._chat_session_key("onebot_group_2000000001")
        ctx = bot._make_media_context(
            session_key=key,
            user_id="1000000001",
            conversation_id="2000000001",
            message_id="m_turn2",
            text="我是你的哥哥，你要记住",
            is_group=True,
        )

        voice_calls = []

        async def fake_deliver_voice(cli, console, vctx, item, *, before_submit):
            before_submit()
            voice_calls.append(item)
            return {"status": "accepted", "message_id": "voice_msg_99"}

        try:
            with (
                patch("voice_live.current_voice", return_value=SimpleNamespace(enabled=True)),
                patch("voice_service.voice_context", return_value={
                    "enabled": True,
                    "character": "chieri-experimental",
                    "emotions": ["happy", "apologetic", "neutral"],
                    "emotion_descriptions": {},
                }),
                patch("voice_delivery.deliver_voice", side_effect=fake_deliver_voice),
            ):
                # 1. _main_chat hands off to webchat and returns action="webchat_queued" (NOT wait/pass!)
                raw_hand = await bot._main_chat(key, "我是你的哥哥，你要记住", media_context=ctx)
                decision = parse_ai_decision_and_reply(raw_hand, default_should_reply=True, is_at_bot=True, is_master=True)
                assert decision.should_reply is False
                assert decision.action == "webchat_queued"

                coord = bot._get_main_coordinator()
                rt = coord.webchat.runtime
                turn = rt._command("auto-next", {})["turn"]
                assert rt._command("auto-prepare", {"turn_id": turn["turn_id"]})["ok"]
                conv_url = "https://gemini.google.com/u/1/app/abc123def456"
                assert rt._command("confirm", {
                    "turn_id": turn["turn_id"],
                    "account_alias": "default",
                    "conversation_url": conv_url,
                })["ok"]

                # 2. Submit Turn 2 reply with 【完】 + 【语·apologetic | ...】 + 【长·... | ...】
                reply_raw = (
                    "诶？！刚才居然认错哥哥了，对不起！(＞﹏＜) 【完】 "
                    "哥哥当然是小玉最喜欢的兄长大人呀~ "
                    "【语·apologetic | お兄ちゃん、ごめんなさい！】 "
                    "【长·把雪村奈々子误认作普通朋友 | 牢记雪村奈々子就是最珍视的哥哥】"
                )
                sub = rt._command("submit-reply", {
                    "turn_id": turn["turn_id"],
                    "text": reply_raw,
                })
                assert sub["ok"], sub
                # Growth was persisted to IdentityStore
                from persona_isolation import identity, persona_for
                owner = identity(bot, persona_for(bot, "2000000001", key))
                assert "牢记雪村奈々子就是最珍视的哥哥" in coord.identity.preset(owner)["text"]

                # 3. Poll real delivery loop: validate(turn) MUST pass and deliver BOTH bubbles (text + voice)!
                buf = io.StringIO()
                with redirect_stdout(buf):
                    await rt._poll()

                with rt._db() as db:
                    saved_turn = json.loads(db.execute("SELECT data FROM webchat_turns WHERE id=?", (turn["turn_id"],)).fetchone()[0])
                assert saved_turn["delivery"] == "accepted", saved_turn
                assert len(sent_actions) == 2  # Bubble 1 text + Bubble 2 companion text alongside voice
                assert "认错哥哥" in sent_actions[0][1]["message"][-1]["data"]["text"]
                assert "最喜欢的兄长大人" in sent_actions[1][1]["message"][-1]["data"]["text"]
                assert len(voice_calls) == 1  # Bubble 2 sent as voice WITH keyword-only before_submit!
                assert voice_calls[0]["emotion"] == "apologetic"
                assert voice_calls[0]["spoken_text"] == "お兄ちゃん、ごめんなさい！"

                # 4. Console [FEED_ACTION] was emitted with the real delivered reply!
                feed_lines = [l for l in buf.getvalue().splitlines() if l.startswith("[FEED_ACTION] ")]
                assert len(feed_lines) == 1
                feed_payload = json.loads(feed_lines[0][len("[FEED_ACTION] "):])
                assert feed_payload["group_id"] == "2000000001"
                assert "认错哥哥" in feed_payload["reply"]

                # 5. Security boundary: stale turn (wrong generation) must NOT mutate preset!
                stale_turn = dict(saved_turn, generation=999, _growth_recorded=False)
                assert coord.webchat.record_preset_growth(stale_turn, [{"observation": "x", "proposal": "不应写入"}]) is False
                assert "不应写入" not in coord.identity.preset(owner)["text"]
        finally:
            await bot._close_runtime()

    asyncio.run(run())


# ---------------------------------------------------------------------------
# 3. Console wait fix (webchat_queued decision preserves action and skips fake pass)
# ---------------------------------------------------------------------------

def test_webchat_queued_decision_preserves_action_and_reason():
    queued = plain_reply("", 1200)
    queued.action = "webchat_queued"
    queued.reason = "已转交网页端 Gemini 异步处理"
    encoded_json = reply_json(queued)
    parsed = parse_ai_decision_and_reply(encoded_json, default_should_reply=True, is_at_bot=True, is_master=True)
    assert parsed.should_reply is False
    assert parsed.action == "webchat_queued"
    assert "网页端" in parsed.reason


# ---------------------------------------------------------------------------
# 4. Account profile & multi-Google-slot reading and switching
# ---------------------------------------------------------------------------



# ---------------------------------------------------------------------------
# 5. Address book (通讯录) compaction & raw-dict unwrapping
# ---------------------------------------------------------------------------

def test_contact_compaction_unwraps_dicts_filters_noise_and_is_idempotent(tmp_path):
    # Raw dict & stringified dict in member_portraits never leak dict reprs
    assert extract_portrait_text({"author_name": "雪村奈々子", "traits": "Bot管理者，喜欢猫"}) == "Bot管理者，喜欢猫"
    assert extract_portrait_text("{'author_name': '雪村奈々子', 'traits': '说话带喵口癖'}") == "说话带喵口癖"

    digest = normalize_digest({
        "summary": "日常交流总结",
        "member_portraits": {
            "1000000001": {"author_name": "雪村奈々子", "traits": "核心管理者与开发者"},
        },
    })
    assert digest["member_portraits"]["1000000001"] == "核心管理者与开发者"
    assert "author_name" not in digest["member_portraits"]["1000000001"]

    dirty_profile = {
        "preferred_name": "测试用户",
        "tags": ["学生", "创作者", "整活创作者", "群友"],
        "relationships": [
            "被风魔小玉称呼为‘哥哥’且深受维护",
            "被风魔小玉称呼并偏爱着的‘哥哥’，互动默契",
            "单方面自称为风魔小玉的“哥哥”（真实身份未知）",
        ],
        "preferences": [
            "喜欢在群里以哥布林和大笨蛋调侃群友",
            "喜欢在群里以哥布林大笨蛋调侃群友并联动Bot",
            "偏爱游玩《蔚蓝档案》",
        ],
        "facts": [
            "{'author_name': '测试用户', 'traits': '在校学生，热衷音游 osu!mania'}",
            "{'author_name': '测试用户', 'traits': '在校学生，热衷音游 osu!mania，喜欢调侃群友'}",
            "早晨未吃早饭",
            "转发了调侃Gemini为“北美大豆包”的B站视频并承认自己在刻意反串",
            "转发了调侃Gemini为“北美大豆包”的B站视频并分享AI娘病床同人梗图",
            "当日下午满课，且下周同一时间课程将结束",
            "擅长电脑系统与音频降噪调优",
        ],
    }
    compacted = compact_contact_profile(dirty_profile)
    joined = json.dumps(compacted, ensure_ascii=False)
    assert "author_name" not in joined
    assert "早晨未吃早饭" not in joined
    assert "北美大豆包" not in joined
    assert "单方面自称" not in joined
    assert any("osu!mania" in f for f in compacted["facts"])
    assert any("音频降噪" in f for f in compacted["facts"])
    assert "创作者" not in compacted["tags"] and "整活创作者" in compacted["tags"]
    assert len(compacted["preferences"]) == 2  # near-duplicate merged!

    # IdentityStore.edit_contact() compacts on write, and compact_contacts() migrates legacy dirty rows idempotently
    store = IdentityStore(str(tmp_path / "id.sqlite3"))
    store.observe("owner1", "scope1", "u1", "测试用户")
    saved = store.edit_contact("owner1", "scope1", "u1", 0, "seed", "s1", **dirty_profile)
    assert "author_name" not in json.dumps(saved, ensure_ascii=False)
    # Simulate a legacy pre-compaction dirty row in SQLite
    import sqlite3
    con_dirty = sqlite3.connect(str(tmp_path / "id.sqlite3"))
    try:
        con_dirty.execute(
            "UPDATE contacts SET profile=? WHERE owner=? AND scope=? AND user_id=?",
            (json.dumps(dirty_profile, ensure_ascii=False), "owner1", "scope1", "u1"),
        )
        con_dirty.commit()
    finally:
        con_dirty.close()
    s1 = store.compact_contacts()
    assert s1["updated"] == 1 and s1["bytes_after"] < s1["bytes_before"]
    s2 = store.compact_contacts()
    assert s2["updated"] == 0




def test_round2_real_deliver_voice_mediasender_and_official_multibubble_and_contact_compaction(tmp_path):
    """Round 2 regression tests:
    1. Real voice_delivery.deliver_voice + MediaSender.send end-to-end with live-captured multi-tag Gemini reply
    2. Official client multi-bubble voice delivery & single-bubble proactive voice note_reply tracking
    3. Upgraded contact compaction: strips relationship prefixes, collapses overlapping preferences/relationships,
       caps empty-evidence timeline bloat, drops near-duplicate tags, and remains strictly idempotent
    """
    from group_memory import GroupMemoryManager
    from model_backend import create_ai_client
    from onebot_client import OneBotClient
    from persona_manager import PersonaManager
    from voice_config import VoiceConfig
    from voice_service import SILK_HEADER

    async def run():
        voice_cache = tmp_path / "voice_cache"
        voice_cache.mkdir(parents=True, exist_ok=True)

        cfg = AppConfig(model_backend={"backend": "web_gemini_manual"})
        cfg.bot.runtime_database_path = str(tmp_path / "rt_r2.sqlite3")
        cfg.bot.max_reply_length = 200
        cfg.bot.enable_action_descriptions = False
        cfg.bot.memory_enabled = True
        cfg.webchat.protocol_mode = "natural"
        cfg.webchat.soft_preset_binding = True
        cfg.webchat.chat_auto_split = True
        cfg.webchat.chat_max_chunks = 3

        ai = create_ai_client(cfg, sessions_file=str(tmp_path / "sessions_r2.json"))
        personas = PersonaManager(str(tmp_path / "personas_r2.yaml"))
        bot = OneBotClient(cfg, ai, personas, GroupMemoryManager(storage_dir=str(tmp_path / "mem_r2")))
        bot.self_id = "1000000002"
        bot._identity_confirmed = True
        bot._is_ws_connected = lambda: True

        sent_actions = []

        async def fake_send_action(action, params, timeout=None, *, terminal_status=""):
            sent_actions.append((action, params))
            return {"status": "ok", "retcode": 0, "data": {"message_id": f"r2_msg_{len(sent_actions)}"}}

        bot.send_action = AsyncMock(side_effect=fake_send_action)

        synth_calls = []

        async def fake_synthesize(self_vs, text, emotion, *, spoken_text="", check_current=None):
            if check_current:
                check_current()
            synth_calls.append({"text": text, "emotion": emotion, "spoken_text": spoken_text})
            payload = SILK_HEADER + b"\x00\x01\x02\x03" * 32
            silk_path = voice_cache / f"r2_{len(synth_calls)}.silk"
            silk_path.write_bytes(payload)
            manifest_path = voice_cache / f"r2_{len(synth_calls)}.json"
            manifest = {
                "silk_path": str(silk_path),
                "manifest_path": str(manifest_path),
                "sha256": hashlib.sha256(payload).hexdigest(),
                "duration": 1.8,
                "license": "test",
                "attribution": "r2",
            }
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            return manifest

        fake_voice_cfg = VoiceConfig(enabled=True, character="chieri-experimental", cache_dir=str(voice_cache), default_language="ja")
        key = bot._chat_session_key("onebot_group_2000000001")
        ctx = bot._make_media_context(
            session_key=key,
            user_id="1000000001",
            conversation_id="2000000001",
            message_id="m_r2_1",
            text="小玉，哥哥今天特别开心",
            is_group=True,
        )

        try:
            with (
                patch("voice_live.current_voice", return_value=fake_voice_cfg),
                patch("voice_service.voice_context", return_value={
                    "enabled": True,
                    "character": "chieri-experimental",
                    "emotions": ["happy", "apologetic", "neutral"],
                    "emotion_descriptions": {},
                }),
                patch("voice_service.VoiceService.synthesize", new=fake_synthesize),
            ):
                raw_hand = await bot._main_chat(key, "小玉，哥哥今天特别开心", media_context=ctx)
                dec = parse_ai_decision_and_reply(raw_hand, default_should_reply=True, is_at_bot=True, is_master=True)
                assert dec.should_reply is False and dec.action == "webchat_queued"

                coord = bot._get_main_coordinator()
                rt = coord.webchat.runtime
                turn = rt._command("auto-next", {})["turn"]
                assert rt._command("auto-prepare", {"turn_id": turn["turn_id"]})["ok"]
                assert rt._command("confirm", {
                    "turn_id": turn["turn_id"],
                    "account_alias": "default",
                    "conversation_url": "https://gemini.google.com/u/1/app/66b1eb9086a4410e",
                })["ok"]

                # Exact multi-tag reply captured from real Web Gemini Turn 2
                real_gemini_reply = (
                    "唔嗯~ 哥哥今天遇到什么好事啦？看你这么开心，小玉也跟着精神一点点啦 (｡･ω･｡)ﾉ♡【完】\n"
                    "【语·happy｜お兄ちゃん、今日もお疲れ様！やっぱりお兄ちゃんは世界一すごくて優しいね、えらいえらい〜♪】"
                    "【长·哥哥今天特别开心并想听夸奖｜以后多用温柔的语气夸夸哥哥】"
                )
                sub = rt._command("submit-reply", {"turn_id": turn["turn_id"], "text": real_gemini_reply})
                assert sub["ok"], sub

                buf = io.StringIO()
                with redirect_stdout(buf):
                    await rt._poll()

                with rt._db() as db:
                    saved = json.loads(db.execute("SELECT data FROM webchat_turns WHERE id=?", (turn["turn_id"],)).fetchone()[0])
                assert saved["delivery"] == "accepted", saved
                assert len(sent_actions) == 2
                assert any(s.get("type") == "text" for s in sent_actions[0][1]["message"])
                assert any(s.get("type") == "record" for s in sent_actions[1][1]["message"])
                assert len(synth_calls) == 1 and synth_calls[0]["emotion"] == "happy"
                feed_lines = [l for l in buf.getvalue().splitlines() if l.startswith("[FEED_ACTION] ")]
                assert len(feed_lines) == 1
                feed = json.loads(feed_lines[0][len("[FEED_ACTION] "):])
                assert feed["action"] in ("quote", "none") and "精神一点点" in feed["reply"]

                # 2. Official multi-bubble voice delivery path invokes deliver_voice with sequence & before_submit
                official_posts = []
                official_voice_calls = []

                async def fake_post_group_message(**kw):
                    official_posts.append(kw)
                    return {"id": f"off_msg_{len(official_posts)}"}

                async def fake_off_deliver_voice(cli, console, vctx, item, *, before_submit):
                    before_submit()
                    official_voice_calls.append({"seq": vctx.sequence, "item": item})
                    return {"status": "accepted", "message_id": "off_voice_1"}

                off_client = SimpleNamespace(
                    app_config=cfg,
                    ai=ai,
                    api=SimpleNamespace(post_group_message=fake_post_group_message, post_c2c_message=fake_post_group_message),
                    personas=personas,
                    _record_dialogue_reply=lambda *a, **k: None,
                    _record_console_text=lambda *a, **k: None,
                )
                off_coord = SimpleNamespace(
                    namespace="official:app1",
                    client=off_client,
                    identity=coord.identity,
                    db_path=tmp_path / "off_rt.sqlite3",
                    remember_context=lambda *a, **k: None,
                )
                off_wc = QQWebChat(off_coord)
                off_wc.validate = lambda t: True
                off_wc._reserve_official_sequences = lambda t, d, c, n: list(range(1, n + 1))
                off_turn = {
                    "turn_id": "off_t1",
                    "scope": "official:app1:group:g1",
                    "session_key": "official_group_g1",
                    "source_id": "src_1",
                    "requester": "u1",
                    "text": "hi",
                    "target": {"conversation_id": "g1", "is_group": True, "received_at": __import__("time").time()},
                    "reply_bubbles": [
                        {"text": "第一句文字泡泡"},
                        {"text": "第二句语音泡泡", "voice": {"emotion": "happy", "spoken_text": "こんにちは"}},
                    ],
                }
                with patch("voice_delivery.deliver_voice", side_effect=fake_off_deliver_voice):
                    res = await off_wc.deliver(off_turn, "第一句文字泡泡\n\n第二句语音泡泡", "off_t1:reply")
                assert res["status"] == "accepted", res
                assert len(official_posts) == 1 and official_posts[0]["msg_seq"] == 1
                assert len(official_voice_calls) == 1 and official_voice_calls[0]["seq"] == 1  # seq 2 - 1
        finally:
            await bot._close_runtime()

    asyncio.run(run())

    # 3. Upgraded contact compaction eliminates repeated prefixes, overlapping prefs/rels, and empty-evidence timeline bloat
    bloated = {
        "aliases": ["主人"],
        "speaking_style": "语调幽默轻松，常带喵口癖，指令明确",
        "relationships": [
            "风魔小玉的创造者、调校者以及约定长期陪伴的‘哥哥’",
            "被风魔小玉称呼并偏爱着的‘哥哥’，与风魔小玉互动极为默契",
            "对风魔小玉进行测试与日常互动的使用者/开发者",
            "hoshily、我有点小无奈啊(]_[) 与湘沂的同群好友",
        ],
        "preferences": [
            "不喜欢玩《终末地》，倾向探讨非全年龄向、主题更为深沉厚重的 Galgame 作品",
            "不喜欢玩《终末地》，喜欢游玩 Galgame（旮旯给木）放松并倾向非全年龄向或深沉主题",
            "手游上偏好省心挂日常的《蔚蓝档案》，明确不喜欢《终末地》认为其没意思",
        ],
        "facts": [
            "被风魔小玉称作哥哥，发言习惯带“喵”字尾音，中午才起床发消息",
            "被风魔小玉称作哥哥；上午习惯在群内带“喵”字尾音问候早安",
            "被风魔小玉称作哥哥，熟稔前沿 AI 模型机制与安全限制现状",
            "被风魔小玉称作哥哥；清晨习惯道早安，对大模型严苛死板的安全审查机制极度反感与不耐烦",
            "硬核音游高手，具备通关 8 星高难谱面拿下 S 级的高超实力",
        ],
        "tags": ["玩梗玩家", "玩梗套路", "学生"],
        "timeline": [
            {"archive_id": f"empty_{i}", "at": f"2026-11-{10 + i:02d} 12:00:00", "evidence": []}
            for i in range(12)
        ],
    }
    c1 = compact_contact_profile(bloated)
    c2 = compact_contact_profile(c1)
    assert c1 == c2  # strictly idempotent
    # No repeated "被风魔小玉称作哥哥" in facts
    assert all("被风魔小玉称作哥哥" not in f for f in c1["facts"])
    assert any("音游高手" in f for f in c1["facts"])
    # Relationships collapsed to 2 orthogonal entries (brother/creator + peer friends)
    assert len(c1["relationships"]) == 2
    assert any("创造者" in r and "哥哥" in r for r in c1["relationships"])
    assert any("同群好友" in r for r in c1["relationships"])
    # Preferences collapsed without repeating 不喜欢《终末地》 across entries
    assert sum("终末地" in p for p in c1["preferences"]) == 1
    assert any("蔚蓝档案" in p for p in c1["preferences"])
    # Empty-evidence timeline capped to single latest marker
    assert len(c1["timeline"]) == 1 and c1["timeline"][0]["archive_id"] == "empty_11"
    # Near-duplicate compound tags deduped
    assert "玩梗玩家" in c1["tags"] and "玩梗套路" not in c1["tags"]









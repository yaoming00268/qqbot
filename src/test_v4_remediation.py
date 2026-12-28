"""Comprehensive unit tests for v1-v4 remediation, continuous [speed:N] transitions,
memory archiver JSON extraction, web->subagent dispatch, and modular plugin Studio GUI."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
import wave
from array import array

SRC = Path(__file__).resolve().parent


class TestV4Remediation(unittest.TestCase):
    def test_continuous_speed_tags_and_smooth_transition_ramp(self):
        from voice_text import VoiceError, inline_prosody, prepare_chunks

        cfg = SimpleNamespace(
            default_language="zh",
            max_text_chars=500,
            chunk_chars=80,
            dictionary={},
            pause_ms=150,
            speed=1.0,
            crossfade_ms=12,
        )
        text = "[speed:1.3]今天天气真好我们快点出发吧[speed:0.8]不过路上慢慢走也可以呀[speed:]好不好"
        chunks = prepare_chunks(text, cfg, default_emotion="happy")
        speeds = [c.speed for c in chunks]
        # Verify continuous speeds and automatic transition ramp between 1.3 and 0.8 (midpoint 1.05)
        self.assertIn(1.3, speeds)
        self.assertIn(1.05, speeds)
        self.assertIn(0.8, speeds)
        self.assertIn(1.0, speeds)
        self.assertTrue(any(c.boundary == "speed-transition" for c in chunks))
        self.assertTrue(any(c.transition_ms >= 20 for c in chunks))

        # Invalid speed values must be rejected with VOICE_PROSODY_INVALID
        for bad in ("[speed:abc]你好", "[speed:3.5]你好", "[speed:0.2]你好"):
            with self.assertRaises(VoiceError) as ctx:
                inline_prosody(bad)
            self.assertEqual(ctx.exception.code, "VOICE_PROSODY_INVALID")

    def test_punctuation_orphan_folded_and_single_lang_tags_allowed(self):
        from voice_text import _KANA, language_spans, prepare_chunks

        cfg_ja = SimpleNamespace(
            default_language="ja",
            max_text_chars=500,
            chunk_chars=80,
            dictionary={},
            pause_ms=150,
            speed=1.0,
            crossfade_ms=12,
        )
        text = "[fast]ちょっと、おにいちゃんったら[/fast]いきなりなにいってるのよ、ばか！……[slow]わたしも、おにいちゃんのこと[/slow][stretch]だいすき[/stretch]にきまってるでしょ、へんっ！"
        chunks = prepare_chunks(text, cfg_ja, default_emotion="neutral")
        self.assertGreaterEqual(len(chunks), 4)
        for chunk in chunks:
            self.assertTrue(_KANA.search(chunk.text), f"Orphan chunk without kana: {chunk.text!r}")

        spans = language_spans("えっ、ほんと！？[en]OK![/en]", "ja")
        self.assertEqual(spans, [("ja", "えっ、ほんと！？"), ("en", "OK!")])

    def test_memory_archive_json_code_card_extraction_and_prompt(self):
        from webchat_integration import QQWebChat
        from web_gemini_agent.skill_builder import format_memory_archive_prompt

        card = 'JSON\n{\n  "summary": "群友在早八前向机器人道早安",\n  "key_topics": ["早八日常"]\n}'
        extracted = json.loads(QQWebChat._extract_archive_json(card))
        self.assertEqual(extracted["summary"], "群友在早八前向机器人道早安")
        self.assertEqual(extracted["key_topics"], ["早八日常"])

        prompt = format_memory_archive_prompt('{"previous":{},"records":[]}')
        self.assertIn("Canvas", prompt)
        self.assertIn("代码块", prompt)

    def test_skill_builder_uses_speed_number_tags(self):
        from web_gemini_agent.skill_builder import build_web_protocol_skill, build_startup_skill_reminder

        skill = build_web_protocol_skill(voice_language="ja")
        self.assertIn("[speed:1.15]", skill["instructions"])
        self.assertIn("[speed:]", skill["instructions"])
        rem = build_startup_skill_reminder(SimpleNamespace(protocol_mode="natural"), voice_language="ja")
        self.assertIn("[speed:数字]", rem)

    def test_rust_pcm_module_and_python_cosine_crossfade(self):
        source_root = Path(os.environ.get("QQBOT_TEST_SOURCE_ROOT") or SRC)
        pcm_rs = (source_root / "rust_cli" / "src" / "pcm.rs").read_text(encoding="utf-8")
        self.assertIn("run_pcm_join", pcm_rs)
        self.assertIn("phase.cos()", pcm_rs)

        from voice_synthesis import join_chunks

        with tempfile.TemporaryDirectory() as td:
            tdp = Path(td)
            for idx, val in enumerate((1000, -1000)):
                with wave.open(str(tdp / f"chunk-{idx:03}.wav"), "wb") as w:
                    w.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
                    w.writeframes(array("h", [val] * 2400).tobytes())
            chunks = [
                SimpleNamespace(pause_before_ms=0, transition_ms=0),
                SimpleNamespace(pause_before_ms=0, transition_ms=30),
            ]
            cfg = SimpleNamespace(crossfade_ms=10, max_duration_seconds=30.0)
            out_wav, dur = join_chunks(chunks, tdp, cfg)
            self.assertTrue(out_wav.is_file())
            self.assertAlmostEqual(dur, (4800 - 720) / 24000, places=5)


if __name__ == "__main__":
    unittest.main()

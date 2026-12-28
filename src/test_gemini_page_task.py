"""Tests for Gemini Web conversational prompts, text/search tasks, and embedded text tasks via `gemini-web-mcp`."""
from __future__ import annotations

from pathlib import Path
import tempfile
import types
import unittest
from unittest.mock import patch

from config import AppConfig, MediaConfig
from gemini_page_prompt import build_conversational_prompt
from media_jobs import MediaService
from media_models import MessageEnvelope
from skills.base import SkillContext
from skills.gemini_web import GeminiWebTaskSkill, run_embedded_text_task


class _FakeBridge:
    def __init__(self, response):
        self._response = response
        self.calls = []
        self.closed = False

    async def submit_subtask(self, prompt, **kwargs):
        self.calls.append((prompt, kwargs))
        if isinstance(self._response, BaseException):
            raise self._response
        return self._response

    async def aclose(self):
        self.closed = True


class TestGeminiPagePrompt(unittest.TestCase):
    def test_prompt_builders_cover_image_video_search_and_files(self):
        img = build_conversational_prompt("画猫", image_task=True, count=2, size="1024x1024", has_files=True)
        self.assertIn("2 张独立的图片", img)
        self.assertIn("1024x1024", img)
        self.assertIn("原图为准", img)

        vid = build_conversational_prompt("让风吹动头发", video_task=True, has_files=True)
        self.assertIn("生成一段视频", vid)
        self.assertIn("原图里的主体", vid)

        search = build_conversational_prompt("查询天气", requires_network=True, has_files=True)
        self.assertIn("来源链接", search)
        self.assertIn("附件", search)


class TestGeminiWebTextAndSearchTasksMCP(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = AppConfig.model_validate({
            "media": MediaConfig(
                enabled=True,
                cache_dir=str(self.root / "cache"),
                database_path=str(self.root / "media.sqlite3"),
            ).model_dump()
        })
        self.service = MediaService(self.cfg.media)

    def tearDown(self):
        self._tmp.cleanup()

    def _make_context(self, msg_id: str = "txt-1") -> SkillContext:
        async def send_text(_text, **_kw):
            return "ok"

        env = MessageEnvelope(
            transport="onebot",
            account_id="1000000002",
            conversation_id="10001",
            sender_id="20002",
            message_id=msg_id,
            text="帮我调研一下",
            send_text=send_text,
            is_group=True,
        )
        ctx = SkillContext(
            session_key="group:10001",
            conversation_id="10001",
            user_id="20002",
            is_group=True,
            media_context=env,
            media_service=self.service,
        )
        ctx.app_config = self.cfg
        return ctx

    async def test_web_search_text_task_routes_via_gemini_web_mcp(self):
        txt_file = self.root / "doc.txt"
        txt_file.write_text("附带参考文档内容", encoding="utf-8")
        bridge = _FakeBridge({
            "ok": True,
            "data": {"state": "completed", "latest_response": "检索结果：一切正常。"},
        })
        with patch("providers.gemini_web_worker.GeminiWebWorkerBridge", return_value=bridge):
            res = await GeminiWebTaskSkill().execute(
                {
                    "task": "总结参考文档并核实最新进展",
                    "_requires_network": True,
                    "_input_files": [{"local_path": str(txt_file)}],
                    "_defer_delivery": True,
                },
                self._make_context("txt-search"),
            )
        self.assertTrue(res.success, res.message)
        self.assertTrue(bridge.closed)
        prompt, kwargs = bridge.calls[0]
        self.assertIn("总结参考文档", prompt)
        self.assertEqual(len(kwargs["attachments"]), 1)
        self.assertIsNone(kwargs["images"])

    async def test_embedded_text_task_falls_back_to_gemini_web_mcp_when_no_webchat(self):
        note = self.root / "notes.md"
        note.write_text("# 标题\n正文内容", encoding="utf-8")

        class _Broker:
            def record(self, _rid):
                return {"state": "running"}

        class _Ctx:
            scope = "group:10001"
            def check_current(self):
                return None

        ai = types.SimpleNamespace(get_session=lambda _k: types.SimpleNamespace(generation=1))
        console = types.SimpleNamespace(
            webchat=None,
            broker=_Broker(),
            client=types.SimpleNamespace(ai=ai, app_config=self.cfg),
        )
        bridge = _FakeBridge({
            "ok": True,
            "data": {"state": "completed", "latest_response": "整理后的要点摘要。"},
        })
        with patch("providers.gemini_web_worker.GeminiWebWorkerBridge", return_value=bridge), \
             patch("runtime_control.generation_is_current", return_value=True):
            res = await run_embedded_text_task(
                console,
                {"id": "req-123456789012", "kind": "search", "task": "提炼要点"},
                _Ctx(),
                {"scope": "group:10001", "session_key": "group:10001", "generation": 1},
                [{"local_path": str(note)}],
            )
        self.assertTrue(res.success, res.message)
        self.assertEqual(res.data["answer"], "整理后的要点摘要。")
        self.assertTrue(bridge.closed)

    async def test_embedded_text_task_reports_login_required(self):
        class _Broker:
            def record(self, _rid):
                return {"state": "running"}

        class _Ctx:
            scope = "group:10001"
            def check_current(self):
                return None

        console = types.SimpleNamespace(
            webchat=None,
            broker=_Broker(),
            client=types.SimpleNamespace(ai=None, app_config=self.cfg),
        )
        bridge = _FakeBridge({
            "ok": True,
            "data": {"state": "login_required", "latest_response": ""},
        })
        with patch("providers.gemini_web_worker.GeminiWebWorkerBridge", return_value=bridge), \
             patch("runtime_control.generation_is_current", return_value=True):
            res = await run_embedded_text_task(
                console,
                {"id": "req-login", "kind": "task", "task": "写一段摘要"},
                _Ctx(),
                {"scope": "group:10001", "session_key": "group:10001", "generation": 1},
                [],
            )
        self.assertFalse(res.success)
        self.assertIn("/worker login", res.message)


if __name__ == "__main__":
    unittest.main()

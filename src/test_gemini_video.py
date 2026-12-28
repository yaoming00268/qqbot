"""Tests for Gemini Web (`gemini-web-mcp`) video generation workflow."""
from __future__ import annotations

from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from PIL import Image

from config import AppConfig, MediaConfig
from media_jobs import MediaService
from media_models import MessageEnvelope
from skills.base import SkillContext
from skills.video_generation import GenerateVideoSkill


def _write_dummy_mp4(path: Path, size: int = 2048) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    # Minimal valid ftyp box header so file is non-empty and identifiable.
    header = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom"
    path.write_bytes(header + b"\x00" * max(0, size - len(header)))
    return path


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


class TestGeminiWebVideoGenerationMCP(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = AppConfig.model_validate({
            "media": MediaConfig(
                enabled=True,
                video_enabled=True,
                video_generation_enabled=True,
                video_generation_provider="gemini_web",
                max_video_mb=5,
                cache_dir=str(self.root / "cache"),
                database_path=str(self.root / "media.sqlite3"),
            ).model_dump()
        })
        self.service = MediaService(self.cfg.media)
        self.sent_videos = []

    def tearDown(self):
        self._tmp.cleanup()

    def _make_context(self, msg_id: str = "vid-1") -> SkillContext:
        async def send_text(_text, **_kw):
            return "ok"

        async def send_action(action, params, **_kw):
            if action in ("send_group_msg", "send_private_msg"):
                msg = params.get("message") or []
                for seg in (msg if isinstance(msg, list) else []):
                    if isinstance(seg, dict) and seg.get("type") == "video":
                        self.sent_videos.append(seg.get("data", {}).get("file", ""))
            return {"status": "ok", "data": {"message_id": 1}}

        env = MessageEnvelope(
            transport="onebot",
            account_id="1000000002",
            conversation_id="10001",
            sender_id="20002",
            message_id=msg_id,
            text="生成一段猫咪视频",
            send_text=send_text,
            is_group=True,
            send_action=send_action,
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

    async def test_video_generation_via_gemini_web_mcp_succeeds(self):
        vid = _write_dummy_mp4(self.root / "out" / "clip.mp4")
        bridge = _FakeBridge({
            "ok": True,
            "data": {"state": "completed", "latest_response": "视频已生成。", "media_paths": [str(vid)]},
        })
        # Bypass ffprobe in unit test via accept_artifact stub
        async def fake_accept(asset, _directory):
            return asset

        with patch("providers.gemini_web_worker.GeminiWebWorkerBridge", return_value=bridge), \
             patch.object(self.service.processor, "accept_artifact", side_effect=fake_accept):
            res = await GenerateVideoSkill().execute(
                {"prompt": "海边日落慢镜头", "provider": "gemini_web", "_defer_delivery": False},
                self._make_context("vid-ok"),
            )
        self.assertTrue(res.success, res.message)
        self.assertTrue(bridge.closed)
        self.assertEqual(len(bridge.calls), 1)
        prompt, kwargs = bridge.calls[0]
        self.assertIn("海边日落慢镜头", prompt)
        self.assertEqual(len(self.sent_videos), 1)

    async def test_video_generation_with_reference_image(self):
        ref = self.root / "in" / "frame.png"
        ref.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (32, 32), (10, 20, 30)).save(ref, format="PNG")
        vid = _write_dummy_mp4(self.root / "out" / "anim.mp4")
        bridge = _FakeBridge({
            "ok": True,
            "data": {"state": "completed", "latest_response": "", "artifacts": [{"local_path": str(vid)}]},
        })
        async def fake_accept(asset, _directory):
            return asset

        with patch("providers.gemini_web_worker.GeminiWebWorkerBridge", return_value=bridge), \
             patch.object(self.service.processor, "accept_artifact", side_effect=fake_accept):
            res = await GenerateVideoSkill().execute(
                {"prompt": "让画面微微飘动", "_input_files": [{"local_path": str(ref)}], "_defer_delivery": True},
                self._make_context("vid-ref"),
            )
        self.assertTrue(res.success, res.message)
        _, kwargs = bridge.calls[0]
        self.assertEqual(len(kwargs["images"]), 1)

    async def test_video_generation_missing_video_output_fails_cleanly(self):
        bridge = _FakeBridge({
            "ok": True,
            "data": {"state": "completed", "latest_response": "仅文字回复", "media_paths": []},
        })
        with patch("providers.gemini_web_worker.GeminiWebWorkerBridge", return_value=bridge):
            res = await GenerateVideoSkill().execute(
                {"prompt": "生成一段太空漫步视频"},
                self._make_context("vid-empty"),
            )
        self.assertFalse(res.success)
        self.assertIn("没有返回生成视频", res.message)

    async def test_video_generation_disabled_short_circuits(self):
        self.service.config.video_generation_enabled = False
        res = await GenerateVideoSkill().execute({"prompt": "测试"}, self._make_context("vid-off"))
        self.assertFalse(res.success)
        self.assertIn("已关闭", res.message)


if __name__ == "__main__":
    unittest.main()

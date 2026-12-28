"""Tests for unified Gemini Web (`gemini-web-mcp`) configuration, routing, and image generation."""
from __future__ import annotations

import asyncio
import logging
from pathlib import Path
import tempfile
import unittest
from unittest.mock import AsyncMock, patch

from PIL import Image

from config import AppConfig, GeminiWebConfig, MediaConfig
from media_jobs import MediaService
from media_models import MessageEnvelope
from model_backend import create_ai_client
from providers.gemini_web_worker import GeminiWebWorkerClient
from skills.base import SkillContext
from skills.gemini_web import GeminiWebTaskSkill, error_diagnostics, public_error
from skills.image_generation import GenerateImageSkill


def _write_png(path: Path, color=(20, 140, 220)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    Image.new("RGB", (32, 32), color).save(path, format="PNG")
    return path


class _FakeBridge:
    def __init__(self, responses):
        self._responses = list(responses)
        self.calls = []
        self.closed = False

    async def submit_subtask(self, prompt, **kwargs):
        self.calls.append((prompt, kwargs))
        item = self._responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

    async def aclose(self):
        self.closed = True


class TestGeminiWebConfigMigration(unittest.TestCase):
    def test_legacy_transport_and_fields_coerce_to_mcp_with_warning(self):
        with self.assertLogs("Config", level=logging.WARNING) as cm:
            cfg = GeminiWebConfig.model_validate({
                "transport": "cookie",
                "cookie_file": "data/gemini_web/cookies.json",
                "page_profile_dir": "data/gemini_web/page-profile",
                "browser": "chrome",
                "model": "pro",
                "timeout_seconds": 300,
            })
        self.assertEqual(cfg.transport, "mcp")
        self.assertEqual(cfg.model, "pro")
        self.assertEqual(cfg.timeout_seconds, 300)
        joined = "\n".join(cm.output)
        self.assertIn("已废弃", joined)
        self.assertIn("gemini-web-mcp", joined)

    def test_legacy_browser_transport_coerces_to_mcp(self):
        with self.assertLogs("Config", level=logging.WARNING):
            cfg = GeminiWebConfig.model_validate({"transport": "browser"})
        self.assertEqual(cfg.transport, "mcp")

    def test_legacy_web_gemini_dom_backend_migrates_to_gemini_web_worker(self):
        with tempfile.TemporaryDirectory() as tmp:
            with self.assertLogs("Config", level=logging.WARNING):
                app_cfg = AppConfig.model_validate({
                    "model_backend": {
                        "backend": "web_gemini_dom",
                        "agent_backend": "web_gemini_dom",
                    }
                })
            self.assertEqual(app_cfg.model_backend.backend, "gemini_web_worker")
            self.assertEqual(app_cfg.model_backend.agent_backend, "gemini_web_worker")
            client = create_ai_client(app_cfg, sessions_file=str(Path(tmp) / "sessions.json"))
            self.assertIsInstance(client, GeminiWebWorkerClient)

    def test_error_diagnostics_strips_sensitive_payloads(self):
        err = TimeoutError("secret_token=abc123 https://internal.invalid")
        diag = error_diagnostics(err, "generation")
        self.assertEqual(diag["stage"], "generation")
        self.assertIn("TimeoutError", diag["error_types"])
        msg = public_error(err, stage="generation", media_kind="image")
        self.assertIn("超时", msg)
        self.assertNotIn("secret_token", msg)
        self.assertNotIn("internal.invalid", msg)


class TestGeminiWebImageGenerationMCP(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.cfg = AppConfig.model_validate({
            "media": MediaConfig(
                enabled=True,
                image_enabled=True,
                image_generation_enabled=True,
                image_generation_provider="gemini_web",
                cache_dir=str(self.root / "cache"),
                database_path=str(self.root / "media.sqlite3"),
            ).model_dump()
        })
        self.service = MediaService(self.cfg.media)
        self.sent_texts = []
        self.sent_images = []

    def tearDown(self):
        self._tmp.cleanup()

    def _make_context(self, msg_id: str = "m1") -> SkillContext:
        async def send_text(text, **_kw):
            self.sent_texts.append(text)
            return "ok"

        async def send_action(action, params, **_kw):
            if action in ("send_group_msg", "send_private_msg"):
                msg = params.get("message") or []
                for seg in (msg if isinstance(msg, list) else []):
                    if isinstance(seg, dict) and seg.get("type") == "image":
                        self.sent_images.append(seg.get("data", {}).get("file", ""))
            return {"status": "ok", "data": {"message_id": 1}}

        env = MessageEnvelope(
            transport="onebot",
            account_id="1000000002",
            conversation_id="10001",
            sender_id="20002",
            message_id=msg_id,
            text="画一只橘猫",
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

    async def test_generate_image_routes_to_gemini_web_mcp_and_delivers_png(self):
        out_img = _write_png(self.root / "worker_out" / "cat.png")
        bridge = _FakeBridge([{
            "ok": True,
            "data": {
                "state": "completed",
                "latest_response": "已生成橘猫图片。",
                "media_paths": [str(out_img)],
            },
        }])
        with patch("providers.gemini_web_worker.GeminiWebWorkerBridge", return_value=bridge):
            res = await GenerateImageSkill().execute(
                {"prompt": "一只打盹的橘猫", "count": 1, "provider": "gemini_web", "_defer_delivery": False},
                self._make_context("img-1"),
            )
        self.assertTrue(res.success, res.message)
        self.assertTrue(bridge.closed)
        self.assertEqual(len(bridge.calls), 1)
        prompt, kwargs = bridge.calls[0]
        self.assertIn("一只打盹的橘猫", prompt)
        self.assertFalse(kwargs["keep_context"])
        self.assertTrue(kwargs["auto_delete_on_collect"])
        self.assertEqual(len(self.sent_images), 1)

    async def test_generate_image_with_reference_image_passes_images_arg(self):
        ref_img = _write_png(self.root / "inputs" / "ref.png", color=(200, 50, 50))
        out_img = _write_png(self.root / "worker_out" / "edited.png", color=(50, 200, 50))
        bridge = _FakeBridge([{
            "ok": True,
            "data": {"state": "completed", "latest_response": "已编辑。", "downloaded_files": [str(out_img)]},
        }])
        with patch("providers.gemini_web_worker.GeminiWebWorkerBridge", return_value=bridge):
            res = await GenerateImageSkill().execute(
                {
                    "prompt": "给猫戴上墨镜",
                    "count": 1,
                    "provider": "gemini_web",
                    "_input_files": [{"local_path": str(ref_img)}],
                    "_defer_delivery": True,
                },
                self._make_context("img-ref"),
            )
        self.assertTrue(res.success, res.message)
        _, kwargs = bridge.calls[0]
        self.assertEqual(len(kwargs["images"]), 1)
        self.assertIsNone(kwargs["attachments"])

    async def test_generate_image_rejects_non_image_reference(self):
        bad_file = self.root / "inputs" / "note.txt"
        bad_file.parent.mkdir(parents=True, exist_ok=True)
        bad_file.write_text("not an image", encoding="utf-8")
        bridge = _FakeBridge([])
        with patch("providers.gemini_web_worker.GeminiWebWorkerBridge", return_value=bridge):
            res = await GenerateImageSkill().execute(
                {
                    "prompt": "画图",
                    "count": 1,
                    "provider": "gemini_web",
                    "_input_files": [{"local_path": str(bad_file)}],
                },
                self._make_context("img-bad-ref"),
            )
        self.assertFalse(res.success)
        self.assertIn("PNG/JPEG/WebP", res.message)
        self.assertEqual(len(bridge.calls), 0)

    async def test_login_required_and_rate_limited_surface_clean_errors(self):
        for state, expected in (
            ("login_required", "/worker login"),
            ("challenge_required", "/worker login"),
            ("rate_limited", "rate_limited"),
        ):
            bridge = _FakeBridge([{"ok": True, "data": {"state": state, "error": "quota"}}])
            with patch("providers.gemini_web_worker.GeminiWebWorkerBridge", return_value=bridge):
                res = await GeminiWebTaskSkill().execute(
                    {"task": "测试任务", "_image_generation": True},
                    self._make_context(f"err-{state}"),
                )
            self.assertFalse(res.success)
            self.assertIn(expected, res.message)
            self.assertTrue(bridge.closed)

    async def test_image_count_mismatch_returns_error(self):
        out_img = _write_png(self.root / "worker_out" / "one.png")
        bridge = _FakeBridge([{
            "ok": True,
            "data": {"state": "completed", "latest_response": "", "media_paths": [str(out_img)]},
        }])
        with patch("providers.gemini_web_worker.GeminiWebWorkerBridge", return_value=bridge):
            res = await GenerateImageSkill().execute(
                {"prompt": "画两张猫", "count": 2, "provider": "gemini_web"},
                self._make_context("img-count-mismatch"),
            )
        self.assertFalse(res.success)
        self.assertIn("数量与请求不一致", res.message)

    async def test_running_state_timeout_and_drive_artifact_image_fallback(self):
        bridge_running = _FakeBridge([{"ok": True, "data": {"state": "running", "conv_id": "c_run"}}])
        with patch("providers.gemini_web_worker.GeminiWebWorkerBridge", return_value=bridge_running):
            res_run = await GeminiWebTaskSkill().execute(
                {"task": "测试超时状态", "_image_generation": True},
                self._make_context("err-running"),
            )
        self.assertFalse(res_run.success)
        self.assertIn("仍在执行中", res_run.message)

        out_img = _write_png(self.root / "drive_out" / "from_drive.png")
        bridge_drive = _FakeBridge([{
            "ok": True,
            "data": {
                "state": "completed",
                "conv_id": "c_drv",
                "drive_artifact": {"local_path": str(out_img)},
            },
        }])
        with patch("providers.gemini_web_worker.GeminiWebWorkerBridge", return_value=bridge_drive):
            res_drv = await GenerateImageSkill().execute(
                {"prompt": "从云盘交付的图片", "count": 1, "provider": "gemini_web", "_defer_delivery": True},
                self._make_context("img-drive-art"),
            )
        self.assertTrue(res_drv.success, res_drv.message)

    async def test_compact_summary_falls_back_to_get_conversation_for_text(self):
        from providers.gemini_web_worker import GeminiWebWorkerBridge
        from gemini_web_worker_config import GeminiWebWorkerConfig

        bridge = GeminiWebWorkerBridge(GeminiWebWorkerConfig())

        async def fake_request(method, path, payload=None, **kwargs):
            if path == "/api/subtasks":
                return {
                    "ok": True,
                    "completed": True,
                    "next_action": "done",
                    "data": {"conv_id": "c_compact", "state": "completed", "artifact_path": None},
                }
            if path == "/api/conversations/c_compact":
                return {
                    "ok": True,
                    "data": {"conv_id": "c_compact", "state": "completed", "latest_response": "完整回复内容"},
                }
            raise AssertionError(f"unexpected {method} {path}")

        bridge.request = fake_request  # type: ignore[method-assign]
        res = await bridge.submit_subtask("测试", wait=True)
        text = await bridge.resolve_output(res["data"])
        self.assertEqual(text, "完整回复内容")
        await bridge.aclose()


if __name__ == "__main__":
    unittest.main()

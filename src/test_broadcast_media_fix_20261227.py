"""Regression tests for Bilibili broadcast media root auth & extensionless received files (2026-12-27)."""
from __future__ import annotations

import hashlib
from pathlib import Path
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import console_files
from broadcast_service import BroadcastService
from console_tools.broker import ConsoleBroker


MP4_BYTES = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"\x00" * 32
JPG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF" + b"\x00" * 32


class BroadcastMediaFixTests(unittest.IsolatedAsyncioTestCase):
    def _make_service(self, tmp_path: Path) -> BroadcastService:
        config_path = tmp_path / "config.yaml"
        config_path.write_text(
            "\n".join(
                [
                    "bilibili:",
                    "  enabled: true",
                    "  database_path: data/broadcast/operations.sqlite3",
                    "  credentials_file: data/broadcast/bilibili-credentials.json",
                    "  media_roots:",
                    "    - data/broadcast/media",
                    "media:",
                    "  cache_dir: data/cache/media",
                ]
            )
            + "\n",
            encoding="utf-8",
        )
        return BroadcastService(config_path)

    def test_video_accepts_broadcast_video_and_cache_cover(self):
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            service = self._make_service(home)
            video = home / "data" / "broadcast" / "media" / "promo.mp4"
            cover = home / "data" / "cache" / "media" / "abc" / "tasks" / "t1" / "cover.jpg"
            video.parent.mkdir(parents=True, exist_ok=True)
            cover.parent.mkdir(parents=True, exist_ok=True)
            video.write_bytes(MP4_BYTES)
            cover.write_bytes(JPG_BYTES)

            body = service.validate_body(
                "video",
                {
                    "title": "Test Promo",
                    "text": "desc",
                    "tags": ["test"],
                    "category_id": 122,
                    "video_path": str(video),
                    "cover_path": str(cover),
                },
            )
            self.assertEqual(body["video_path"], str(video.resolve()))
            self.assertEqual(body["cover_path"], str(cover.resolve()))
            self.assertEqual(body["video_sha256"], hashlib.sha256(MP4_BYTES).hexdigest())
            self.assertEqual(body["cover_sha256"], hashlib.sha256(JPG_BYTES).hexdigest())

    def test_video_accepts_received_cache_mp4_and_cache_cover(self):
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            service = self._make_service(home)
            video = home / "data" / "cache" / "media" / "ns" / "received" / "scope" / "fid" / "gemini-web-mcp-promo-zh.mp4"
            cover = home / "data" / "cache" / "media" / "ns" / "tasks" / "t1" / "gemini_web_mcp_cover.jpg"
            video.parent.mkdir(parents=True, exist_ok=True)
            cover.parent.mkdir(parents=True, exist_ok=True)
            video.write_bytes(MP4_BYTES)
            cover.write_bytes(JPG_BYTES)

            body = service.validate_body(
                "video",
                {
                    "title": "Test Promo",
                    "text": "desc",
                    "tags": ["test"],
                    "category_id": 122,
                    "video_path": str(video),
                    "cover_path": str(cover),
                },
            )
            self.assertEqual(body["video_path"], str(video.resolve()))
            self.assertEqual(body["cover_path"], str(cover.resolve()))

    def test_video_rejects_outside_media_roots_with_clear_error(self):
        import tempfile

        with tempfile.TemporaryDirectory() as td1, tempfile.TemporaryDirectory() as td2:
            home = Path(td1)
            service = self._make_service(home)
            outside_video = Path(td2) / "outside.mp4"
            outside_video.write_bytes(MP4_BYTES)
            cover = home / "data" / "broadcast" / "media" / "cover.jpg"
            cover.parent.mkdir(parents=True, exist_ok=True)
            cover.write_bytes(JPG_BYTES)

            with self.assertRaises(PermissionError) as ctx:
                service.validate_body(
                    "video",
                    {
                        "title": "Test",
                        "text": "desc",
                        "tags": ["test"],
                        "category_id": 122,
                        "video_path": str(outside_video),
                        "cover_path": str(cover),
                    },
                )
            msg = str(ctx.exception)
            self.assertIn("投稿视频", msg)
            self.assertIn("媒体必须位于授权媒体目录中，并为支持的文件类型。", msg)
            self.assertIn("data\\broadcast\\media", msg)

    def test_video_rejects_empty_cover_with_value_error(self):
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            service = self._make_service(home)
            video = home / "data" / "broadcast" / "media" / "promo.mp4"
            video.parent.mkdir(parents=True, exist_ok=True)
            video.write_bytes(MP4_BYTES)

            with self.assertRaises(ValueError) as ctx:
                service.validate_body(
                    "video",
                    {
                        "title": "Test",
                        "text": "desc",
                        "tags": ["test"],
                        "category_id": 122,
                        "video_path": str(video),
                        "cover_path": "",
                    },
                )
            self.assertIn("投稿封面路径不能为空", str(ctx.exception))

    def test_video_rejects_extensionless_file_inside_cache_media(self):
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            service = self._make_service(home)
            video = home / "data" / "cache" / "media" / "received" / "file"
            cover = home / "data" / "broadcast" / "media" / "cover.jpg"
            video.parent.mkdir(parents=True, exist_ok=True)
            cover.parent.mkdir(parents=True, exist_ok=True)
            video.write_bytes(MP4_BYTES)
            cover.write_bytes(JPG_BYTES)

            with self.assertRaises(PermissionError) as ctx:
                service.validate_body(
                    "video",
                    {
                        "title": "Test",
                        "text": "desc",
                        "tags": ["test"],
                        "category_id": 122,
                        "video_path": str(video),
                        "cover_path": str(cover),
                    },
                )
            msg = str(ctx.exception)
            self.assertIn("扩展名不受支持", msg)
            self.assertIn("无后缀", msg)

    def test_status_exposes_media_roots_including_cache_media(self):
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            service = self._make_service(home)
            status = service.status()
            self.assertIn("media_roots", status)
            self.assertIn(str((home / "data" / "cache" / "media").resolve()), status["media_roots"])
            self.assertIn(str((home / "data" / "broadcast" / "media").resolve()), status["media_roots"])

    async def test_receive_qq_file_renames_extensionless_via_sibling_and_magic_bytes(self):
        import json
        import tempfile

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            cache_dir = home / "data" / "cache" / "media"
            ctx_dir = home / "ctx"
            broker = ConsoleBroker(home / "console.sqlite3")
            ns, scope = "onebot:account_1", "onebot:account_1:group:2000000001"

            def issue_token(sc: str, sess: str, conv: str, msg_id: str) -> str:
                p = broker.issue_context(
                    {
                        "namespace": ns,
                        "scope": sc,
                        "session_key": sess,
                        "transport": "onebot",
                        "conversation_id": conv,
                        "is_group": True,
                        "sender_id": "1000000001",
                        "source_message_id": msg_id,
                    },
                    ctx_dir,
                )
                return json.loads(Path(p).read_text(encoding="utf-8"))["token"]

            token = issue_token(scope, "sess", "2000000001", "1001")
            ctx = SimpleNamespace(
                scope=scope,
                transport="onebot",
                is_group=True,
                conversation_id="2000000001",
                check_current=lambda: None,
            )
            media_cfg = SimpleNamespace(cache_dir=str(cache_dir), max_file_mb=50, download_timeout_seconds=30)
            client = SimpleNamespace(_get_media_service=lambda: SimpleNamespace(config=media_cfg))

            # 1) Fresh download with matching-size sibling carrying real filename
            fid_sib, fid_raw = broker.record_files(
                ns,
                scope,
                "1001",
                "1000000001",
                [
                    {"native_id": "n1", "name": "gemini-web-mcp-promo-zh.mp4", "size": len(MP4_BYTES), "busid": 102, "url": ""},
                    {"native_id": "n2", "name": "file", "size": len(MP4_BYTES), "busid": 0, "url": "https://example.com/file"},
                ],
            )

            async def fake_download(url, target: Path, **kwargs):
                target.write_bytes(MP4_BYTES)

            with patch.object(console_files, "download_url", side_effect=fake_download), \
                 patch.object(console_files, "public_url", side_effect=lambda u: u):
                # Disable get_group_file_url call by clearing native_id or stubbing send_action
                async def fake_action(action, params):
                    return {"data": {"url": "https://example.com/file"}}

                client.send_action = fake_action
                res = await console_files.receive_qq_file(client, broker, token, fid_raw, ctx)

            self.assertEqual(res["name"], "gemini-web-mcp-promo-zh.mp4")
            self.assertTrue(res["local_path"].endswith("gemini-web-mcp-promo-zh.mp4"))
            self.assertTrue(Path(res["local_path"]).is_file())
            self.assertNotEqual(fid_sib, fid_raw)

            # 2) Fresh download without sibling falls back to magic-byte .mp4 inference
            solo_scope = "onebot:account_1:group:222222"
            token2 = issue_token(solo_scope, "sess2", "222222", "2002")
            ctx2 = SimpleNamespace(
                scope=solo_scope,
                transport="onebot",
                is_group=True,
                conversation_id="222222",
                check_current=lambda: None,
            )
            (fid_magic,) = broker.record_files(
                ns,
                solo_scope,
                "2002",
                "1000000001",
                [{"native_id": "", "name": "file", "size": len(MP4_BYTES), "busid": 0, "url": "https://example.com/f2"}],
            )
            with patch.object(console_files, "download_url", side_effect=fake_download), \
                 patch.object(console_files, "public_url", side_effect=lambda u: u):
                res2 = await console_files.receive_qq_file(client, broker, token2, fid_magic, ctx2)

            self.assertEqual(res2["name"], "file.mp4")
            self.assertTrue(res2["local_path"].endswith("file.mp4"))
            self.assertTrue(Path(res2["local_path"]).is_file())

            # 3) Cached extensionless file upgrades in-place on cache hit
            solo_scope3 = "onebot:account_1:group:333333"
            token3 = issue_token(solo_scope3, "sess3", "333333", "3003")
            ctx3 = SimpleNamespace(
                scope=solo_scope3,
                transport="onebot",
                is_group=True,
                conversation_id="333333",
                check_current=lambda: None,
            )
            (fid_cached,) = broker.record_files(
                ns,
                solo_scope3,
                "3003",
                "1000000001",
                [{"native_id": "", "name": "file", "size": len(MP4_BYTES), "busid": 0, "url": ""}],
            )
            digest = hashlib.sha256(MP4_BYTES).hexdigest()
            cached_dir = cache_dir.resolve() / "received" / hashlib.sha256(solo_scope3.encode()).hexdigest()[:20] / fid_cached
            cached_dir.mkdir(parents=True, exist_ok=True)
            cached_path = cached_dir / "file"
            cached_path.write_bytes(MP4_BYTES)
            broker.save_received_file(token3, fid_cached, local_path=str(cached_path), sha256=digest)

            res3 = await console_files.receive_qq_file(client, broker, token3, fid_cached, ctx3)
            self.assertEqual(res3["name"], "file.mp4")
            self.assertTrue(res3["local_path"].endswith("file.mp4"))
            self.assertTrue(Path(res3["local_path"]).is_file())
            self.assertFalse(cached_path.exists())

    def _enable_publish(self, home: Path) -> None:
        cfg_path = home / "config.yaml"
        if not cfg_path.exists():
            self._make_service(home)
        txt = cfg_path.read_text(encoding="utf-8")
        txt = txt.replace("  enabled: true\n", "  enabled: true\n  allow_publish: true\n", 1)
        cfg_path.write_text(txt, encoding="utf-8")

    async def test_publish_dynamic_extracts_dyn_id_str_and_marks_accepted(self):
        import tempfile
        from unittest.mock import AsyncMock
        from bilibili_adapter import BilibiliAdapter

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._enable_publish(home)
            adapter = BilibiliAdapter(home / "creds.json")
            adapter.credential = lambda: SimpleNamespace(sessdata="s", bili_jct="j")
            adapter.fresh_credential = AsyncMock(return_value=SimpleNamespace(sessdata="s", bili_jct="j"))

            # Top-level dyn_id_str
            fake_send = AsyncMock(return_value={"dyn_id": 1286523467510841348, "dyn_id_str": "1286523467510841348"})
            with patch("bilibili_api.dynamic.send_dynamic", fake_send):
                res = await adapter.publish_dynamic({"text": "hello world", "images": [], "topic": ""})
            self.assertEqual(res["dynamic_id"], "1286523467510841348")
            self.assertEqual(res["url"], "https://t.bilibili.com/1286523467510841348")

            # Nested data.dyn_id_str
            fake_send_nested = AsyncMock(return_value={"data": {"dyn_id_str": "999"}})
            with patch("bilibili_api.dynamic.send_dynamic", fake_send_nested):
                res_nested = await adapter.publish_dynamic({"text": "hello nested", "images": [], "topic": ""})
            self.assertEqual(res_nested["dynamic_id"], "999")
            self.assertEqual(res_nested["url"], "https://t.bilibili.com/999")

            # Full BroadcastService flow marks receipt accepted and draft published
            service = BroadcastService(home / "config.yaml", adapter=adapter)
            draft = await service.execute("draft", {"broadcast_kind": "dynamic", "text": "post"})
            with patch("bilibili_api.dynamic.send_dynamic", fake_send):
                receipt = await service.execute(
                    "publish",
                    {"draft_id": draft["id"], "revision": draft["revision"], "request_key": "dyn-ok-1"},
                )
            self.assertEqual(receipt["state"], "accepted")
            self.assertEqual(receipt["result"]["dynamic_id"], "1286523467510841348")
            self.assertEqual(service.store.draft(draft["id"])["state"], "published")

    async def test_publish_video_preupload_406_marks_failed_and_sanitizes(self):
        import tempfile
        from unittest.mock import AsyncMock
        from bilibili_adapter import BilibiliAdapter, BilibiliPreSubmitError

        class FakeNetworkErr(Exception):
            def __init__(self, status, msg):
                super().__init__(msg)
                self.status = status

        class FakeUploader:
            def __init__(self, pages, meta, cred):
                self.listeners = {}

            def on(self, event_name):
                def decorator(fn):
                    self.listeners.setdefault(event_name, []).append(fn)
                    return fn
                return decorator

            async def start(self):
                for fn in self.listeners.get("PREUPLOAD", []):
                    await fn({})
                raise FakeNetworkErr(406, "SESSDATA=SECRET_COOKIE")

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._enable_publish(home)
            video = home / "data" / "broadcast" / "media" / "promo.mp4"
            cover = home / "data" / "broadcast" / "media" / "cover.jpg"
            video.parent.mkdir(parents=True, exist_ok=True)
            video.write_bytes(MP4_BYTES)
            cover.write_bytes(JPG_BYTES)

            adapter = BilibiliAdapter(home / "creds.json")
            adapter.credential = lambda: SimpleNamespace(sessdata="s", bili_jct="j")
            adapter.fresh_credential = AsyncMock(return_value=SimpleNamespace(sessdata="s", bili_jct="j"))

            # Direct adapter check
            with patch("bilibili_api.video_uploader.VideoUploader", FakeUploader), \
                 patch("bilibili_api.video_uploader.VideoMeta", lambda **kw: kw), \
                 patch("bilibili_api.video_uploader.VideoUploaderPage", lambda *a, **kw: (a, kw)):
                with self.assertRaises(BilibiliPreSubmitError) as ctx:
                    await adapter.publish_video({
                        "title": "T",
                        "text": "D",
                        "tags": ["t"],
                        "category_id": 27,
                        "copyright": 1,
                        "video_path": str(video),
                        "cover_path": str(cover),
                    })
                err_msg = str(ctx.exception)
                self.assertIn("HTTP 406", err_msg)
                self.assertIn("风控", err_msg)
                self.assertIn("未提交", err_msg)
                self.assertNotIn("SECRET_COOKIE", err_msg)

            # Full BroadcastService flow marks receipt & draft failed and does not replay
            service = BroadcastService(home / "config.yaml", adapter=adapter)
            draft = await service.execute("draft", {
                "broadcast_kind": "video",
                "title": "Test Video",
                "text": "desc",
                "tags": ["test"],
                "category_id": 27,
                "video_path": str(video),
                "cover_path": str(cover),
            })
            params = {"draft_id": draft["id"], "revision": draft["revision"], "request_key": "vid-406-1"}
            with patch("bilibili_api.video_uploader.VideoUploader", FakeUploader), \
                 patch("bilibili_api.video_uploader.VideoMeta", lambda **kw: kw), \
                 patch("bilibili_api.video_uploader.VideoUploaderPage", lambda *a, **kw: (a, kw)):
                receipt = await service.execute("publish", params)
                again = await service.execute("publish", params)
            self.assertEqual(receipt["state"], "failed")
            self.assertEqual(again["state"], "failed")
            self.assertEqual(service.store.draft(draft["id"])["state"], "failed")
            self.assertNotIn("SECRET_COOKIE", str(receipt))

    async def test_publish_video_error_after_pre_submit_stays_unknown_and_sanitized(self):
        import tempfile
        from unittest.mock import AsyncMock
        from bilibili_adapter import BilibiliAdapter

        class FakeAfterSubmitUploader:
            def __init__(self, pages, meta, cred):
                self.listeners = {}

            def on(self, event_name):
                def decorator(fn):
                    self.listeners.setdefault(event_name, []).append(fn)
                    return fn
                return decorator

            async def start(self):
                for fn in self.listeners.get("PRE_SUBMIT", []):
                    await fn({})
                raise RuntimeError("SESSDATA=SECRET_COOKIE")

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._enable_publish(home)
            video = home / "data" / "broadcast" / "media" / "promo.mp4"
            cover = home / "data" / "broadcast" / "media" / "cover.jpg"
            video.parent.mkdir(parents=True, exist_ok=True)
            video.write_bytes(MP4_BYTES)
            cover.write_bytes(JPG_BYTES)

            adapter = BilibiliAdapter(home / "creds.json")
            adapter.credential = lambda: SimpleNamespace(sessdata="s", bili_jct="j")
            adapter.fresh_credential = AsyncMock(return_value=SimpleNamespace(sessdata="s", bili_jct="j"))

            service = BroadcastService(home / "config.yaml", adapter=adapter)
            draft = await service.execute("draft", {
                "broadcast_kind": "video",
                "title": "Test Video",
                "text": "desc",
                "tags": ["test"],
                "category_id": 27,
                "video_path": str(video),
                "cover_path": str(cover),
            })
            with patch("bilibili_api.video_uploader.VideoUploader", FakeAfterSubmitUploader), \
                 patch("bilibili_api.video_uploader.VideoMeta", lambda **kw: kw), \
                 patch("bilibili_api.video_uploader.VideoUploaderPage", lambda *a, **kw: (a, kw)):
                receipt = await service.execute(
                    "publish",
                    {"draft_id": draft["id"], "revision": draft["revision"], "request_key": "vid-unknown-1"},
                )
            self.assertEqual(receipt["state"], "unknown")
            self.assertEqual(service.store.draft(draft["id"])["state"], "unknown")
            self.assertNotIn("SECRET_COOKIE", str(receipt))


if __name__ == "__main__":
    unittest.main()

# -*- coding: utf-8 -*-
"""Regression tests for Round-2 live test fixes (2026-12-25): P1-1..P2-4."""
from __future__ import annotations

import asyncio
import io
import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from PIL import Image

from agy_cli_config import AgyCliConfig
from config import AppConfig
from console_delivery import deliver_console_result
from console_tools.broker import ConsoleBroker
from console_tools.chat_commands import parse_command
from console_tools.cli import execute
from console_tools.compact import compact_receipt
from console_tools.rpc_server import ConsoleRpcServer
from image_handler import strip_multimodal_tags
from media_models import MediaAsset, MediaIntent
from media_router import is_priority_control, is_work_request
from messaging import OutboundText, split_text
from providers.agy_cli import AgyCliClient
from skills.task_skills import RunTaskSkill
from visual_verification import VerificationCache, inspect_image, verify_media_image, viewed_image_hashes
from voice_config import VoiceConfig
from voice_text import japanese_tokens, prepare_chunks


# ---------------------------------------------------------------------------
# P1-1: Long reply splitting (no mid-number split, no leading punctuation)
# ---------------------------------------------------------------------------

def test_p1_1_split_text_preserves_numbers_tokens_and_avoids_leading_punctuation():
    # Exact Round-2 failure cases at 100-char limit:
    num_text = "这是一段稍微长一点的排行榜分析说明文字用来测试数字在边界附近会不会被硬生生切开而且前面没有句号直到这里连第 100 名的地板都被抬高了不少呢。"
    parts = split_text(num_text, 60)
    assert "".join(parts) == num_text
    assert any("100" in p for p in parts), f"Number 100 was split across chunks: {parts}"
    for p in parts:
        assert not p.startswith(("、", "，", "。", "！", "？", "；", "：")), f"Leading punct in chunk: {p!r}"

    punct_text = "系统先把角色台词按语音配置做假名化、合成、降噪，最后转成腾讯 SILK 发出来，整套流水线在本地完成。"
    for limit in range(12, 45):
        chunks = split_text(punct_text, limit)
        assert "".join(chunks) == punct_text
        for chunk in chunks:
            assert chunk, "Empty chunk produced"
            assert not chunk[0] in "、，,。！？!?;；:：）)】]」』”’》", f"Leading punct at limit={limit}: {chunks}"
        assert any("SILK" in c for c in chunks), f"ASCII token SILK split at limit={limit}: {chunks}"

    # Decimal, comma-grouped numbers, colon tokens, and URLs remain intact even across backtracking.
    mixed = "价格是 1,234.56 元，键值 foo:bar:baz、链接 https://example.com/a/b/c?x=1&y=2 请查看，另外还有 99.5% 的进度。"
    for limit in (20, 25, 35, 50):
        chunks = split_text(mixed, limit)
        assert "".join(chunks) == mixed
        assert any("https://example.com/a/b/c?x=1&y=2" in c for c in chunks)
        assert any("1,234.56" in c for c in chunks)
        assert any("foo:bar:baz" in c for c in chunks)
        assert any("99.5%" in c for c in chunks)

    # Edge cases: empty, whitespace, limit=1, unbroken long punctuation run.
    assert split_text("", 100) == []
    assert split_text("   ", 100) == []
    assert "".join(split_text("你好，世界！", 3)) == "你好，世界！"


# ---------------------------------------------------------------------------
# P1-2: /generate-image[CQ:image,...]画出她的全身像 (CQ spacing & image vision)
# ---------------------------------------------------------------------------

def test_p1_2_cq_image_adjacent_to_command_parses_and_enables_image_vision():
    raw = "/generate-image[CQ:image,file=abc.jpg,url=https://example.com/a.jpg]画出她的全身像"
    cleaned = strip_multimodal_tags(raw)
    assert cleaned == "/generate-image 画出她的全身像"

    parsed = parse_command(cleaned)
    assert parsed.name == "generate-image"
    assert parsed.argument == "画出她的全身像"

    # Even without intervening CQ tag (ASCII command + CJK arg directly):
    parsed_direct = parse_command("/generate-image画出她的全身像")
    assert parsed_direct.name == "generate-image"
    assert parsed_direct.argument == "画出她的全身像"

    parsed_search = parse_command("/search星恋twinkle")
    assert parsed_search.name == "search"
    assert parsed_search.argument == "星恋twinkle"

    # Must NOT match ASCII command followed by ASCII letters (regression guard).
    with pytest.raises(ValueError):
        parse_command("/codeXYZ demo")
    with pytest.raises(ValueError):
        parse_command("/status extra")

    # media_router must recognize it as a work request (NOT priority control) so image_directed stays True!
    assert is_work_request(raw) is True
    assert is_priority_control(raw) is False
    assert is_priority_control("/generate-image画出她的全身像") is False
    assert is_priority_control("/help") is True

    # Multimodal block stripping also preserves space separation (both CJK and ASCII args).
    enriched = "/generate-image[用户发送了图片: [原图: ![img](a.jpg)] 粉色双马尾]画出她的全身像"
    assert strip_multimodal_tags(enriched) == "/generate-image 画出她的全身像"
    ascii_raw = "/generate-image[CQ:image,file=abc.jpg]draw full body"
    assert strip_multimodal_tags(ascii_raw) == "/generate-image draw full body"
    assert parse_command(strip_multimodal_tags(ascii_raw)).name == "generate-image"
    assert parse_command(strip_multimodal_tags(ascii_raw)).argument == "draw full body"


# ---------------------------------------------------------------------------
# P1-3: Deterministic read-only commands bypass agy_cli LLM review loop
# ---------------------------------------------------------------------------

def test_p1_3_agy_cli_deterministic_readonly_commands_bypass_llm(tmp_path: Path):
    from main_chat import MainChat

    cfg = AppConfig()
    cfg.model_backend.backend = "agy_cli"
    cfg.agy_cli.enable_console_tools = True
    cfg.agy_cli.direct_deterministic_commands = True
    cfg.bot.runtime_database_path = str(tmp_path / "runtime.sqlite3")

    delivered_texts: list[str] = []

    class _FakeAI:
        supports_console_tools = True
        chat = AsyncMock(side_effect=AssertionError("LLM must NOT be invoked for /help or command_error under agy_cli"))

        def get_or_create_session(self, key):
            return SimpleNamespace(generation=0, model="gemini-4-hydrogen-medium", chat_state={})

    class _FakeClient:
        app_config = cfg
        ai = _FakeAI()
        personas = SimpleNamespace(
            get_persona=lambda name: None,
            get_active_persona=lambda: SimpleNamespace(name="雪村樱吹雪", prompt="你是雪村樱吹雪。"),
        )
        _text_outbox = None
        _ws_connected = True
        _chat_turns = SimpleNamespace(groups={})

        def _is_ws_connected(self):
            return True

        def _image_scope(self, target):
            return f"onebot:acc1:group:{target}"

        def _chat_session_key(self, key):
            return key

        def _get_media_service(self):
            return SimpleNamespace(config=SimpleNamespace(cache_dir=str(tmp_path / "media")))

        def _get_runtime(self):
            return None

        async def send_action(self, action, params):
            return {"status": "ok", "retcode": 0}

        async def send_group_message(self, group_id, msg):
            delivered_texts.append(msg.body if isinstance(msg, OutboundText) else str(msg))
            return {"status": "ok", "retcode": 0}

        def _record_console_text(self, *args, **kwargs):
            pass

        def _record_dialogue_reply(self, *args, **kwargs):
            pass

        def _finish_console_work(self, *args, **kwargs):
            pass

        def _get_main_coordinator(self):
            return coord

        async def _deliver_console_result(self, request_id, media_ctx, metadata):
            return await deliver_console_result(self, request_id, media_ctx, metadata)

        async def _main_chat(self, *args, **kwargs):
            raise AssertionError("_main_chat LLM must NOT be invoked for pre-approved /help or command_error")

    client = _FakeClient()
    coord = MainChat(client)
    # Prevent background watcher loop from spawning during unit test
    coord.start = lambda: None
    coord.poll = AsyncMock()

    ctx = SimpleNamespace(
        scope="onebot:acc1:group:2000000001",
        media_scope="onebot:acc1:group:2000000001",
        conversation_id="2000000001",
        sender_id="1000000001",
        sender_role="member",
        mentioned_user_ids=[],
        transport="onebot",
        message_id="msg-help-1",
        text="/help",
        is_group=True,
        ai_session_key="onebot_group_2000000001",
        received_at=time.time(),
        sequence=0,
        quoted_message_id="",
        quoted_images=[],
        proactive_event=False,
        reply_sources=[],
        guard=lambda: True,
        check_reply_available=lambda: None,
        send_text=AsyncMock(),
    )

    async def _run():
        receipt_help = await coord.submit_chat_command(ctx, "/help")
        row_help = coord.broker.record(receipt_help["id"])
        data_help = json.loads(row_help["result"])
        assert (data_help.get("delivery") or {}).get("approved_by"), "/help must be pre-approved under agy_cli"

        receipt_err = await coord.submit_chat_command(ctx, "/nonexistent_cmd_xyz")
        row_err = coord.broker.record(receipt_err["id"])
        data_err = json.loads(row_err["result"])
        assert row_err["kind"] == "command_error"
        assert (data_err.get("delivery") or {}).get("approved_by"), "command_error must be pre-approved under agy_cli"

        # Non-readonly command like /emotion must NOT be auto-approved.
        receipt_emo = await coord.submit_chat_command(ctx, "/emotion 今天开心")
        row_emo = coord.broker.record(receipt_emo["id"])
        data_emo = json.loads(row_emo["result"])
        assert not (data_emo.get("delivery") or {}).get("approved_by")

        # Verify _queue_result + deliver_console_result delivers /help with zero LLM invocations.
        from console_tools.chat_commands import format_help
        data_help.update(
            type="task_result",
            request_id=row_help["id"],
            success=True,
            result={"answer": format_help(), "files": []},
            error="",
        )
        coord.broker.update(row_help["id"], "ready", data_help)
        task = coord._queue_result(
            coord.broker.record(row_help["id"]), ctx,
            {"session_key": "onebot_group_2000000001", "generation": 0, "sender_id": "1000000001"},
        )
        assert task is not None
        await task
        assert len(delivered_texts) == 1
        assert "/help" in delivered_texts[0]
        assert client.ai.chat.await_count == 0

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# P1-4: Japanese kana frontend readings (お兄様 -> おにいさま, etc.)
# ---------------------------------------------------------------------------

def test_p1_4_japanese_kana_readings_fix_oniisama_and_compounds():
    tokens = japanese_tokens("お兄様、大好きです！")
    joined = "".join(tokens)
    assert "おにいさま" in joined, f"Expected おにいさま, got {joined!r} ({tokens})"
    assert "おあにさま" not in joined

    assert "".join(japanese_tokens("お母様、可愛いですね。")) == "おかあさま、かわいいですね。"
    assert "".join(japanese_tokens("今年もお兄様と一緒です。")) == "ことしもおにいさまといっしょです。"
    assert "".join(japanese_tokens("お兄ちゃま、ありがとう！")) == "おにいちゃま、ありがとう!"

    # Caller's explicit dictionary still overrides built-in defaults.
    assert "".join(japanese_tokens("お兄様", {"お兄様": "おあにさま"})) == "おあにさま"

    # Full prepare_chunks pipeline produces correct kana.
    cfg = VoiceConfig(default_language="ja")
    chunks = prepare_chunks("お兄様、大好きです！", cfg, "neutral")
    assert len(chunks) == 1
    assert "おにいさま" in chunks[0].text
    assert "だいすきです" in chunks[0].text


# ---------------------------------------------------------------------------
# P2-1: Voice receipt surfaces duration / language / emotion
# ---------------------------------------------------------------------------

def test_p2_1_voice_receipt_surfaces_duration_language_and_emotion(tmp_path: Path):
    broker = ConsoleBroker(tmp_path / "console.sqlite3")
    ctx_file = broker.issue_context({
        "namespace": "onebot:acc1",
        "scope": "onebot:acc1:group:2000000001",
        "session_key": "onebot_group_2000000001",
        "sender_id": "1000000001",
        "is_group": True,
        "voice": {"enabled": True, "language": "ja", "character": "popukar", "emotions": ["neutral"]},
    }, tmp_path / "contexts")

    reply_receipt = execute(
        "reply", ctx_file,
        text="哥哥大人，最喜欢你了！",
        voice=True, emotion="neutral", spoken_text="お兄様、大好きです！", finish=True,
    )
    assert reply_receipt["ok"] is True
    assert reply_receipt["voice"] is True
    assert reply_receipt["emotion"] == "neutral"
    assert reply_receipt["language"] == "ja"

    # compact_receipt must retain voice metadata.
    compact = compact_receipt("reply", reply_receipt)
    assert compact["voice"] is True
    assert compact["emotion"] == "neutral"
    assert compact["language"] == "ja"

    # After voice delivery updates outgoing.receipt, status surfaces duration/emotion/language top-level.
    msg_id = reply_receipt["message_ids"][0]
    broker.message_state(msg_id, "accepted", {
        "status": "accepted",
        "message_id": "1567274197",
        "voice_manifest": "C:/workspace/qqbot/data/cache/voice/test/manifest.json",
        "duration": 4.04,
        "emotion": "neutral",
        "language": "ja",
    })
    status_receipt = execute("status", ctx_file, request_id=msg_id)
    assert status_receipt["state"] == "accepted"
    assert status_receipt["duration"] == 4.04
    assert status_receipt["emotion"] == "neutral"
    assert status_receipt["language"] == "ja"
    assert status_receipt["message_id"] == "1567274197"


# ---------------------------------------------------------------------------
# P2-2: generate_image reference-image verification & skipping redundant check
# ---------------------------------------------------------------------------

def _make_png(path: Path, color=(200, 120, 180)) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), color).save(buf, format="PNG")
    path.write_bytes(buf.getvalue())
    return path


def test_p2_2_generate_image_skips_redundant_verify_and_passes_reference_when_needed(tmp_path: Path):
    task_dir = tmp_path / "task_dir"
    brain_dir = tmp_path / "brain_dir"
    ref_img = _make_png(task_dir / "inputs" / "001-ref.png", (10, 20, 30))
    gen_brain = _make_png(brain_dir / "gen_full_body.png", (40, 50, 60))
    gen_task = task_dir / "full_body.png"
    gen_task.write_bytes(gen_brain.read_bytes())

    # Subagent read BOTH the reference image and the byte-identical brain copy of full_body.png.
    trace = [
        {
            "step_index": 1, "state": "DONE", "step_type": "tool", "tool_name": "read_file",
            "tool_info": {"name": "read_file", "parameters": {"Path": ref_img.as_posix()}},
        },
        {
            "step_index": 2, "state": "DONE", "step_type": "tool", "tool_name": "read_file",
            "tool_info": {"name": "read_file", "parameters": {"Path": gen_brain.as_posix()}},
        },
    ]
    hashes = viewed_image_hashes(trace, task_dir)
    from media_downloader import sha256_file
    assert sha256_file(gen_task) in hashes.values()
    assert sha256_file(ref_img) in hashes.values()

    # Case A: subagent viewed both ref and generated bytes + supplied verification -> NO redundant verify_media_image!
    async def _run_case_a():
        verify_called = False

        async def _fail_if_called(*args, **kwargs):
            nonlocal verify_called
            verify_called = True
            raise AssertionError("Redundant verify_media_image must NOT run when subagent already viewed exact bytes + ref")

        import visual_verification
        orig_verify = visual_verification.verify_media_image
        visual_verification.verify_media_image = _fail_if_called
        try:
            service = SimpleNamespace(
                config=SimpleNamespace(image_enabled=True, video_enabled=True, file_enabled=True),
                processor=SimpleNamespace(accept_artifact=AsyncMock(side_effect=lambda asset, d: asset.model_copy(
                    update={"sha256": sha256_file(Path(asset.local_path))}
                ))),
                update=MagicMock(),
            )
            manifest = {
                "answer": "全身像完成",
                "sources": [],
                "files": [{
                    "path": str(gen_task),
                    "kind": "image",
                    "title": "full_body.png",
                    "verification": {"matched": True, "description": "与参考图角色一致的全身像", "reason": "一致"},
                }],
            }
            sources, assets, answer = await RunTaskSkill()._prepare_manifest(
                {"_image_generation": True, "_generation_count": 1, "_input_files": [{"local_path": str(ref_img)}]},
                SimpleNamespace(ai_client=None, ai_session_key="k"),
                service, "画出她的全身像", task_dir, {"id": "j1"}, manifest, trace,
                image_hashes=hashes, reference_paths=[str(ref_img)],
            )
            assert not verify_called
            assert len(assets) == 1
            assert assets[0].metadata["visual_verification"]["matched"] is True
        finally:
            visual_verification.verify_media_image = orig_verify

    asyncio.run(_run_case_a())

    # Case B: when inspect_image / verify_media_image DOES run with reference_paths, it includes ref preview & verifies both!
    async def _run_case_b():
        seen_prompts = []

        async def _fake_vision_chat(key, prompt, **kwargs):
            seen_prompts.append(prompt)
            # Extract both candidate preview and reference preview paths from prompt.
            lines = prompt.splitlines()
            cand = Path(next(l.split("指定图片绝对路径：", 1)[1] for l in lines if l.startswith("指定图片绝对路径：")))
            ref_line = next(l for l in lines if "1. " in l and ".media_previews" in l)
            ref_prev = Path(ref_line.split("1. ", 1)[1].split("（", 1)[0].strip())
            kwargs["response_trace"].extend([
                {"step_index": 1, "state": "DONE", "step_type": "tool", "tool_name": "read_file",
                 "tool_info": {"name": "read_file", "parameters": {"Path": cand.as_posix()}}},
                {"step_index": 2, "state": "DONE", "step_type": "tool", "tool_name": "read_file",
                 "tool_info": {"name": "read_file", "parameters": {"Path": ref_prev.as_posix()}}},
            ])
            return json.dumps({"matched": True, "description": "角色特征与参考图完全一致", "reason": "发色服装饰品一致"})

        ai = SimpleNamespace(chat=_fake_vision_chat)
        ctx = SimpleNamespace(ai_client=ai, ai_session_key="onebot_group_1")
        asset = MediaAsset(kind="image", title="full_body.png", local_path=str(gen_task), sha256=sha256_file(gen_task))
        intent = MediaIntent(operation="search_send", kind="image", request_text="画出她的全身像")
        res = await verify_media_image(ctx, asset, intent, reference_paths=[str(ref_img)])
        assert res["matched"] is True
        assert "参考原图" in seen_prompts[0]
        assert len(res["view_evidence"]["references"]) == 1

    asyncio.run(_run_case_b())


# ---------------------------------------------------------------------------
# P2-3: Background tail drain on warm stream + RPC instant wakeup
# ---------------------------------------------------------------------------

def test_p2_3_warm_stream_releases_turn_immediately_on_finish_and_stays_warm(tmp_path: Path, monkeypatch):
    fake_exe = tmp_path / "agy.exe"
    fake_exe.write_bytes(b"")
    spawns = []

    class _DelayedTailProc:
        def __init__(self, idx: int):
            self.idx = idx
            self.returncode = None
            self._q: asyncio.Queue[bytes] = asyncio.Queue()
            self._err_ev = asyncio.Event()
            self.turns = 0
            self.stdin = self
            self.stdout = self
            self.stderr = self

        def is_closing(self):
            return self.returncode is not None

        def write(self, data: bytes):
            self.turns += 1
            turn_num = self.turns
            cid = f"22222222-2222-2222-2222-{self.idx:012d}"
            self._q.put_nowait((json.dumps({"event": "init", "conversation_id": cid}) + "\n").encode("utf-8"))

            async def _emit_later():
                # Simulate slow 0.45s post-finish LLM tail before emitting `result`
                await asyncio.sleep(0.45)
                self._q.put_nowait((json.dumps({
                    "event": "result",
                    "result": {"conversation_id": cid, "status": "SUCCESS", "response": f"p={self.idx} t={turn_num}"},
                }) + "\n").encode("utf-8"))

            asyncio.create_task(_emit_later())

        async def drain(self):
            pass

        def close(self):
            self.returncode = 0
            self._q.put_nowait(b"")
            self._err_ev.set()

        async def readline(self) -> bytes:
            return await self._q.get()

        async def read(self, n: int = 4096) -> bytes:
            await self._err_ev.wait()
            return b""

        def terminate(self):
            self.close()

        def kill(self):
            self.close()

        async def wait(self):
            return 0

    async def _fake_exec(*args, **kwargs):
        p = _DelayedTailProc(len(spawns) + 1)
        spawns.append(p)
        return p

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    cfg = AgyCliConfig(
        binary_path=str(fake_exe),
        enable_console_tools=True,
        persistent_stream_session=True,
    )

    async def _run():
        client = AgyCliClient(cfg, sessions_file=str(tmp_path / "warm_tail.json"))
        try:
            finished_flag = False

            async def _mark_finished():
                nonlocal finished_flag
                await asyncio.sleep(0.05)
                finished_flag = True

            asyncio.create_task(_mark_finished())
            t0 = time.monotonic()
            r1 = await client.chat(
                "onebot_group_2000000001", "hello 1",
                stop_requested=lambda: "finished" if finished_flag else False,
            )
            elapsed = time.monotonic() - t0
            # Must return well BEFORE the 0.45s slow LLM tail finishes!
            assert elapsed < 0.30, f"Turn waited on post-finish tail: {elapsed:.3f}s"
            assert r1 == ""
            assert len(spawns) == 1

            # Turn 2 awaits background drain cleanly and REUSES the exact same warm process!
            r2 = await client.chat("onebot_group_2000000001", "hello 2")
            assert r2 == "p=1 t=2"
            assert len(spawns) == 1
        finally:
            await client.aclose()

    asyncio.run(_run())


def test_p2_3_rpc_server_triggers_delivery_wakeup_callback(tmp_path: Path):
    broker = ConsoleBroker(tmp_path / "console.sqlite3")
    ctx_file = broker.issue_context({
        "namespace": "onebot:acc1",
        "scope": "onebot:acc1:group:2000000001",
        "session_key": "onebot_group_2000000001",
        "sender_id": "1000000001",
        "is_group": True,
    }, tmp_path / "contexts")
    woke = []
    server = ConsoleRpcServer(broker.path, on_dispatch=lambda: woke.append(True))
    info = server.start()
    try:
        import socket
        with socket.create_connection(("127.0.0.1", info["port"]), timeout=3) as sock:
            req = json.dumps({
                "token": server.token,
                "argv": ["reply", "--context-file", ctx_file, "--text", "秒回测试", "--finish"],
            }) + "\n"
            sock.sendall(req.encode("utf-8"))
            resp = json.loads(sock.makefile("r", encoding="utf-8").readline())
        assert resp["exit_code"] == 0
        assert len(woke) == 1
    finally:
        server.close()


# ---------------------------------------------------------------------------
# P2-4: Search task sources surfaced in delivered QQ reply
# ---------------------------------------------------------------------------

def test_p2_4_search_sources_surfaced_via_flag_and_agy_cli_fallback(tmp_path: Path):
    broker = ConsoleBroker(tmp_path / "console.sqlite3")
    ctx_file = broker.issue_context({
        "namespace": "onebot:acc1",
        "scope": "onebot:acc1:group:2000000001",
        "session_key": "onebot_group_2000000001",
        "generation": 0,
        "sender_id": "1000000001",
        "is_group": True,
    }, tmp_path / "contexts")
    token = json.loads(Path(ctx_file).read_text(encoding="utf-8"))["token"]
    sources = [
        {"title": "VNDB - Hoshi Koi * Twinkle (v19595)", "url": "https://vndb.org/v19595"},
        {"title": "Wikipedia (JA) - 星恋＊ティンクル", "url": "https://ja.wikipedia.org/wiki/星恋＊ティンクル"},
        {"title": "Bangumi - 星恋＊ティンクルSOUND TRACK", "url": "https://bgm.tv/subject/250012"},
    ]

    # Case 1: explicit --include-sources appends deduplicated sources in approve_delivery.
    req1 = broker.submit(token, "search", "星恋*twinkle")
    broker.update(req1["id"], "ready", {
        "type": "task_result",
        "request_id": req1["id"],
        "success": True,
        "result": {"answer": "查好了", "sources": sources, "files": []},
        "error": "",
    })
    res1 = execute(
        "deliver", ctx_file,
        request_id=req1["id"], text="查好啦，详细资料发过来了。", finish=False, include_sources=True,
    )
    assert res1["ok"] is True
    plan1 = json.loads(broker.record(req1["id"])["result"])["delivery"]
    assert "https://vndb.org/v19595" in plan1["text"]
    assert "https://bgm.tv/subject/250012" in plan1["text"]

    # Case 2: under agy_cli, even if main agent omits --include-sources, deliver_console_result appends them.
    req2 = broker.submit(token, "search", "星恋*twinkle 二次")
    broker.update(req2["id"], "ready", {
        "type": "task_result",
        "request_id": req2["id"],
        "success": True,
        "result": {"answer": "查好了", "sources": sources, "files": []},
        "error": "",
    })
    execute("deliver", ctx_file, request_id=req2["id"], text="查好啦，卷心菜社的出道作。", finish=True)

    cfg = AppConfig()
    cfg.model_backend.backend = "agy_cli"
    sent: list[OutboundText] = []

    class _FakeClient:
        app_config = cfg
        ai = SimpleNamespace(get_or_create_session=lambda key: SimpleNamespace(generation=0))
        personas = SimpleNamespace(
            get_persona=lambda name: None,
            get_active_persona=lambda: SimpleNamespace(name="雪村樱吹雪", prompt="你是雪村樱吹雪。"),
        )

        def _is_ws_connected(self):
            return True

        def _get_main_coordinator(self):
            return SimpleNamespace(broker=broker, closed=False, directory=lambda key: tmp_path)

        def _get_media_service(self):
            return SimpleNamespace(config=SimpleNamespace(cache_dir=str(tmp_path / "media")))

        def _get_runtime(self):
            return None

        async def send_action(self, action, params):
            return {"status": "ok", "retcode": 0}

        async def send_group_message(self, group_id, msg):
            sent.append(msg)
            return {"status": "ok", "retcode": 0}

        def _record_console_text(self, *args, **kwargs):
            pass

        def _record_dialogue_reply(self, *args, **kwargs):
            pass

        def _finish_console_work(self, *args, **kwargs):
            pass

    ctx = SimpleNamespace(
        scope="onebot:acc1:group:2000000001",
        media_scope="onebot:acc1:group:2000000001",
        conversation_id="2000000001",
        sender_id="1000000001",
        message_id="m-search-2",
        text="/search 星恋*twinkle",
        is_group=True,
        ai_session_key="onebot_group_2000000001",
        sequence=0,
        guard=lambda: True,
        check_reply_available=lambda: None,
    )
    asyncio.run(deliver_console_result(
        _FakeClient(), req2["id"], ctx,
        {"session_key": "onebot_group_2000000001", "generation": 0, "sender_id": "1000000001"},
    ))
    assert len(sent) == 1
    assert "参考来源：" in sent[0].body
    assert "https://vndb.org/v19595" in sent[0].body
    assert "https://ja.wikipedia.org/wiki/星恋＊ティンクル" in sent[0].body
    assert "https://bgm.tv/subject/250012" in sent[0].body


# ---------------------------------------------------------------------------
# Round-2 Review Adversarial Regression Tests (2026-12-25)
# ---------------------------------------------------------------------------

def test_p1_1_url_does_not_swallow_following_chinese_prose_and_ascii_ellipsis_protected():
    url_prose = (
        "链接https://vndb.org/v19595，这是一段紧跟在链接后面的超长中文介绍文字，"
        "没有任何空格，一直写到超过一百个字，用来验证链接正则不会把整段中文吞掉。"
    )
    chunks = split_text(url_prose, 40)
    assert "".join(chunks) == url_prose
    assert len(chunks) >= 3, f"Chinese prose after URL was not split: {chunks}"
    assert any("https://vndb.org/v19595" in c for c in chunks)
    for c in chunks:
        assert not c.startswith(("，", "。", "、", "}", "..."))

    ellipsis_text = "测试前面一段比较长的中文铺垫内容...后面继续说下去。"
    for limit in range(10, 24):
        ec = split_text(ellipsis_text, limit)
        assert "".join(ec) == ellipsis_text
        assert not any(c.startswith(".") for c in ec), f"Leading dot/ellipsis at limit={limit}: {ec}"


def test_p1_2_napcat_segments_only_and_image_before_command():
    from onebot_helpers import clean_cq_mentions

    segs = [
        {"type": "text", "data": {"text": "/generate-image"}},
        {"type": "image", "data": {"file": "abc.jpg", "url": "https://example.com/a.jpg"}},
        {"type": "text", "data": {"text": "画出她的全身像"}},
    ]
    clean, at_bot, _ = clean_cq_mentions("", "999", segments=segs)
    assert clean == "/generate-image 画出她的全身像"
    assert at_bot is False
    parsed = parse_command(clean)
    assert parsed.name == "generate-image"
    assert parsed.argument == "画出她的全身像"
    assert is_work_request(clean) is True
    assert is_priority_control(clean) is False

    img_first = "[CQ:image,file=abc.jpg]/generate-image 画出她的全身像"
    clean2, _, _ = clean_cq_mentions(img_first, "999")
    cmd2 = strip_multimodal_tags(clean2)
    assert cmd2.startswith("/")
    assert parse_command(cmd2).name == "generate-image"
    assert is_work_request(cmd2) is True
    assert is_priority_control(cmd2) is False


def test_p1_3_direct_tasks_command_formats_json_to_readable_chinese(tmp_path: Path):
    broker = ConsoleBroker(tmp_path / "console.sqlite3")
    ctx_file = broker.issue_context({
        "namespace": "onebot:acc1",
        "scope": "onebot:acc1:group:2000000001",
        "session_key": "onebot_group_2000000001",
        "generation": 0,
        "sender_id": "1000000001",
        "is_group": True,
    }, tmp_path / "contexts")
    token = json.loads(Path(ctx_file).read_text(encoding="utf-8"))["token"]
    req_empty = broker._enqueue(token, broker.context(token), "bot_command", "/tasks", {"command": "tasks"}, "tasks-empty")
    broker.update(req_empty["id"], "ready", {
        "type": "task_result",
        "request_id": req_empty["id"],
        "success": True,
        "result": {"answer": "[]", "files": []},
        "error": "",
        "delivery": {"approved_by": token, "mode": "main_agent", "text": "", "reply_to": "", "mention": ""},
    })
    req_list = broker._enqueue(token, broker.context(token), "bot_command", "/tasks", {"command": "tasks"}, "tasks-list")
    broker.update(req_list["id"], "ready", {
        "type": "task_result",
        "request_id": req_list["id"],
        "success": True,
        "result": {"answer": json.dumps([{"id": "abc123", "kind": "search", "state": "running", "task": "查星恋"}], ensure_ascii=False), "files": []},
        "error": "",
        "delivery": {"approved_by": token, "mode": "main_agent", "text": "", "reply_to": "", "mention": ""},
    })

    sent: list[str] = []
    cfg = AppConfig()
    cfg.model_backend.backend = "agy_cli"

    class _FakeClient:
        app_config = cfg
        ai = SimpleNamespace(get_or_create_session=lambda key: SimpleNamespace(generation=0))
        personas = SimpleNamespace(
            get_persona=lambda name: None,
            get_active_persona=lambda: SimpleNamespace(name="雪村樱吹雪", prompt="P"),
        )
        def _is_ws_connected(self): return True
        def _get_main_coordinator(self): return SimpleNamespace(broker=broker, closed=False, directory=lambda k: tmp_path)
        def _get_media_service(self): return SimpleNamespace(config=SimpleNamespace(cache_dir=str(tmp_path)))
        def _get_runtime(self): return None
        async def send_action(self, a, p): return {"status": "ok", "retcode": 0}
        async def send_group_message(self, g, m):
            sent.append(m.body if isinstance(m, OutboundText) else str(m))
            return {"status": "ok", "retcode": 0}
        def _record_console_text(self, *a, **k): pass
        def _record_dialogue_reply(self, *a, **k): pass
        def _finish_console_work(self, *a, **k): pass

    ctx = SimpleNamespace(
        scope="onebot:acc1:group:2000000001",
        media_scope="onebot:acc1:group:2000000001",
        conversation_id="2000000001",
        sender_id="1000000001",
        message_id="m-tasks",
        text="/tasks",
        is_group=True,
        ai_session_key="onebot_group_2000000001",
        sequence=0,
        guard=lambda: True,
        check_reply_available=lambda: None,
    )
    meta = {"session_key": "onebot_group_2000000001", "generation": 0, "sender_id": "1000000001"}
    asyncio.run(deliver_console_result(_FakeClient(), req_empty["id"], ctx, meta))
    asyncio.run(deliver_console_result(_FakeClient(), req_list["id"], ctx, meta))
    assert sent[0] == "当前没有任务记录。"
    assert "当前任务进度（共 1 项）" in sent[1]
    assert "abc123" in sent[1] and "查星恋" in sent[1]


def test_p1_4_extra_kinship_readings_and_p2_1_commit_voice_receipt(tmp_path: Path):
    assert "".join(japanese_tokens("お義兄さん")) == "おにいさん"
    assert "".join(japanese_tokens("お義姉さん")) == "おねえさん"
    assert "".join(japanese_tokens("お義兄ちゃん")) == "おにいちゃん"
    assert "".join(japanese_tokens("お義姉ちゃん")) == "おねえちゃん"

    broker = ConsoleBroker(tmp_path / "console.sqlite3")
    ctx_file = broker.issue_context({
        "namespace": "onebot:acc1",
        "scope": "onebot:acc1:group:2000000001",
        "session_key": "onebot_group_2000000001",
        "sender_id": "1000000001",
        "is_group": True,
        "voice": {"enabled": True, "language": "ja", "character": "popukar", "emotions": ["neutral"]},
    }, tmp_path / "contexts")
    staged = execute("message", ctx_file, text="哥哥大人", voice=True, emotion="neutral", spoken_text="お兄様")
    assert staged["ok"] is True
    committed = execute("commit", ctx_file, finish=True)
    assert committed["ok"] is True
    assert committed["voice"] is True
    assert committed["emotion"] == "neutral"
    assert committed["language"] == "ja"


def test_p2_2_viewed_image_hashes_matches_relative_paths(tmp_path: Path):
    task_dir = tmp_path / "task_rel"
    ref_img = _make_png(task_dir / "inputs" / "001-ref.png", (11, 22, 33))
    gen_img = _make_png(task_dir / "full_body.png", (44, 55, 66))
    trace = [
        {"step_index": 1, "state": "DONE", "step_type": "tool", "tool_name": "read_file",
         "tool_info": {"name": "read_file", "parameters": {"Path": "inputs/001-ref.png"}}},
        {"step_index": 2, "state": "DONE", "step_type": "tool", "tool_name": "read_file",
         "tool_info": {"name": "read_file", "parameters": {"Path": "full_body.png"}}},
    ]
    hashes = viewed_image_hashes(trace, task_dir)
    from media_downloader import sha256_file
    assert sha256_file(ref_img) in hashes.values()
    assert sha256_file(gen_img) in hashes.values()


def test_p2_3_deferred_tail_late_conv_id_race_and_error_close(tmp_path: Path, monkeypatch):
    fake_exe = tmp_path / "agy.exe"
    fake_exe.write_bytes(b"")
    spawns = []
    error_on_turn = {"flag": False}

    class _LateCidProc:
        def __init__(self, idx: int):
            self.idx = idx
            self.returncode = None
            self._q: asyncio.Queue[bytes] = asyncio.Queue()
            self._err = asyncio.Event()
            self.turns = 0
            self.stdin = self
            self.stdout = self
            self.stderr = self

        def is_closing(self):
            return self.returncode is not None

        def write(self, data: bytes):
            self.turns += 1
            turn_num = self.turns
            cid = f"33333333-3333-3333-3333-{self.idx:012d}"
            err_mode = error_on_turn["flag"]

            async def _emit():
                await asyncio.sleep(0.20 if turn_num == 1 else 0.02)
                status = "ERROR" if err_mode else "SUCCESS"
                self._q.put_nowait((json.dumps({
                    "event": "result",
                    "result": {"conversation_id": cid, "status": status, "response": f"p={self.idx} t={turn_num}"},
                }) + "\n").encode("utf-8"))

            asyncio.create_task(_emit())

        async def drain(self):
            pass

        def close(self):
            self.returncode = 0
            self._q.put_nowait(b"")
            self._err.set()

        async def readline(self):
            return await self._q.get()

        async def read(self, n=4096):
            await self._err.wait()
            return b""

        def terminate(self):
            self.close()

        def kill(self):
            self.close()

        async def wait(self):
            return 0

    async def _fake_exec(*args, **kwargs):
        p = _LateCidProc(len(spawns) + 1)
        spawns.append(p)
        return p

    monkeypatch.setattr(asyncio, "create_subprocess_exec", _fake_exec)
    sessions_file = tmp_path / "late_cid_sessions.json"
    cfg = AgyCliConfig(binary_path=str(fake_exe), enable_console_tools=True, persistent_stream_session=True)

    async def _run():
        client = AgyCliClient(cfg, sessions_file=str(sessions_file))
        try:
            fin = False

            async def _mark():
                nonlocal fin
                await asyncio.sleep(0.04)
                fin = True

            asyncio.create_task(_mark())
            # Turn 1 finishes early BEFORE conversation_id is ever emitted.
            r1 = await client.chat("onebot_group_late", "turn1", stop_requested=lambda: "finished" if fin else False)
            assert r1 == ""
            # Turn 2 arrives immediately while Turn 1 drain is still awaiting late conversation_id!
            r2 = await client.chat("onebot_group_late", "turn2")
            assert len(spawns) == 1, f"Warm proc was killed/recreated on late conv_id race: spawns={len(spawns)}"
            assert r2 == "p=1 t=2"
            assert client.get_or_create_session("onebot_group_late").conversation_id == "33333333-3333-3333-3333-000000000001"
            assert "33333333-3333-3333-3333-000000000001" in sessions_file.read_text(encoding="utf-8")

            # Case 2: if Turn 1's trailing result frame has status=ERROR, warm proc MUST be closed!
            error_on_turn["flag"] = True
            fin2 = False

            async def _mark2():
                nonlocal fin2
                await asyncio.sleep(0.04)
                fin2 = True

            asyncio.create_task(_mark2())
            await client.chat("onebot_group_err", "turn1", stop_requested=lambda: "finished" if fin2 else False)
            error_on_turn["flag"] = False
            r_after = await client.chat("onebot_group_err", "turn2")
            assert len(spawns) == 3, f"Errored warm proc was not closed before next turn: spawns={len(spawns)}"
            assert r_after == "p=3 t=1"
        finally:
            await client.aclose()

    asyncio.run(_run())


def test_p2_4_no_duplicate_sources_footer_and_explicit_opt_out(tmp_path: Path):
    broker = ConsoleBroker(tmp_path / "console.sqlite3")
    ctx_file = broker.issue_context({
        "namespace": "onebot:acc1",
        "scope": "onebot:acc1:group:2000000001",
        "session_key": "onebot_group_2000000001",
        "generation": 0,
        "sender_id": "1000000001",
        "is_group": True,
    }, tmp_path / "contexts")
    token = json.loads(Path(ctx_file).read_text(encoding="utf-8"))["token"]
    sources = [{"title": f"Source {i}", "url": f"https://example.com/s/{i}"} for i in range(1, 7)]

    req_a = broker.submit(token, "search", "six sources")
    broker.update(req_a["id"], "ready", {
        "type": "task_result", "request_id": req_a["id"], "success": True,
        "result": {"answer": "ok", "sources": sources, "files": []}, "error": "",
    })
    execute("deliver", ctx_file, request_id=req_a["id"], text="完成", finish=False, include_sources=True)

    req_b = broker.submit(token, "search", "opt out sources")
    broker.update(req_b["id"], "ready", {
        "type": "task_result", "request_id": req_b["id"], "success": True,
        "result": {"answer": "ok", "sources": sources[:2], "files": []}, "error": "",
    })
    execute("deliver", ctx_file, request_id=req_b["id"], text="只要结论", finish=False, include_sources=False)

    sent: list[str] = []
    cfg = AppConfig()
    cfg.model_backend.backend = "agy_cli"

    class _FakeClient:
        app_config = cfg
        ai = SimpleNamespace(get_or_create_session=lambda key: SimpleNamespace(generation=0))
        personas = SimpleNamespace(
            get_persona=lambda name: None,
            get_active_persona=lambda: SimpleNamespace(name="雪村樱吹雪", prompt="P"),
        )
        def _is_ws_connected(self): return True
        def _get_main_coordinator(self): return SimpleNamespace(broker=broker, closed=False, directory=lambda k: tmp_path)
        def _get_media_service(self): return SimpleNamespace(config=SimpleNamespace(cache_dir=str(tmp_path)))
        def _get_runtime(self): return None
        async def send_action(self, a, p): return {"status": "ok", "retcode": 0}
        async def send_group_message(self, g, m):
            sent.append(m.body if isinstance(m, OutboundText) else str(m))
            return {"status": "ok", "retcode": 0}
        def _record_console_text(self, *a, **k): pass
        def _record_dialogue_reply(self, *a, **k): pass
        def _finish_console_work(self, *a, **k): pass

    ctx = SimpleNamespace(
        scope="onebot:acc1:group:2000000001",
        media_scope="onebot:acc1:group:2000000001",
        conversation_id="2000000001",
        sender_id="1000000001",
        message_id="m-src",
        text="/search q",
        is_group=True,
        ai_session_key="onebot_group_2000000001",
        sequence=0,
        guard=lambda: True,
        check_reply_available=lambda: None,
    )
    meta = {"session_key": "onebot_group_2000000001", "generation": 0, "sender_id": "1000000001"}
    asyncio.run(deliver_console_result(_FakeClient(), req_a["id"], ctx, meta))
    asyncio.run(deliver_console_result(_FakeClient(), req_b["id"], ctx, meta))

    assert sent[0].count("参考来源：") == 1, f"Duplicate source footer header: {sent[0]}"
    assert "参考来源：" not in sent[1], f"Explicit --no-include-sources was ignored: {sent[1]}"
    assert sent[1] == "只要结论"

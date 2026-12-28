"""Offline regressions for natural phrasing, prosody and one-click B站 setup."""
from testing_sandbox import bootstrap_test_module
bootstrap_test_module(__name__, __file__)

import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
import io
import json
from pathlib import Path
from unittest.mock import patch
import wave

from aiohttp import web
import pytest

from config import AppConfig
from console_tools.broker import ConsoleBroker
from console_tools.cli import execute
from console_tools.files import ConsoleFileError
from voice_config import BroadcastVoiceConfig, VoiceConfig
from voice_text import VoiceError, inline_prosody, prepare_chunks, strip_controls


INVALID_PROSODY = ["[fast]hello", "hello[/slow]", "[fast]hello[/slow]", "[slow", "[stretch:2]a",
    "[slow][fast]hello[/fast][/slow]", "[stretch][/stretch]", "[fast]…[/fast]",
    "[slow][emotion:neutral][/slow]", "[fast]a[/fast]" * 65]


@pytest.mark.parametrize("text", INVALID_PROSODY)
def test_malformed_prosody_rejected_before_a_reply_is_committed(tmp_path, text):
    broker = ConsoleBroker(tmp_path / "console.sqlite3")
    context = broker.issue_context({"namespace": "fixture", "session_key": "fixture", "scope": "private", "transport": "onebot", "main_agent": True,
        "voice": {"enabled": True, "emotions": ["neutral"]}}, tmp_path / "contexts")
    _, token = ConsoleBroker.from_context(context)
    with pytest.raises(ConsoleFileError) as error:
        execute("reply", context, text="完整台词", spoken_text=text, voice=True, emotion="neutral")
    assert error.value.code == "VOICE_PROSODY_INVALID"
    assert broker.committed_messages(token) == []


def test_language_emotion_and_prosody_compose_without_extra_pause():
    text = ("[slow][ja]今日は[emotion:sad]ゆっくり。[/ja][zh]慢一点。[/zh][/slow]"
            "[fast][en]Let's go![/en][/fast][stretch][ja]ねえ[/ja][/stretch][ja]またね。[/ja]")
    chunks = prepare_chunks(text, VoiceConfig(default_language="mixed"), "neutral")
    assert [c.language for c in chunks] == ["ja", "ja", "zh", "en", "ja", "ja"]
    assert [c.prosody for c in chunks] == ["slow", "slow", "slow", "fast", "stretch", "normal"]
    assert [c.speed for c in chunks] == [.8, .8, .8, 1.2, .65, 1.0]
    assert [c.emotion for c in chunks] == ["neutral", "sad", "sad", "sad", "sad", "sad"]
    assert chunks[1].pause_before_ms == 0 and chunks[-1].pause_before_ms == 0
    assert "[" not in "".join(c.text for c in chunks)
    assert "ねえ" in strip_controls(text) and "[" not in strip_controls(text)


@pytest.mark.parametrize("base,marker,expected", [(2, "fast", 2), (.5, "slow", .5), (.5, "stretch", .5), (1.1, "fast", 1.32)])
def test_relative_speed_respects_backend_limits(base, marker, expected):
    chunks = prepare_chunks(f"[{marker}]完整的短句。[/{marker}]", VoiceConfig(default_language="zh", speed=base))
    assert chunks[0].speed == expected


def test_visual_line_wraps_and_short_acknowledgements_stay_in_a_phrase():
    chunks = prepare_chunks("嗯。今\n天\n我\n们\n一\n起出去散步吧。", VoiceConfig(default_language="zh"))
    assert len(chunks) == 1
    assert chunks[0].text == "嗯。今天我们一起出去散步吧。"
    assert chunks[0].speed == 1 and chunks[0].prosody == "normal"
    mixed = prepare_chunks("今\n天\n我们一起出去散步吧。", VoiceConfig(default_language="mixed"))
    assert len(mixed) == 1 and mixed[0].text == "今天我们一起出去散步吧。"
    english = prepare_chunks("Let's\nread together.", VoiceConfig(default_language="mixed"))
    assert len(english) == 1 and english[0].text == "Let's read together."


@pytest.mark.parametrize("text", ["好" * 21 + "。", "好" * 20 + "。", "Hello there " * 30])
def test_hard_limit_does_not_leave_a_one_character_or_punctuation_request(text):
    language = "en" if text.isascii() else "zh"
    chunks = prepare_chunks(text, VoiceConfig(default_language=language, chunk_chars=20))
    assert "".join(c.text for c in chunks) == text.strip()
    assert all(4 <= len(c.text) <= 20 for c in chunks)


def test_default_emotion_switches_and_explicit_stretch_keep_their_boundaries():
    chunks = prepare_chunks("好[emotion:sad]难过[emotion:]呀[stretch]啊[/stretch]。", VoiceConfig(default_language="zh"), "neutral")
    assert [(c.text, c.emotion, c.prosody) for c in chunks[:4]] == [
        ("好", "neutral", "normal"), ("难过", "sad", "normal"), ("呀", "neutral", "normal"), ("啊。", "neutral", "stretch")]
    japanese = prepare_chunks("[stretch]ねえ[/stretch]。", VoiceConfig(), "neutral")
    assert len(japanese) == 1 and japanese[0].text == "ねえ。" and japanese[0].speed == .65


def wav_bytes(seconds=1):
    output = io.BytesIO()
    with wave.open(output, "wb") as stream:
        stream.setparams((1, 2, 24000, 0, "NONE", "not compressed"))
        stream.writeframes(b"\xe8\x03" * round(24000 * seconds))
    return output.getvalue()


@pytest.mark.parametrize("pipeline,provider,mode", [
    ("qq", "gpt_sovits_v2", "streaming"), ("qq", "gpt_sovits_v2", "validated"),
    ("qq", "gpt_sovits_inference", "validated"), ("qq", "voicestudio", "streaming"),
    ("broadcast", "gpt_sovits_v2", "streaming"), ("broadcast", "gpt_sovits_v2", "validated"),
    ("broadcast", "voicestudio", "streaming"), ("broadcast", "voicestudio", "validated")])
def test_actual_http_and_ws_requests_receive_phrase_speeds_and_clean_text(tmp_path, pipeline, provider, mode):
    from broadcast_tts import BroadcastVoiceService
    from voice_service import VoiceService
    requests, events = [], []
    async def scenario():
        async def select(request):
            return web.json_response({"message": "success"})
        async def characters(request):
            return web.json_response({"fixture": ["neutral"]})
        async def native(request):
            body = await request.json()
            requests.append(body)
            return web.Response(body=wav_bytes(1 / body.get("speed_factor", body.get("speed", 1))), content_type="audio/wav")
        async def websocket(request):
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            async for message in ws:
                body = json.loads(message.data)
                requests.append(body)
                pcm = wav_bytes(1 / body["speed"])[44:]
                await ws.send_json({"type": "start", "sample_rate": 24000, "channels": 1, "format": "pcm16"})
                await ws.send_bytes(pcm)
                await ws.send_json({"type": "done", "audio_bytes": len(pcm)})
            return ws
        app = web.Application()
        app.router.add_get("/set_gpt_weights", select)
        app.router.add_get("/set_sovits_weights", select)
        app.router.add_get("/character_list", characters)
        app.router.add_post("/tts", native)
        app.router.add_get("/ws/tts", websocket)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        url = "http://127.0.0.1:" + str(site._server.sockets[0].getsockname()[1])
        reference, catalog = tmp_path / "reference.wav", tmp_path / "catalog.json"
        reference.write_bytes(wav_bytes())
        catalog.write_text(json.dumps({"version": 1, "characters": {"fixture": {
            "gpt_weights": "fixture.ckpt", "sovits_weights": "fixture.pth", "emotions": {"neutral": {
                "reference_audio": str(reference), "prompt_text": "こんにちは。", "prompt_language": "ja"}}}}}), encoding="utf-8")
        kind = VoiceConfig if pipeline == "qq" else BroadcastVoiceConfig
        config = kind(enabled=True, provider=provider, character="fixture", endpoint=url, speed=1.1,
            catalog_path=str(catalog), cache_dir=str(tmp_path / "cache"), streaming=mode == "streaming",
            reuse_audio=False, denoise={"enabled": False})
        config.voicestudio.backend_endpoint = url
        text = "通常の台詞。[fast]すぐにいこう。[/fast][slow]ゆっくりはなす。[/slow][stretch]ねえ[/stretch]またあした。"
        try:
            if pipeline == "qq":
                result = await VoiceService(config).synthesize("自然な台詞", "neutral", spoken_text=text)
                assert Path(result["silk_path"]).is_file()
                assert result["completion_policy"]["frontend_version"] == 6
            else:
                config.delivery_mode = mode
                async def sink(event):
                    events.append(event)
                with patch("voice_service.encode_silk", side_effect=AssertionError("Live must not encode QQ audio")):
                    result = await BroadcastVoiceService(config).synthesize("自然な台詞", "neutral", spoken_text=text, audio_sink=sink)
                assert events and not list(tmp_path.rglob("*.silk"))
                assert all(base64.b64decode(e["pcm_base64"]) for e in events)
            assert result["state"] == "ready"
            assert len(requests) == 5
            assert [body.get("speed_factor", body.get("speed")) for body in requests] == [1.1, 1.32, .88, .715, 1.1]
            assert all("[" not in body["text"] and len(body["text"]) > 1 for body in requests)
            # Test transport plus resulting duration, not just duplicated metadata.
            durations = []
            folder = Path(result["manifest_path"]).parent
            paths = sorted(folder.glob("chunk-*.source.wav")) if pipeline == "qq" else sorted(folder.glob("chunk-???.wav"))
            for path in paths:
                with wave.open(str(path), "rb") as stream:
                    durations.append(stream.getnframes() / stream.getframerate())
            assert len(durations) == 5 and durations[1] < durations[0] < durations[2] < durations[3]
        finally:
            await runner.cleanup()
    asyncio.run(scenario())








def test_native_bilibili_account_lists_operations_and_legacy_draft_uses_native_checks(tmp_path):
    from agent_core.runtime import ActorRuntime
    from agent_core.tools import operate
    from bilibili_operations import account_capabilities, schedule
    from broadcast_commands import context_binding
    from broadcast_service import BroadcastService
    from test_bilibili_account import AccountFixture
    config = AppConfig.model_validate({"agent": {"database_path": str(tmp_path / "actors.sqlite3"),
        "actors": {"operator": {"name": "运营"}}}, "bilibili": {"enabled": True,
        "autonomy": {"enabled": True, "actor_id": "operator"}}})
    path = tmp_path / "config.yaml"
    config.save(str(path))
    service = BroadcastService(path, adapter=AccountFixture())
    runtime = ActorRuntime(config.agent)
    try:
        res = schedule(service)
        assert res["scheduled"] is False and res.get("disabled") is True
        runtime.store.upsert_account("bilibili:account:operator", "operator", "bilibili", account_capabilities(config.bilibili), True)
        runtime.store.ingest("operator", "bilibili:account:operator", "bilibili.account_cycle", {}, source_id="one")
        owner, _ = runtime.store.claim_events("operator")
        broker = ConsoleBroker(tmp_path / "console.sqlite3")
        payload = {**context_binding(path, actor_id="operator", account_ops=True), "namespace": "fixture", "session_key": "fixture", "scope": "private",
            "main_agent": True, "actor_id": "operator", "actor_event": True, "actor_database": str(runtime.store.path), "actor_lease_owner": owner}
        context = broker.issue_context(payload, tmp_path / "contexts")
        _, token = ConsoleBroker.from_context(context)
        account = operate(broker, token, "accounts")["accounts"][0]
        assert account["tool"] == {"action": "broadcast"} and "draft" in account["actions"]
        assert "publish" not in account["actions"] and "create_draft" not in account["actions"]
        with patch("broadcast_host.execute", side_effect=lambda path, op, params: asyncio.run(service.execute(op, params))):
            draft = operate(broker, token, "draft", account_id=account["id"], text="这是本机草稿。")
            assert draft["kind"] == "dynamic" and draft["body"]["text"] == "这是本机草稿。"
            assert service.store.drafts()[0]["id"] == draft["id"]
            config.bilibili.autonomy.enabled = False
            config.save(str(path))
            with pytest.raises(PermissionError, match="授权已撤回"):
                operate(broker, token, "draft", account_id=account["id"], text="撤权后不得保存。")
        service.adapter.publish_dynamic.assert_not_awaited()
    finally:
        asyncio.run(runtime.close())


def test_m7_regressions_broadcast_voice_media_and_studio(tmp_path):
    from bilibili_studio import _merge_wav_clips
    from broadcast_service import BroadcastService
    from media_models import MediaAsset, MediaIntent
    from media_router import parse_media_intent
    from media_search import MediaSearcher
    from pydantic import ValidationError
    from voice_config import VideoVoiceConfig

    # 1. VoiceConfig / VideoVoiceConfig avoid 9880/9884 collision when local_bridge=True
    auto_v = VoiceConfig(provider="voicestudio")
    assert auto_v.endpoint == "http://127.0.0.1:9881"
    auto_vv = VideoVoiceConfig(provider="voicestudio")
    assert auto_vv.endpoint == "http://127.0.0.1:9885"
    with pytest.raises(ValidationError):
        VoiceConfig(provider="voicestudio", endpoint="http://127.0.0.1:9880")
    with pytest.raises(ValidationError):
        VideoVoiceConfig(provider="voicestudio", endpoint="http://127.0.0.1:9884")

    # 2. BroadcastService guards empty draft_id on publish, room_id <= 0 on listener, and containment on execute
    cfg = AppConfig.model_validate({"bilibili": {"enabled": True, "allow_publish": True, "room_id": 0}})
    cfg_path = tmp_path / "config.yaml"
    cfg.save(str(cfg_path))
    svc = BroadcastService(cfg_path)
    with pytest.raises(ValueError, match="draft_id"):
        asyncio.run(svc.execute("publish", {"request_key": "k1"}))
    with pytest.raises(ValueError, match="直播间"):
        asyncio.run(svc.execute("listener", {"mode": "start"}))
    outside = tmp_path.parent / "outside.mp3"
    with pytest.raises(PermissionError):
        asyncio.run(svc.execute("compose_video", {"title": "t", "scenes": [{"text": "hi"}], "bgm_path": str(outside)}))
    with pytest.raises(PermissionError):
        asyncio.run(svc.execute("prepare_video_pack", {"title": "t", "scenes": [{"text": "hi"}], "output_dir": str(tmp_path.parent)}))

    # 3. media_router preserves nouns containing single-char verbs & media_search guards zero aspect_ratio
    assert "白发" in parse_media_intent("搜一张白发少女图片发我").query
    assert "看板娘" in parse_media_intent("找几张看板娘壁纸").query
    assert "搜狗" in parse_media_intent("搜狗图片").query
    asset = MediaAsset(kind="image", url="https://example.com/a.png", width=100, height=100)
    assert MediaSearcher.matches_dimensions(asset, MediaIntent(operation="search", kind="image", query="a", aspect_ratio="16:0")) is False

    # 4. _merge_wav_clips resamples non-24kHz stereo WAV cleanly when ffmpeg is None
    stereo_48k = tmp_path / "stereo_48k.wav"
    with wave.open(str(stereo_48k), "wb") as wf:
        wf.setparams((2, 2, 48000, 0, "NONE", "not compressed"))
        wf.writeframes(b"\x10\x02\x20\x04" * 4800)
    merged = tmp_path / "merged.wav"
    assert _merge_wav_clips([stereo_48k], merged, None) == merged
    with wave.open(str(merged), "rb") as wf:
        assert (wf.getnchannels(), wf.getsampwidth(), wf.getframerate()) == (1, 2, 24000)
        assert wf.getnframes() == 2400

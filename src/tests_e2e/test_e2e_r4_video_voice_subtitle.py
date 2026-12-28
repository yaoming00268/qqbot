"""E2E Tier 1 & Tier 2 tests for R4: Independent Video Voice & Subtitle Pipeline (F8, F9, F10)."""
from __future__ import annotations

from testing_sandbox import bootstrap_test_module
bootstrap_test_module(__name__, __file__)

import asyncio
from pathlib import Path
import re

from pydantic import ValidationError
import pytest

from bilibili_studio import compose_video
from broadcast_service import BroadcastService
from config import AppConfig
from tests_e2e.conftest import get_src_root, make_green_portrait, seed_voice_catalog
from voice_engine import runtime_directory


SRT_BLOCK_RE = re.compile(
    r"(?m)^(\d+)\r?\n(\d{2}:\d{2}:\d{2},\d{3}) --> (\d{2}:\d{2}:\d{2},\d{3})\r?\n(.+(?:\r?\n.+)*)"
)


def _parse_srt(path: Path) -> list[tuple[int, str, str, str]]:
    text = path.read_text(encoding="utf-8").strip()
    assert text, f"SRT file is empty: {path}"
    blocks = re.split(r"\r?\n\r?\n", text)
    parsed = []
    for idx, block in enumerate(blocks, start=1):
        m = SRT_BLOCK_RE.match(block.strip())
        assert m, f"Malformed SRT block #{idx}: {block!r}"
        seq = int(m.group(1))
        assert seq == idx, f"Expected SRT sequence {idx}, got {seq}"
        assert m.group(2) < m.group(3), f"Invalid SRT timestamp order: {m.group(2)} -> {m.group(3)}"
        parsed.append((seq, m.group(2), m.group(3), m.group(4).strip()))
    return parsed


def _seed_avatar(home: Path) -> None:
    from avatar_library import AvatarLibrary

    lib = AvatarLibrary(home / "data" / "avatars")
    lib.import_file(make_green_portrait(home / "raw_av.jpg"), ["开心"], category="expression")


# ---------------------------------------------------------------------------
# Tier 1: Config schema, bidirectional isolation & UI/API contract (>= 5)
# ---------------------------------------------------------------------------


@pytest.mark.tier1
def test_r4_tier1_video_voice_config_schema_and_namespace():
    """AppConfig defines independent video_voice with namespace='video', streaming, and subtitle_language."""
    cfg = AppConfig()
    assert hasattr(cfg, "video_voice")
    vv = cfg.video_voice
    assert vv.process_namespace == "video"
    assert vv.default_language in ("zh", "ja", "en", "mixed")
    assert isinstance(vv.streaming, bool)
    assert vv.subtitle_language in ("zh", "ja", "en", "bilingual")
    assert len({vv.cache_dir, cfg.broadcast_voice.cache_dir, cfg.voice.cache_dir}) == 3
    assert len({runtime_directory(vv), runtime_directory(cfg.broadcast_voice), runtime_directory(cfg.voice)}) == 3


@pytest.mark.tier1
def test_r4_tier1_bidirectional_config_isolation(tmp_path: Path):
    """Mutating video_voice never alters voice/broadcast_voice, and mutating live/QQ never alters video_voice."""
    cfg_path = tmp_path / "config.yaml"
    before = AppConfig.load(str(cfg_path), create=True)
    orig_voice = before.voice.model_dump()
    orig_broadcast = before.broadcast_voice.model_dump()

    before.video_voice = before.video_voice.model_copy(
        update={
            "enabled": True,
            "default_language": "en",
            "streaming": False,
            "subtitle_language": "bilingual",
            "character": "video_speaker",
            "endpoint": "http://127.0.0.1:9884",
        }
    )
    before.save(str(cfg_path))
    mid = AppConfig.load(str(cfg_path))
    assert mid.voice.model_dump() == orig_voice
    assert mid.broadcast_voice.model_dump() == orig_broadcast
    assert mid.video_voice.default_language == "en"
    assert mid.video_voice.streaming is False
    assert mid.video_voice.subtitle_language == "bilingual"

    saved_video_voice = mid.video_voice.model_dump()
    mid.broadcast_voice = mid.broadcast_voice.model_copy(
        update={"enabled": True, "default_language": "ja", "character": "live_speaker", "delivery_mode": "streaming"}
    )
    mid.voice = mid.voice.model_copy(update={"enabled": False, "default_language": "zh", "character": "qq_speaker"})
    mid.save(str(cfg_path))
    after = AppConfig.load(str(cfg_path))
    assert after.video_voice.model_dump() == saved_video_voice
    assert after.broadcast_voice.character == "live_speaker"
    assert after.voice.character == "qq_speaker"


@pytest.mark.tier1
def test_r4_tier1_video_voice_invalid_language_enums_rejected():
    """Invalid subtitle_language or default_language values are rejected by schema validation."""
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"video_voice": {"subtitle_language": "invalid_lang"}})
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"video_voice": {"default_language": "invalid_lang"}})
    with pytest.raises(ValidationError):
        AppConfig.model_validate({"video_voice": {"subtitle_language": "klingon"}})


@pytest.mark.tier1
def test_r4_tier1_app_config_schema_exposes_video_voice_and_independent_cache_dir():
    """AppConfig JSON schema includes VideoVoiceConfig fields and persists an independent cache_dir."""
    cfg = AppConfig()
    schema = AppConfig.model_json_schema()
    assert "video_voice" in schema["properties"]
    vv_props = schema["$defs"]["VideoVoiceConfig"]["properties"]
    for field in ("enabled", "default_language", "streaming", "subtitle_language"):
        assert field in vv_props
    assert cfg.video_voice.cache_dir != cfg.broadcast_voice.cache_dir


# ---------------------------------------------------------------------------
# Tier 2: Single-feature E2E loopback TTS, video & SRT subtitle tests (>= 5)
# ---------------------------------------------------------------------------


@pytest.mark.tier2
def test_r4_tier2_compose_video_hits_only_video_voice_endpoint_streaming_zh(tmp_path: Path, tts_server_pair):
    """compose_video with video_voice(zh, streaming=True, sub=zh) hits ONLY video_voice.endpoint."""
    video_srv, broadcast_srv = tts_server_pair
    cat_path = seed_voice_catalog(tmp_path, character="e2e_char")
    _seed_avatar(tmp_path)

    cfg = AppConfig.model_validate(
        {
            "voice": {"enabled": True, "provider": "gpt_sovits_v2", "endpoint": broadcast_srv.url, "default_language": "ja", "character": "e2e_char", "catalog_path": str(cat_path)},
            "broadcast_voice": {"enabled": True, "provider": "gpt_sovits_v2", "endpoint": broadcast_srv.url, "default_language": "ja", "streaming": False, "character": "e2e_char", "catalog_path": str(cat_path)},
            "video_voice": {
                "enabled": True,
                "provider": "gpt_sovits_v2",
                "endpoint": video_srv.url,
                "default_language": "zh",
                "streaming": True,
                "subtitle_language": "zh",
                "character": "e2e_char",
                "catalog_path": str(cat_path),
                "cache_dir": str(tmp_path / "data" / "cache" / "video-voice"),
                "denoise": {"enabled": False},
            },
        }
    )
    cfg_path = tmp_path / "config.yaml"
    cfg.save(str(cfg_path))

    result = compose_video(
        cfg_path,
        title="中文测试视频",
        scenes=[
            {"text": "大家好，今天测试独立视频语音管线。", "emotion": "happy", "avatar_tag": "开心", "duration": 1.2},
            {"text": "第二段字幕也由视频配置控制。", "emotion": "neutral", "avatar_tag": "开心", "duration": 1.2},
        ],
        resolution="640x360",
        fps=15,
    )

    assert len(broadcast_srv.requests) == 0, f"Unexpected requests to broadcast/voice endpoint: {broadcast_srv.requests}"
    assert len(video_srv.tts_requests) >= 2
    for req in video_srv.tts_requests:
        assert req["json"]["text_lang"] == "zh"
        assert req["json"]["streaming_mode"] is True

    assert result["voice_synthesized"] is True
    assert result["audio_language"] == "zh"
    assert result["streaming"] is True
    assert result["subtitle_language"] == "zh"
    assert Path(result["video_path"]).is_file()
    assert Path(result["cover_path"]).is_file()
    srt_path = Path(result["subtitle_path"])
    assert srt_path.is_file() and srt_path.suffix == ".srt"
    cues = _parse_srt(srt_path)
    assert len(cues) == 2
    assert "独立视频语音管线" in cues[0][3]


@pytest.mark.tier2
def test_r4_tier2_compose_video_non_streaming_ja_and_ja_subtitles(tmp_path: Path, tts_server_pair):
    """compose_video honors default_language='ja', streaming=False, and subtitle_language='ja'."""
    video_srv, broadcast_srv = tts_server_pair
    cat_path = seed_voice_catalog(tmp_path, character="e2e_char")
    _seed_avatar(tmp_path)

    cfg = AppConfig.model_validate(
        {
            "broadcast_voice": {"enabled": True, "provider": "gpt_sovits_v2", "endpoint": broadcast_srv.url, "default_language": "en", "streaming": True, "character": "e2e_char", "catalog_path": str(cat_path)},
            "video_voice": {
                "enabled": True,
                "provider": "gpt_sovits_v2",
                "endpoint": video_srv.url,
                "default_language": "ja",
                "streaming": False,
                "subtitle_language": "ja",
                "character": "e2e_char",
                "catalog_path": str(cat_path),
                "cache_dir": str(tmp_path / "data" / "cache" / "video-voice"),
                "denoise": {"enabled": False},
            },
        }
    )
    cfg_path = tmp_path / "config.yaml"
    cfg.save(str(cfg_path))

    result = compose_video(
        cfg_path,
        title="日本語テスト",
        scenes=[
            {
                "text": "こんにちは、今日は動画専用の音声パイプラインです。",
                "subtitle_ja": "こんにちは、今日は動画専用の音声パイプラインです。",
                "subtitle_zh": "你好，今天是视频专用语音管线。",
                "emotion": "neutral",
                "avatar_tag": "开心",
                "duration": 1.2,
            }
        ],
        resolution="640x360",
        fps=15,
    )

    assert len(broadcast_srv.requests) == 0
    assert len(video_srv.tts_requests) >= 1
    for req in video_srv.tts_requests:
        assert req["json"]["text_lang"] == "ja"
        assert req["json"]["streaming_mode"] is False

    assert result["audio_language"] == "ja"
    assert result["streaming"] is False
    assert result["subtitle_language"] == "ja"
    cues = _parse_srt(Path(result["subtitle_path"]))
    assert "動画専用" in cues[0][3]


@pytest.mark.tier2
def test_r4_tier2_compose_video_english_audio_bilingual_subtitles(tmp_path: Path, tts_server_pair):
    """compose_video supports default_language='en' audio paired with bilingual .srt subtitles."""
    video_srv, broadcast_srv = tts_server_pair
    cat_path = seed_voice_catalog(tmp_path, character="e2e_char")
    _seed_avatar(tmp_path)

    cfg = AppConfig.model_validate(
        {
            "video_voice": {
                "enabled": True,
                "provider": "gpt_sovits_v2",
                "endpoint": video_srv.url,
                "default_language": "en",
                "streaming": False,
                "subtitle_language": "bilingual",
                "character": "e2e_char",
                "catalog_path": str(cat_path),
                "cache_dir": str(tmp_path / "data" / "cache" / "video-voice"),
                "denoise": {"enabled": False},
            },
        }
    )
    cfg_path = tmp_path / "config.yaml"
    cfg.save(str(cfg_path))

    result = compose_video(
        cfg_path,
        title="Bilingual Showcase",
        scenes=[
            {
                "text": "Welcome to this brand new studio showcase episode today!",
                "subtitle_en": "Welcome to this brand new studio showcase episode today!",
                "subtitle_zh": "欢迎来到今天的工作室特别展示节目！",
                "emotion": "happy",
                "avatar_tag": "开心",
                "duration": 1.3,
            }
        ],
        resolution="640x360",
        fps=15,
    )

    assert len(broadcast_srv.requests) == 0
    assert len(video_srv.tts_requests) >= 1
    assert video_srv.tts_requests[0]["json"]["text_lang"] == "en"
    assert result["audio_language"] == "en"
    assert result["subtitle_language"] == "bilingual"
    cues = _parse_srt(Path(result["subtitle_path"]))
    assert "Welcome" in cues[0][3]
    assert "欢迎" in cues[0][3]


@pytest.mark.tier2
def test_r4_tier2_disabled_video_voice_never_falls_back_to_broadcast_or_qq_voice(tmp_path: Path, tts_server_pair):
    """When video_voice.enabled=False, compose_video must NOT fall back to broadcast_voice or voice."""
    _, broadcast_srv = tts_server_pair
    cat_path = seed_voice_catalog(tmp_path, character="e2e_char")
    _seed_avatar(tmp_path)

    cfg = AppConfig.model_validate(
        {
            "voice": {"enabled": True, "provider": "gpt_sovits_v2", "endpoint": broadcast_srv.url, "character": "e2e_char", "catalog_path": str(cat_path)},
            "broadcast_voice": {"enabled": True, "provider": "gpt_sovits_v2", "endpoint": broadcast_srv.url, "character": "e2e_char", "catalog_path": str(cat_path)},
            "video_voice": {"enabled": False, "subtitle_language": "zh"},
        }
    )
    cfg_path = tmp_path / "config.yaml"
    cfg.save(str(cfg_path))

    result = compose_video(
        cfg_path,
        title="静音视频",
        scenes=[{"text": "仅字幕无配音片段", "avatar_tag": "开心", "duration": 1.0}],
        resolution="640x360",
        fps=15,
    )
    assert len(broadcast_srv.requests) == 0
    assert result["voice_synthesized"] is False
    assert Path(result["video_path"]).is_file()
    assert Path(result["subtitle_path"]).is_file()


@pytest.mark.tier2
def test_r4_tier2_broadcast_service_compose_video_uses_video_voice(tmp_path: Path, tts_server_pair):
    """BroadcastService.execute('compose_video') runs the separated video voice and SRT pipeline."""
    video_srv, broadcast_srv = tts_server_pair
    cat_path = seed_voice_catalog(tmp_path, character="e2e_char")
    _seed_avatar(tmp_path)

    cfg = AppConfig.model_validate(
        {
            "broadcast_voice": {"enabled": True, "provider": "gpt_sovits_v2", "endpoint": broadcast_srv.url, "default_language": "ja", "character": "e2e_char", "catalog_path": str(cat_path)},
            "video_voice": {
                "enabled": True,
                "provider": "gpt_sovits_v2",
                "endpoint": video_srv.url,
                "default_language": "zh",
                "streaming": False,
                "subtitle_language": "zh",
                "character": "e2e_char",
                "catalog_path": str(cat_path),
                "cache_dir": str(tmp_path / "data" / "cache" / "video-voice"),
                "denoise": {"enabled": False},
            },
        }
    )
    cfg_path = tmp_path / "config.yaml"
    cfg.save(str(cfg_path))

    async def _run():
        svc = BroadcastService(cfg_path)
        try:
            return await svc.execute(
                "compose_video",
                {
                    "title": "服务合成测试",
                    "scenes": [{"text": "通过广播服务制作视频", "emotion": "neutral", "avatar_tag": "开心", "duration": 1.0}],
                    "resolution": "640x360",
                },
            )
        finally:
            await svc.close()

    res = asyncio.run(_run())
    assert len(broadcast_srv.requests) == 0
    assert len(video_srv.tts_requests) >= 1
    assert res["subtitle_language"] == "zh"
    assert Path(res["subtitle_path"]).is_file()


@pytest.mark.tier2
def test_r4_tier2_compose_video_empty_scenes_rejected(tmp_path: Path):
    """Empty scenes input raises explicit ValueError without leaving stray artifacts."""
    cfg_path = tmp_path / "config.yaml"
    AppConfig().save(str(cfg_path))
    with pytest.raises(ValueError):
        compose_video(cfg_path, title="空分镜", scenes=[], output_dir=str(tmp_path / "out"))
    out_dir = tmp_path / "out"
    if out_dir.exists():
        assert not list(out_dir.glob("*.mp4"))

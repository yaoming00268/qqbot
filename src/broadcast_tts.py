"""Live-only PCM synthesis. Shares model adapters, never QQ packaging or SILK."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
import time
import uuid

import aiohttp

from voice_completion import inspect_chunk
from voice_engine import backend_endpoint, ready
from voice_model_cache import select_models
from voice_pcm import build_tts_chunk_body, engine_lock, load_catalog, prepare_sovits_reference, prepare_tts_chunks, run_ffmpeg
from voice_service import VoiceService
from voice_stream import completed_pcm_events, native_sovits_stream, voicestudio_stream
from voice_synthesis import open_provider_session
from voice_text import VoiceError, PROSODY_INSTRUCTION, PROSODY_SPEEDS


def broadcast_voice_context(config):
    result = {"enabled": config.enabled, "pipeline": "broadcast", "provider": config.provider,
              "language": config.default_language, "character": config.character,
              "delivery_mode": config.delivery_mode, "emotions": [], "inline_emotion": True,
              "prosody": PROSODY_SPEEDS,
              "instruction": "直播语音独立配置，使用 broadcast speak；显式指定默认 emotion，句内可用 [emotion:标签] 切换。即时 PCM 不生成 QQ SILK。" + PROSODY_INSTRUCTION}
    if config.enabled:
        try:
            references = load_catalog(config)["characters"][config.character]["emotions"]
            result["emotions"] = list(references)
            result["emotion_descriptions"] = {key: ref.get("description", key) for key, ref in references.items()}
        except (KeyError, ValueError, OSError) as error:
            result["error"] = str(error)
    return result


class BroadcastVoiceService:
    def __init__(self, config, *, home=None):
        self.config = config
        # Only transport/catalog selection is shared. VoiceService.synthesize is
        # deliberately absent from this pipeline, including validated delivery.
        self.adapter = VoiceService(config, home=home)
        self.home = self.adapter.home

    async def synthesize(self, text, emotion, *, spoken_text="", audio_sink):
        config = self.config
        if not config.enabled:
            raise VoiceError("请先在虚拟主播页面启用直播专用语音。")
        started = time.perf_counter()
        spoken, emotion, character, selections, chunks, _, _ = prepare_tts_chunks(
            self.adapter, text, emotion, spoken_text=spoken_text, config=config
        )
        root = Path(config.cache_dir).resolve()
        folder = root / uuid.uuid4().hex
        folder.mkdir(parents=True)
        manifest_path = folder / "manifest.json"
        manifest = {"id": folder.name, "pipeline": "broadcast", "state": "synthesizing",
                    "provider": config.provider, "character": config.character,
                    "delivery_mode": config.delivery_mode, "text": text, "spoken_text": spoken,
                    "chunks": [chunk.to_dict() for chunk in chunks], "created_at": time.time()}
        first, seconds, byte_count = None, 0.0, 0

        def save():
            temporary = manifest_path.with_suffix(".tmp")
            temporary.write_text(json.dumps(manifest, ensure_ascii=False, indent=2), encoding="utf-8")
            temporary.replace(manifest_path)

        async def emit(event, chunk):
            nonlocal first, seconds, byte_count
            import base64
            data = base64.b64decode(event["pcm_base64"], validate=True)
            byte_count += len(data)
            seconds += len(data) / (event["sample_rate"] * event["channels"] * 2)
            if byte_count > config.max_audio_mb * 1024 * 1024 or seconds > config.max_duration_seconds:
                raise VoiceError("直播音频超过大小或时长上限。")
            if first is None:
                first = (time.perf_counter() - started) * 1000
            await audio_sink({**event, "emotion": chunk.emotion, "text": chunk.text,
                              "pause_before_ms": chunk.pause_before_ms})

        async def render():
            ws = None
            async with engine_lock(backend_endpoint(config), home=self.home):
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=config.timeout_seconds)) as client:
                    effective, native, _, ws = await open_provider_session(
                        client, config, self.adapter, character,
                        manifest=manifest, home=self.home,
                        ready_fn=ready, select_models_fn=select_models,
                    )
                    try:
                        references = {}
                        for index, chunk in enumerate(chunks):
                            info = manifest["chunks"][index]
                            reference = selections[chunk.emotion][1]
                            source = folder / f"chunk-{index:03}.wav"
                            guarded = bool(character.get("experimental"))
                            validated = config.delivery_mode == "validated"
                            async def sink(event):
                                await emit(event, chunk)
                            # Once audible, neither retry nor final-WAV replay may
                            # repeat a prefix. Validation failures stop the stream.
                            for attempt in range(2 if validated and guarded else 1):
                                if effective == "voicestudio":
                                    body = build_tts_chunk_body(effective, config, character, reference, chunk, attempt=attempt)
                                    info["stream"] = await voicestudio_stream(ws, body, source, config,
                                        index=index, audio_sink=None if validated else sink)
                                else:
                                    ref_info = await prepare_sovits_reference(reference, config, root, references, chunk.emotion)
                                    info["reference_denoise"] = ref_info[1]
                                    body = build_tts_chunk_body(effective, config, character, reference, chunk, attempt=attempt, ref_info=ref_info, streaming_mode=True)
                                    info["stream"] = await native_sovits_stream(client, native.endpoint, body, source,
                                        config, index=index, audio_sink=None if validated else sink)
                                if guarded:
                                    check = inspect_chunk(source, chunk.text, chunk.language, chunk.speed)
                                    info.setdefault("duration_checks", []).append(check)
                                    if check["suspected_early_end"]:
                                        if validated and not attempt:
                                            continue
                                        raise VoiceError("直播片段疑似提前结束；已停止且不会重播已出声内容。可更换参考切片或使用先校验模式。")
                                if validated:
                                    target = folder / f"chunk-{index:03}.processed.wav"
                                    processed = config.model_copy(deep=True)
                                    if info.get("stream", {}).get("server", {}).get("output_denoise"):
                                        processed.denoise.enabled = False
                                    await run_ffmpeg(processed, source, target)
                                    for event in completed_pcm_events(target, config, index=index):
                                        await emit(event, chunk)
                                break
                            save()
                    finally:
                        if ws is not None:
                            await ws.close()

        save()
        try:
            async with asyncio.timeout(config.timeout_seconds):
                await render()
            if first is None:
                raise VoiceError("直播推理没有生成可播放音频。")
            manifest.update(state="ready", source_seconds=seconds, manifest_path=str(manifest_path),
                            metrics={"first_audio_ms": round(first, 2),
                                     "total_ms": round((time.perf_counter() - started) * 1000, 2)})
            save()
            return manifest
        except BaseException as error:
            manifest.update(state="cancelled" if isinstance(error, asyncio.CancelledError) else "failed",
                            error=str(error)[:1000], completed_at=time.time())
            save()
            raise

"""Validate and reuse completed PCM WAVs without a redundant FFmpeg process."""
from __future__ import annotations

from array import array
import asyncio
from contextlib import asynccontextmanager
import hashlib
import io
import json
import logging
import math
import os
from pathlib import Path
import shutil
import subprocess
import sys
import wave

from audio_processing import clean_reference, denoise_filter
from voice_text import VoiceError, completion_limit, inline_emotions, japanese_tokens, prepare_chunks

logger = logging.getLogger(__name__)

SILK_HEADER = b"\x02#!SILK_V3"


def resolve_voice_home(home=None) -> Path:
    """Resolve runtime home without falling back to arbitrary CWD when QQBOT_HOME is configured."""
    if home is not None:
        return Path(home).expanduser().resolve()
    env_home = os.environ.get("QQBOT_HOME", "").strip()
    if env_home:
        candidate = Path(env_home).expanduser()
        if candidate.is_dir():
            return candidate.resolve()
    return Path.cwd().resolve()


def load_catalog(config):
    path = Path(config.catalog_path).resolve()
    if not path.is_file():
        raise VoiceError("语音样本目录不存在，请先在语音工作室配置角色与情绪切片。")
    if path.stat().st_size > 2 * 1024 * 1024:
        raise VoiceError("语音样本目录过大。")
    catalog = json.loads(path.read_text(encoding="utf-8-sig"))
    if catalog.get("version") != 1 or not isinstance(catalog.get("characters"), dict):
        raise VoiceError("语音样本目录格式无效，需要 version: 1 和 characters。")
    return catalog


@asynccontextmanager
async def engine_lock(endpoint, *, home=None):
    """Interprocess lock also covers previews in Studio and all synthesis chunks."""
    root = (resolve_voice_home(home) / "data/voice/locks").resolve()
    root.mkdir(parents=True, exist_ok=True)
    path = root / (hashlib.sha256(endpoint.encode()).hexdigest()[:24] + ".lock")
    with path.open("a+b") as stream:
        stream.seek(0, 2)
        if stream.tell() == 0:
            stream.write(b"0")
            stream.flush()
        while True:
            try:
                stream.seek(0)
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError:
                await asyncio.sleep(0.15)
        try:
            yield
        finally:
            stream.seek(0)
            if os.name == "nt":
                msvcrt.locking(stream.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_UN)


async def run_ffmpeg(config, source, target):
    try:
        process = await asyncio.create_subprocess_exec(config.ffmpeg_path, "-nostdin", "-v", "error", "-y",
            "-i", str(source), "-vn", "-t", str(config.max_duration_seconds + 1),
            "-ar", "24000", "-ac", "1", "-af", denoise_filter(config.denoise), "-c:a", "pcm_s16le", str(target),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
            **({"creationflags": 0x08000000} if os.name == "nt" else {}))
    except FileNotFoundError:
        raise VoiceError("找不到 ffmpeg，请在语音设置中填写可执行文件路径。") from None
    try:
        _, stderr = await asyncio.wait_for(process.communicate(), 60)
    except BaseException:
        if process.returncode is None:
            process.kill()
        await process.communicate()
        raise
    if process.returncode:
        raise VoiceError("语音 PCM 转换失败：" + stderr.decode("utf-8", errors="replace")[-400:])


def encode_silk(wav_path, silk_path, bit_rate=24000):
    from pysilk import encode
    with wave.open(str(wav_path), "rb") as audio:
        if (audio.getnchannels(), audio.getsampwidth(), audio.getframerate()) != (1, 2, 24000):
            raise VoiceError("SILK 输入必须为 24kHz 单声道 16bit PCM。")
        pcm = audio.readframes(audio.getnframes())
    output = io.BytesIO()
    encode(io.BytesIO(pcm), output, sample_rate=24000, bit_rate=bit_rate, tencent=True)
    data = output.getvalue()
    if not data.startswith(SILK_HEADER) or len(data) <= len(SILK_HEADER) + 2:
        raise VoiceError("编码器未生成有效腾讯 SILK 语音。")
    Path(silk_path).write_bytes(data)
    return hashlib.sha256(data).hexdigest()


def cosine_crossfade_samples(previous: array, samples: array, count: int, channels: int = 1) -> None:
    """In-place raised-cosine crossfade of the last `count` frames of `previous` with the start of `samples`."""
    for offset in range(count * channels):
        alpha = 0.5 * (1.0 - math.cos(math.pi * (offset // channels + 1) / (count + 1)))
        previous[-count * channels + offset] = round(previous[-count * channels + offset] * (1 - alpha) + samples[offset] * alpha)


def cosine_crossfade_bytes(previous_data: bytes, data: bytes, channels: int = 1) -> tuple[bytes, bytes]:
    """Raised-cosine crossfade for PCM16 byte buffers; returns (blended_previous, remaining_current)."""
    count = min(len(previous_data), len(data)) // (channels * 2)
    previous, current = array("h"), array("h")
    previous.frombytes(previous_data)
    current.frombytes(data[:count * channels * 2])
    if sys.byteorder != "little":
        previous.byteswap()
        current.byteswap()
    cosine_crossfade_samples(previous, current, count, channels=channels)
    if sys.byteorder != "little":
        previous.byteswap()
    return previous.tobytes(), data[count * channels * 2:]


def prepare_tts_chunks(adapter, text: str, emotion: str, *, spoken_text: str = "", config, clause_limit_fn=None):
    """Resolve inline emotions, canonical character/reference selections, and prepared chunks."""
    spoken = str(spoken_text or text).strip()
    labels = inline_emotions(spoken, emotion)
    canonical = {}
    selections = {}
    for tag in labels:
        if hasattr(adapter, "resolve_emotion"):
            key, char_info, ref_info = adapter.resolve_emotion(tag)
        else:
            key = tag
            char_info, ref_info = adapter._selection(tag)
        canonical[tag] = key
        selections[key] = (char_info, ref_info)
    resolved_emotion = canonical[emotion]
    character = selections[resolved_emotion][0]
    clause_limit = (clause_limit_fn or completion_limit)(character)
    chunks = prepare_chunks(spoken, config, emotion, clause_limit=clause_limit)
    for chunk in chunks:
        chunk.emotion = canonical.get(chunk.emotion, chunk.emotion)
    return spoken, resolved_emotion, character, selections, chunks, list(dict.fromkeys(canonical.values())), clause_limit


async def prepare_sovits_reference(reference: dict, config, cache_root: Path, prepared_references: dict, emotion_key: str, *, check_current=None):
    """Clean and cache reference audio + kana prompt once per emotion."""
    if emotion_key not in prepared_references:
        ref, cleanup = await clean_reference(
            reference["reference_audio"], config.denoise,
            ffmpeg=config.ffmpeg_path, cache_root=cache_root, check_current=check_current,
        )
        prompt = reference.get("prompt_text", "")
        if reference.get("prompt_language", "ja") == "ja" and prompt:
            prompt = "".join(japanese_tokens(prompt, config.dictionary))
        prepared_references[emotion_key] = (ref, cleanup, prompt)
    return prepared_references[emotion_key]


def build_tts_chunk_body(effective: str, config, character: dict, reference: dict, chunk, *, attempt: int, ref_info=None, streaming_mode: bool = False):
    """Build provider-specific TTS request payload for VoiceStudio or GPT-SoVITS v2."""
    seed = 42 if attempt == 0 else 17
    if effective == "voicestudio":
        voice = reference.get("voicestudio_profile_id") or character.get("voicestudio_profile_id") or ("qqbot:" + config.character + ":" + chunk.emotion)
        body = {
            "text": chunk.text, "voice": voice, "language": chunk.language,
            "speed": chunk.speed, "engine": config.voicestudio.engine,
            "seed": seed, "parallel_infer": attempt == 0,
        }
        controls = reference.get("voicestudio", {})
        for field in ("instruct", "emo_text", "emo_alpha", "emo_vector"):
            if field in controls:
                body[field] = controls[field]
        return body
    ref, _, prompt = ref_info
    return {
        "text": chunk.text, "text_lang": chunk.language, "ref_audio_path": ref,
        "prompt_text": prompt, "prompt_lang": reference.get("prompt_language", "ja"),
        "text_split_method": "cut0", "batch_size": 1, "speed_factor": chunk.speed,
        "sample_steps": config.sample_steps, "parallel_infer": attempt == 0,
        "media_type": "wav", "streaming_mode": streaming_mode, "seed": seed,
    }

_RUST_CLI_CACHE: dict[str, Path | None] = {"bin": None, "checked": None}


def find_rust_cli() -> Path | None:
    """Locate compiled native qqbot_cli binary if available (compatible with runtime & source layouts)."""
    env_bin = os.environ.get("QQBOT_CLI_BIN", "").strip()
    if env_bin:
        p = Path(env_bin)
        if p.is_file():
            return p
    if _RUST_CLI_CACHE["checked"] is not None:
        return _RUST_CLI_CACHE["bin"]
    src_root = Path(__file__).resolve().parent
    repo_root = src_root.parent
    candidates = [
        src_root / "rust_cli" / "target" / "release" / "qqbot_cli.exe",
        src_root / "rust_cli" / "target" / "release" / "qqbot_cli",
        repo_root / "runtime" / "QQBot" / "QQBotCLI.exe",
    ]
    active_txt = repo_root / "runtime" / "active-runtime.txt"
    if active_txt.is_file():
        try:
            active_name = active_txt.read_text(encoding="utf-8", errors="ignore").strip()
            if active_name:
                candidates.insert(0, repo_root / "runtime" / active_name / "QQBotCLI.exe")
        except OSError as exc:
            logger.debug("读取 active-runtime.txt 失败: %s", exc)
    found = next((c for c in candidates if c.is_file()), None)
    _RUST_CLI_CACHE["bin"] = found
    _RUST_CLI_CACHE["checked"] = Path(".")
    return found


def join_pcm_chunks_rust(chunks, folder, config):
    """Accelerate multi-chunk PCM16 crossfade joining via native Rust CLI when available."""
    cli = find_rust_cli()
    if cli is None:
        return None
    output = Path(folder) / "voice.wav"
    cmd = [
        str(cli),
        "pcm-join",
        "--output",
        str(output),
        "--crossfade-ms",
        str(int(getattr(config, "crossfade_ms", 0) or 0)),
        "--max-seconds",
        str(float(getattr(config, "max_duration_seconds", 120.0) or 120.0)),
    ]
    for index, chunk in enumerate(chunks):
        pause_ms = int(getattr(chunk, "pause_before_ms", 0) or 0) if index else 0
        trans_ms = int(getattr(chunk, "transition_ms", 0) or 0) if index else 0
        cmd.extend(["--chunk", f"{pause_ms}:{trans_ms}|{Path(folder) / f'chunk-{index:03}.wav'}"])
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode == 0 and output.is_file():
        try:
            payload = json.loads(proc.stdout.strip().splitlines()[-1])
            if payload.get("ok"):
                return output, float(payload["duration"])
        except Exception:
            return None
    return None


def copy_ready_pcm(source, target, config):
    """Copy only complete 24 kHz mono PCM16; return False when conversion is needed.

    Callers decide whether denoising has already been performed. Header agreement
    alone is insufficient: reject truncated files and validate the complete payload.
    """
    source, target = Path(source), Path(target)
    try:
        with wave.open(str(source), "rb") as stream:
            if (stream.getnchannels(), stream.getsampwidth(), stream.getframerate(), stream.getcomptype()) != (1, 2, 24000, "NONE"):
                return False
            frames = stream.getnframes()
            if not frames or frames / 24000 > config.max_duration_seconds or frames * 2 > config.max_audio_mb * 1024 * 1024:
                raise VoiceError("PCM 音频为空或超过大小／时长限制。")
            remaining = frames * 2
            while remaining:
                data = stream.readframes(min(65536, (remaining + 1) // 2))
                if not data or len(data) % 2 or len(data) > remaining:
                    raise VoiceError("PCM WAV 在完成前中断或包含不完整采样。")
                remaining -= len(data)
    except (wave.Error, EOFError):
        return False
    shutil.copyfile(source, target)
    return True

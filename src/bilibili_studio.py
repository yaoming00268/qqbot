"""Personal Bilibili video & cover studio using the character's own avatar library and voice."""
from __future__ import annotations

import asyncio
from concurrent.futures import ThreadPoolExecutor
import logging
import math
from pathlib import Path
import shutil
import subprocess
import tempfile
import textwrap
import time
from typing import Any, Dict, List, Optional
import uuid
import wave

from PIL import Image, ImageDraw, ImageFont

from avatar_library import AvatarLibrary

logger = logging.getLogger(__name__)


def _run_coro(coro):
    """Run an async coroutine safely whether or not an event loop is already active."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    with ThreadPoolExecutor(max_workers=1) as pool:
        return pool.submit(asyncio.run, coro).result()


def _load_cjk_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    candidates = [
        r"C:\Windows\Fonts\msyh.ttc",
        r"C:\Windows\Fonts\msyhbd.ttc",
        r"C:\Windows\Fonts\simhei.ttf",
        r"C:\Windows\Fonts\simsun.ttc",
        "/usr/share/fonts/truetype/noto/NotoSansCJK-Regular.ttc",
    ]
    for path in candidates:
        if Path(path).is_file():
            try:
                return ImageFont.truetype(path, size=size)
            except OSError:
                continue
    return ImageFont.load_default()


def _write_silence_wav(path: Path, seconds: float, sample_rate: int = 24000) -> float:
    dur = max(1.5, float(seconds or 3.0))
    frames = int(dur * sample_rate)
    with wave.open(str(path), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(b"\x00\x00" * frames)
    return dur


def _wav_duration(path: Path) -> float:
    with wave.open(str(path), "rb") as wf:
        rate = wf.getframerate() or 24000
        return wf.getnframes() / float(rate)


SUBTITLE_LANGUAGES = ("zh", "ja", "en", "bilingual")


def _wrap_subtitle_lines(text: str) -> str:
    """Wrap subtitle lines cleanly across CJK, Latin, and bilingual multiline text."""
    lines_out: List[str] = []
    for raw_line in str(text or "").splitlines():
        segment = raw_line.strip()
        if not segment:
            continue
        ascii_ratio = sum(1 for ch in segment if ord(ch) < 128) / max(1, len(segment))
        wrap_width = 44 if ascii_ratio > 0.75 else 24
        lines_out.extend(textwrap.wrap(segment, width=wrap_width) or [segment])
    return "\n".join(lines_out[:4])


def _resolve_scene_subtitle(scene: Dict[str, Any], subtitle_language: str, audio_language: str = "zh") -> str:
    """Pick or combine scene subtitle text matching video_voice.subtitle_language."""
    fallback = str(scene.get("text") or "").strip()
    by_lang: Dict[str, str] = {}
    nested = scene.get("subtitles")
    if isinstance(nested, dict):
        for lang in ("zh", "ja", "en"):
            val = str(nested.get(lang) or "").strip()
            if val:
                by_lang[lang] = val
    for lang in ("zh", "ja", "en"):
        val = str(scene.get(f"subtitle_{lang}") or "").strip()
        if val:
            by_lang[lang] = val
    lang = str(subtitle_language or "zh").strip().lower()
    if lang in ("zh", "ja", "en"):
        return by_lang.get(lang) or fallback
    if lang == "bilingual":
        order = [audio_language if audio_language in ("zh", "ja", "en") else "en", "en", "ja", "zh"]
        picked: List[str] = []
        for code in order:
            candidate = by_lang.get(code, "")
            if candidate and candidate not in picked:
                picked.append(candidate)
            if len(picked) == 2:
                break
        if len(picked) >= 2:
            return "\n".join(picked)
        if len(picked) == 1:
            if fallback and fallback != picked[0]:
                return f"{picked[0]}\n{fallback}"
            return picked[0]
    return fallback


def _format_srt_time(seconds: float) -> str:
    total_ms = max(0, int(round(float(seconds) * 1000)))
    hours, rem = divmod(total_ms, 3_600_000)
    minutes, rem = divmod(rem, 60_000)
    secs, millis = divmod(rem, 1000)
    return f"{hours:02d}:{minutes:02d}:{secs:02d},{millis:03d}"


def _write_srt(cues: List[tuple[float, float, str]], out_path: Path) -> Path:
    blocks = []
    for idx, (start, end, body) in enumerate(cues, start=1):
        clean_body = str(body or "").strip() or "…"
        blocks.append(f"{idx}\n{_format_srt_time(start)} --> {_format_srt_time(max(start + 0.2, end))}\n{clean_body}")
    out_path.write_text("\n\n".join(blocks) + ("\n" if blocks else ""), encoding="utf-8")
    return out_path


def _render_scene_frame(
    out_path: Path,
    *,
    width: int,
    height: int,
    text: str,
    title: str = "",
    avatar_cutout: Optional[Path] = None,
    background: str = "",
) -> Path:
    if background and Path(background).is_file():
        with Image.open(background) as bg_img:
            canvas = bg_img.convert("RGBA").resize((width, height), Image.Resampling.LANCZOS)
    else:
        # Soft sakura-tinted dark studio gradient
        canvas = Image.new("RGBA", (width, height), (28, 30, 44, 255))
        draw_bg = ImageDraw.Draw(canvas)
        for y in range(height):
            t = y / max(1, height - 1)
            r = int(28 + t * 24)
            g = int(30 + t * 18)
            b = int(46 + t * 26)
            draw_bg.line([(0, y), (width, y)], fill=(r, g, b, 255))

    if avatar_cutout and avatar_cutout.is_file():
        with Image.open(avatar_cutout) as av:
            av_rgba = av.convert("RGBA")
            max_h = int(height * 0.86)
            max_w = int(width * 0.56)
            scale = min(max_w / max(1, av_rgba.width), max_h / max(1, av_rgba.height))
            nw, nh = max(1, int(av_rgba.width * scale)), max(1, int(av_rgba.height * scale))
            resized = av_rgba.resize((nw, nh), Image.Resampling.LANCZOS)
            px = (width - nw) // 2
            py = height - nh - int(height * 0.04)
            canvas.alpha_composite(resized, (px, max(0, py)))

    overlay = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    draw = ImageDraw.Draw(overlay)
    if title:
        title_font = _load_cjk_font(max(24, int(height * 0.032)))
        draw.rounded_rectangle([(36, 28), (min(width - 36, 48 + len(title) * 34), 84)], radius=14, fill=(18, 20, 32, 165))
        draw.text((54, 40), title[:36], font=title_font, fill=(255, 224, 236, 255))

    clean_text = str(text or "").strip()
    if clean_text:
        wrapped = _wrap_subtitle_lines(clean_text)
        line_count = max(1, wrapped.count("\n") + 1)
        font_size = max(22, int(height * (0.036 if line_count >= 3 else 0.042)))
        sub_font = _load_cjk_font(font_size)
        bar_top = int(height * (0.72 if line_count >= 3 else 0.78))
        draw.rounded_rectangle([(80, bar_top), (width - 80, height - 32)], radius=20, fill=(14, 16, 26, 205))
        draw.multiline_text((width // 2, (bar_top + height - 32) // 2), wrapped, font=sub_font, fill=(255, 255, 255, 255), anchor="mm", align="center", spacing=8)

    composed = Image.alpha_composite(canvas, overlay).convert("RGB")
    composed.save(out_path, format="PNG")
    return out_path


def _render_cover(out_path: Path, *, title: str, subtitle: str = "", avatar_cutout: Optional[Path] = None) -> Path:
    width, height = 1280, 720
    canvas = Image.new("RGBA", (width, height), (42, 32, 54, 255))
    draw = ImageDraw.Draw(canvas)
    for y in range(height):
        t = y / max(1, height - 1)
        draw.line([(0, y), (width, y)], fill=(int(54 + t * 38), int(38 + t * 24), int(68 + t * 32), 255))

    if avatar_cutout and avatar_cutout.is_file():
        with Image.open(avatar_cutout) as av:
            av_rgba = av.convert("RGBA")
            scale = min((width * 0.48) / max(1, av_rgba.width), (height * 0.94) / max(1, av_rgba.height))
            nw, nh = max(1, int(av_rgba.width * scale)), max(1, int(av_rgba.height * scale))
            resized = av_rgba.resize((nw, nh), Image.Resampling.LANCZOS)
            canvas.alpha_composite(resized, (int(width * 0.50), height - nh))

    title_font = _load_cjk_font(56)
    sub_font = _load_cjk_font(30)
    wrapped = "\n".join(textwrap.wrap(str(title or "日常分享").strip(), width=11)[:3])
    draw.multiline_text((64, 190), wrapped, font=title_font, fill=(255, 248, 252, 255), spacing=16)
    if subtitle:
        draw.text((66, 460), str(subtitle)[:28], font=sub_font, fill=(255, 198, 222, 255))
    canvas.convert("RGB").save(out_path, format="JPEG", quality=92)
    return out_path


async def _synthesize_scene_voice(config, home: Path, text: str, spoken_text: str, emotion: str, wav_out: Path) -> tuple[bool, str]:
    """Synthesize speech using ONLY the independent video_voice pipeline."""
    from voice_service import VoiceService
    raw_cfg = getattr(config, "video_voice", None)
    if raw_cfg is None or not getattr(raw_cfg, "enabled", False):
        return False, "视频制作语音管线未启用，已自动生成静音轨。"
    voice_cfg = raw_cfg.model_copy(deep=True)
    for key in ("catalog_path", "cache_dir", "engine_python", "engine_directory", "engine_config"):
        val = str(getattr(voice_cfg, key, "") or "").strip()
        if val and not Path(val).is_absolute():
            setattr(voice_cfg, key, str((home / val).resolve()))
    src_dir = str(getattr(voice_cfg.voicestudio, "source_directory", "") or "").strip()
    if src_dir and not Path(src_dir).is_absolute():
        voice_cfg.voicestudio.source_directory = str((home / src_dir).resolve())
    try:
        svc = VoiceService(voice_cfg)
        res = await svc.synthesize(text=text, emotion=emotion or "neutral", spoken_text=spoken_text or text)
        audio_path = Path(str(res.get("wav_path") or res.get("audio_path") or ""))
        if audio_path.is_file():
            shutil.copyfile(audio_path, wav_out)
            return True, ""
        return False, "视频语音服务未返回有效音频文件。"
    except Exception as exc:
        return False, str(exc)[:180]


def _prepare_scene_assets(
    *,
    idx: int,
    scene: Dict[str, Any],
    config,
    home: Path,
    avatar_lib: AvatarLibrary,
    persona_id: str,
    sub_lang: str,
    audio_language: str,
    cutout_dest: Path,
    wav_dest: Path,
) -> Dict[str, Any]:
    """Resolve one scene's avatar cutout, video_voice WAV (or timed silence), subtitle text, and duration."""
    text = str(scene.get("text") or "").strip()
    spoken = str(scene.get("spoken_text") or "").strip()
    subtitle_text = _resolve_scene_subtitle(scene, sub_lang, audio_language)
    emotion = str(scene.get("emotion") or "neutral").strip()
    av_id = str(scene.get("avatar_id") or "").strip()
    av_tag = str(scene.get("avatar_tag") or emotion or "").strip()

    avatar_item = avatar_lib.get(av_id) if av_id else None
    if not avatar_item and av_tag:
        matches = avatar_lib.search(av_tag, persona_id=persona_id, limit=1)
        avatar_item = matches[0] if matches else None
    if not avatar_item:
        fallback = avatar_lib.list(persona_id=persona_id, limit=1)
        avatar_item = fallback[0] if fallback else None

    cutout_path: Optional[Path] = None
    avatar_meta: Optional[Dict[str, Any]] = None
    if avatar_item:
        cutout_path = avatar_lib.export_cutout(avatar_item["id"], cutout_dest)
        avatar_meta = {"id": avatar_item["id"], "tags": avatar_item["tags"]}

    synthesized = False
    voice_note = ""
    if text or spoken:
        synthesized, voice_note = _run_coro(
            _synthesize_scene_voice(config, home, text or spoken, spoken or text, emotion, wav_dest)
        )

    if synthesized and wav_dest.is_file():
        dur = max(1.2, _wav_duration(wav_dest) + 0.35)
    else:
        est = max(2.2, len(subtitle_text or text) * 0.22) if (subtitle_text or text) else 3.0
        dur = max(0.5, float(scene.get("duration") or est))
        _write_silence_wav(wav_dest, dur)

    return {
        "index": idx + 1,
        "text": text,
        "spoken_text": spoken or text,
        "subtitle_text": subtitle_text,
        "emotion": emotion,
        "avatar_item": avatar_item,
        "avatar_meta": avatar_meta,
        "cutout_path": cutout_path,
        "wav_path": wav_dest,
        "synthesized": synthesized,
        "voice_note": voice_note,
        "duration": dur,
        "note": str(scene.get("note") or scene.get("visual_note") or scene.get("broll") or "").strip(),
    }


def _resample_pcm_wav_24k_mono(clip: Path) -> bytes:
    """Resample an uncompressed PCM WAV (8/16-bit, N-ch, any positive rate) to 24kHz mono PCM16."""
    import numpy as np
    with wave.open(str(clip), "rb") as wf:
        channels = wf.getnchannels()
        width = wf.getsampwidth()
        rate = wf.getframerate()
        comptype = wf.getcomptype()
        nframes = wf.getnframes()
        raw = wf.readframes(nframes)
    if comptype != "NONE" or width not in (1, 2) or channels < 1 or rate <= 0:
        raise RuntimeError(f"未检测到 ffmpeg，无法转换音频格式 {clip.name}")
    if not raw or nframes == 0:
        return b""
    if width == 1:
        samples = (np.frombuffer(raw, dtype=np.uint8).astype(np.float32) - 128.0) * 256.0
    else:
        samples = np.frombuffer(raw, dtype="<i2").astype(np.float32)
    usable = (len(samples) // channels) * channels
    if usable <= 0:
        return b""
    mono = samples[:usable].reshape(-1, channels).mean(axis=1)
    if rate != 24000:
        out_len = max(1, int(round(len(mono) * 24000.0 / float(rate))))
        x_old = np.linspace(0.0, 1.0, num=len(mono), endpoint=False)
        x_new = np.linspace(0.0, 1.0, num=out_len, endpoint=False)
        mono = np.interp(x_new, x_old, mono)
    return np.clip(np.round(mono), -32768, 32767).astype("<i2").tobytes()


def _merge_wav_clips(clips: List[Path], out_wav: Path, ffmpeg: Optional[str]) -> Optional[Path]:
    """Concatenate per-scene WAV files into one editing voiceover track normalized to 24kHz mono PCM16."""
    if not clips:
        return None
    norm_frames: List[bytes] = []
    with tempfile.TemporaryDirectory(prefix="qqbot_wav_merge_") as tmp:
        tmp_dir = Path(tmp)
        for idx, clip in enumerate(clips):
            if not clip.is_file():
                continue
            target = clip
            need_convert = False
            try:
                with wave.open(str(clip), "rb") as wf:
                    if (wf.getnchannels(), wf.getsampwidth(), wf.getframerate(), wf.getcomptype()) != (1, 2, 24000, "NONE"):
                        need_convert = True
                    else:
                        norm_frames.append(wf.readframes(wf.getnframes()))
            except wave.Error:
                need_convert = True
            if need_convert:
                if ffmpeg:
                    conv = tmp_dir / f"norm_{idx:03d}.wav"
                    proc = subprocess.run(
                        [ffmpeg, "-y", "-i", str(clip), "-ar", "24000", "-ac", "1", "-c:a", "pcm_s16le", str(conv)],
                        capture_output=True, text=True, errors="ignore",
                    )
                    if proc.returncode != 0 or not conv.is_file():
                        raise RuntimeError(f"ffmpeg 转换音轨失败 ({clip.name}): {proc.stderr[-200:]}")
                    target = conv
                    with wave.open(str(target), "rb") as wf:
                        norm_frames.append(wf.readframes(wf.getnframes()))
                else:
                    try:
                        norm_frames.append(_resample_pcm_wav_24k_mono(clip))
                    except wave.Error as exc:
                        raise RuntimeError(f"未检测到 ffmpeg，无法转换非标准音频文件 {clip.name}") from exc
    if not norm_frames:
        return None
    with wave.open(str(out_wav), "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(24000)
        wf.writeframes(b"".join(norm_frames))
    return out_wav


def compose_video(
    config_path: str | Path,
    *,
    title: str,
    scenes: List[Dict[str, Any]],
    output_dir: str = "",
    bgm_path: str = "",
    resolution: str = "1280x720",
    fps: int = 30,
    persona_id: str = "",
    cover_avatar_tag: str = "",
    cover_subtitle: str = "",
    subtitle_language: str = "",
) -> Dict[str, Any]:
    """Compose a multi-scene MP4 video, SRT subtitles, and 16:9 cover using video_voice & AvatarLibrary."""
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        raise RuntimeError("未检测到 ffmpeg，无法合成视频。")
    if not scenes or not isinstance(scenes, list):
        raise ValueError("scenes 至少需要包含一个分镜。")
    from config import AppConfig
    cfg_path = Path(config_path).resolve()
    config = AppConfig.load(str(cfg_path))
    video_voice_cfg = getattr(config, "video_voice", None)
    audio_language = str(getattr(video_voice_cfg, "default_language", "zh") or "zh")
    streaming_mode = bool(getattr(video_voice_cfg, "streaming", True))
    sub_lang = str(subtitle_language or getattr(video_voice_cfg, "subtitle_language", "zh") or "zh").strip().lower()
    if sub_lang not in SUBTITLE_LANGUAGES:
        raise ValueError(f"不支持的字幕语言: {sub_lang}")
    home = cfg_path.parent
    width, height = 1280, 720
    if isinstance(resolution, str) and "x" in resolution.lower():
        try:
            w_s, h_s = resolution.lower().split("x", 1)
            width, height = max(320, min(3840, int(w_s))), max(240, min(2160, int(h_s)))
        except ValueError:
            logger.debug("无效分辨率 %r，回退默认 1280x720", resolution)

    avatars_dir = home / "data" / "avatars"
    avatar_lib = AvatarLibrary(avatars_dir)
    media_root = Path(output_dir).resolve() if output_dir else (home / "data" / "broadcast" / "media")
    media_root.mkdir(parents=True, exist_ok=True)
    stamp = time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
    video_out = media_root / f"video_{stamp}.mp4"
    cover_out = media_root / f"cover_{stamp}.jpg"
    subtitle_out = media_root / f"subtitle_{stamp}.srt"

    used_avatars: List[Dict[str, Any]] = []
    voice_used = False
    voice_notes: List[str] = []
    srt_cues: List[tuple[float, float, str]] = []
    total_duration = 0.0

    with tempfile.TemporaryDirectory(prefix="qqbot_video_") as tmp:
        tmp_dir = Path(tmp)
        segment_files: List[Path] = []
        cover_cutout: Optional[Path] = None

        for idx, scene in enumerate(scenes):
            if not isinstance(scene, dict):
                continue
            prepared = _prepare_scene_assets(
                idx=idx,
                scene=scene,
                config=config,
                home=home,
                avatar_lib=avatar_lib,
                persona_id=persona_id,
                sub_lang=sub_lang,
                audio_language=audio_language,
                cutout_dest=tmp_dir / f"cutout_{idx}.png",
                wav_dest=tmp_dir / f"audio_{idx}.wav",
            )
            if prepared["avatar_meta"]:
                used_avatars.append(prepared["avatar_meta"])
                if cover_cutout is None:
                    cover_cutout = prepared["cutout_path"]
            if prepared["synthesized"]:
                voice_used = True
            elif prepared["voice_note"] and prepared["voice_note"] not in voice_notes:
                voice_notes.append(prepared["voice_note"])

            dur = prepared["duration"]
            subtitle_text = prepared["subtitle_text"]
            cue_start = total_duration
            total_duration += dur
            if subtitle_text:
                srt_cues.append((cue_start, total_duration, subtitle_text))

            frame_path = tmp_dir / f"frame_{idx}.png"
            _render_scene_frame(
                frame_path,
                width=width,
                height=height,
                text=subtitle_text,
                title=title if idx == 0 else "",
                avatar_cutout=prepared["cutout_path"],
                background=str(scene.get("background") or ""),
            )
            seg_path = tmp_dir / f"seg_{idx}.mp4"
            cmd = [
                ffmpeg, "-y",
                "-loop", "1", "-framerate", str(max(1, int(fps or 30))), "-i", str(frame_path),
                "-i", str(prepared["wav_path"]),
                "-t", f"{dur:.2f}",
                "-c:v", "libx264", "-tune", "stillimage", "-pix_fmt", "yuv420p",
                "-c:a", "aac", "-ar", "44100", "-ac", "2", "-b:a", "192k",
                "-shortest", str(seg_path),
            ]
            proc = subprocess.run(cmd, capture_output=True, text=True, errors="ignore")
            if proc.returncode != 0:
                raise RuntimeError(f"ffmpeg 分镜渲染失败: {proc.stderr[-300:]}")
            segment_files.append(seg_path)

        if not segment_files:
            raise ValueError("没有可合成的有效分镜。")

        if len(segment_files) == 1:
            shutil.copyfile(segment_files[0], video_out)
        else:
            concat_txt = tmp_dir / "concat.txt"
            concat_txt.write_text("\n".join(f"file '{p.as_posix()}'" for p in segment_files), encoding="utf-8")
            proc = subprocess.run(
                [ffmpeg, "-y", "-f", "concat", "-safe", "0", "-i", str(concat_txt), "-c", "copy", str(video_out)],
                capture_output=True, text=True, errors="ignore",
            )
            if proc.returncode != 0:
                raise RuntimeError(f"ffmpeg 拼接失败: {proc.stderr[-300:]}")

        if bgm_path and Path(bgm_path).is_file():
            mixed_out = tmp_dir / "mixed.mp4"
            proc = subprocess.run(
                [
                    ffmpeg, "-y", "-i", str(video_out), "-stream_loop", "-1", "-i", str(Path(bgm_path).resolve()),
                    "-filter_complex", "[0:a]volume=1.0[va];[1:a]volume=0.18[ba];[va][ba]amix=inputs=2:duration=first[aout]",
                    "-map", "0:v", "-map", "[aout]", "-c:v", "copy", "-c:a", "aac", "-shortest", str(mixed_out),
                ],
                capture_output=True, text=True, errors="ignore",
            )
            if proc.returncode == 0 and mixed_out.is_file():
                shutil.copyfile(mixed_out, video_out)

        if cover_avatar_tag:
            cov_match = avatar_lib.search(cover_avatar_tag, persona_id=persona_id, limit=1)
            if cov_match:
                cover_cutout = avatar_lib.export_cutout(cov_match[0]["id"], tmp_dir / "cover_cutout.png")
        _render_cover(cover_out, title=title, subtitle=cover_subtitle, avatar_cutout=cover_cutout)
        _write_srt(srt_cues, subtitle_out)

    return {
        "video_path": str(video_out),
        "cover_path": str(cover_out),
        "subtitle_path": str(subtitle_out),
        "subtitle_language": sub_lang,
        "audio_language": audio_language,
        "streaming": streaming_mode,
        "duration_seconds": round(total_duration, 2),
        "scene_count": len(segment_files),
        "voice_synthesized": voice_used,
        "voice_notes": voice_notes,
        "used_avatars": used_avatars,
    }


def prepare_video_pack(
    config_path: str | Path,
    *,
    title: str,
    scenes: List[Dict[str, Any]],
    output_dir: str = "",
    persona_id: str = "",
    cover_avatar_tag: str = "",
    cover_subtitle: str = "",
    subtitle_language: str = "",
    script_notes: str = "",
    include_full_audio: bool = True,
    include_cover: bool = True,
) -> Dict[str, Any]:
    """Generate a co-production editing pack: script, SRT subtitles, per-scene + merged WAVs, transparent avatars & cover."""
    if not scenes or not isinstance(scenes, list):
        raise ValueError("scenes 至少需要包含一个分镜。")
    from config import AppConfig
    import json

    ffmpeg = shutil.which("ffmpeg")
    cfg_path = Path(config_path).resolve()
    config = AppConfig.load(str(cfg_path))
    video_voice_cfg = getattr(config, "video_voice", None)
    audio_language = str(getattr(video_voice_cfg, "default_language", "zh") or "zh")
    streaming_mode = bool(getattr(video_voice_cfg, "streaming", True))
    sub_lang = str(subtitle_language or getattr(video_voice_cfg, "subtitle_language", "zh") or "zh").strip().lower()
    if sub_lang not in SUBTITLE_LANGUAGES:
        raise ValueError(f"不支持的字幕语言: {sub_lang}")

    home = cfg_path.parent
    avatars_dir = home / "data" / "avatars"
    avatar_lib = AvatarLibrary(avatars_dir)
    media_root = Path(output_dir).resolve() if output_dir else (home / "data" / "broadcast" / "media")
    stamp = time.strftime("%Y%m%d_%H%M%S") + "_" + uuid.uuid4().hex[:6]
    pack_dir = media_root / f"pack_{stamp}"
    audio_dir = pack_dir / "audio"
    avatars_out_dir = pack_dir / "avatars"
    audio_dir.mkdir(parents=True, exist_ok=True)
    avatars_out_dir.mkdir(parents=True, exist_ok=True)

    used_avatars: List[Dict[str, Any]] = []
    avatar_files: List[str] = []
    audio_clips: List[Path] = []
    srt_cues: List[tuple[float, float, str]] = []
    timeline_entries: List[Dict[str, Any]] = []
    script_sections: List[str] = []
    voice_used = False
    voice_notes: List[str] = []
    total_duration = 0.0
    cover_cutout: Optional[Path] = None

    for idx, scene in enumerate(scenes):
        if not isinstance(scene, dict):
            continue
        scene_no = len(audio_clips) + 1
        raw_tag = str(scene.get("avatar_tag") or scene.get("emotion") or "default").strip()
        safe_tag = "".join(ch if ch.isalnum() or ch in ("_", "-") else "_" for ch in raw_tag)[:24] or "avatar"
        cutout_dest = avatars_out_dir / f"scene_{scene_no:02d}_{safe_tag}.png"
        wav_dest = audio_dir / f"scene_{scene_no:02d}.wav"

        prepared = _prepare_scene_assets(
            idx=idx,
            scene=scene,
            config=config,
            home=home,
            avatar_lib=avatar_lib,
            persona_id=persona_id,
            sub_lang=sub_lang,
            audio_language=audio_language,
            cutout_dest=cutout_dest,
            wav_dest=wav_dest,
        )
        if prepared["synthesized"]:
            voice_used = True
        elif prepared["voice_note"] and prepared["voice_note"] not in voice_notes:
            voice_notes.append(prepared["voice_note"])

        if prepared["avatar_meta"]:
            used_avatars.append(prepared["avatar_meta"])
        if prepared["cutout_path"] and prepared["cutout_path"].is_file():
            avatar_files.append(str(prepared["cutout_path"]))
            if cover_cutout is None:
                cover_cutout = prepared["cutout_path"]
        audio_clips.append(wav_dest)

        start_sec = total_duration
        dur = prepared["duration"]
        total_duration += dur
        subtitle_text = prepared["subtitle_text"]
        if subtitle_text:
            srt_cues.append((start_sec, total_duration, subtitle_text))

        avatar_rel = prepared["cutout_path"].relative_to(pack_dir).as_posix() if prepared["cutout_path"] else "（未匹配立绘）"
        audio_rel = wav_dest.relative_to(pack_dir).as_posix()
        timeline_entries.append({
            "scene": scene_no,
            "start_seconds": round(start_sec, 3),
            "end_seconds": round(total_duration, 3),
            "duration_seconds": round(dur, 3),
            "emotion": prepared["emotion"],
            "spoken_text": prepared["spoken_text"],
            "subtitle_text": subtitle_text,
            "audio_file": audio_rel,
            "avatar_file": avatar_rel if prepared["cutout_path"] else "",
            "note": prepared["note"],
            "voice_synthesized": prepared["synthesized"],
        })
        script_sections.append(
            f"### 分镜 {scene_no:02d}（{_format_srt_time(start_sec)} -> {_format_srt_time(total_duration)}，{dur:.2f}s）\n"
            f"- 情绪与配音：{prepared['emotion']}（{'已合成配音' if prepared['synthesized'] else '静音占位轨'}）\n"
            f"- 朗读台词：{prepared['spoken_text']}\n"
            f"- 字幕文本（{sub_lang}）：{subtitle_text.replace(chr(10), ' / ')}\n"
            f"- 音频文件：`{audio_rel}`\n"
            f"- 透明立绘：`{avatar_rel}`\n"
            + (f"- 画面与剪辑提示：{prepared['note']}\n" if prepared["note"] else "")
        )

    if not audio_clips:
        raise ValueError("没有可整理的有效分镜。")

    subtitle_out = pack_dir / "01_完整字幕.srt"
    _write_srt(srt_cues, subtitle_out)

    full_audio_out = pack_dir / "02_完整配音.wav"
    merged_audio = _merge_wav_clips(audio_clips, full_audio_out, ffmpeg) if include_full_audio else None

    cover_out = pack_dir / "cover.jpg"
    cover_created: Optional[Path] = None
    if include_cover:
        if cover_avatar_tag:
            cov_match = avatar_lib.search(cover_avatar_tag, persona_id=persona_id, limit=1)
            if cov_match:
                cover_cutout = avatar_lib.export_cutout(cov_match[0]["id"], pack_dir / "cover_cutout.png")
        _render_cover(cover_out, title=title, subtitle=cover_subtitle, avatar_cutout=cover_cutout)
        cover_created = cover_out

    script_out = pack_dir / "00_企划与文案脚本.md"
    header = (
        f"# {title}\n\n"
        f"- 总时长：{round(total_duration, 2)}s · 分镜数：{len(audio_clips)}\n"
        f"- 音频语言：{audio_language} · 流式合成：{streaming_mode} · 字幕语言：{sub_lang}\n"
        f"- 字幕文件：`01_完整字幕.srt`"
        + (f"\n- 完整配音：`02_完整配音.wav`" if merged_audio else "")
        + (f"\n- 参考封面：`cover.jpg`" if cover_created else "")
        + ("\n\n## 企划说明\n" + script_notes.strip() if str(script_notes or "").strip() else "")
        + "\n\n## 分镜清单\n\n"
    )
    script_out.write_text(header + "\n".join(script_sections), encoding="utf-8")

    timeline_out = pack_dir / "timeline.json"
    timeline_out.write_text(
        json.dumps(
            {
                "title": title,
                "duration_seconds": round(total_duration, 2),
                "scene_count": len(audio_clips),
                "audio_language": audio_language,
                "streaming": streaming_mode,
                "subtitle_language": sub_lang,
                "script_notes": script_notes,
                "scenes": timeline_entries,
            },
            ensure_ascii=False,
            indent=2,
        ),
        encoding="utf-8",
    )

    return {
        "pack_dir": str(pack_dir),
        "script_path": str(script_out),
        "subtitle_path": str(subtitle_out),
        "full_audio_path": str(merged_audio) if merged_audio else "",
        "cover_path": str(cover_created) if cover_created else "",
        "timeline_path": str(timeline_out),
        "audio_clips": [str(p) for p in audio_clips],
        "avatar_files": avatar_files,
        "duration_seconds": round(total_duration, 2),
        "scene_count": len(audio_clips),
        "audio_language": audio_language,
        "subtitle_language": sub_lang,
        "streaming": streaming_mode,
        "voice_synthesized": voice_used,
        "voice_notes": voice_notes,
        "used_avatars": used_avatars,
    }

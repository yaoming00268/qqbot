"""GPT-SoVITS adapters, serialized model selection, WAV joining and QQ SILK."""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path

import aiohttp

from singing_config import singing_context
from voice_config import VoiceConfig
from voice_pcm import SILK_HEADER, encode_silk, engine_lock, load_catalog, resolve_voice_home, run_ffmpeg
from voice_text import VoiceError, PROSODY_INSTRUCTION, PROSODY_SPEEDS


SUPPORTED_VOICE_LANGUAGES = ("ja", "zh", "en", "mixed")


def normalize_voice_language(language) -> str:
    """Normalize voice default_language across Agent and WebChat pipelines."""
    val = str(language or "").strip().lower()
    return val if val in SUPPORTED_VOICE_LANGUAGES else "ja"


def voice_language_instruction(language, *, concise: bool = False) -> str:
    """Single source of truth for voice language formatting rules shared by Agent and WebChat."""
    lang = normalize_voice_language(language)
    if lang == "ja":
        if concise:
            return "语音语言为日语(ja)，spoken_text 须用纯日语假名；跨语种片段可用 [ja]假名[/ja]、[zh]中文[/zh]、[en]English[/en] 分段标注"
        return (
            "当前语音语言为日语(ja)：文字泡泡写中文方便阅读，发语音时带上纯日语平假名/片假名的 spoken_text（如 いますぐしゅっぱつするね！）；"
            "如果夹带中/英文词句，用 [ja]纯假名[/ja]、[zh]中文[/zh]、[en]English[/en] 分段标注。"
        )
    if lang == "zh":
        if concise:
            return "语音语言为中文(zh)，spoken_text 写自然中文或省略；跨语种可用 [zh]/[ja]/[en] 标签分段"
        return (
            "当前语音语言为中文(zh)：spoken_text 可写自然中文朗读台词，或省略以直接朗读当前气泡正文；"
            "如台词夹带日文或英文，可用 [zh]中文[/zh]、[ja]纯假名[/ja]、[en]English[/en] 显式分段标注语言。"
        )
    if lang == "en":
        if concise:
            return "语音语言为英语(en)，spoken_text 写自然英文；跨语种可用 [en]/[zh]/[ja] 标签分段"
        return (
            "当前语音语言为英语(en)：发语音请在 spoken_text 中提供自然英文朗读台词；"
            "如台词夹带中文或日文，可用 [en]English[/en]、[zh]中文[/zh]、[ja]纯假名[/ja] 显式分段标注语言。"
        )
    if concise:
        return "语音语言为混语(mixed)，使用 [ja]纯假名[/ja] [zh]中文[/zh] [en]English[/en] 显式分段"
    return "当前语音语言为混语(mixed)：spoken_text 应使用 [ja]纯假名[/ja]、[zh]中文[/zh]、[en]English[/en] 显式分段混排（其中 [ja] 段须严格用日语假名）。"


def voice_context(config):
    """Small, path-free capability for the main agent; no network on each turn."""
    lang = normalize_voice_language(getattr(config, "default_language", "ja"))
    result = {"enabled": config.enabled, "language": lang,
              "character": config.character, "emotions": [],
              "streaming": config.streaming, "inline_emotion": True,
              "prosody": PROSODY_SPEEDS,
              "instruction": "选择语音必须显式 emotion 作为默认情绪。spoken_text 可在句中多次插入 [emotion:可用标签]，持续到下个标记；[emotion:] 恢复默认。标签不朗读，未知标签拒绝。"
              + voice_language_instruction(lang, concise=False)
              + "QQ 需要完整 SILK 后发送，控制台可边生成边听。" + PROSODY_INSTRUCTION}
    from singing_config import singing_context as _singing_context
    result["singing"] = _singing_context(config)
    if not config.enabled:
        return result
    try:
        character = load_catalog(config)["characters"][config.character]
        emotions = character.get("emotions", {})
        result["emotions"] = list(emotions)
        result["emotion_descriptions"] = {key: value.get("description", key) for key, value in emotions.items()}
    except (KeyError, ValueError, OSError) as error:
        result["error"] = str(error)
    return result


class VoiceService:
    def __init__(self, config: VoiceConfig, *, home=None):
        self.config = config
        self.home = resolve_voice_home(home)

    def for_config(self, config: VoiceConfig):
        return VoiceService(config, home=self.home)

    async def _run_ffmpeg(self, config, source, target):
        return await run_ffmpeg(config, source, target)

    def _encode_silk(self, wav_path, silk_path, bit_rate=24000):
        return encode_silk(wav_path, silk_path, bit_rate)

    async def _request(self, client, method, endpoint, *, params=None, body=None):
        async with client.request(method, self.config.endpoint + endpoint, params=params, json=body,
                                  headers=self._studio_headers() if self.config.provider == "voicestudio" else None,
                                  allow_redirects=False) as response:
            data = bytearray()
            async for chunk in response.content.iter_chunked(65536):
                data.extend(chunk)
                if len(data) > self.config.max_audio_mb * 1024 * 1024:
                    raise VoiceError("推理响应超过设置的语音大小上限。")
            if response.status != 200:
                raise VoiceError(f"GPT-SoVITS 接口 {endpoint} 返回 HTTP {response.status}：" + bytes(data).decode("utf-8", errors="replace")[:400])
            return bytes(data)

    def resolve_emotion(self, emotion):
        if not self.config.enabled:
            raise VoiceError("语音输出尚未启用。")
        if not emotion:
            raise VoiceError("选择语音时必须显式指定 emotion 情绪标签。")
        try:
            character = load_catalog(self.config)["characters"][self.config.character]
            emotions = character["emotions"]
            canonical = emotion
            if canonical not in emotions:
                from voice_emotions import resolve_emotion_label
                descriptions = {k: v.get("description", "") for k, v in emotions.items() if isinstance(v, dict)}
                resolved = resolve_emotion_label(canonical, list(emotions), descriptions)
                if resolved is not None:
                    canonical = resolved
            reference = emotions[canonical]
        except KeyError:
            raise VoiceError("角色或情绪不在已配置样本目录中；请先查询 voice 可用标签。") from None
        if self.config.provider == "gpt_sovits_v2" or self.config.provider == "voicestudio" and self.config.voicestudio.local_bridge:
            for key in ("gpt_weights", "sovits_weights"):
                if not character.get(key):
                    raise VoiceError("当前角色没有配置 " + key)
            if not reference.get("reference_audio") or not reference.get("prompt_text"):
                raise VoiceError("所选情绪缺少真实参考音频或参考文字。")
        return canonical, character, reference

    def _selection(self, emotion):
        _, character, reference = self.resolve_emotion(emotion)
        return character, reference

    async def check(self):
        result = voice_context(self.config)
        if self.config.auto_start and self.config.provider == "voicestudio":
            from voice_engine import ready
            await ready(self.config, home=self.home)
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as client:
            if self.config.provider == "voicestudio":
                result["engines"] = json.loads(await self._request(client, "GET", "/engines/tts"))
                result["profiles"] = json.loads(await self._request(client, "GET", "/profiles"))
                profiles = result["profiles"]
                if not isinstance(profiles, list):
                    raise VoiceError("VoiceStudio /profiles 未返回声音列表。")
                ids = {row.get("id") for row in profiles if isinstance(row, dict)}
                character = load_catalog(self.config)["characters"].get(self.config.character, {})
                missing = [tag for tag, reference in character.get("emotions", {}).items()
                           if (reference.get("voicestudio_profile_id") or character.get("voicestudio_profile_id")
                               or "qqbot:" + self.config.character + ":" + tag) not in ids]
                if missing:
                    raise VoiceError("VoiceStudio 缺少所选角色的声音配置：" + ", ".join(missing))
                url = self.config.endpoint.replace("http:", "ws:", 1).replace("https:", "wss:", 1)
                headers = self._studio_headers()
                async with client.ws_connect(url + "/ws/tts", headers=headers, max_msg_size=131072):
                    result["websocket"] = True
            elif self.config.provider == "gpt_sovits_inference":
                data = json.loads(await self._request(client, "GET", "/character_list"))
                if not isinstance(data, dict):
                    raise VoiceError("Inference /character_list 未返回角色情绪映射。")
                result["server_characters"] = data
                result["server_emotions"] = data.get(self.config.character, [])
            else:
                data = json.loads(await self._request(client, "GET", "/openapi.json"))
                if "/tts" not in data.get("paths", {}):
                    raise VoiceError("该服务没有 api_v2 /tts 接口。")
            result["reachable"] = True
        return result

    def _studio_headers(self):
        token = os.environ.get(self.config.voicestudio.api_key_env, "")
        return {"Authorization": "Bearer " + token} if token else {}

    async def synthesize(self, text, emotion, *, spoken_text="", check_current=None, progress=None):
        from voice_synthesis import synthesize
        return await synthesize(self, text, emotion, spoken_text=spoken_text,
                                check_current=check_current, progress=progress)

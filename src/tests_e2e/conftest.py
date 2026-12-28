"""Shared opaque-box fixtures and test helpers for QQBot 4-tier E2E tests."""
from __future__ import annotations

from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import socket
import subprocess
import sys
import threading
import time
from types import SimpleNamespace
import urllib.parse
import wave

import numpy as np
from PIL import Image
import pytest

from config import AppConfig
from console_tools.broker import ConsoleBroker
from testing_sandbox import own_browser_service, playwright_fixture_driver


def pytest_configure(config):
    config.addinivalue_line("markers", "tier1: Fast opaque-box contract, config, and schema smoke tests")
    config.addinivalue_line("markers", "tier2: Single-feature opaque-box E2E tests via public CLI, API, and service interfaces")
    config.addinivalue_line("markers", "tier3: Cross-feature pairwise combinatorial E2E tests and live read-only checks")
    config.addinivalue_line("markers", "tier4: Realistic end-to-end application scenarios including headless browser UI")


def get_src_root() -> Path:
    raw = os.environ.get("QQBOT_TEST_SOURCE_ROOT", "")
    if raw:
        return Path(raw).resolve()
    return Path(__file__).resolve().parents[1]


def get_repo_root() -> Path:
    return get_src_root().parent


def build_pcm16_wav_bytes(duration_seconds: float = 0.35, sample_rate: int = 24000, freq_hz: float = 440.0) -> bytes:
    """Create a valid 24kHz mono PCM16 WAV payload (>= 2400 frames)."""
    n_frames = max(3600, int(round(duration_seconds * sample_rate)))
    t = np.arange(n_frames, dtype=np.float32) / float(sample_rate)
    samples = (np.sin(2.0 * np.pi * freq_hz * t) * 8000.0).astype("<i2")
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        wf.writeframes(samples.tobytes())
    return buf.getvalue()


def make_green_portrait(path: Path, *, size: tuple[int, int] = (240, 320), textured: bool = False) -> Path:
    """Create a synthetic green-screen portrait matching live corner hues."""
    w, h = size
    arr = np.zeros((h, w, 3), dtype=np.uint8)
    arr[:, :] = (14, 162, 24)
    y0, y1 = int(h * 0.18), int(h * 0.90)
    x0, x1 = int(w * 0.25), int(w * 0.75)
    if textured:
        rng = np.random.default_rng(12345)
        arr[y0:y1, x0:x1] = rng.integers(50, 235, size=(y1 - y0, x1 - x0, 3), dtype=np.uint8)
    else:
        arr[y0:y1, x0:x1] = (235, 190, 205)
        arr[int(h * 0.22):int(h * 0.42), int(w * 0.36):int(w * 0.64)] = (255, 225, 210)
        arr[int(h * 0.44):int(h * 0.85), int(w * 0.30):int(w * 0.70)] = (65, 55, 110)
    path.parent.mkdir(parents=True, exist_ok=True)
    suffix = path.suffix.lower()
    fmt = "PNG" if suffix == ".png" else "JPEG"
    Image.fromarray(arr, mode="RGB").save(path, format=fmt, quality=92)
    return path


def make_gradient_portrait(path: Path, *, size: tuple[int, int] = (240, 320), textured: bool = False) -> Path:
    """Create a synthetic white-to-pink studio gradient portrait matching live non-green corners."""
    w, h = size
    y_grad = np.linspace(0.0, 1.0, h, dtype=np.float32)[:, None]
    arr = np.zeros((h, w, 3), dtype=np.uint8)
    arr[:, :, 0] = 255
    arr[:, :, 1] = np.clip(255.0 - y_grad * 56.0, 0, 255).astype(np.uint8)
    arr[:, :, 2] = np.clip(255.0 - y_grad * 32.0, 0, 255).astype(np.uint8)
    y0, y1 = int(h * 0.18), int(h * 0.90)
    x0, x1 = int(w * 0.26), int(w * 0.74)
    if textured:
        rng = np.random.default_rng(67890)
        arr[y0:y1, x0:x1] = rng.integers(30, 190, size=(y1 - y0, x1 - x0, 3), dtype=np.uint8)
    else:
        arr[y0:y1, x0:x1] = (48, 38, 72)
        arr[int(h * 0.22):int(h * 0.42), int(w * 0.36):int(w * 0.64)] = (180, 130, 120)
    path.parent.mkdir(parents=True, exist_ok=True)
    suffix = path.suffix.lower()
    fmt = "PNG" if suffix == ".png" else "JPEG"
    Image.fromarray(arr, mode="RGB").save(path, format=fmt, quality=92)
    return path


class MockTTSServer:
    """Loopback mock gpt_sovits_v2 HTTP server recording all model/TTS requests."""

    def __init__(self, wav_bytes: bytes | None = None):
        self.wav_bytes = wav_bytes or build_pcm16_wav_bytes()
        self.requests: list[dict] = []
        self._lock = threading.Lock()
        parent = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                parsed = urllib.parse.urlsplit(self.path)
                query = urllib.parse.parse_qs(parsed.query)
                with parent._lock:
                    parent.requests.append({"method": "GET", "path": parsed.path, "query": query})
                if parsed.path == "/tts":
                    self.send_response(200)
                    self.send_header("Content-Type", "audio/wav")
                    self.send_header("Content-Length", str(len(parent.wav_bytes)))
                    self.end_headers()
                    self.wfile.write(parent.wav_bytes)
                    return
                body_obj = {"message": "success"} if parsed.path in ("/set_gpt_weights", "/set_sovits_weights") else {"ok": True, "path": parsed.path}
                body = json.dumps(body_obj).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def do_POST(self):
                parsed = urllib.parse.urlsplit(self.path)
                length = int(self.headers.get("Content-Length", "0") or 0)
                raw = self.rfile.read(length)
                try:
                    payload = json.loads(raw.decode("utf-8"))
                except Exception:
                    payload = {"raw": raw.decode("utf-8", errors="replace")}
                with parent._lock:
                    parent.requests.append({"method": "POST", "path": parsed.path, "json": payload})
                if parsed.path == "/tts":
                    self.send_response(200)
                    self.send_header("Content-Type", "audio/wav")
                    self.send_header("Content-Length", str(len(parent.wav_bytes)))
                    self.end_headers()
                    self.wfile.write(parent.wav_bytes)
                else:
                    body = json.dumps({"ok": True}).encode("utf-8")
                    self.send_response(200)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

            def log_message(self, *args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.server.server_port}"

    @property
    def tts_requests(self) -> list[dict]:
        with self._lock:
            return [r for r in self.requests if r["path"] == "/tts"]

    def reset(self) -> None:
        with self._lock:
            self.requests.clear()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(2.0)


def seed_voice_catalog(home: Path, character: str = "e2e_char") -> Path:
    """Create a valid reference WAV, dummy weight files, and voice catalog JSON inside tmp_path."""
    ref_dir = home / "data" / "voice_refs"
    ref_dir.mkdir(parents=True, exist_ok=True)
    ref_wav = ref_dir / "neutral.wav"
    ref_wav.write_bytes(build_pcm16_wav_bytes(duration_seconds=0.4))
    gpt_ckpt = ref_dir / "gpt.ckpt"
    gpt_ckpt.write_bytes(b"mock-gpt-weights")
    sovits_pth = ref_dir / "sovits.pth"
    sovits_pth.write_bytes(b"mock-sovits-weights")
    catalog_path = ref_dir / "catalog.json"
    catalog = {
        "version": 1,
        "characters": {
            character: {
                "gpt_weights": str(gpt_ckpt),
                "sovits_weights": str(sovits_pth),
                "emotions": {
                    "neutral": {
                        "description": "平静",
                        "reference_audio": str(ref_wav),
                        "prompt_text": "你好呀",
                        "prompt_language": "zh",
                    },
                    "happy": {
                        "description": "开心",
                        "reference_audio": str(ref_wav),
                        "prompt_text": "今天真开心",
                        "prompt_language": "zh",
                    },
                },
            }
        },
    }
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")
    return catalog_path


class FixtureBilibiliAdapter:
    """Deterministic in-memory BilibiliAdapter substitute for opaque-box publish tests."""

    def __init__(self) -> None:
        self.dynamics: list[dict] = []
        self.videos: list[dict] = []
        self.comments: list[dict] = []
        self.likes: list[dict] = []

    def status(self) -> dict:
        return {"sdk_ready": True, "sdk_version": "fixture", "credentials_present": True, "credentials_source": "fixture"}

    def credential(self) -> object:
        return object()

    async def disconnect(self) -> None:
        pass

    async def publish_dynamic(self, body: dict) -> dict:
        self.dynamics.append(dict(body))
        idx = len(self.dynamics)
        return {"dynamic_id": f"e2e-dyn-{idx}", "url": f"https://t.bilibili.com/e2e-dyn-{idx}"}

    async def publish_video(self, body: dict) -> dict:
        self.videos.append(dict(body))
        idx = len(self.videos)
        return {"bvid": f"BV1E2E00000{idx}", "aid": 9000 + idx, "url": f"https://www.bilibili.com/video/BV1E2E00000{idx}"}

    async def feed(self, **kwargs) -> list[dict]:
        return []

    async def search(self, query: str, **kwargs) -> list[dict]:
        return []


@pytest.fixture
def tts_server_pair():
    """Two independent loopback TTS servers: (video_tts, broadcast_tts)."""
    video_srv = MockTTSServer()
    broadcast_srv = MockTTSServer()
    try:
        yield video_srv, broadcast_srv
    finally:
        video_srv.close()
        broadcast_srv.close()


def run_cli_subprocess(args: list[str], *, cwd: Path | None = None, timeout: float = 20.0) -> tuple[int, dict, str]:
    """Execute python -m console_tools inside sandbox guards and parse single-line JSON output."""
    proc = subprocess.run(
        [sys.executable, "-m", "console_tools", *args],
        cwd=str(cwd or Path.cwd()),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    raw = (proc.stdout or "").strip()
    last_line = raw.splitlines()[-1] if raw else "{}"
    try:
        parsed = json.loads(last_line)
    except Exception:
        parsed = {"ok": False, "raw_stdout": raw, "raw_stderr": proc.stderr}
    return proc.returncode, parsed, (proc.stderr or "")


def issue_worker_context(
    broker: ConsoleBroker,
    ctx_dir: Path,
    *,
    worker_id: str,
    scope: str = "onebot:acc:group:1001",
    input_id: int = 1,
    output_dir: Path | None = None,
) -> tuple[Path, str]:
    """Issue a real worker context file matching SubagentRuntime."""
    out = output_dir or (ctx_dir / f"out_{worker_id}")
    out.mkdir(parents=True, exist_ok=True)
    ctx_file = broker.issue_context(
        {
            "namespace": "e2e",
            "scope": scope,
            "session_key": "shared_main",
            "generation": 1,
            "sender_id": worker_id,
            "is_group": True,
            "conversation_id": scope.rsplit(":", 1)[-1],
            "main_agent": False,
            "turn_managed": True,
            "is_master": False,
            "agent_worker_id": worker_id,
            "agent_input_id": input_id,
            "output_dir": str(out),
            "artifact_roots": [str(out)],
        },
        ctx_dir,
    )
    token = json.loads(Path(ctx_file).read_text(encoding="utf-8"))["token"]
    return Path(ctx_file), token

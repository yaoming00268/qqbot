"""Start/stop only the independently installed, explicitly configured local engine."""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import subprocess
import time
from urllib.parse import urlsplit

import aiohttp

from voice_pcm import engine_lock, resolve_voice_home
from voice_text import VoiceError

logger = logging.getLogger(__name__)


def backend_config(config):
    if config.provider == "voicestudio" and config.voicestudio.local_bridge:
        return config.model_copy(update={"provider": "gpt_sovits_v2", "endpoint": config.voicestudio.backend_endpoint})
    return config


def backend_endpoint(config):
    return backend_config(config).endpoint


def runtime_directory(config=None, home=None):
    namespace = getattr(config, "process_namespace", "qq")
    rel = {"broadcast": "data/broadcast/voice", "video": "data/video/voice", "osu-live": "data/osu-live/voice"}.get(namespace, "data/voice")
    base = resolve_voice_home(home)
    return (base / rel).resolve()


def studio_status(config=None, *, home=None):
    import psutil
    try:
        data = json.loads((runtime_directory(config, home=home) / "studio-process.json").read_text(encoding="utf-8"))
        process = psutil.Process(data["pid"])
        if (abs(process.create_time() - data["create_time"]) > .01 or
                Path(process.exe()).resolve() != Path(data["python"]).resolve() or
                data["script"] not in process.cmdline() or data["config"] not in process.cmdline()):
            return {"running": False, "owned": False}
        return {**data, "running": True, "owned": True}
    except (OSError, ValueError, KeyError, psutil.Error):
        return {"running": False, "owned": False}


def _diagnose_log_tail(log_path, max_lines=8):
    """Extract the most informative error line(s) from an engine startup log."""
    try:
        lines = Path(log_path).read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    tail = [line.strip() for line in lines[-max_lines:] if line.strip()]
    for line in reversed(tail):
        if any(token in line for token in ("Error:", "Exception:", "ModuleNotFoundError", "ImportError", "OSError", "ValueError")):
            return line[:260]
    return tail[-1][:260] if tail else ""


def validate_engine_environment(config):
    """Inspect engine_python and its site-packages .pth references for broken links."""
    python = Path(config.engine_python).resolve()
    issues = []
    if not python.is_file():
        issues.append(f"engine_python 不存在：{python}")
        return {"ok": False, "python": str(python), "issues": issues}
    venv_root = python.parent.parent
    site_packages = venv_root / "Lib" / "site-packages"
    if site_packages.is_dir():
        for pth in sorted(site_packages.glob("*.pth")):
            try:
                for raw in pth.read_text(encoding="utf-8", errors="replace").splitlines():
                    line = raw.strip()
                    if not line or line.startswith("#") or line.startswith("import "):
                        continue
                    target = Path(line)
                    if not target.is_absolute():
                        target = (site_packages / target).resolve()
                    if not target.exists():
                        issues.append(f"{pth.name} 指向不存在的目录：{line}")
            except OSError as exc:
                logger.debug("读取 .pth 失败 %s: %s", pth, exc)
    return {"ok": not issues, "python": str(python), "issues": issues}


def start_studio(config, *, home=None):
    import psutil
    from runtime_paths import resource_path
    resolved_home = resolve_voice_home(home)
    parsed = urlsplit(config.endpoint)
    if not config.voicestudio.local_bridge or parsed.hostname not in ("127.0.0.1", "localhost") or parsed.path.strip("/"):
        raise VoiceError("自动启动 VoiceStudio 仅支持本机轻量服务；完整或远程服务请自行启动。")
    be_parsed = urlsplit(config.voicestudio.backend_endpoint)
    if (parsed.scheme, "127.0.0.1" if parsed.hostname in ("localhost", "127.0.0.1") else parsed.hostname, parsed.port or 80) == (
            be_parsed.scheme, "127.0.0.1" if be_parsed.hostname in ("localhost", "127.0.0.1") else be_parsed.hostname, be_parsed.port or 80):
        raise VoiceError("VoiceStudio 前端与原生后端端口冲突，请修改为不同端口。")
    status = studio_status(config, home=resolved_home)
    identity = config.model_dump(mode="json")
    for key in ("engine_python", "engine_directory", "engine_config", "catalog_path", "cache_dir"):
        p = Path(identity[key])
        identity[key] = str((p if p.is_absolute() else resolved_home / p).resolve())
    src_p = Path(identity["voicestudio"]["source_directory"])
    identity["voicestudio"]["source_directory"] = str((src_p if src_p.is_absolute() else resolved_home / src_p).resolve())
    # Playback and final-file caching do not change the inference service.
    signature = {key: value for key, value in identity.items() if key not in (
        "singing", "training", "enabled", "provider", "character", "default_language", "speed", "auto_start",
        "reuse_audio", "streaming", "bit_rate", "crossfade_ms", "pause_ms", "chunk_chars",
        "delivery_mode", "max_ahead_seconds", "queue_blocks")}
    worker = resource_path("voice_runtime/voicestudio_bridge.py") if getattr(__import__("sys"), "frozen", False) else Path(__file__).with_name("voicestudio_bridge.py")
    worker_stamp = [str(worker.resolve()), worker.stat().st_size, worker.stat().st_mtime_ns]
    if status["running"]:
        if status.get("endpoint") != config.endpoint or status.get("settings") != signature or status.get("worker_stamp") != worker_stamp:
            stop_studio(config, home=resolved_home)
        else:
            return status
    directory = Path(identity["voicestudio"]["source_directory"]).resolve()
    if not (directory / "backend/services/tts_backend.py").is_file():
        raise VoiceError("VoiceStudio 尚未安装，请先运行 voice.bat studio-setup。")
    settings = runtime_directory(config, home=resolved_home) / "studio-config.json"
    settings.parent.mkdir(parents=True, exist_ok=True)
    temp = settings.with_suffix(".tmp")
    temp.write_text(json.dumps(identity, ensure_ascii=False, indent=2), encoding="utf-8")
    temp.replace(settings)
    python = Path(identity["engine_python"]).resolve()
    log = settings.with_name("studio-engine.log")
    pythonpath = os.pathsep.join(part for part in (str(worker.resolve().parent), os.environ.get("PYTHONPATH", "")) if part)
    with log.open("ab") as stream:
        process = subprocess.Popen([str(python), "-X", "utf8", str(worker), "--home", str(resolved_home),
            "--config", str(settings), "--port", str(parsed.port or 9881)], cwd=resolved_home,
            stdin=subprocess.DEVNULL, stdout=stream, stderr=subprocess.STDOUT,
            env={**os.environ, "PYTHONUTF8": "1", "PYTHONPATH": pythonpath},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    owned = psutil.Process(process.pid)
    data = {"pid": owned.pid, "create_time": owned.create_time(), "python": str(python), "script": str(worker),
            "config": str(settings), "endpoint": config.endpoint, "settings": signature, "worker_stamp": worker_stamp, "log": str(log)}
    path = settings.with_name("studio-process.json")
    path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    return {**data, "owned": True, "running": True}


def stop_studio(config=None, *, home=None):
    import psutil
    status = studio_status(config, home=home)
    if status["running"]:
        process = psutil.Process(status["pid"])
        children = [*reversed(process.children(recursive=True)), process]
        for child in children:
            with __import__("contextlib").suppress(psutil.NoSuchProcess):
                child.terminate()
        _, alive = psutil.wait_procs(children, timeout=5)
        for child in alive:
            with __import__("contextlib").suppress(psutil.NoSuchProcess):
                child.kill()
    return {"running": False, "owned": status.get("owned", False)}


async def ready_studio(config, *, check_current=None, home=None):
    resolved_home = resolve_voice_home(home)
    await ready(backend_config(config), check_current=check_current, home=resolved_home)
    async with engine_lock("studio-start:" + config.endpoint, home=resolved_home):
        await asyncio.to_thread(start_studio, config, home=resolved_home)
        for _ in range(100):
            if check_current:
                check_current()
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=1)) as client:
                    async with client.get(config.endpoint + "/health", allow_redirects=False) as response:
                        health = await response.json()
                        if response.status == 200 and health.get("integration") == "qqbot-voicestudio":
                            return {"running": True, "reused": True, "health": health}
            except (aiohttp.ClientError, TimeoutError, ValueError) as exc:
                logger.debug("等待 VoiceStudio 就绪: %s", exc)
            if not studio_status(config, home=resolved_home)["running"]:
                log_path = runtime_directory(config, home=resolved_home) / "studio-engine.log"
                detail = _diagnose_log_tail(log_path)
                suffix = f"（{detail}）" if detail else ""
                raise VoiceError("VoiceStudio 启动后退出，请查看 " + str(log_path) + suffix)
            await asyncio.sleep(.2)
    raise VoiceError("VoiceStudio 尚未就绪，请查看 " + str(runtime_directory(config, home=resolved_home) / "studio-engine.log"))


def state_path(config=None, home=None):
    path = runtime_directory(config, home=home) / "engine-process.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def _engine_status_with_process(config=None, *, home=None):
    import psutil
    try:
        data = json.loads(state_path(config, home=home).read_text(encoding="utf-8"))
        process = psutil.Process(data["pid"])
        if abs(process.create_time() - data["create_time"]) > 0.01 or process.exe().casefold() != data["python"].casefold():
            return {"owned": False, "running": False}, None
        arguments = process.cmdline()
        if data["script"] not in arguments or data["config"] not in arguments:
            return {"owned": False, "running": False}, None
        return {**data, "owned": True, "running": process.is_running()}, process
    except (OSError, ValueError, KeyError, psutil.Error):
        return {"owned": False, "running": False}, None


def engine_status(config=None, *, home=None):
    return _engine_status_with_process(config, home=home)[0]


def start_engine(config, *, on_started=None, home=None):
    import psutil
    resolved_home = resolve_voice_home(home)
    status = engine_status(config, home=resolved_home)
    if status["running"]:
        if status.get("endpoint") != config.endpoint:
            raise VoiceError("已有本地引擎使用另一个接口地址；请先停止该引擎再切换地址。")
        return status
    parsed = urlsplit(config.endpoint)
    if config.provider != "gpt_sovits_v2" or parsed.hostname not in ("127.0.0.1", "localhost", "::1") or parsed.path.strip("/"):
        raise VoiceError("自动启动仅支持本机 api_v2 根地址；远程或角色接口请启动对应服务。")
    def _res(val):
        p = Path(val)
        return (p if p.is_absolute() else resolved_home / p).resolve()
    python = _res(config.engine_python)
    directory = _res(config.engine_directory)
    script, settings = directory / "api_v2.py", _res(config.engine_config)
    if not all(path.is_file() for path in (python, script, settings)):
        raise VoiceError("独立语音引擎尚未安装完整，请检查 Python、引擎目录与推理配置。")
    log = state_path(config, home=resolved_home).parent / "engine.log"
    with log.open("ab") as output:
        process = subprocess.Popen([str(python), "-X", "utf8", str(script), "-a", parsed.hostname,
            "-p", str(parsed.port or 9880), "-c", str(settings)], cwd=directory,
            stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
            env={**os.environ, "NLTK_DATA": str(directory.parent / "nltk_data")},
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    owned = None
    try:
        owned = psutil.Process(process.pid)
        data = {"pid": process.pid, "create_time": owned.create_time(), "python": str(python),
            "script": str(script), "config": str(settings), "endpoint": config.endpoint, "log": str(log), "started_at": time.time()}
        if on_started: on_started(owned, dict(data))
        path = state_path(config, home=resolved_home)
        temp = path.with_suffix(".tmp")
        temp.write_text(json.dumps(data, indent=2), encoding="utf-8")
        temp.replace(path)
        return {**data, "running": True, "owned": True}
    except BaseException:
        if owned is not None:
            _stop_owned_process(owned)
        else:
            try: process.terminate(); process.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired) as exc: logger.debug("终止未就绪语音进程失败: %s", exc)
        raise


def _stop_owned_process(process):
    """Stop only this verified Process object and its descendants."""
    import psutil
    try:
        processes = [*reversed(process.children(recursive=True)), process]
    except psutil.NoSuchProcess:
        return
    for target in processes:
        try: target.terminate()
        except psutil.NoSuchProcess: logger.debug("子进程已退出")
    _, alive = psutil.wait_procs(processes, timeout=10)
    for target in alive:
        try: target.kill()
        except psutil.NoSuchProcess: logger.debug("子进程在 kill 前已退出")
    psutil.wait_procs(alive, timeout=5)


def stop_engine(config=None, *, expected_identity=None, home=None):
    status, process = _engine_status_with_process(config, home=home)
    if expected_identity is not None and (status.get("pid"), status.get("create_time"), status.get("endpoint")) != expected_identity:
        return {**status, "stopped": False, "reason": "identity_changed"}
    if not status["running"] or process is None:
        return status
    _stop_owned_process(process)
    return {"running": False, "owned": True, "stopped_pid": status["pid"]}


async def ready(config, *, check_current=None, on_started=None, home=None):
    resolved_home = resolve_voice_home(home)
    if config.provider == "voicestudio":
        if not config.voicestudio.local_bridge:
            return {"running": True, "managed": False}
        return await ready_studio(config, check_current=check_current, home=resolved_home)
    async def reachable():
        try:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=1)) as client:
                async with client.get(config.endpoint + "/openapi.json", allow_redirects=False) as response:
                    data = await response.json()
                    return response.status == 200 and "/tts" in data.get("paths", {})
        except (aiohttp.ClientError, TimeoutError, ValueError):
            return False
    if await reachable():
        return {**engine_status(config, home=resolved_home), "running": True, "reused": True}
    async with engine_lock("start:" + config.endpoint, home=resolved_home):
        if await reachable():
            return {"running": True, "reused": True}
        extra = {"on_started": on_started} if on_started is not None else {}
        if home is not None:
            extra["home"] = resolved_home
        startup = asyncio.create_task(asyncio.to_thread(start_engine, config, **extra))
        try:
            status = await asyncio.shield(startup)
        except asyncio.CancelledError:
            while not startup.done():
                try: await asyncio.shield(startup)
                except asyncio.CancelledError: continue
                except BaseException as exc: logger.debug("取消等待引擎启动: %s", exc); break
            if startup.done():
                try: startup.result()
                except BaseException as exc: logger.debug("已取消的引擎启动异常: %s", exc)
            raise
        for _ in range(180):
            if check_current:
                check_current()
            if await reachable():
                return {**status, "ready": True}
            if not engine_status(config, home=resolved_home)["running"]:
                log_path = runtime_directory(config, home=resolved_home) / "engine.log"
                detail = _diagnose_log_tail(log_path)
                suffix = f"（{detail}）" if detail else ""
                raise VoiceError("语音引擎启动后退出，请查看 " + str(log_path) + suffix)
            await asyncio.sleep(0.5)
        raise VoiceError("语音引擎尚未就绪，进程和日志已保留。")

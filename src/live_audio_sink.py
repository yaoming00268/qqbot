"""Owned long-lived local WAV sink for the selected live room; never starts a stream."""
from __future__ import annotations
import asyncio,json,logging,os,sys,time,wave,winsound,sqlite3
from contextlib import closing
from pathlib import Path
import psutil
from bilibili_adapter import BilibiliAdapter
from config import AppConfig
from osu_telemetry_mcp import own_audio_session
from osu_telemetry_worker import publish_latest
from live_events import ROOM, storage_root

logger = logging.getLogger(__name__)
_CONFIG_CACHE: dict[Path, tuple[tuple[int, int], AppConfig]] = {}


def _load_config(home: Path) -> AppConfig:
    cfg_path = home / "config.yaml"
    try:
        st = cfg_path.stat()
        stamp = (st.st_mtime_ns, st.st_size)
    except OSError:
        stamp = None
    cached = _CONFIG_CACHE.get(home)
    if stamp is not None and cached is not None and cached[0] == stamp:
        return cached[1]
    cfg = AppConfig.load(str(cfg_path))
    if stamp is not None:
        _CONFIG_CACHE[home] = (stamp, cfg)
    return cfg


def local_enabled(home):
    try:
        config = _load_config(home)
        x = json.loads((storage_root(home, config) / "control.json").read_text(encoding="utf8"))
        return x.get("enabled") is True and x.get("stop") is not True
    except (OSError, ValueError):
        return False


def parent_alive(pid, created):
    try:
        return abs(psutil.Process(pid).create_time() - created) < 0.01
    except psutil.Error:
        return False


async def available(home):
    try:
        config = _load_config(home)
        control = json.loads((storage_root(home, config) / "control.json").read_text(encoding="utf8"))
        room_id = int(getattr(config.bilibili, "room_id", 0) or 0) or (int(ROOM) if str(ROOM).isdigit() else 0)
        if control.get("enabled") is not True or control.get("stop") is True or not config.bilibili.enabled or room_id <= 0:
            return False
        cred = Path(config.bilibili.credentials_file)
        cred_path = cred if cred.is_absolute() else home / cred
        data = await asyncio.wait_for(BilibiliAdapter(cred_path).room_info(room_id), timeout=5)
        return data.get("live_status") == 1
    except Exception as exc:
        logger.debug("检查直播间在线状态失败: %s", exc)
        return False


async def async_main():
    home = Path(sys.argv[1]).resolve()
    root = Path(sys.argv[2]).resolve()
    pid = int(sys.argv[3])
    created = float(sys.argv[4])
    database = Path(sys.argv[5]).resolve()
    config = _load_config(home)
    data_root = storage_root(home, config)
    if root.parent != data_root or database != data_root.parent / "main_chat/console.sqlite3":
        raise ValueError("invalid sink directory")
    initialized = False
    while parent_alive(pid, created) and not (root / "stop.request").exists():
        request = root / "audio-request.json"
        if not request.exists():
            await asyncio.sleep(.1)
            continue
        data = {}
        started = False
        try:
            data = json.loads(request.read_text(encoding="utf8"))
            request.unlink()
            path = Path(data["path"]).resolve()
            if not path.is_relative_to(root) or path.suffix.lower() != ".wav" or not path.is_file():
                raise ValueError("invalid wav")
            if not await available(home) or not parent_alive(pid, created) or (root / "stop.request").exists():
                raise PermissionError("live closed")
            if not initialized:
                own_audio_session(unmute=True)
                initialized = True
                # Fresh room check after initial audio setup, immediately before playback.
                if not await available(home) or not parent_alive(pid, created) or (root / "stop.request").exists():
                    raise PermissionError("live closed")
            with wave.open(str(path), "rb") as f:
                seconds = f.getnframes() / f.getframerate()
            superseded_by_analysis = False
            with closing(sqlite3.connect(database, timeout=5)) as db:
                with db:
                    db.execute("BEGIN IMMEDIATE")
                    row = db.execute("SELECT o.state,e.kind,e.namespace FROM live_outgoing o JOIN live_events e ON e.id=o.event_id WHERE o.id=?", (data["id"],)).fetchone()
                    if not row or row[0] != "speaking":
                        raise PermissionError("speech superseded")
                    if row[1] == "idle" and db.execute("SELECT 1 FROM live_events WHERE namespace=? AND kind='analysis' AND state IN ('queued','running') LIMIT 1", (row[2],)).fetchone():
                        db.execute("UPDATE live_outgoing SET state='superseded' WHERE id=?", (data["id"],))
                        superseded_by_analysis = True
                    else:
                        db.execute("UPDATE live_outgoing SET state='playing' WHERE id=? AND state='speaking'", (data["id"],))
            if superseded_by_analysis:
                raise PermissionError("analysis pending")
            winsound.PlaySound(str(path), winsound.SND_FILENAME | winsound.SND_ASYNC)
            started = True
            begin = time.monotonic()
            while time.monotonic() - begin < seconds:
                if (root / "stop.request").exists() or not parent_alive(pid, created) or not local_enabled(home):
                    winsound.PlaySound(None, winsound.SND_PURGE)
                    raise InterruptedError("stopped")
                await asyncio.sleep(.1)
            result = {"id": data["id"], "state": "played"}
        except Exception as error:
            result = {"id": data.get("id", ""), "state": "unknown" if started else "cancelled", "error": type(error).__name__}
        publish_latest(root / "audio-response.json", result)
    winsound.PlaySound(None, winsound.SND_PURGE)


def main():
    asyncio.run(async_main())


if __name__ == "__main__":
    main()

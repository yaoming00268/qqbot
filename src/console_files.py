"""Receive QQ uploads through a scoped console request, without model work."""
from __future__ import annotations

import asyncio
import hashlib
from pathlib import Path

from console_tools.files import ConsoleFileError, safe_file_name
from media_downloader import download_url, public_url, sha256_file


def _infer_magic_suffix(path: Path) -> str:
    try:
        with path.open("rb") as fh:
            head = fh.read(64)
    except OSError:
        return ""
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return ".mov" if head[8:12] == b"qt  " else ".mp4"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return ".webm" if b"webm" in head.lower() else ".mkv"
    if head.startswith(b"FLV"):
        return ".flv"
    if head.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if head.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    if len(head) >= 12 and head[:4] == b"RIFF":
        if head[8:12] == b"WEBP":
            return ".webp"
        if head[8:12] == b"WAVE":
            return ".wav"
    if head.startswith((b"GIF87a", b"GIF89a")):
        return ".gif"
    if head.startswith(b"%PDF-"):
        return ".pdf"
    if head.startswith(b"OggS"):
        return ".ogg"
    if head.startswith(b"fLaC"):
        return ".flac"
    if head.startswith(b"ID3") or (len(head) >= 2 and head[0] == 0xFF and (head[1] & 0xE0) == 0xE0):
        return ".mp3"
    return ""


def _resolve_received_name(broker, token, record, target: Path) -> str:
    info = record.get("info") or {}
    base_name = safe_file_name(info.get("name") or "file")
    if Path(base_name).suffix:
        return base_name
    rec_size = int(info.get("size") or 0)
    if rec_size <= 0 and target.is_file():
        try:
            rec_size = target.stat().st_size
        except OSError:
            rec_size = 0
    rec_id = record.get("id") or info.get("file_id") or ""
    rec_created = record.get("created")
    if rec_size > 0 and hasattr(broker, "inbox"):
        try:
            siblings = broker.inbox(token, limit=20)
        except Exception:
            siblings = []
        for sib in siblings or []:
            if not isinstance(sib, dict):
                continue
            sib_id = sib.get("file_id") or sib.get("id") or ""
            if sib_id and sib_id == rec_id:
                continue
            if int(sib.get("size") or 0) != rec_size:
                continue
            sib_name = safe_file_name(sib.get("name") or "")
            if not Path(sib_name).suffix:
                continue
            if rec_created is not None and sib_id and hasattr(broker, "attachment"):
                try:
                    sib_rec = broker.attachment(token, sib_id)
                    sib_created = sib_rec.get("created")
                    if sib_created is not None and abs(float(sib_created) - float(rec_created)) > 120:
                        continue
                except Exception:
                    pass
            return sib_name
    if target.is_file():
        suffix = _infer_magic_suffix(target)
        if suffix:
            return base_name + suffix
    return base_name


async def receive_qq_file(client, broker, token, file_id, ctx):
    record = broker.attachment(token, file_id)
    info = record["info"]
    config = client._get_media_service().config
    root = Path(config.cache_dir).resolve() / "received" / hashlib.sha256(ctx.scope.encode()).hexdigest()[:20]
    file_dir = (root / file_id).resolve()
    target = file_dir / safe_file_name(info["name"])
    cached = target
    if info.get("local_path"):
        try:
            cand = Path(info["local_path"]).resolve()
            if cand.is_relative_to(file_dir) and cand.is_file():
                cached = cand
        except (OSError, ValueError):
            pass
    if cached.is_file() and info.get("sha256"):
        if await asyncio.to_thread(sha256_file, cached) == info["sha256"]:
            out_name = info["name"]
            if not Path(safe_file_name(out_name)).suffix or not cached.suffix:
                better_name = _resolve_received_name(broker, token, record, cached)
                if better_name and better_name != cached.name:
                    new_path = file_dir / better_name
                    cached.replace(new_path)
                    cached = new_path
                    out_name = better_name
                    broker.save_received_file(token, file_id, name=better_name, local_path=str(cached), sha256=info["sha256"])
            return {"file_id": file_id, "name": out_name, "local_path": str(cached),
                    "size": cached.stat().st_size, "sha256": info["sha256"], "state": "received"}
    limit = config.max_file_mb * 1024 * 1024
    if info["size"] > limit:
        raise ConsoleFileError("FILE_TOO_LARGE", "上传文件超过接收大小限制。")
    url = info.get("url")
    if info.get("native_id") and ctx.transport == "onebot":
        video = info.get("media_type") == "video"
        action = "get_video" if video else "get_group_file_url" if ctx.is_group else "get_private_file_url"
        params = {"file" if video else "file_id": info["native_id"]}
        if ctx.is_group and not video:
            params.update(group_id=int(ctx.conversation_id), busid=info["busid"])
        try:
            response = await client.send_action(action, params)
            url = (response.get("data") or {}).get("url") or url
        except Exception:
            if not url:
                raise
    if not url:
        raise ConsoleFileError("FILE_URL_UNAVAILABLE", "网关没有返回文件下载地址。", "请重新上传文件后使用新的 file_id。")
    ctx.check_current()
    target.parent.mkdir(parents=True, exist_ok=True)
    await download_url(public_url(url), target, max_bytes=limit, timeout=config.download_timeout_seconds)
    ctx.check_current()
    if info["size"] and target.stat().st_size != info["size"]:
        target.unlink(missing_ok=True)
        raise ConsoleFileError("FILE_SIZE_MISMATCH", "下载文件大小与 QQ 上传记录不一致。", "重新接收或让群友重新上传。")
    better_name = _resolve_received_name(broker, token, record, target)
    if better_name and better_name != target.name:
        new_target = file_dir / better_name
        target.replace(new_target)
        target = new_target
    digest = await asyncio.to_thread(sha256_file, target)
    broker.save_received_file(token, file_id, name=better_name, local_path=str(target), sha256=digest)
    return {"file_id": file_id, "name": better_name, "local_path": str(target),
            "size": target.stat().st_size, "sha256": digest, "state": "received"}

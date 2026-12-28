"""Pinned public model assets with resumable ranges and LFS digest validation."""
from __future__ import annotations
from concurrent.futures import ThreadPoolExecutor
import hashlib
import os
from pathlib import Path
import shutil
import time
from urllib.parse import quote


def download_hf_ranges(
    url: str,
    target: Path,
    size: int,
    *,
    block_bytes: int = 8 * 1024 * 1024,
    max_workers: int = 8,
    retries: int = 6,
    trust_env: bool = True,
    on_progress=None,
    on_retry=None,
    read_timeout: int = 30,
) -> tuple[Path, list[Path]]:
    """Download a HuggingFace LFS blob in validated byte ranges and assemble into `target.assembled`."""
    import requests
    parts = target.with_name(target.name + ".chunks")
    parts.mkdir(exist_ok=True)
    bounds = [(i, min(i + block_bytes, size) - 1) for i in range(0, size, block_bytes)]

    def fetch(pair):
        start, end = pair
        final = parts / str(start)
        if final.is_file() and final.stat().st_size == end - start + 1:
            return final
        temporary = final.with_suffix(".part")
        session = requests.Session()
        session.trust_env = trust_env
        try:
            for attempt in range(retries):
                have = temporary.stat().st_size if temporary.exists() else 0
                if have == end - start + 1:
                    temporary.replace(final)
                    return final
                if have > end - start + 1:
                    temporary.unlink()
                    have = 0
                try:
                    offset = start + have
                    with session.get(
                        url,
                        params={"qqbot_range": f"{offset}-{end}"},
                        headers={"Range": f"bytes={offset}-{end}"},
                        stream=True,
                        timeout=(20, read_timeout),
                    ) as response:
                        response.raise_for_status()
                        if response.status_code != 206 or response.headers.get("Content-Range") != f"bytes {offset}-{end}/{size}":
                            raise ValueError("模型下载服务器返回了错误的范围。")
                        with temporary.open("ab") as output:
                            for data in response.iter_content(1024 * 1024):
                                have += len(data)
                                if have > end - start + 1:
                                    raise ValueError("模型下载数据超过请求范围。")
                                output.write(data)
                    if have != end - start + 1:
                        raise ValueError("模型下载数据块不完整。")
                    temporary.replace(final)
                    if on_progress:
                        on_progress(sum(p.stat().st_size for p in parts.iterdir() if p.is_file() and p.suffix != ".part"))
                    return final
                except (requests.RequestException, ValueError) as error:
                    if on_retry:
                        on_retry(start, attempt, retries, error)
                    if attempt == retries - 1:
                        raise
                    time.sleep(attempt + 1)
        finally:
            session.close()

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        pieces = list(pool.map(fetch, bounds))
    assembled = target.with_name(target.name + ".assembled")
    with assembled.open("wb") as output:
        for piece in pieces:
            with piece.open("rb") as source:
                shutil.copyfileobj(source, output, 1024 * 1024)
    return assembled, pieces


def download_model(repo, target, names, *, emit=lambda *a, **k: None):
    import requests
    response = requests.get("https://huggingface.co/api/models/" + repo, params={"blobs": "true"}, timeout=45)
    response.raise_for_status()
    info = response.json()
    revision = info["sha"]
    indexed = {r["rfilename"]:r for r in info["siblings"]}
    target = Path(target)
    target.mkdir(parents=True, exist_ok=True)
    records = {}
    def digest(path):
        with path.open("rb") as stream:
            return hashlib.file_digest(stream, "sha256").hexdigest()
    for name in names:
        row = indexed.get(name)
        if row is None:
            if name in ("preprocessor_config.json", "vocabulary.json", "vocabulary.txt"):
                continue
            raise ValueError("官方模型仓库缺少资产：" + name)
        relative = Path(name)
        if relative.is_absolute() or ".." in relative.parts:
            raise ValueError("模型仓库包含非法路径。")
        path = target / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        expected = row.get("lfs", {}).get("sha256")
        size = row.get("size") or row.get("lfs", {}).get("size")
        if not (path.is_file() and expected and path.stat().st_size == size and digest(path) == expected):
            emit("downloading", file=name, bytes=size)
            url = "https://huggingface.co/" + repo + "/resolve/" + revision + "/" + quote(name)
            assembled = path.with_name(path.name + ".assembled")
            if size and size > 16*1024*1024:
                assembled, _ = download_hf_ranges(
                    url, path, size, block_bytes=8 * 1024 * 1024, max_workers=8, retries=6, read_timeout=30,
                    on_progress=lambda completed: emit("download-progress", file=name, completed=completed, total=size),
                )
            else:
                with requests.get(url, timeout=(20,90),stream=True) as response:
                    response.raise_for_status()
                    with assembled.open("wb") as output:
                        for data in response.iter_content(1024*1024):
                            output.write(data)
            actual = digest(assembled)
            if size and assembled.stat().st_size != size or expected and actual != expected:
                raise ValueError("官方资产大小或 SHA256 校验失败："+name)
            assembled.replace(path)
        records[name] = {"path":str(path),"sha256":digest(path),"size":path.stat().st_size}
    return {"repository":repo,"revision":revision,"files":records}

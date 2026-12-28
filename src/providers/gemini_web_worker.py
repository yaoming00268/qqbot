# -*- coding: utf-8 -*-
"""QQBot adapter for the Rust + WebView2 `gemini-web-mcp` bridge (`gemini-web-worker`).

Ports the full workflow into QQBot:
- Silent daemon auto-discovery & startup (`CREATE_NO_WINDOW`) via `daemon.json` + `X-Bridge-Token`
- Prompt humanization (`none` / `light` / `natural`) with code/URL protection
- DAG cycle & missing-dependency validation before parallel batch dispatch
- Explicit context retention (`keep_context`) vs anti-crash remote chat deletion
- Google Drive artifact listing & collection (`gdrive` readonly / WebView2 session)
- Shared async AI backend contract (`GeminiWebWorkerClient`) for QQBot chat sessions
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import shutil
import subprocess
import time
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import quote
import uuid

import aiohttp

from gemini_web_worker_config import GeminiWebWorkerConfig
from providers.base import (
    BaseSession,
    SessionStore,
    close_http_session_safe,
    normalize_timeout,
)

logger = logging.getLogger("GeminiWebWorker")

WorkerSession = BaseSession


def resolve_worker_binary(explicit: str = "") -> Optional[Path]:
    """Locate `gemini-web-mcp.exe` across config, env, skill record, default dirs, and PATH."""
    candidates: List[Path] = []
    if explicit and explicit.strip():
        candidates.append(Path(explicit.strip()))
    env_bin = os.environ.get("GEMINI_WEB_MCP_BIN", "").strip()
    if env_bin:
        candidates.append(Path(env_bin))
    user_profile = os.environ.get("USERPROFILE", "").strip()
    if user_profile:
        bin_txt = Path(user_profile) / ".gemini" / "config" / "skills" / "gemini-web-worker" / "bin-path.txt"
        if bin_txt.is_file():
            try:
                recorded = bin_txt.read_text(encoding="utf-8-sig").strip()
                if recorded:
                    candidates.append(Path(recorded))
            except OSError as exc:
                logger.debug("Ignoring unreadable gemini-web-worker bin-path.txt: %s", exc)
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app:
        candidates.append(Path(local_app) / "gemini-web-mcp" / "gemini-web-mcp.exe")
    for cand in candidates:
        if cand.is_file():
            return cand
    found = shutil.which("gemini-web-mcp.exe") or shutil.which("gemini-web-mcp")
    return Path(found) if found else None


def resolve_worker_data_dir(explicit: str = "") -> Path:
    """Locate the `gemini-web-mcp` data directory storing `daemon.json`."""
    if explicit and explicit.strip():
        return Path(explicit.strip())
    env_dir = os.environ.get("GWM_DATA_DIR", "").strip()
    if env_dir:
        return Path(env_dir)
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA", "").strip()
        if local_app:
            return Path(local_app) / "gemini-web-mcp"
    else:
        return Path.home() / ".local" / "share" / "gemini-web-mcp"
    return Path("data/gemini_web_worker")


def _is_pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        import psutil
        return psutil.pid_exists(pid)
    except Exception:
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False


def validate_subtask_dag(subtasks: List[Dict[str, Any]]) -> List[str]:
    """Validate unique IDs, existing dependencies, and acyclicity. Returns topo order."""
    if not subtasks:
        raise ValueError("subtasks 列表不能为空。")
    ids: List[str] = []
    deps_map: Dict[str, List[str]] = {}
    seen: set[str] = set()
    for idx, item in enumerate(subtasks):
        if not isinstance(item, dict):
            raise ValueError(f"subtasks[{idx}] 必须是对象。")
        prompt = str(item.get("prompt") or "").strip()
        if not prompt:
            raise ValueError(f"subtasks[{idx}].prompt 不能为空。")
        sid = str(item.get("subtask_id") or "").strip() or f"subtask_{idx + 1}"
        if sid in seen:
            raise ValueError(f"重复的 subtask_id: {sid}")
        seen.add(sid)
        raw_deps = item.get("depends_on") or []
        deps = [str(d).strip() for d in raw_deps if str(d).strip()]
        deps_map[sid] = deps
        ids.append(sid)

    for sid, deps in deps_map.items():
        for dep in deps:
            if dep == sid:
                raise ValueError(f"子任务 '{sid}' 不能依赖自身。")
            if dep not in seen:
                raise ValueError(f"子任务 '{sid}' 依赖不存在的 subtask_id: '{dep}'")

    state: Dict[str, int] = {}
    order: List[str] = []

    def _visit(node: str) -> None:
        st = state.get(node, 0)
        if st == 1:
            raise ValueError(f"检测到子任务 DAG 循环依赖，涉及节点: '{node}'")
        if st == 2:
            return
        state[node] = 1
        for dep in deps_map.get(node, ()):
            _visit(dep)
        state[node] = 2
        order.append(node)

    for sid in ids:
        _visit(sid)
    return order


def auto_select_model(hint: str = "") -> str:
    """Route visual/frontend/creative tasks to `neon` and backend/reasoning/research to `helium`."""
    low = str(hint or "").strip().lower()
    if low in ("neon", "helium", "auto"):
        return low
    if any(k in low for k in ("image", "video", "ui", "css", "svg", "frontend", "design", "canvas", "visual", "画", "图", "视频")):
        return "neon"
    if any(k in low for k in ("search", "research", "code", "rust", "backend", "arch", "debug", "refactor", "分析", "代码", "架构", "搜索")):
        return "helium"
    return "auto"


def capability_to_worker_spec(capability: str, explicit_model: str = "") -> Tuple[str, str]:
    """Map QQBot web-task capability to `(task_mode, model)` for `gemini-web-mcp`."""
    cap = str(capability or "task").strip().lower()
    mode_map = {
        "task": "task",
        "chat": "default",
        "web_search": "fast",
        "deep_research": "deep_research",
        "canvas": "canvas",
        "image_gen": "task",
        "image_edit": "task",
        "video_gen": "task",
        "audio_gen": "task",
        "music_gen": "task",
    }
    task_mode = mode_map.get(cap, "task")
    model = str(explicit_model or "").strip().lower()
    if model not in ("auto", "neon", "helium"):
        model = auto_select_model(cap)
    return task_mode, model


def build_attachment_specs(
    attachments: Optional[List[Any]] = None,
    images: Optional[List[Any]] = None,
    drive_files: Optional[List[Any]] = None,
) -> List[Dict[str, Any]]:
    """Normalize local files, images, and Google Drive refs into `gemini-web-mcp` `AttachmentSpec` objects."""
    specs: List[Dict[str, Any]] = []

    def _add(items: Optional[List[Any]], default_kind: str) -> None:
        if not items:
            return
        for item in items:
            if isinstance(item, dict):
                spec = {k: v for k, v in item.items() if v is not None and v != ""}
                if spec:
                    spec.setdefault("kind", default_kind)
                    specs.append(spec)
                continue
            text = str(item or "").strip()
            if not text:
                continue
            if default_kind in ("drive", "drive_link"):
                specs.append({"kind": default_kind, "drive_url": text})
            else:
                specs.append({"kind": default_kind, "path": text})

    _add(attachments, "file")
    _add(images, "image")
    _add(drive_files, "drive")
    return specs


def extract_worker_output(rec: Dict[str, Any]) -> str:
    """Read best available output text from a `gemini-web-mcp` conversation record or local artifact."""
    if not isinstance(rec, dict):
        return ""
    for key in ("drive_artifact",):
        da = rec.get(key)
        if isinstance(da, dict):
            lp = str(da.get("local_path") or "").strip()
            if lp and Path(lp).is_file():
                try:
                    content = Path(lp).read_text(encoding="utf-8", errors="replace").strip()
                    if content:
                        return content
                except OSError:
                    pass
    art = str(rec.get("artifact_path") or "").strip()
    if art and Path(art).is_file():
        try:
            content = Path(art).read_text(encoding="utf-8", errors="replace").strip()
            if content:
                return content
        except OSError:
            pass
    return str(rec.get("latest_response") or rec.get("output") or "").strip()


class GeminiWebWorkerBridge:
    """Async/sync loopback HTTP client for `gemini-web-mcp`."""

    def __init__(self, config: Optional[GeminiWebWorkerConfig] = None):
        self.config = config or GeminiWebWorkerConfig()
        self._http: Optional[aiohttp.ClientSession] = None
        self._http_loop: Optional[asyncio.AbstractEventLoop] = None

    @property
    def data_dir(self) -> Path:
        return resolve_worker_data_dir(self.config.data_dir)

    @property
    def binary_path(self) -> Optional[Path]:
        return resolve_worker_binary(self.config.binary_path)

    def read_live_daemon(self) -> Optional[Dict[str, Any]]:
        path = self.data_dir / "daemon.json"
        if not path.is_file():
            return None
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        pid = int(data.get("pid") or 0)
        port = int(data.get("port") or 0)
        token = str(data.get("token") or "")
        if pid > 0 and port > 0 and token and _is_pid_alive(pid):
            return data
        return None

    async def ensure_daemon(self, timeout: float = 12.0) -> Dict[str, Any]:
        info = self.read_live_daemon()
        if info is not None:
            return info
        if not self.config.auto_start_daemon:
            raise RuntimeError("gemini-web-mcp 后台守护未运行（auto_start_daemon=false）。")
        bin_path = self.binary_path
        if bin_path is None:
            raise RuntimeError(
                "未找到 gemini-web-mcp.exe；请设置 GEMINI_WEB_MCP_BIN 或在 config.yaml 配置 gemini_web_worker.binary_path。"
            )
        env = os.environ.copy()
        env["GWM_DATA_DIR"] = str(self.data_dir)
        kwargs: Dict[str, Any] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "env": env,
        }
        if os.name == "nt":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        subprocess.Popen([str(bin_path), "daemon"], **kwargs)

        deadline = time.monotonic() + max(2.0, timeout)
        while time.monotonic() < deadline:
            info = self.read_live_daemon()
            if info is not None:
                return info
            await asyncio.sleep(0.15)
        raise RuntimeError("等待 gemini-web-mcp daemon 启动超时。")

    async def _session(self) -> aiohttp.ClientSession:
        loop = asyncio.get_running_loop()
        if self._http is None or self._http.closed or self._http_loop is not loop:
            await close_http_session_safe(self._http, self._http_loop)
            self._http = aiohttp.ClientSession(
                timeout=aiohttp.ClientTimeout(total=normalize_timeout(self.config.request_timeout_seconds + 15.0))
            )
            self._http_loop = loop
        return self._http

    async def request(
        self,
        method: str,
        path: str,
        payload: Optional[Dict[str, Any]] = None,
        *,
        auto_start: bool = True,
        timeout: Optional[float] = None,
    ) -> Dict[str, Any]:
        info = await self.ensure_daemon() if auto_start else self.read_live_daemon()
        if info is None:
            raise RuntimeError("gemini-web-mcp 后台守护未运行。")
        host = str(info.get("host") or "127.0.0.1")
        port = int(info["port"])
        token = str(info["token"])
        url = f"http://{host}:{port}{path}"
        headers = {"X-Bridge-Token": token, "Accept": "application/json"}
        total = (
            self.config.request_timeout_seconds + 15.0
            if timeout is None
            else normalize_timeout(timeout)
        )
        req_timeout = aiohttp.ClientTimeout(total=total)
        sess = await self._session()
        async with sess.request(method.upper(), url, headers=headers, json=payload, timeout=req_timeout) as resp:
            raw_text = await resp.text()
            try:
                data = json.loads(raw_text)
            except ValueError as exc:
                raise RuntimeError(f"gemini-web-mcp 返回无效 JSON (HTTP {resp.status}): {raw_text[:200]}") from exc
            if resp.status >= 400 or (isinstance(data, dict) and data.get("ok") is False):
                err_msg = data.get("error") if isinstance(data, dict) else raw_text[:200]
                raise RuntimeError(f"gemini-web-mcp 调用失败 (HTTP {resp.status}): {err_msg}")
            return data

    async def health(self, *, auto_start: bool = False) -> Dict[str, Any]:
        info = self.read_live_daemon()
        if info is None and not auto_start:
            return {
                "ok": True,
                "daemon_running": False,
                "binary": str(self.binary_path) if self.binary_path else None,
                "data_dir": str(self.data_dir),
                "message": "后台守护尚未运行；派发任务时会自动静默拉起，如需登录可执行 /worker login。",
            }
        return await self.request("GET", "/api/health", auto_start=auto_start, timeout=5.0)

    async def preview_humanize(
        self,
        prompt: str,
        *,
        humanize_mode: Optional[str] = None,
        typing_preset: Optional[str] = None,
        drive_output: Optional[str] = None,
        subtask_id: str = "preview",
    ) -> Dict[str, Any]:
        return await self.request(
            "POST",
            "/api/preview_humanize",
            {
                "prompt": prompt,
                "humanize_mode": humanize_mode or self.config.default_humanize_mode,
                "typing_preset": typing_preset or self.config.default_typing_preset,
                "drive_output": drive_output or self.config.default_drive_output,
                "subtask_id": subtask_id,
            },
            auto_start=True,
            timeout=15.0,
        )

    async def submit_subtask(
        self,
        prompt: str,
        *,
        title: Optional[str] = None,
        subtask_id: Optional[str] = None,
        parent_task_id: Optional[str] = None,
        task_mode: Optional[str] = None,
        model: Optional[str] = None,
        attachments: Optional[List[str]] = None,
        images: Optional[List[str]] = None,
        drive_files: Optional[List[str]] = None,
        keep_context: Optional[bool] = None,
        auto_delete_on_collect: Optional[bool] = None,
        humanize_mode: Optional[str] = None,
        typing_preset: Optional[str] = None,
        drive_output: Optional[str] = None,
        drive_folder_id: Optional[str] = None,
        expected_output_format: Optional[str] = None,
        depends_on: Optional[List[str]] = None,
        wait: bool = False,
        wait_timeout_secs: Optional[int] = None,
    ) -> Dict[str, Any]:
        keep = self.config.default_keep_context if keep_context is None else bool(keep_context)
        auto_del = (not keep and self.config.default_auto_delete_on_collect) if auto_delete_on_collect is None else bool(auto_delete_on_collect)
        total_wait = int(wait_timeout_secs or self.config.request_timeout_seconds)
        step_wait = min(55, max(5, total_wait)) if wait else total_wait
        payload: Dict[str, Any] = {
            "prompt": prompt,
            "task_mode": task_mode or self.config.default_task_mode,
            "humanize_mode": humanize_mode or self.config.default_humanize_mode,
            "typing_preset": typing_preset or self.config.default_typing_preset,
            "drive_output": drive_output or self.config.default_drive_output,
            "keep_context": keep,
            "auto_delete_on_collect": auto_del,
            "depends_on": list(depends_on or []),
            "wait": bool(wait),
            "wait_timeout_secs": step_wait,
        }
        chosen_model = str(model or getattr(self.config, "default_model", "auto") or "").strip().lower()
        if chosen_model and chosen_model != "auto":
            payload["model"] = chosen_model
        attachment_specs = build_attachment_specs(
            attachments=attachments,
            images=images,
            drive_files=drive_files,
        )
        if attachment_specs:
            payload["attachments"] = attachment_specs
        if title:
            payload["title"] = title
        if subtask_id:
            payload["subtask_id"] = subtask_id
        if parent_task_id:
            payload["parent_task_id"] = parent_task_id
        if drive_folder_id:
            payload["drive_folder_id"] = drive_folder_id
        if expected_output_format:
            payload["expected_output_format"] = expected_output_format
        res = await self.request("POST", "/api/subtasks", payload, auto_start=True)
        if wait and total_wait > step_wait:
            res = await self._poll_wait_if_capped(res, total_timeout_secs=total_wait)
        return res

    async def wait_for_conversation(
        self,
        conv_id: str,
        *,
        timeout_secs: int = 55,
    ) -> Dict[str, Any]:
        capped = max(5, min(55, int(timeout_secs)))
        return await self.request(
            "POST",
            "/api/wait",
            {"conv_id": conv_id, "timeout_secs": capped},
            auto_start=False,
            timeout=float(capped + 15),
        )

    async def _poll_wait_if_capped(
        self,
        initial_res: Dict[str, Any],
        *,
        total_timeout_secs: int,
    ) -> Dict[str, Any]:
        """Honor gemini-web-mcp's 55s wait cap by continuing to poll when `next_action == 'poll_wait'`."""
        res = initial_res
        deadline = time.monotonic() + max(10.0, float(total_timeout_secs))
        while isinstance(res, dict) and time.monotonic() < deadline:
            data = res.get("data") if isinstance(res.get("data"), dict) else res
            if not isinstance(data, dict):
                break
            next_action = str(data.get("next_action") or res.get("next_action") or "").strip().lower()
            wait_capped = bool(data.get("wait_capped") or res.get("wait_capped"))
            completed = data.get("completed") if "completed" in data else res.get("completed")
            if completed is True or next_action == "done":
                break
            fallback = data.get("fallback") or res.get("fallback") or {}
            if isinstance(fallback, dict) and fallback.get("fallback_recommended") is True:
                break
            state = str(data.get("state") or "").strip().lower()
            if state in ("completed", "done", "failed", "rate_limited", "login_required", "challenge_required", "deleted"):
                break
            if next_action != "poll_wait" and not wait_capped:
                break
            conv_id = str(data.get("conv_id") or (data.get("conversation") or {}).get("conv_id") or "").strip()
            if not conv_id:
                break
            remaining = int(max(5.0, deadline - time.monotonic()))
            res = await self.wait_for_conversation(conv_id, timeout_secs=min(55, remaining))
        return res

    async def batch_dispatch(
        self,
        subtasks: List[Dict[str, Any]],
        *,
        parent_task_id: Optional[str] = None,
        wait_all: bool = False,
        wait_timeout_secs: Optional[int] = None,
    ) -> Dict[str, Any]:
        validate_subtask_dag(subtasks)
        payload: Dict[str, Any] = {
            "subtasks": subtasks,
            "wait_all": bool(wait_all),
            "wait_timeout_secs": int(wait_timeout_secs or max(self.config.request_timeout_seconds, 300.0)),
        }
        if parent_task_id:
            payload["parent_task_id"] = parent_task_id
        return await self.request("POST", "/api/batch", payload, auto_start=True)

    async def list_conversations(self, *, parent_task_id: Optional[str] = None, state: Optional[str] = None) -> Dict[str, Any]:
        params = []
        if parent_task_id:
            params.append(f"parent_task_id={quote(parent_task_id, safe='')}")
        if state:
            params.append(f"state={quote(state, safe='')}")
        suffix = f"?{'&'.join(params)}" if params else ""
        return await self.request("GET", f"/api/conversations{suffix}", auto_start=False, timeout=10.0)

    async def get_conversation(self, conv_id: str) -> Dict[str, Any]:
        return await self.request("GET", f"/api/conversations/{quote(conv_id, safe='')}", auto_start=False, timeout=10.0)

    async def send_followup(
        self,
        conv_id: str,
        prompt: str,
        *,
        keep_context: Optional[bool] = None,
        humanize_mode: Optional[str] = None,
        drive_output: Optional[str] = None,
        wait: bool = True,
        wait_timeout_secs: Optional[int] = None,
    ) -> Dict[str, Any]:
        total_wait = int(wait_timeout_secs or self.config.request_timeout_seconds)
        step_wait = min(55, max(5, total_wait)) if wait else total_wait
        payload: Dict[str, Any] = {
            "conv_id": conv_id,
            "prompt": prompt,
            "wait": bool(wait),
            "wait_timeout_secs": step_wait,
        }
        if keep_context is not None:
            payload["keep_context"] = bool(keep_context)
        if humanize_mode:
            payload["humanize_mode"] = humanize_mode
        if drive_output:
            payload["drive_output"] = drive_output
        res = await self.request("POST", "/api/followup", payload, auto_start=True)
        if wait and total_wait > step_wait:
            res = await self._poll_wait_if_capped(res, total_timeout_secs=total_wait)
        return res

    async def set_context_policy(
        self,
        conv_id: str,
        keep_context: bool,
        *,
        auto_delete_on_collect: Optional[bool] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"conv_id": conv_id, "keep_context": bool(keep_context)}
        if auto_delete_on_collect is not None:
            payload["auto_delete_on_collect"] = bool(auto_delete_on_collect)
        return await self.request("POST", "/api/policy", payload, auto_start=False, timeout=15.0)

    async def delete_conversation(self, conv_id: str, *, force: bool = False, purge_local_record: bool = False) -> Dict[str, Any]:
        return await self.request(
            "POST",
            "/api/delete",
            {"conv_id": conv_id, "force": bool(force), "purge_local_record": bool(purge_local_record)},
            auto_start=False,
            timeout=30.0,
        )

    async def focus_conversation(self, conv_id: str = "__login__") -> Dict[str, Any]:
        await self.request("POST", "/api/window", {"visible": True}, auto_start=True, timeout=10.0)
        return await self.request("POST", "/api/focus", {"conv_id": conv_id}, auto_start=True, timeout=20.0)

    async def drive_list(self, *, query: Optional[str] = None, folder_id: Optional[str] = None, max_items: int = 25) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"max": int(max_items)}
        if query:
            payload["query"] = query
        if folder_id:
            payload["folder_id"] = folder_id
        return await self.request("POST", "/api/drive/list", payload, auto_start=True, timeout=30.0)

    async def drive_collect(
        self,
        *,
        artifact_tag: Optional[str] = None,
        file_id: Optional[str] = None,
        drive_url: Optional[str] = None,
        folder_id: Optional[str] = None,
        export_format: Optional[str] = None,
        conv_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {"export_format": export_format or self.config.drive_export_format}
        if artifact_tag:
            payload["artifact_tag"] = artifact_tag
        if file_id:
            payload["file_id"] = file_id
        if drive_url:
            payload["drive_url"] = drive_url
        if folder_id:
            payload["folder_id"] = folder_id
        if conv_id:
            payload["conv_id"] = conv_id
        return await self.request("POST", "/api/drive/collect", payload, auto_start=True, timeout=90.0)

    async def resolve_output(self, rec: Dict[str, Any]) -> str:
        """Extract output text from a task record, fetching full conversation details if a compact summary omitted it."""
        text = extract_worker_output(rec)
        if text or not isinstance(rec, dict):
            return text
        conv_id = str(rec.get("conv_id") or "").strip()
        if conv_id and "latest_response" not in rec:
            try:
                detail = await self.get_conversation(conv_id)
                full_rec = detail.get("data") if isinstance(detail, dict) else None
                if isinstance(full_rec, dict):
                    return extract_worker_output(full_rec)
            except Exception as exc:
                logger.debug("Fallback get_conversation(%s) failed: %s", conv_id, exc)
        return text

    async def aclose(self) -> None:
        await close_http_session_safe(self._http, self._http_loop)
        self._http = None
        self._http_loop = None


class GeminiWebWorkerClient:
    """Shared QQBot AI backend backed by `gemini-web-mcp` embedded WebView2 conversations.

    Maps each QQ session to a kept Gemini Web conversation URL (`keep_context=True`) and
    automatically triggers remote deletion on `reset_session()` to prevent tab bloat/crashes.
    """

    local_only = False
    supports_console_tools = False

    def __init__(
        self,
        config: GeminiWebWorkerConfig,
        *,
        system_prompt: str = "",
        sessions_file: str = "data/sessions_web_worker.json",
        account_key: str = "",
    ):
        self.config = config
        self.bridge = GeminiWebWorkerBridge(config)
        self.system_prompt = system_prompt or ""
        self.account_key = account_key
        self._cleanup_tasks: set[asyncio.Task] = set()
        self._store: SessionStore[BaseSession] = SessionStore(
            sessions_file,
            default_model_factory=lambda: self.config.default_task_mode,
            include_conv_id=True,
        )
        self._store.load()

    @property
    def sessions_file(self) -> Path:
        return self._store.sessions_file

    @sessions_file.setter
    def sessions_file(self, value: str | Path) -> None:
        self._store.sessions_file = Path(value)

    @property
    def _sessions(self) -> Dict[str, BaseSession]:
        return self._store.sessions

    @property
    def _lock(self):
        return self._store.lock

    def _load_sessions(self) -> None:
        self._store.load()

    def _save_sessions(self) -> None:
        self._store.save()

    def get_or_create_session(self, session_key: str) -> BaseSession:
        return self._store.get_or_create(session_key)

    def set_session_model(self, session_key: str, model_name: str) -> bool:
        allowed = {
            "auto", "neon", "helium",
            "default", "fast", "flash", "thinking", "pro", "task", "agent", "deep_research", "canvas",
        }
        raw = str(model_name or "").strip().lower()
        if raw not in allowed:
            return False
        with self._store.lock:
            sess = self._store.get_or_create(session_key)
            sess.model = raw
            sess.updated_at = time.time()
            self._store.save()
        return True

    def _schedule_remote_delete(self, conv_id: str) -> None:
        if not conv_id:
            return
        try:
            loop = asyncio.get_running_loop()
            task = loop.create_task(self.bridge.delete_conversation(conv_id))
            self._cleanup_tasks.add(task)
            task.add_done_callback(self._cleanup_tasks.discard)
        except RuntimeError as exc:
            logger.debug("Skipping remote delete for %s outside active event loop: %s", conv_id, exc)

    def reset_session(self, session_key: str) -> None:
        sess = self._store.get(session_key)
        if sess is None:
            return
        old_remote_cid = sess.conv_id
        self._store.reset(session_key)
        if old_remote_cid:
            self._schedule_remote_delete(old_remote_cid)

    def reset_all_sessions(self) -> None:
        with self._store.lock:
            old_ids = [sess.conv_id for sess in self._store.sessions.values() if sess.conv_id]
        self._store.reset_all()
        for cid in old_ids:
            self._schedule_remote_delete(cid)

    async def probe(self, timeout: float = 15.0) -> Tuple[bool, str]:
        try:
            data = await self.bridge.health(auto_start=False)
            if not data.get("daemon_running", data.get("ok")):
                return (
                    self.bridge.binary_path is not None,
                    "gemini-web-mcp 二进制就绪（守护尚未启动，首次请求时自动拉起；如未登录请执行 /worker login）",
                )
            snap = data.get("data") or {}
            logged_in = bool(snap.get("logged_in"))
            slots = f"{snap.get('live_slots_used', 0)}/{snap.get('max_concurrency', self.config.max_concurrency)}"
            if not logged_in:
                return False, f"gemini-web-mcp 已运行但未登录 Gemini Web（槽位 {slots}），请执行 /worker login。"
            return True, f"gemini-web-mcp 在线且已登录（槽位 {slots}，gdrive={snap.get('drive_available')}）"
        except Exception as exc:
            return False, f"gemini-web-mcp 不可用: {exc}"

    async def chat(
        self,
        session_key: str,
        prompt: str,
        *,
        system_prompt: Optional[str] = None,
        model: Optional[str] = None,
        timeout: Optional[float] = None,
        **_: Any,
    ) -> str:
        sess = self.get_or_create_session(session_key)
        if timeout is None:
            wait_timeout = int(self.config.request_timeout_seconds)
        elif timeout <= 0:
            wait_timeout = 3600
        else:
            wait_timeout = max(5, int(timeout))
        async with sess.lock:
            gen_before = sess.generation
            sys_text = self.system_prompt if system_prompt is None else system_prompt
            raw_choice = str(model or sess.model or self.config.default_task_mode).strip().lower()
            chosen_model = raw_choice if raw_choice in ("auto", "neon", "helium") else None
            task_mode = self.config.default_task_mode if chosen_model else raw_choice

            if sess.conv_id:
                res = await self.bridge.send_followup(
                    sess.conv_id,
                    str(prompt),
                    keep_context=True,
                    wait=True,
                    wait_timeout_secs=wait_timeout,
                )
            else:
                composed = f"{sys_text.strip()}\n\n{prompt}" if sys_text.strip() else str(prompt)
                res = await self.bridge.submit_subtask(
                    composed,
                    title=f"qqbot:{session_key[:40]}",
                    task_mode=task_mode,
                    model=chosen_model,
                    keep_context=True,
                    auto_delete_on_collect=False,
                    wait=True,
                    wait_timeout_secs=wait_timeout,
                )

            rec = res.get("data") if isinstance(res, dict) else {}
            if not isinstance(rec, dict):
                raise RuntimeError("gemini-web-mcp 返回空会话记录。")
            state = str(rec.get("state") or "")
            if state in ("login_required", "challenge_required"):
                raise RuntimeError(f"Gemini Web 需要用户登录或验证（{state}），请在 QQ 发送 /worker login 或运行 gemini-web-mcp gui。")
            if state in ("failed", "rate_limited"):
                raise RuntimeError(f"Gemini Web 任务失败（{state}）: {rec.get('error') or '未知错误'}")
            if state in ("queued", "running", "in_progress"):
                raise RuntimeError(f"Gemini Web 任务仍在执行中（{state}），等待已超时。")
            reply = await self.bridge.resolve_output(rec)
            new_cid = str(rec.get("conv_id") or "")
            with self._store.lock:
                if sess.generation == gen_before:
                    if new_cid:
                        sess.conv_id = new_cid
                    if not sess.conversation_id:
                        sess.conversation_id = uuid.uuid4().hex
                    sess.updated_at = time.time()
                    sess.last_active = sess.updated_at
            await asyncio.to_thread(self._store.save)
            return reply

    async def aclose(self) -> None:
        pending = list(self._cleanup_tasks)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._cleanup_tasks.clear()
        await self.bridge.aclose()

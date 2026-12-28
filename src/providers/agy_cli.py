# -*- coding: utf-8 -*-
"""Independent Antigravity CLI (`agy.exe`) backend adapter for QQBot.

Coexists with the legacy `antigravity` Language Server relay backend without
altering it. Uses `agy.exe` directly via bounded subprocesses.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
import re
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

from agy_cli_config import AgyCliConfig
from antigravity_errors import (
    AgentServiceError,
    AgentServiceTimeoutError,
    ConversationMissingError,
    ReplyDeferred,
    SessionInvalidatedError,
    is_valid_model_name,
    normalize_model_name,
)
from providers.agy_cli_protocol import (
    _CONVERSATION_ID_RE,
    _EFFORT_SUFFIX_RE,
    _JSON_CLI_MAX_PROMPT_CHARS,
    _MAX_OUTPUT_CHARS,
    _MAX_STDERR_BYTES,
    _MAX_STREAM_LINE_BYTES,
    _STRICT_DENY_RULES,
    _UUID_RE,
    _VALID_EFFORTS,
    _WINDOWS_NO_WINDOW,
    _build_isolated_settings,
    _conversation_error_is_missing,
    _discover_configured_mcp_servers,
    _load_settings_dict,
    _materialize_json_arg,
    build_agy_command,
    is_group_session_key,
    is_temp_or_probe_session,
    model_has_effort_suffix,
    parse_conversations_list_output,
    parse_json_envelope,
    parse_mcp_list_output,
    parse_models_output,
    parse_stream_json_lines,
    resolve_agy_binary,
    resolve_model_and_effort,
)
from providers.base import BaseSession, SessionStore, normalize_timeout

logger = logging.getLogger("AgyCliClient")

AgyCliSession = BaseSession

__all__ = [
    "AgyCliClient",
    "AgyCliServiceError",
    "AgyCliSession",
    "build_agy_command",
    "is_group_session_key",
    "is_temp_or_probe_session",
    "model_has_effort_suffix",
    "parse_conversations_list_output",
    "parse_json_envelope",
    "parse_mcp_list_output",
    "parse_models_output",
    "parse_stream_json_lines",
    "resolve_agy_binary",
    "resolve_model_and_effort",
]


class AgyCliServiceError(AgentServiceError):
    """Typed failure raised when `agy.exe` exits abnormally, denies a tool, or returns empty output."""

    code = "AGY_CLI_ERROR"
    user_message = "⚠️ Antigravity CLI 执行失败，请查看日志或稍后重试。"

    def __init__(self, detail: str = ""):
        self.detail = str(detail or "").strip()
        msg = f"agy CLI 执行失败: {self.detail}" if self.detail else self.user_message
        RuntimeError.__init__(self, msg)


class AgyCliClient:
    """Async QQBot AI backend driving local `agy.exe` via bounded subprocesses."""

    local_only = False

    @property
    def supports_console_tools(self) -> bool:
        return bool(self.config.enable_console_tools)

    def __init__(
        self,
        config: AgyCliConfig | dict | None = None,
        *,
        system_prompt: str = "",
        sessions_file: str = "data/sessions_agy_cli.json",
        account_key: str = "",
    ):
        self.config = config if isinstance(config, AgyCliConfig) else AgyCliConfig.model_validate(config or {})
        self.system_prompt = system_prompt or ""
        self.account_key = account_key
        self._discovered_models: set[str] = set()
        self._discovered_mcp_servers: set[str] = set()
        self._last_models: List[Dict[str, str]] = []
        self._active_procs: set[asyncio.subprocess.Process] = set()
        self._warm_procs: Dict[str, Dict[str, Any]] = {}
        self._cleanup_tasks: set[asyncio.Task] = set()
        self._sem_by_loop: Dict[asyncio.AbstractEventLoop, asyncio.Semaphore] = {}
        self._store: SessionStore[BaseSession] = SessionStore(
            sessions_file,
            default_model_factory=lambda: self.config.model,
            allow_empty_conversation_id=True,
            include_effort=True,
            session_filter=lambda key: not is_temp_or_probe_session(key),
            item_loader=self._load_session_item,
        )
        self._store.load()

    def _load_session_item(self, key: str, item: Dict[str, Any]) -> BaseSession:
        cid = str(item.get("conversation_id") or "").strip()
        if cid and not _CONVERSATION_ID_RE.match(cid):
            cid = ""
        raw_effort = item.get("effort")
        sess_effort = None if raw_effort is None else str(raw_effort).strip().lower()
        if sess_effort and sess_effort not in _VALID_EFFORTS:
            sess_effort = None
        now = time.time()
        return BaseSession(
            key=key,
            model=str(item.get("model") or self.config.model),
            effort=sess_effort,
            conversation_id=cid,
            generation=int(item.get("generation") or 0),
            updated_at=float(item.get("updated_at") or now),
            last_active=float(item.get("last_active") or item.get("updated_at") or now),
        )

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

    @property
    def binary_path(self) -> Optional[Path]:
        return resolve_agy_binary(self.config.binary_path)

    def _require_binary(self) -> Path:
        bin_path = self.binary_path
        if bin_path is None:
            raise RuntimeError(
                "未找到 agy.exe；请设置 AGY_CLI_BIN 或在 config.yaml 配置 agy_cli.binary_path。"
            )
        return bin_path

    def _semaphore(self) -> asyncio.Semaphore:
        loop = asyncio.get_running_loop()
        sem = self._sem_by_loop.get(loop)
        if sem is None:
            sem = asyncio.Semaphore(self.config.max_concurrent_processes)
            self._sem_by_loop[loop] = sem
        return sem

    def _load_sessions(self) -> None:
        self._store.load()

    def _save_sessions(self) -> None:
        self._store.save()

    def _evict_sessions_locked(self) -> None:
        limit = self.config.max_idle_sessions
        if len(self._sessions) <= limit:
            return
        candidates = [
            (sess.last_active, key)
            for key, sess in self._sessions.items()
            if not sess.lock.locked()
        ]
        candidates.sort()
        while len(self._sessions) > limit and candidates:
            _, evict_key = candidates.pop(0)
            self._sessions.pop(evict_key, None)

    def get_or_create_session(self, session_key: str) -> BaseSession:
        with self._store.lock:
            sess = self._sessions.get(session_key)
            if sess is None:
                sess = BaseSession(
                    key=session_key,
                    model=self.config.model,
                    conversation_id="",
                    effort=None,
                )
                self._sessions[session_key] = sess
                self._evict_sessions_locked()
            return sess

    def set_session_model(self, session_key: str, model_name: str) -> bool:
        raw = str(model_name or "").strip()
        if not raw or len(raw) > 200 or any(ch.isspace() for ch in raw):
            return False
        low = raw.lower()
        alias_keys = {str(k).lower() for k in (self.config.model_aliases or {})}
        if low not in alias_keys and low not in ("auto", "default"):
            if not is_valid_model_name(raw, discovered=self._discovered_models):
                return False
        resolved_model, resolved_effort = resolve_model_and_effort(
            raw,
            self.config.effort,
            self.config,
            discovered_models=self._discovered_models,
        )
        with self._store.lock:
            sess = self.get_or_create_session(session_key)
            sess.model = resolved_model or "auto"
            sess.effort = resolved_effort if resolved_effort else ("" if model_has_effort_suffix(resolved_model) else sess.effort)
            sess.updated_at = time.time()
            self._save_sessions()
        return True

    def set_session_effort(self, session_key: str, effort: Optional[str]) -> bool:
        if effort is None:
            clean: Optional[str] = None
        else:
            clean = str(effort).strip().lower()
            if clean and clean not in _VALID_EFFORTS:
                return False
        with self._store.lock:
            sess = self.get_or_create_session(session_key)
            sess.effort = clean
            sess.updated_at = time.time()
            self._save_sessions()
        return True

    @staticmethod
    def _invalidate_session(sess: BaseSession) -> None:
        from providers.session_store import invalidate_session_event
        invalidate_session_event(sess)

    def _schedule_cleanup(self, conv_id: str) -> None:
        if not conv_id or not self.config.auto_clean_temp_conversations:
            return
        if not _UUID_RE.match(conv_id):
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        task = loop.create_task(self.clean_conversations([conv_id], timeout=20.0))
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._cleanup_tasks.discard)

    def _schedule_warm_close(self, session_key: str) -> None:
        entry = self._warm_procs.pop(session_key, None)
        if entry is None:
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            proc = entry.get("proc")
            if proc is not None and proc.returncode is None:
                try:
                    proc.terminate()
                except OSError:
                    pass
            for tmp_path in entry.get("temp_files") or ():
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
            return
        task = loop.create_task(self._dispose_warm_entry(entry))
        self._cleanup_tasks.add(task)
        task.add_done_callback(self._cleanup_tasks.discard)

    async def _dispose_warm_entry(self, entry: Dict[str, Any]) -> None:
        proc = entry.get("proc")
        drain_task = entry.get("drain_task")
        stderr_task = entry.get("stderr_task")
        temp_files = entry.get("temp_files") or []
        if drain_task is not None and not drain_task.done() and drain_task is not asyncio.current_task():
            drain_task.cancel()
            try:
                await drain_task
            except (asyncio.CancelledError, Exception):
                pass
        if proc is not None:
            try:
                if proc.stdin is not None and not proc.stdin.is_closing():
                    proc.stdin.close()
            except Exception:
                pass
            await self._terminate_proc(proc)
            self._active_procs.discard(proc)
        if stderr_task is not None:
            stderr_task.cancel()
            try:
                await stderr_task
            except (asyncio.CancelledError, Exception):
                pass
        for tmp_path in temp_files:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError as exc:
                logger.debug("Warm temp file cleanup failed for %s: %s", tmp_path, exc)

    async def _close_warm_proc(self, session_key: str) -> None:
        entry = self._warm_procs.pop(session_key, None)
        if entry is not None:
            await self._dispose_warm_entry(entry)

    async def _evict_warm_procs_if_needed(self, keep_key: str) -> None:
        max_warm = max(2, int(self.config.max_concurrent_processes))
        while len(self._warm_procs) >= max_warm:
            candidates = [
                (float(item.get("last_used") or 0.0), key)
                for key, item in self._warm_procs.items()
                if key != keep_key and not item.get("busy")
            ]
            if not candidates:
                break
            candidates.sort()
            _, victim = candidates[0]
            await self._close_warm_proc(victim)

    def reset_session(self, session_key: str) -> None:
        old_cid = ""
        with self._store.lock:
            sess = self._sessions.get(session_key)
            if sess is not None:
                old_cid = sess.conversation_id
                self._store.invalidate(sess, regenerate_conversation_id=False)
                self._save_sessions()
        self._schedule_warm_close(session_key)
        if old_cid and is_temp_or_probe_session(session_key):
            self._schedule_cleanup(old_cid)

    def reset_all_sessions(self) -> None:
        temp_ids: List[str] = []
        with self._store.lock:
            for key, sess in self._sessions.items():
                if sess.conversation_id and is_temp_or_probe_session(key):
                    temp_ids.append(sess.conversation_id)
                self._store.invalidate(sess, regenerate_conversation_id=False)
            self._save_sessions()
        for warm_key in list(self._warm_procs):
            self._schedule_warm_close(warm_key)
        for cid in temp_ids:
            self._schedule_cleanup(cid)

    def queue_probe_cleanup(self, outcome: str = "startup") -> int:
        _ = outcome
        stale: List[str] = []
        with self._store.lock:
            for key, sess in list(self._sessions.items()):
                if is_temp_or_probe_session(key) and sess.conversation_id and not sess.lock.locked():
                    stale.append(sess.conversation_id)
                    sess.conversation_id = ""
                    self._sessions.pop(key, None)
        for cid in stale:
            self._schedule_cleanup(cid)
        return len(stale)

    def tick_archives(self) -> None:
        timeout_min = self.config.session_timeout_minutes
        if timeout_min <= 0:
            return
        cutoff = timeout_min * 60.0
        stale: List[str] = []
        with self._store.lock:
            for key, sess in list(self._sessions.items()):
                if is_temp_or_probe_session(key) and not sess.lock.locked() and sess.is_expired(cutoff):
                    if sess.conversation_id:
                        stale.append(sess.conversation_id)
                    self._sessions.pop(key, None)
        for cid in stale:
            self._schedule_cleanup(cid)
        now_mono = time.monotonic()
        for warm_key, entry in list(self._warm_procs.items()):
            if not entry.get("busy") and (now_mono - float(entry.get("last_used") or 0.0)) >= cutoff:
                self._schedule_warm_close(warm_key)

    @staticmethod
    async def _terminate_proc(proc: asyncio.subprocess.Process) -> None:
        if proc.returncode is not None:
            return
        try:
            proc.terminate()
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
            return
        except (asyncio.TimeoutError, ProcessLookupError) as exc:
            logger.debug("Graceful terminate did not exit agy subprocess: %s", exc)
        try:
            proc.kill()
        except ProcessLookupError:
            return
        try:
            await asyncio.wait_for(proc.wait(), timeout=2.0)
        except (asyncio.TimeoutError, ProcessLookupError) as exc:
            logger.debug("Kill wait for agy subprocess ended with: %s", exc)

    def _spawn_kwargs(self) -> Dict[str, Any]:
        kwargs: Dict[str, Any] = {}
        if self.config.workspace.strip():
            cwd = Path(self.config.workspace.strip())
            if cwd.is_dir():
                kwargs["cwd"] = str(cwd)
        if os.name == "nt":
            kwargs["creationflags"] = _WINDOWS_NO_WINDOW
        return kwargs

    async def _run_subcommand(self, args: Sequence[str], *, timeout: float = 15.0) -> Tuple[int, str, str]:
        binary = self._require_binary()
        proc = await asyncio.create_subprocess_exec(
            str(binary),
            *args,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            **self._spawn_kwargs(),
        )
        self._active_procs.add(proc)
        try:
            norm = normalize_timeout(timeout, default=15.0)
            wait_coro = proc.communicate()
            stdout_b, stderr_b = await (
                asyncio.wait_for(wait_coro, timeout=max(2.0, norm)) if norm is not None else wait_coro
            )
            return (
                int(proc.returncode or 0),
                stdout_b.decode("utf-8", errors="replace"),
                stderr_b[:_MAX_STDERR_BYTES].decode("utf-8", errors="replace"),
            )
        except BaseException:
            await self._terminate_proc(proc)
            raise
        finally:
            self._active_procs.discard(proc)

    async def list_models(self, timeout: float = 15.0) -> List[Dict[str, str]]:
        rc, out, err = await self._run_subcommand(["models"], timeout=timeout)
        if rc != 0:
            raise RuntimeError(f"agy models 失败 (exit {rc}): {(err or out).strip()[:200]}")
        models = parse_models_output(out)
        if models:
            self._last_models = models
            self._discovered_models.update(item["id"] for item in models)
        return models

    async def list_mcp_servers(self, timeout: float = 15.0) -> List[Dict[str, str]]:
        rc, out, err = await self._run_subcommand(["mcp", "list"], timeout=timeout)
        if rc != 0:
            raise RuntimeError(f"agy mcp list 失败 (exit {rc}): {(err or out).strip()[:200]}")
        servers = parse_mcp_list_output(out)
        enabled = {s["name"] for s in servers if s.get("status") == "enabled" and s.get("name")}
        if enabled:
            self._discovered_mcp_servers.update(enabled)
        return servers

    async def list_conversations(self, *, limit: int = 20, sort: str = "age", timeout: float = 15.0) -> List[Dict[str, str]]:
        safe_sort = sort if sort in ("size", "age") else "age"
        safe_limit = max(0, min(int(limit), 500))
        rc, out, err = await self._run_subcommand(
            ["conversations", "list", "--limit", str(safe_limit), "--sort", safe_sort],
            timeout=timeout,
        )
        if rc != 0:
            raise RuntimeError(f"agy conversations list 失败 (exit {rc}): {(err or out).strip()[:200]}")
        return parse_conversations_list_output(out)

    async def clean_conversations(
        self,
        ids: Optional[Sequence[str]] = None,
        *,
        older_than: str = "",
        min_size: str = "",
        keep_recent: int = 0,
        dry_run: bool = False,
        timeout: float = 30.0,
    ) -> Tuple[bool, str]:
        clean_ids = [str(i).strip() for i in (ids or []) if str(i).strip()]
        for cid in clean_ids:
            if not _UUID_RE.match(cid):
                return False, f"非法会话 ID 格式: {cid}"
        older = str(older_than or "").strip()
        min_sz = str(min_size or "").strip()
        if not clean_ids and not older and not min_sz:
            return False, "拒绝无条件全量清理：请指定会话 ID、older_than 或 min_size。"

        args = ["conversations", "clean"]
        if dry_run:
            args.append("--dry-run")
        else:
            args.append("-y")
        if older:
            if not re.fullmatch(r"[1-9]\d*[smhdw]", older):
                return False, f"非法 older_than 格式: {older}"
            args.extend(["--older-than", older])
        if min_sz:
            if not re.fullmatch(r"\d+(?:KB|MB|GB)", min_sz, re.I):
                return False, f"非法 min_size 格式: {min_sz}"
            args.extend(["--min-size", min_sz])
        if keep_recent > 0:
            args.extend(["--keep-recent", str(int(keep_recent))])
        args.extend(clean_ids)

        rc, out, err = await self._run_subcommand(args, timeout=timeout)
        summary = (out or err).strip()
        return rc == 0, summary[:500]

    async def probe(self, timeout: float = 15.0) -> Tuple[bool, str]:
        """Verify binary, model catalog, and MCP registration without spending a model turn."""
        if self.binary_path is None:
            return False, "未找到 agy.exe；请安装 Antigravity CLI 或配置 agy_cli.binary_path。"
        try:
            models = await self.list_models(timeout=timeout)
        except Exception as exc:
            return False, f"agy CLI 自检失败: {exc}"
        if not models:
            return False, "agy models 未返回任何可用模型，请确认已执行 agy login。"

        mcp_note = ""
        try:
            servers = await self.list_mcp_servers(timeout=min(timeout, 10.0) if timeout > 0 else 10.0)
            enabled = {s["name"] for s in servers if s.get("status") == "enabled"}
            hints = list(self.config.mcp_servers_hint or [])
            matched = [name for name in hints if name in enabled]
            missing = [name for name in hints if name not in enabled]
            mcp_note = f"；MCP 已启用: {', '.join(matched) if matched else '无'}"
            if missing:
                mcp_note += f"（未启用/缺失: {', '.join(missing)}）"
        except Exception as exc:
            mcp_note = f"；MCP 检查跳过: {exc}"

        resolved_model, resolved_effort = resolve_model_and_effort(
            self.config.model,
            self.config.effort,
            self.config,
            discovered_models=self._discovered_models,
        )
        model_desc = resolved_model or "auto"
        if resolved_effort:
            model_desc += f" (effort={resolved_effort})"
        return True, f"agy CLI 就绪：{len(models)} 个模型可用，默认 {model_desc}{mcp_note}（未发送计费请求）"

    async def _run_cli_turn(
        self,
        argv: List[str],
        effective_transport: str,
        prompt: str,
        *,
        timeout: Optional[float],
        stop_requested=None,
        check_generation=None,
        on_conversation_id=None,
    ) -> Dict[str, Any]:
        proc = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE if effective_transport == "stream-json" else asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            limit=_MAX_STREAM_LINE_BYTES,
            **self._spawn_kwargs(),
        )
        self._active_procs.add(proc)
        stderr_chunks: List[bytes] = []

        async def _drain_stderr() -> None:
            total = 0
            assert proc.stderr is not None
            while True:
                chunk = await proc.stderr.read(4096)
                if not chunk:
                    break
                if total < _MAX_STDERR_BYTES:
                    keep = chunk[: _MAX_STDERR_BYTES - total]
                    stderr_chunks.append(keep)
                    total += len(keep)

        stderr_task = asyncio.create_task(_drain_stderr())
        norm_timeout = normalize_timeout(timeout, default=0.0)
        deadline = time.monotonic() + norm_timeout if norm_timeout is not None else float("inf")

        async def _finish_proc_and_stderr() -> None:
            wait_limit = 10.0 if deadline == float("inf") else max(2.0, min(10.0, deadline - time.monotonic()))
            await asyncio.wait_for(proc.wait(), timeout=wait_limit)
            try:
                await asyncio.wait_for(stderr_task, timeout=2.0)
            except asyncio.TimeoutError:
                stderr_task.cancel()
                try:
                    await stderr_task
                except (asyncio.CancelledError, Exception) as exc:
                    logger.debug("Draining cancelled agy stderr task ended with: %s", exc)

        try:
            if effective_transport == "stream-json":
                assert proc.stdin is not None
                wire = json.dumps(
                    {"event": "user", "message": {"content": prompt}},
                    ensure_ascii=False,
                ) + "\n"
                proc.stdin.write(wire.encode("utf-8"))
                await proc.stdin.drain()
                proc.stdin.close()

                lines: List[str] = []
                total_chars = 0
                assert proc.stdout is not None
                while True:
                    if check_generation is not None:
                        check_generation()
                    if stop_requested is not None:
                        decision = stop_requested()
                        if decision:
                            raise ReplyDeferred(decision)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise AgentServiceTimeoutError()
                    wait_slice = 0.25 if remaining == float("inf") else min(remaining, 0.25)
                    try:
                        raw_line = await asyncio.wait_for(proc.stdout.readline(), timeout=wait_slice)
                    except asyncio.TimeoutError:
                        continue
                    if not raw_line:
                        break
                    decoded = raw_line.decode("utf-8", errors="replace")
                    if on_conversation_id is not None and '"conversation_id"' in decoded:
                        try:
                            ev = json.loads(decoded)
                            if isinstance(ev, dict):
                                cid = str(ev.get("conversation_id") or "").strip()
                                if not cid and isinstance(ev.get("step_update"), dict):
                                    cid = str(ev["step_update"].get("conversation_id") or "").strip()
                                if not cid and isinstance(ev.get("result"), dict):
                                    cid = str(ev["result"].get("conversation_id") or "").strip()
                                if cid:
                                    on_conversation_id(cid)
                        except ValueError as exc:
                            logger.debug("Skipping non-JSON stream line during cid sniff: %s", exc)
                    lines.append(decoded)
                    total_chars += len(decoded)
                    if total_chars > _MAX_OUTPUT_CHARS * 4:
                        raise AgyCliServiceError("agy stream-json 输出超出安全上限。")

                await _finish_proc_and_stderr()
                parsed = parse_stream_json_lines(lines)
            else:
                assert proc.stdout is not None
                chunks: List[bytes] = []
                total_out = 0
                while True:
                    if check_generation is not None:
                        check_generation()
                    if stop_requested is not None:
                        decision = stop_requested()
                        if decision:
                            raise ReplyDeferred(decision)
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise AgentServiceTimeoutError()
                    wait_slice = 0.25 if remaining == float("inf") else min(remaining, 0.25)
                    try:
                        chunk = await asyncio.wait_for(proc.stdout.read(8192), timeout=wait_slice)
                    except asyncio.TimeoutError:
                        continue
                    if not chunk:
                        break
                    total_out += len(chunk)
                    if total_out > _MAX_OUTPUT_CHARS * 4:
                        raise AgyCliServiceError("agy json 输出超出安全上限。")
                    chunks.append(chunk)
                await _finish_proc_and_stderr()
                parsed = parse_json_envelope(b"".join(chunks).decode("utf-8", errors="replace"))

            stderr_text = b"".join(stderr_chunks).decode("utf-8", errors="replace").strip()
            parsed["stderr"] = stderr_text
            if proc.returncode not in (0, None) and parsed.get("status") != "ERROR":
                parsed["status"] = "ERROR"
                parsed["error"] = parsed.get("error") or stderr_text[:400] or f"agy exited with code {proc.returncode}"
            if (
                not str(parsed.get("response") or "").strip()
                and parsed.get("structured_output") is None
                and stderr_text
                and ("no output produced" in stderr_text.lower() or "auto-denied" in stderr_text.lower())
            ):
                parsed["status"] = "ERROR"
                parsed["error"] = stderr_text[:400]
            if parsed.get("status") == "ERROR" and not parsed.get("error") and stderr_text:
                parsed["error"] = stderr_text[:400]
            return parsed
        except BaseException:
            stderr_task.cancel()
            await self._terminate_proc(proc)
            try:
                await stderr_task
            except (asyncio.CancelledError, Exception) as exc:
                logger.debug("Draining aborted agy stderr task ended with: %s", exc)
            raise
        finally:
            self._active_procs.discard(proc)

    @staticmethod
    def _warm_signature(argv: Sequence[str], temp_files: Sequence[Path]) -> Tuple[Any, ...]:
        """Stable signature ignoring random temp filenames and --conversation id."""
        temp_contents: Dict[str, str] = {}
        for p in temp_files:
            try:
                temp_contents[str(p)] = p.read_text(encoding="utf-8")
            except OSError:
                temp_contents[str(p)] = ""
        normalized: List[str] = []
        i = 0
        items = list(argv)
        while i < len(items):
            tok = items[i]
            if tok == "--conversation" and i + 1 < len(items):
                i += 2
                continue
            if tok in ("--settings", "--json-schema") and i + 1 < len(items):
                val = items[i + 1]
                normalized.append(tok)
                normalized.append(temp_contents.get(val, val))
                i += 2
                continue
            normalized.append(tok)
            i += 1
        return tuple(normalized)

    async def _run_persistent_stream_turn(
        self,
        session_key: str,
        argv: List[str],
        sig: Tuple[Any, ...],
        prompt: str,
        temp_files: List[Path],
        resume_id: str,
        *,
        timeout: Optional[float],
        stop_requested=None,
        check_generation=None,
        on_conversation_id=None,
        need_trace: bool = False,
    ) -> Tuple[Dict[str, Any], bool]:
        """Run one turn on a persistent multi-turn stream-json subprocess.

        Returns `(parsed_result, took_temp_files)`.
        """
        took_temp_files = False
        reused = False

        async def _spawn_entry() -> Dict[str, Any]:
            nonlocal took_temp_files
            await self._evict_warm_procs_if_needed(session_key)
            proc = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                limit=_MAX_STREAM_LINE_BYTES,
                **self._spawn_kwargs(),
            )
            self._active_procs.add(proc)
            stderr_state: Dict[str, Any] = {"chunks": [], "bytes": 0}

            async def _drain_stderr() -> None:
                assert proc.stderr is not None
                while True:
                    chunk = await proc.stderr.read(4096)
                    if not chunk:
                        break
                    used = int(stderr_state["bytes"])
                    if used < _MAX_STDERR_BYTES:
                        keep = chunk[: _MAX_STDERR_BYTES - used]
                        stderr_state["chunks"].append(keep)
                        stderr_state["bytes"] = used + len(keep)

            stderr_task = asyncio.create_task(_drain_stderr())
            entry = {
                "sig": sig,
                "proc": proc,
                "stderr_task": stderr_task,
                "stderr_state": stderr_state,
                "temp_files": list(temp_files),
                "conversation_id": resume_id,
                "busy": False,
                "last_used": time.monotonic(),
            }
            self._warm_procs[session_key] = entry
            took_temp_files = True
            return entry

        for attempt in range(2):
            entry = self._warm_procs.get(session_key)
            if entry is not None:
                prev_drain = entry.get("drain_task")
                if prev_drain is not None:
                    if not prev_drain.done():
                        try:
                            await prev_drain
                        except Exception:
                            pass
                    entry["drain_task"] = None
                # Re-fetch in case background drain closed a timed-out/failed warm proc.
                entry = self._warm_procs.get(session_key)
            if entry is not None:
                proc = entry["proc"]
                stale = (
                    entry["sig"] != sig
                    or proc.returncode is not None
                    or proc.stdin is None
                    or proc.stdin.is_closing()
                    or str(entry.get("conversation_id") or "") != resume_id
                )
                if stale:
                    await self._close_warm_proc(session_key)
                    entry = None
            if entry is None:
                reused = False
                entry = await _spawn_entry()
            else:
                reused = True

            proc = entry["proc"]
            entry["busy"] = True
            entry["last_used"] = time.monotonic()
            # Reset per-turn stderr capture so long-lived warm procs always retain recent stderr.
            entry["stderr_state"]["chunks"].clear()
            entry["stderr_state"]["bytes"] = 0
            norm_timeout = normalize_timeout(timeout, default=0.0)
            deadline = time.monotonic() + norm_timeout if norm_timeout is not None else float("inf")
            lines: List[str] = []
            total_chars = 0
            grace_deadline: Optional[float] = None
            pending_stop_decision: Optional[str] = None
            try:
                assert proc.stdin is not None and proc.stdout is not None
                wire = json.dumps(
                    {"event": "user", "message": {"content": prompt}},
                    ensure_ascii=False,
                ) + "\n"
                proc.stdin.write(wire.encode("utf-8"))
                await proc.stdin.drain()

                got_result = False
                while True:
                    if check_generation is not None:
                        check_generation()
                    if stop_requested is not None:
                        decision = stop_requested()
                        if decision:
                            if decision == "rebatched":
                                raise ReplyDeferred(decision)
                            if not need_trace and str(decision) in ("finished", "wait", "sealed"):
                                # Release the reply-turn lock immediately while keeping the warm proc
                                # synchronized by draining the trailing `result` frame asynchronously.
                                async def _drain_turn_tail(
                                    _entry=entry,
                                    _proc=proc,
                                    _key=session_key,
                                    _on_cid=on_conversation_id,
                                ) -> None:
                                    tail_deadline = time.monotonic() + 12.0
                                    tail_got_result = False
                                    cid_persisted = False
                                    try:
                                        assert _proc.stdout is not None
                                        while True:
                                            rem = tail_deadline - time.monotonic()
                                            if rem <= 0:
                                                break
                                            try:
                                                tail_raw = await asyncio.wait_for(
                                                    _proc.stdout.readline(),
                                                    timeout=min(0.25, rem),
                                                )
                                            except asyncio.TimeoutError:
                                                continue
                                            if not tail_raw:
                                                break
                                            tail_dec = tail_raw.decode("utf-8", errors="replace")
                                            if '"conversation_id"' in tail_dec or '"result"' in tail_dec:
                                                try:
                                                    tail_ev = json.loads(tail_dec)
                                                    if isinstance(tail_ev, dict):
                                                        tcid = str(tail_ev.get("conversation_id") or "").strip()
                                                        if not tcid and isinstance(tail_ev.get("step_update"), dict):
                                                            tcid = str(tail_ev["step_update"].get("conversation_id") or "").strip()
                                                        if not tcid and isinstance(tail_ev.get("result"), dict):
                                                            tcid = str(tail_ev["result"].get("conversation_id") or "").strip()
                                                        if tcid:
                                                            _entry["conversation_id"] = tcid
                                                            try:
                                                                setattr(_proc, "_agy_conversation_id", tcid)
                                                            except Exception:
                                                                pass
                                                            if _on_cid is not None and _on_cid(tcid):
                                                                cid_persisted = True
                                                        if str(tail_ev.get("event") or "").strip().lower() == "result":
                                                            res_body = tail_ev.get("result") if isinstance(tail_ev.get("result"), dict) else {}
                                                            res_status = str(res_body.get("status") or tail_ev.get("status") or "").strip().upper()
                                                            if res_status != "ERROR":
                                                                tail_got_result = True
                                                            break
                                                except ValueError:
                                                    pass
                                    except asyncio.CancelledError:
                                        raise
                                    except Exception as exc:
                                        logger.debug("Warm stream tail drain ended with error: %s", exc)
                                    finally:
                                        _entry["busy"] = False
                                        _entry["last_used"] = time.monotonic()
                                        if cid_persisted:
                                            try:
                                                await asyncio.to_thread(self._save_sessions)
                                            except Exception as exc:
                                                logger.debug("Failed to persist late warm conversation_id: %s", exc)
                                        if not tail_got_result and self._warm_procs.get(_key) is _entry:
                                            await self._close_warm_proc(_key)

                                entry["drain_task"] = asyncio.create_task(_drain_turn_tail())
                                parsed_early = parse_stream_json_lines(lines) if lines else {}
                                parsed_early["status"] = "SUCCESS"
                                parsed_early.pop("error", None)
                                if not parsed_early.get("conversation_id") and entry.get("conversation_id"):
                                    parsed_early["conversation_id"] = entry["conversation_id"]
                                parsed_early["response"] = ""
                                parsed_early["deferred_tail"] = True
                                return parsed_early, took_temp_files
                            if pending_stop_decision is None:
                                pending_stop_decision = str(decision)
                                grace_deadline = time.monotonic() + 12.0
                    if grace_deadline is not None and time.monotonic() >= grace_deadline:
                        raise ReplyDeferred(pending_stop_decision or "finished")
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise AgentServiceTimeoutError()
                    wait_slice = 0.05 if (stop_requested is not None and remaining == float("inf")) else (
                        0.25 if remaining == float("inf") else min(remaining, 0.05 if stop_requested is not None else 0.25)
                    )
                    if grace_deadline is not None:
                        wait_slice = min(wait_slice, max(0.05, grace_deadline - time.monotonic()))
                    try:
                        raw_line = await asyncio.wait_for(proc.stdout.readline(), timeout=wait_slice)
                    except asyncio.TimeoutError:
                        continue
                    if not raw_line:
                        break
                    decoded = raw_line.decode("utf-8", errors="replace")
                    lines.append(decoded)
                    total_chars += len(decoded)
                    if total_chars > _MAX_OUTPUT_CHARS * 4:
                        raise AgyCliServiceError("agy stream-json 输出超出安全上限。")
                    if '"conversation_id"' in decoded or '"result"' in decoded:
                        try:
                            ev = json.loads(decoded)
                            if isinstance(ev, dict):
                                cid = str(ev.get("conversation_id") or "").strip()
                                if not cid and isinstance(ev.get("step_update"), dict):
                                    cid = str(ev["step_update"].get("conversation_id") or "").strip()
                                if not cid and isinstance(ev.get("result"), dict):
                                    cid = str(ev["result"].get("conversation_id") or "").strip()
                                if cid:
                                    entry["conversation_id"] = cid
                                    try:
                                        setattr(proc, "_agy_conversation_id", cid)
                                    except Exception:
                                        pass
                                    if on_conversation_id is not None:
                                        on_conversation_id(cid)
                                if str(ev.get("event") or "").strip().lower() == "result":
                                    got_result = True
                                    break
                        except ValueError:
                            pass

                if not got_result:
                    # Subprocess exited before emitting a result event.
                    await self._close_warm_proc(session_key)
                    if reused and not lines and attempt == 0:
                        continue
                else:
                    entry["busy"] = False
                    entry["last_used"] = time.monotonic()

                parsed = parse_stream_json_lines(lines)
                if parsed.get("conversation_id") and session_key in self._warm_procs:
                    self._warm_procs[session_key]["conversation_id"] = parsed["conversation_id"]
                    try:
                        setattr(proc, "_agy_conversation_id", parsed["conversation_id"])
                    except Exception:
                        pass
                stderr_text = b"".join(entry["stderr_state"]["chunks"]).decode("utf-8", errors="replace").strip()
                parsed["stderr"] = stderr_text
                if not got_result and proc.returncode not in (0, None) and parsed.get("status") != "ERROR":
                    parsed["status"] = "ERROR"
                    parsed["error"] = parsed.get("error") or stderr_text[:400] or f"agy exited with code {proc.returncode}"
                if (
                    not str(parsed.get("response") or "").strip()
                    and parsed.get("structured_output") is None
                    and stderr_text
                    and ("no output produced" in stderr_text.lower() or "auto-denied" in stderr_text.lower())
                ):
                    parsed["status"] = "ERROR"
                    parsed["error"] = stderr_text[:400]
                if parsed.get("status") == "ERROR" and not parsed.get("error") and stderr_text:
                    parsed["error"] = stderr_text[:400]
                if parsed.get("status") == "ERROR":
                    await self._close_warm_proc(session_key)
                return parsed, took_temp_files
            except BaseException as exc:
                entry["busy"] = False
                await self._close_warm_proc(session_key)
                if reused and not lines and attempt == 0 and isinstance(
                    exc, (BrokenPipeError, ConnectionResetError, OSError)
                ):
                    continue
                raise
        raise AgyCliServiceError("agy 持久流会话重建失败。")

    async def chat(
        self,
        session_key: str,
        prompt: str,
        *,
        system_prompt: Optional[str] = None,
        model: Optional[str] = None,
        effort: Optional[str] = None,
        json_schema: Any = None,
        is_group: Optional[bool] = None,
        trusted_private_admin: bool = False,
        settings: Any = None,
        response_trace: Optional[List[Dict[str, Any]]] = None,
        timeout: Optional[float] = None,
        stop_requested=None,
        allow_empty_response: bool = False,
        **_: Any,
    ) -> str:
        sess = self.get_or_create_session(session_key)
        gen_before = sess.generation
        temp_mode = is_temp_or_probe_session(session_key)
        group_mode = is_group_session_key(session_key) if is_group is None else bool(is_group)
        effective_timeout = (
            normalize_timeout(self.config.timeout_seconds)
            if timeout is None
            else normalize_timeout(timeout)
        )

        def _check_generation() -> None:
            if sess.generation != gen_before:
                raise SessionInvalidatedError("Session changed during agy_cli turn")

        async with sess.lock:
            # Wait for any deferred background tail drain on this session BEFORE snapshotting
            # sess.conversation_id / building argv, so Turn 2 always sees Turn 1's late conversation_id
            # and reuses the warm process without re-injecting the system prompt or losing context.
            warm_entry = self._warm_procs.get(session_key)
            if warm_entry is not None:
                prev_drain = warm_entry.get("drain_task")
                if prev_drain is not None:
                    if not prev_drain.done():
                        try:
                            await prev_drain
                        except Exception:
                            pass
                    warm_entry["drain_task"] = None
            _check_generation()
            sess.chat_state.pop("last_structured_output", None)
            binary = self._require_binary()
            effective_effort = effort if effort is not None else (self.config.effort if sess.effort is None else sess.effort)
            target_model, target_effort = resolve_model_and_effort(
                model or sess.model or self.config.model,
                effective_effort,
                self.config,
                discovered_models=self._discovered_models,
            )
            resume_id = sess.conversation_id if (self.config.persist_chat_conversations and not temp_mode) else ""
            sys_text = (self.system_prompt if system_prompt is None else system_prompt).strip()
            composed = f"{sys_text}\n\n{prompt}" if (sys_text and not resume_id) else str(prompt)

            temp_files: List[Path] = []
            created_temp_conv_id = ""
            observed_conv_id = ""

            def _capture_conv_id(cid: str) -> bool:
                nonlocal created_temp_conv_id, observed_conv_id
                updated = False
                if cid:
                    if not observed_conv_id:
                        observed_conv_id = cid
                    if temp_mode and not created_temp_conv_id:
                        created_temp_conv_id = cid
                    elif not temp_mode and self.config.persist_chat_conversations:
                        with self._store.lock:
                            if sess.generation == gen_before and not sess.conversation_id:
                                sess.conversation_id = cid
                                sess.updated_at = time.time()
                                sess.last_active = sess.updated_at
                                updated = True
                return updated

            try:
                argv, effective_transport, temp_files = build_agy_command(
                    binary,
                    self.config,
                    prompt=composed,
                    model=target_model,
                    effort=target_effort,
                    resume_conversation_id=resume_id,
                    is_group=group_mode,
                    is_probe=temp_mode and str(session_key).startswith(("__system_probe__", "__agy_probe__")),
                    trusted_private_admin=bool(trusted_private_admin),
                    json_schema=json_schema,
                    settings=settings,
                    discovered_mcp_servers=sorted(
                        set(self._discovered_mcp_servers) | set(_discover_configured_mcp_servers())
                    ),
                    temp_files=temp_files,
                )
                use_warm = bool(
                    self.config.persistent_stream_session
                    and not temp_mode
                    and effective_transport == "stream-json"
                )
                sem = self._semaphore()
                async with sem:
                    _check_generation()
                    try:
                        if use_warm:
                            sig = self._warm_signature(argv, temp_files)
                            result, took_temps = await self._run_persistent_stream_turn(
                                session_key,
                                argv,
                                sig,
                                composed,
                                temp_files,
                                resume_id,
                                timeout=0.0 if effective_timeout is None else effective_timeout,
                                stop_requested=stop_requested,
                                check_generation=_check_generation,
                                on_conversation_id=_capture_conv_id,
                                need_trace=response_trace is not None,
                            )
                            if took_temps:
                                temp_files = []
                        else:
                            result = await self._run_cli_turn(
                                argv,
                                effective_transport,
                                composed,
                                timeout=0.0 if effective_timeout is None else effective_timeout,
                                stop_requested=stop_requested,
                                check_generation=_check_generation,
                                on_conversation_id=_capture_conv_id,
                            )
                    except ReplyDeferred:
                        if observed_conv_id and not temp_mode and self.config.persist_chat_conversations:
                            with self._store.lock:
                                if sess.generation == gen_before and not sess.conversation_id:
                                    sess.conversation_id = observed_conv_id
                                    sess.updated_at = time.time()
                                    sess.last_active = sess.updated_at
                            await asyncio.to_thread(self._save_sessions)
                        raise
                _check_generation()
                conv_id = str(result.get("conversation_id") or "").strip()
                if temp_mode and conv_id:
                    created_temp_conv_id = conv_id

                if result.get("status") == "ERROR":
                    err_msg = str(result.get("error") or "未知错误").strip()
                    if resume_id and _conversation_error_is_missing(err_msg):
                        with self._store.lock:
                            if sess.generation == gen_before:
                                sess.conversation_id = ""
                        await asyncio.to_thread(self._save_sessions)
                        raise ConversationMissingError(resume_id, err_msg)
                    raise AgyCliServiceError(err_msg)

                if response_trace is not None and result.get("trace"):
                    response_trace.extend(result["trace"])

                structured = result.get("structured_output")
                reply = str(result.get("response") or "").strip()
                if structured is not None:
                    sess.chat_state["last_structured_output"] = structured
                    if not reply or (json_schema is not None or self.config.default_json_schema.strip()):
                        reply = json.dumps(structured, ensure_ascii=False)
                if not reply and not allow_empty_response and not result.get("deferred_tail"):
                    detail = str(result.get("error") or result.get("stderr") or "").strip()[:400]
                    raise AgyCliServiceError(detail or "agy CLI 返回空响应。")

                with self._store.lock:
                    if sess.generation == gen_before:
                        if conv_id and not temp_mode and self.config.persist_chat_conversations:
                            sess.conversation_id = conv_id
                        if result.get("usage"):
                            sess.chat_state["last_usage"] = result["usage"]
                        sess.updated_at = time.time()
                        sess.last_active = sess.updated_at
                await asyncio.to_thread(self._save_sessions)
                return reply
            finally:
                for tmp_path in temp_files:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError as exc:
                        logger.debug("Temp file cleanup failed for %s: %s", tmp_path, exc)
                if created_temp_conv_id and self.config.auto_clean_temp_conversations and _UUID_RE.match(created_temp_conv_id):
                    cleanup_task = asyncio.create_task(self.clean_conversations([created_temp_conv_id], timeout=15.0))
                    self._cleanup_tasks.add(cleanup_task)
                    cleanup_task.add_done_callback(self._cleanup_tasks.discard)
                    try:
                        await asyncio.shield(cleanup_task)
                    except Exception as exc:
                        logger.debug("Auto cleanup for temp agy conversation %s skipped: %s", created_temp_conv_id, exc)

    async def chat_structured(
        self,
        session_key: str,
        prompt: str,
        json_schema: Dict[str, Any] | str,
        **kwargs: Any,
    ) -> Tuple[Any, str]:
        """Run a turn enforcing `--json-schema` and return `(parsed_object, raw_json_text)`."""
        raw = await self.chat(session_key, prompt, json_schema=json_schema, **kwargs)
        sess = self.get_or_create_session(session_key)
        structured = sess.chat_state.get("last_structured_output")
        if structured is not None:
            return structured, raw
        return json.loads(raw), raw

    async def _cancel_native_conversation(self, conversation_id: str) -> bool:
        """Best-effort cancellation hook for subagent runtime compatibility."""
        cid = str(conversation_id or "").strip()
        if not cid:
            return False
        for key, entry in list(self._warm_procs.items()):
            if entry.get("conversation_id") == cid:
                await self._close_warm_proc(key)
                return True
        for proc in list(self._active_procs):
            if getattr(proc, "_agy_conversation_id", "") == cid:
                await self._terminate_proc(proc)
                return True
        return False

    async def archive_session(self, session_key: str, archive_path: str = "", *, expected_id: Optional[str] = None) -> bool:
        """Archive and detach an owned agy_cli session for subagent_runtime compatibility."""
        with self._store.lock:
            sess = self._store.sessions.get(session_key)
            if sess is None:
                return False
            cid = str(sess.conversation_id or "").strip()
            if expected_id and cid and cid != str(expected_id):
                return False
            self._invalidate_session(sess)
            self._store.sessions.pop(session_key, None)
        await self._close_warm_proc(session_key)
        await asyncio.to_thread(self._save_sessions)
        if cid and _UUID_RE.match(cid):
            self._schedule_cleanup(cid)
        return True

    async def aclose(self) -> None:
        for warm_key in list(self._warm_procs):
            await self._close_warm_proc(warm_key)
        procs = list(self._active_procs)
        for proc in procs:
            await self._terminate_proc(proc)
        self._active_procs.clear()
        pending = list(self._cleanup_tasks)
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        self._cleanup_tasks.clear()

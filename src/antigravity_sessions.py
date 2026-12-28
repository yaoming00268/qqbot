# -*- coding: utf-8 -*-
"""Antigravity session persistence, archiving, model listing, and probe mixin."""
from __future__ import annotations

import importlib
import json
import logging
import os
import re
import sys
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import aiohttp

from antigravity_archive import (
    copy_trace_gzip,
    load_archive_queue,
    queue_probe_cleanup as _queue_probe_cleanup_impl,
    queue_session_archive as _queue_session_archive_impl,
    queue_work_cleanup as _queue_work_cleanup_impl,
    read_archive_json,
    save_archive_queue,
)
from antigravity_discovery import probe_antigravity_http
from antigravity_errors import (
    AgentAPIConnectionRefusedError,
    AgentServiceError,
    ConversationMissingError,
    SessionInvalidatedError,
    UserSession,
    completed_memory_reads,
    is_probe_session,
    is_valid_model_name,
    memory_file_key,
    native_session_key,
    normalize_model_name,
    prepare_memory_request,
    remember_memory_reads,
)
from infra_io import atomic_json

logger = logging.getLogger("AntigravityClient")


def _ag():
    return sys.modules.get("antigravity_client") or importlib.import_module("antigravity_client")


class AntigravitySessionsMixin:
    """Session store, lifecycle, archiving, probe, and intent helpers for AntigravityClient."""

    def _load_sessions(self) -> None:
        """从持久化文件加载已有会话映射，确保重启后继续原有对话而非创建新对话"""
        if not os.path.isfile(self.sessions_file):
            return
        try:
            with open(self.sessions_file, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return
            migrated = False
            for key, val in data.items():
                if isinstance(val, dict):
                    cid = val.get("conversation_id")
                    m = val.get("model", self.default_model)
                    # Remove the obsolete setting without throwing away the
                    # existing backend conversation and its learned context.
                    if "thinking_level" in val:
                        migrated = True
                    try:
                        upd = float(val.get("updated_at", _ag().time.time()))
                    except (ValueError, TypeError):
                        upd = _ag().time.time()
                    sess = UserSession(
                        session_key=key,
                        conversation_id=cid,
                        model=m,
                        generation=val.get("generation", 0) if isinstance(val.get("generation", 0), int) and val.get("generation", 0) >= 0 else 0,
                        last_active=upd,
                        memory_context=val.get("memory_context") if isinstance(val.get("memory_context"), dict) else {},
                        chat_state=val.get("chat_state") if isinstance(val.get("chat_state"), dict) else {}
                    )
                    if (not self._is_probe_session(key) and not self._is_chat_session(key)
                            and not self._is_work_session(key) and not self._is_summary_session(key)
                            and self.session_timeout_seconds > 0):
                        if sess.is_expired(self.session_timeout_seconds):
                            sess.conversation_id = None
                    self._sessions[key] = sess
            logger.info(f"已加载持久化会话映射: {len(self._sessions)} 个会话 ({self.sessions_file})")
            if migrated:
                self._save_sessions()
                logger.info("已移除旧思考速度设置，保留现有对话映射。")
        except Exception as e:
            logger.warning(f"读取会话映射文件 {self.sessions_file} 失败: {e}")

    @staticmethod
    def _get_conversation_title(session_key: str) -> str:
        """根据会话标识生成可读的 Antigravity 对话标题，防止 IDE 侧边栏堆积大量混乱的无序对话"""
        for prefix, label in (("__work__:", "后台任务_"), ("__vision__:", "图片核对_"),
                              ("__qq_capture__:", "QQ截图_"), ("group_summary_", "群记忆归档_")):
            if session_key.startswith(prefix):
                return label + AntigravitySessionsMixin._get_conversation_title(session_key[len(prefix):])
        if session_key.startswith("__native__:"):
            return "网络检索_" + AntigravitySessionsMixin._get_conversation_title(session_key[len("__native__:"):])
        if is_probe_session(session_key):
            return "系统配额自检探针"
        elif session_key.startswith("onebot_group_"):
            return f"OneBot群聊_{session_key[len('onebot_group_'):]}"
        elif session_key.startswith("onebot_private_"):
            return f"OneBot私聊_{session_key[len('onebot_private_'):]}"
        elif session_key.startswith("group_"):
            return f"QQ官方群聊_{session_key[len('group_'):]}"
        elif session_key.startswith("c2c_"):
            return f"QQ官方私聊_{session_key[len('c2c_'):]}"
        else:
            return f"QQBot_{session_key}"

    def _save_sessions(self) -> None:
        """持久化当前会话映射至 sessions.json（支持多线程/跨进程增量合并）"""
        try:
            with self._sessions_lock:
                snapshot = {
                    k: {
                        "conversation_id": s.conversation_id,
                        "model": s.model,
                        "generation": s.generation,
                        "updated_at": s.last_active,
                        "memory_context": dict(s.memory_context),
                        "chat_state": dict(s.chat_state),
                    }
                    for k, s in self._sessions.items()
                }
                target_file = self.sessions_file
            disk_data = {}
            if os.path.isfile(target_file):
                try:
                    with open(target_file, "r", encoding="utf-8") as f:
                        loaded = json.load(f)
                    if isinstance(loaded, dict):
                        disk_data = loaded
                except (OSError, ValueError) as exc:
                    logger.debug("Ignoring unreadable existing sessions file %s: %s", target_file, exc)
            disk_data.update(snapshot)
            atomic_json(target_file, disk_data)
        except Exception as e:
            logger.warning("保存会话映射 %s 失败: %s", self.sessions_file, e)

    def get_or_create_session(self, session_key: str) -> UserSession:
        """Reuse chats and organizers; expire only other auxiliary sessions."""
        session = self._sessions.get(session_key)
        if not session:
            session = UserSession(
                session_key=session_key,
                model=self.default_model,
                last_active=_ag().time.time()
            )
            self._sessions[session_key] = session
            self._save_sessions()
        elif (
            not self._is_probe_session(session_key)
            and not self._is_work_session(session_key)
            and not self._is_chat_session(session_key)
            and not self._is_summary_session(session_key)
            and self.session_timeout_seconds > 0
            and not session.lock.locked()
            and not session.chat_state.get("stop_pending")
            and session.is_expired(self.session_timeout_seconds)
        ):
            logger.info(f"会话 {session_key} 已空闲超时，重置上下文")
            self._invalidate(session)
            self._save_sessions()
        return session

    def reset_session(self, session_key: str) -> bool:
        """重置指定会话的上下文并持久化同步"""
        native = self._sessions.get(self._native_session_key(session_key))
        if native:
            self._invalidate(native)
        if session_key in self._sessions:
            self._invalidate(self._sessions[session_key])
            self._save_sessions()
            return True
        return False

    def reset_all_sessions(self) -> None:
        """重置所有活跃会话的上下文并持久化同步，确保新系统提示词或全局配置立即对所有会话生效"""
        for session in self._sessions.values():
            self._invalidate(session)
        self._save_sessions()

    @staticmethod
    def _invalidate(session: UserSession) -> None:
        session.generation += 1
        session.invalidated.set()
        session.invalidated = _ag().asyncio.Event()
        session.conversation_id = None
        session.memory_context.clear()
        session.chat_state.clear()
        session.last_active = _ag().time.time()

    _memory_file_key = staticmethod(memory_file_key)
    _completed_memory_reads = classmethod(lambda cls, trace: completed_memory_reads(trace))

    def _prepare_memory_request(self, session, manifest, user_text):
        return prepare_memory_request(session, manifest, user_text)

    def _remember_memory_reads(self, session, plan, trace):
        remember_memory_reads(session, plan, trace, save_cb=self._save_sessions)

    @staticmethod
    def _check_generation(session: UserSession, generation: int) -> None:
        if session.generation != generation:
            raise SessionInvalidatedError("会话已重置，本轮旧请求已取消。")

    async def _guarded(self, session: UserSession, generation: int, awaitable):
        operation = _ag().asyncio.ensure_future(awaitable)
        changed = _ag().asyncio.create_task(session.invalidated.wait())
        try:
            self._check_generation(session, generation)
            done, _ = await _ag().asyncio.wait((operation, changed), return_when=_ag().asyncio.FIRST_COMPLETED)
            self._check_generation(session, generation)
            return await operation
        finally:
            for task in (operation, changed):
                if not task.done():
                    task.cancel()
            await _ag().asyncio.gather(operation, changed, return_exceptions=True)

    def set_session_model(self, session_key: str, model_name: str) -> bool:
        """设置会话使用的模型 tier 或具体模型 ID 并持久化同步"""
        normalized = normalize_model_name(model_name)
        discovered = getattr(self, "_discovered_models", None)
        if not normalized or not is_valid_model_name(normalized, discovered=discovered):
            return False
        session = self.get_or_create_session(session_key)
        if session.model != normalized:
            session.model = normalized
            self._invalidate(session)
            native = self._sessions.get(self._native_session_key(session_key))
            if native:
                self._invalidate(native)
            self._save_sessions()
        return True


    def _archive_queue(self):
        return load_archive_queue(self.sessions_file)

    def _save_archive_queue(self, queue):
        save_archive_queue(self.sessions_file, queue)

    def _queue_session_archive(self, session_key, archive_path, *, expected_id=None):
        return _queue_session_archive_impl(self.sessions_file, self._sessions, session_key, archive_path, expected_id=expected_id)

    def queue_work_cleanup(self, agent_key, archive_path, *, completed_at=None):
        return _queue_work_cleanup_impl(self.sessions_file, self._sessions, agent_key, archive_path, completed_at=completed_at)

    def queue_probe_cleanup(self, outcome="startup"):
        return _queue_probe_cleanup_impl(self.sessions_file, self._sessions, self._save_sessions, outcome=outcome)

    async def archive_session(self, session_key: str, archive_path: str, *, expected_id=None) -> bool:
        """Persist cleanup intent before attempting removal of an owned branch."""
        record = self._queue_session_archive(session_key, archive_path, expected_id=expected_id)
        if record is None:
            return False
        return await self._try_archive_record(record)

    async def _try_archive_record(self, record):
        if len(self._archive_locks) > 256:
            for cid_k in list(self._archive_locks):
                if cid_k != record["conversation_id"] and not self._archive_locks[cid_k].locked():
                    self._archive_locks.pop(cid_k, None)
                    if len(self._archive_locks) <= 192:
                        break
        lock = self._archive_locks.setdefault(record["conversation_id"], _ag().asyncio.Lock())
        async with lock:
            return await self._try_archive_record_once(record)

    async def _try_archive_record_once(self, record):
        cid, key = record["conversation_id"], record["session_key"]
        session = self._sessions.get(key)
        # Old versions queued organizers for deletion after every archive.
        # Retire that intent when loading an old queue: these sessions are now
        # reused, and their source archives must remain untouched.
        current = (self._is_cleanup_session(key) and session is not None and session.conversation_id == cid
                   and session.last_active == record["last_active"])
        done = False
        if current:
            try:
                done = await self._archive_session_once(key, record["archive"], expected_id=cid,
                                                       expected_last_active=record["last_active"])
            except Exception as error:
                logger.warning("分支清理稍后重试 %s: %s", key, type(error).__name__)
        queue = await _ag().asyncio.to_thread(self._archive_queue)
        if queue.get(cid) == record:
            if done or not current:
                queue.pop(cid, None)
            else:
                attempts = record.get("attempts", 0) + 1
                queue[cid] = {**record, "attempts": attempts,
                              "next_attempt": _ag().time.time() + min(300, 5 * 2 ** min(attempts - 1, 6))}
            await _ag().asyncio.to_thread(self._save_archive_queue, queue)
        return done

    async def retry_archives(self, *, probe_only=False):
        for record in self._archive_queue().values():
            if (isinstance(record, dict) and all(k in record for k in
                    ("conversation_id", "session_key", "last_active", "archive"))
                    and (not probe_only or self._is_probe_session(record["session_key"]))
                    and record.get("next_attempt", 0) <= _ag().time.time()):
                await self._try_archive_record(record)
        for previous in list(self._previous_cleanup_clients):
            previous._is_ready = self._is_ready
            previous.ls_address, previous.csrf_token = self.ls_address, self.csrf_token
            previous._executable = self._executable
            await previous.retry_archives(probe_only=probe_only)
            if not previous._archive_queue():
                self._previous_cleanup_clients.remove(previous)

    def tick_archives(self):
        """Retry in the background, without holding up chat/control polling."""
        if _ag().time.monotonic() < getattr(self, "_next_archive_poll", 0):
            return
        self._next_archive_poll = _ag().time.monotonic() + 5
        task = getattr(self, "_archive_retry_task", None)
        if task is not None and not task.done():
            return
        if task is not None and not task.cancelled():
            error = task.exception()
            if error is not None:
                logger.warning("分支归档重试未完成: %s", type(error).__name__)
        self._archive_retry_task = _ag().asyncio.create_task(self.retry_archives())

    async def _archive_session_once(self, session_key: str, archive_path: str, *, expected_id=None,
                                    expected_last_active=None) -> bool:
        """Clean temporary branches after archiving; preserve user conversations."""
        archive = Path(archive_path).resolve(strict=True)
        if not archive.is_file() or not archive.stat().st_size:
            return False
        payload = await _ag().asyncio.to_thread(read_archive_json, archive)
        if not isinstance(payload, dict) or not payload:
            return False
        if not self._is_cleanup_session(session_key):
            return False
        session = self._sessions.get(session_key)
        if not session or not session.conversation_id or session.lock.locked():
            return False
        cid = session.conversation_id
        last_active = session.last_active
        if expected_id is not None and cid != expected_id:
            return False
        if expected_last_active is not None and last_active != expected_last_active:
            return False
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,100}", cid):
            return False
        if not self._is_ready and not await _ag().asyncio.to_thread(self.initialize):
            return False
        directory = archive.parent / "conversations"
        directory.mkdir(parents=True, exist_ok=True)
        source = Path(self._brain_dir) / cid / ".system_generated/logs/transcript.jsonl"
        if source.is_file():
            await _ag().asyncio.to_thread(copy_trace_gzip, source, directory, cid)
        async with session.lock:
            if (self._sessions.get(session_key) is not session or session.conversation_id != cid
                    or session.last_active != last_active):
                return False
            url = f"http://{self.ls_address}/exa.language_server_pb.LanguageServerService/DeleteCascadeTrajectory"
            try:
                async with aiohttp.ClientSession(trust_env=False, timeout=aiohttp.ClientTimeout(total=15)) as http:
                    async with http.post(url, json={"cascadeId": cid},
                        headers={"X-Codeium-Csrf-Token": self.csrf_token}) as response:
                        response.raise_for_status()
                        body = await response.read()
                        if isinstance(body, (bytes, bytearray)) and body.strip():
                            try:
                                self._check_agentapi_response(["delete-conversation", cid], json.loads(body))
                            except RuntimeError as error:
                                if not self._conversation_is_missing(error):
                                    raise
            except Exception as error:
                logger.warning("归档已保存，会话 %s 的后端清理未成功: %s", session_key, type(error).__name__)
                return False
            receipt = {"conversation_id": cid, "session_key": session_key, "archive": str(archive),
                       "deleted_at": _ag().time.time()}
            await _ag().asyncio.to_thread(atomic_json, directory / (cid + ".json"), receipt)
            self._invalidate(session)
            await _ag().asyncio.to_thread(self._save_sessions)
            return True

    def list_live_models(self, timeout: float = 3.0) -> List[Dict[str, Any]]:
        """Query live Antigravity Language Server model catalog (no hardcoded stale list)."""
        if not self._is_ready and not self.initialize():
            return []
        if not self.ls_address or not self.csrf_token:
            return []
        try:
            url = f"http://{self.ls_address}/exa.language_server_pb.LanguageServerService/GetCascadeModelConfigData"
            req = urllib.request.Request(
                url,
                data=b"{}",
                headers={"Content-Type": "application/json", "X-Codeium-Csrf-Token": self.csrf_token},
                method="POST",
            )
            opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
            with opener.open(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8"))
        except Exception as exc:
            logger.debug("获取实时模型列表失败: %s", exc)
            return []
        items: List[Dict[str, Any]] = []
        discovered: set[str] = set()
        for row in data.get("clientModelConfigs") or []:
            if not isinstance(row, dict):
                continue
            mid = str(row.get("modelId") or "").strip()
            if not mid:
                continue
            discovered.add(mid)
            quota = row.get("quotaInfo") or {}
            items.append({
                "id": mid,
                "label": str(row.get("label") or mid),
                "placeholder": str((row.get("modelOrAlias") or {}).get("model") or ""),
                "remaining_fraction": quota.get("remainingFraction"),
                "reset_time": quota.get("resetTime"),
                "disabled": bool(row.get("disabled")),
            })
        if discovered:
            self._discovered_models = discovered
        return items

    async def probe(self, timeout: float = 10.0) -> Tuple[bool, str]:
        """Run a bounded health request, then archive and remove its temporary conversation."""
        async with self._probe_lock:
            outcome = "interrupted"
            try:
                self.queue_probe_cleanup()
                if not self._is_ready and not self.initialize():
                    outcome = "unavailable"
                    return False, "未能连接到 Antigravity Language Server 服务，请确保 Google Antigravity 正在运行。"
                reply = await self.chat("__system_probe__", "请只回复'OK'进行健康检查。",
                                        raise_on_error=True, timeout=timeout)
                reply_clean = reply.strip()
                error_keywords = ("❌", "⏱️", "⚠️", "resource_exhausted", "quota", "rate limit", "exceeded", "429")
                if not reply_clean or any(k in reply_clean.lower() for k in error_keywords):
                    outcome = "failed"
                    return False, f"模型探针返回异常内容: {reply_clean}"
                outcome = "completed"
                return True, reply_clean
            except Exception as e:
                outcome = "failed"
                return False, f"模型请求失败或超时: {e}"
            finally:
                try:
                    self.queue_probe_cleanup(outcome)
                    if self._is_ready:
                        await self.retry_archives(probe_only=True)
                except Exception as error:
                    logger.warning("探针清理稍后重试: %s", type(error).__name__)

    async def aclose(self) -> None:
        task = getattr(self, "_archive_retry_task", None)
        if task is not None and not task.done():
            task.cancel()
            await _ag().asyncio.gather(task, return_exceptions=True)
        for previous in list(self._previous_cleanup_clients):
            await previous.aclose()

    async def deliberate_intent(self, user_text: str, is_group: bool = False, is_at_bot: bool = False, is_master: bool = False) -> Any:
        """
        前置意图思考：分析用户发言是属于可执行命令（多模态检索/下载/控制）还是日常闲聊。
        驱动反重力内置意图思考引擎消除死板前缀。
        """
        from command_deliberation import default_command_deliberator
        return await default_command_deliberator.deliberate_async(
            user_text,
            is_group=is_group,
            is_at_bot=is_at_bot,
            is_master=is_master,
            ai_client=self,
            use_ai_thinking=False
        )


# -*- coding: utf-8 -*-
"""
Antigravity Gemini Relay Client.
Interacts with the local Antigravity Language Server to leverage the user's
logged-in Google Antigravity Gemini quota (Gemini 3.8 Flash, Pro, Flash-Lite).
"""

from __future__ import annotations
import asyncio
import json
import logging
import os
import re
import threading
import time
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
from antigravity_discovery import (
    build_process_env,
    discover_daemon_hub_records,
    discover_executable,
    discover_ls_credentials,
    discover_project_id,
    is_pid_alive,
    loopback_port,
    probe_antigravity_http,
    verify_ls_token,
)
from antigravity_errors import (
    _ALLOWED_MODEL_PREFIXES,
    _MODEL_ALIASES,
    _ZW_MARKER_ALPHABET,
    AgentAPIConnectionRefusedError,
    AgentServiceBusyError,
    AgentServiceError,
    AgentServiceTimeoutError,
    ContentBlockedError,
    ConversationMissingError,
    ConversationRecoveryError,
    InvalidMediaError,
    RepeatedModelOutputError,
    ReplyDeferred,
    SessionInvalidatedError,
    StopUnconfirmedError,
    UserSession,
    _make_request_marker,
    completed_memory_reads,
    is_chat_session,
    is_cleanup_session,
    is_probe_session,
    is_summary_session,
    is_valid_model_name,
    is_work_session,
    memory_file_key,
    native_session_key,
    normalize_model_name,
    prepare_memory_request,
    remember_memory_reads,
    resolve_sessions_file,
)
from infra_io import atomic_json

logger = logging.getLogger("AntigravityClient")


from antigravity_rpc import AntigravityRpcMixin
from antigravity_sessions import AntigravitySessionsMixin


class AntigravityClient(AntigravityRpcMixin, AntigravitySessionsMixin):
    """Antigravity 本地 Gemini 配额中继客户端"""

    _CONVERSATION_CHECK_DELAY = 5
    _CONVERSATION_CHECK_INTERVAL = 15

    @staticmethod
    def _invalid_media(detail):
        value = json.dumps(detail, ensure_ascii=False) if isinstance(detail, (dict, list)) else str(detail)
        return bool(re.search(r"\bINVALID_MEDIA\b", value, re.I))

    @staticmethod
    def _retryable_attempt_error(row):
        """An attempt log is provisional while the native invocation retries."""
        if (row.get("type") != "ERROR_MESSAGE" or row.get("source") != "SYSTEM"
                or row.get("status") != "DONE"):
            return False
        detail = str(row.get("error") or row.get("message") or row.get("content") or "")
        if not re.match(r"\s*API error \(attempt [1-9]\d*\):", detail, re.I):
            return False
        if re.search(r"retries? exhausted|no retries|retries remaining:\s*0\b|"
                     r"UNAUTHENTICATED|PERMISSION_DENIED|INVALID_ARGUMENT|\b(?:400|401|403)\b", detail, re.I):
            return False
        return bool(re.search(r"\b(?:429|500|502|503|504|UNAVAILABLE|INTERNAL|RESOURCE_EXHAUSTED|"
            r"DEADLINE_EXCEEDED|EOF)\b|no capacity|stream idle timeout|context deadline exceeded|"
            r"connection (?:reset|refused)|connection was (?:forcibly )?closed|temporarily unavailable", detail, re.I))

    @staticmethod
    def _content_is_blocked(detail):
        value = json.dumps(detail, ensure_ascii=False) if isinstance(detail, (dict, list)) else str(detail)
        value = re.sub(r"\s+", " ", value)
        return bool(re.search(r"content[_ -]?(?:filter|blocked)|prohibited[_ -]?content|"
            r"(?:safety|policy)[^\n]{0,60}(?:block|filter|violation)|"
            r"(?:block|filter)[^\n]{0,60}(?:safety|policy)|"
            r"violat(?:e[sd]?|ing|ions?)[^\n]{0,160}(?:polic(?:y|ies)|safety guidelines)|"
            r"(?:finish[_ ]?reason|block[_ ]?reason|code)[\s\"':=]*"
            r"(?:safety|blocklist|spii|image_safety|model_armor)\b|"
            r"(?:安全|内容)[^\n]{0,20}(?:过滤|拦截)|"
            r"(?:违反|触发|不符合)[^\n]{0,30}(?:安全策略|安全政策|内容政策|使用政策)", value, re.I))

    @classmethod
    def _is_policy_notice(cls, content):
        # Some relay versions log Google's own rejection notice as a completed
        # MODEL/PLANNER_RESPONSE rather than an ERROR_MESSAGE.
        return bool(re.match(r"\s*(?:The prompt could not be submitted\.\s*The prompt contains sensitive words|"
            r"(?:Your previous response was blocked by content safety filters:\s*)?"
            r"The model output could not be generated\.\s*This output contains sensitive words)",
            str(content), re.I) and cls._content_is_blocked(content))

    @classmethod
    def _content_block_reason(cls, node):
        """Inspect provider metadata without treating quoted/model text as an error."""
        if not isinstance(node, dict):
            return None
        for key in ("finish_reason", "finishReason", "block_reason", "blockReason"):
            if node.get(key) and cls._content_is_blocked({key: node[key]}):
                return str(node[key])
        for key in ("prompt_feedback", "promptFeedback"):
            reason = cls._content_block_reason(node.get(key))
            if reason:
                return reason
        candidates = node.get("candidates")
        for candidate in candidates if isinstance(candidates, list) else []:
            reason = cls._content_block_reason(candidate)
            if reason:
                return reason
        return None

    _is_work_session = staticmethod(is_work_session)
    _is_probe_session = staticmethod(is_probe_session)
    _is_summary_session = staticmethod(is_summary_session)
    _is_cleanup_session = staticmethod(is_cleanup_session)
    _is_chat_session = staticmethod(is_chat_session)

    @staticmethod
    def _conversation_is_missing(error):
        if isinstance(error, ConversationMissingError):
            return True
        text = str(error).lower()
        name = r"(?:conversation|cascade|trajectory)"
        return bool(re.search(
            rf"\b(?:unknown|invalid|no such) {name}\b|\b{name}\b[^\n]{{0,120}}"
            r"(?:not[_ -]?found|does not exist|doesn't exist|not exist|\bdeleted\b|\b404\b)"
            rf"|\b(?:not[_ -]?found|404)\b[^\n]{{0,120}}\b{name}\b"
            r"|(?:会话|对话|轨迹)[^\n]{0,60}(?:不存在|已删除|未找到|找不到)", text))

    @classmethod
    def _check_agentapi_response(cls, args, response):
        """An exit code of zero does not guarantee the RPC succeeded."""
        if not isinstance(response, dict):
            raise RuntimeError("AgentAPI 返回的响应不是 JSON 对象")
        nodes = [response]
        body = response.get("response")
        if isinstance(body, dict):
            nodes.append(body)
            nodes.extend(value for value in body.values() if isinstance(value, dict))
        for node in nodes:
            reason = cls._content_block_reason(node)
            if reason:
                raise ContentBlockedError(reason)
            error = node.get("error")
            if not error and (node.get("success") is False or str(node.get("status", "")).upper() in ("ERROR", "FAILED")):
                error = node.get("message") or "请求失败"
            if not error:
                continue
            detail = json.dumps(error, ensure_ascii=False) if isinstance(error, (dict, list)) else str(error)
            code = error.get("code") if isinstance(error, dict) else node.get("code")
            if cls._invalid_media(error):
                raise InvalidMediaError(detail)
            if cls._content_is_blocked({"code": code, "detail": detail}):
                raise ContentBlockedError(detail)
            missing_metadata = (args[0] == "get-conversation-metadata" and
                                str(code).lower().replace("_", "") in ("5", "404", "notfound"))
            if args[0] in ("send-message", "get-conversation-metadata") and (missing_metadata or cls._conversation_is_missing(detail)):
                raise ConversationMissingError(args[1], detail)
            raise RuntimeError(f"AgentAPI 返回错误: {detail}")

    def __init__(
        self,
        default_model: str = "flash",
        ls_address: Optional[str] = None,
        csrf_token: Optional[str] = None,
        project_id: Optional[str] = None,
        language_server_path: Optional[str] = None,
        timeout_seconds: int = 0,
        session_timeout_minutes: int = 30,
        system_prompt: str = "",
        sessions_file: str = "data/sessions.json",
        account_key: str = "",
        subagent_model: Optional[str] = None,
        tier_overrides: Optional[Dict[str, str]] = None,
    ):
        self.default_model = default_model
        self.local_only = False
        self.supports_console_tools = True
        self.subagent_model = subagent_model or default_model
        self.tier_overrides = {
            str(k).strip().lower(): str(v).strip()
            for k, v in (tier_overrides or {}).items()
            if str(k).strip() and str(v).strip()
        }
        self.ls_address = ls_address
        self.csrf_token = csrf_token
        self.project_id = project_id
        self.language_server_path = language_server_path
        self.timeout_seconds = timeout_seconds
        self.session_timeout_seconds = session_timeout_minutes * 60
        self.system_prompt = system_prompt
        self.account_key = account_key
        self._base_sessions_file = os.path.abspath(sessions_file)
        self.sessions_file = self._resolve_sessions_file(account_key)

        self._sessions_lock = threading.RLock()
        self._sessions: Dict[str, UserSession] = {}
        self._brain_dir = os.path.expanduser("~/.gemini/antigravity/brain")
        self._daemon_dir = os.path.expanduser("~/.gemini/antigravity/daemon")
        self._executable: Optional[str] = None
        self._is_ready = False
        self._reconnect_lock = asyncio.Lock()
        self._connection_generation = 0
        self._last_discovery_failure = None
        self._probe_lock = asyncio.Lock()
        self._archive_locks = {}
        self._previous_cleanup_clients = []

        self._load_sessions()

    def _resolve_sessions_file(self, account_key: str) -> str:
        return resolve_sessions_file(self._base_sessions_file, account_key)

    def bind_account(self, account_key: str) -> None:
        """为当前客户端绑定账号命名空间，隔离多账号会话"""
        if not account_key:
            return
        if self.account_key == account_key:
            return
        self.queue_probe_cleanup()
        if self._sessions:
            self._save_sessions()
        if self._archive_queue():
            # The startup probe belongs to the original session file. Keep its
            # retry context when OneBot switches to an account-specific file.
            previous = AntigravityClient(sessions_file=self.sessions_file, session_timeout_minutes=0,
                language_server_path=self.language_server_path, project_id=self.project_id)
            previous._brain_dir = self._brain_dir
            self._previous_cleanup_clients.append(previous)
        self.account_key = account_key
        self.sessions_file = self._resolve_sessions_file(account_key)
        self._sessions.clear()
        self._load_sessions()
        # Returning to an earlier account makes this instance its owner again.
        self._previous_cleanup_clients = [previous for previous in self._previous_cleanup_clients
                                          if previous.sessions_file != self.sessions_file]

    def initialize(self) -> bool:
        """检查并自动发现运行中的 Antigravity 环境"""
        logger.info("正在初始化 Antigravity 配额中继...")
        self._is_ready = False

        # 1. 定位可执行文件
        self._executable = self._discover_executable()
        if not self._executable:
            logger.error("未找到 Antigravity language_server.exe 或 agentapi 可执行程序！")
            return False

        # 2. 检查或自动发现环境变量与端口/Token
        address, token = self._discover_ls_credentials()
        if not address or not token:
            logger.error("未能检测到正在运行的 Antigravity Language Server 服务，请确保 Antigravity 正在运行！")
            return False

        self.ls_address = address
        self.csrf_token = token

        # 3. 检查或自动发现 Project ID
        if not self.project_id:
            self.project_id = self._discover_project_id()

        logger.info(f"Antigravity 配额服务连接成功: LS={self.ls_address}, ProjectID={self.project_id}, 发现程序={self._executable}")
        self._is_ready = True
        return True

    def _discover_project_id(self) -> str:
        return discover_project_id()

    def _discover_executable(self) -> Optional[str]:
        return discover_executable(self.language_server_path)

    _is_pid_alive = staticmethod(is_pid_alive)

    def _discover_daemon_hub_records(self) -> List[Dict[str, Any]]:
        return discover_daemon_hub_records(getattr(self, "_daemon_dir", ""))

    _verify_ls_token = staticmethod(verify_ls_token)
    _probe_antigravity_http = staticmethod(probe_antigravity_http)
    _loopback_port = staticmethod(loopback_port)

    def _discover_ls_credentials(self, *, refresh: bool = False, timeout: float = 12.0) -> Tuple[Optional[str], Optional[str]]:
        return discover_ls_credentials(self, refresh=refresh, timeout=timeout)

    def _get_process_env(self) -> dict:
        return build_process_env(self.ls_address, self.csrf_token, self.project_id)


    async def chat(
        self,
        session_key: str,
        user_text: str,
        raise_on_error: bool = False,
        timeout: Optional[float] = None,
        system_prompt: Optional[str] = None,
        response_trace: Optional[list[dict]] = None,
        native_only: bool = False,
        memory_manifest: Optional[dict] = None,
        allow_empty_response: bool = False,
        bind_response: bool = False,
        stop_requested=None,
        cascade_config=None,
        single_response: bool = False,
        model: Optional[str] = None,
        is_group: Optional[bool] = None,
        **_: Any,
    ) -> str:
        """
        主对话接口：传入用户/群唯一会话标识与输入文本，返回由 Antigravity Gemini 账号配额生成的回复。
        支持传入群聊独立隔离的专属 system_prompt。
        服务故障抛出 AgentServiceError；raise_on_error=True 时保留原始执行/模型异常，绝不将故障当作回复返回。
        """
        if not self._is_ready:
            if not await asyncio.to_thread(self.initialize):
                raise AgentServiceError()

        if model:
            self.set_session_model(session_key, model)
        session = self.get_or_create_session(session_key)
        generation = session.generation

        async with session.lock:
            self._check_generation(session, generation)
            pending_cid = session.chat_state.get("stop_pending")
            if pending_cid and pending_cid == session.conversation_id:
                await self._resolve_pending_stop(session, generation, pending_cid)
            session.last_active = time.time()
            clean_text = user_text.strip()
            if not clean_text:
                return "请输入有效内容哦~"
            original_text = clean_text
            # The controller generates an invisible boundary; the model never
            # sees tool tags or needs to produce a fixed output protocol.
            request_marker = _make_request_marker() if bind_response else ""
            memory_plan = None
            try:
                clean_text, memory_plan = self._prepare_memory_request(session, memory_manifest, original_text)
                if cascade_config is not None:
                    clean_text = clean_text.replace("read_file/view_file", "qqbot_read_memory（传本轮 context_file 和清单中的 path）")
            except (OSError, ValueError, TypeError) as error:
                logger.warning("[%s] 记忆文件清单暂不可用: %s", session_key, type(error).__name__)

            async def collect_completed_turn(conversation_id, step_min):
                if response_trace is None and memory_plan is None:
                    return
                trace = await asyncio.to_thread(self._read_response_trace, conversation_id, step_min, request_marker)
                if response_trace is not None:
                    response_trace.extend(trace)
                if memory_plan is not None:
                    try:
                        await asyncio.to_thread(
                            remember_memory_reads,
                            session,
                            memory_plan,
                            trace,
                            save_cb=self._save_sessions,
                        )
                    except (OSError, ValueError, TypeError, AttributeError) as error:
                        logger.warning("[%s] 记忆读取证据尚未登记，下轮重试: %s", session_key, type(error).__name__)

            start_time = time.time()
            effective_timeout = float(timeout) if timeout is not None else (
                0 if self._is_work_session(session_key) or self._is_chat_session(session_key) else float(self.timeout_seconds))
            deadline = start_time + (effective_timeout if effective_timeout > 0 else float("inf"))

            effective_sys_prompt = system_prompt if system_prompt is not None else self.system_prompt
            active_conversation_id = session.conversation_id
            trace_step_min = 0
            recovery_attempted = False
            configured = {"cascade_config": cascade_config} if cascade_config is not None else {}

            try:
                # Sending and waiting share one bounded recovery path. A
                # conversation may disappear after send-message was accepted.
                for attempt in range(2):
                    try:
                        reply = None
                        wire_text = f"{request_marker}\n{clean_text}" if request_marker else clean_text
                        wait_options = {"allow_empty_response": True} if allow_empty_response else {}
                        if single_response:
                            wait_options["single_response"] = True
                        if native_only:
                            wait_options["native_only"] = True
                        if request_marker:
                            wait_options["request_marker"] = request_marker
                        if stop_requested:
                            wait_options["stop_requested"] = stop_requested
                        if not session.conversation_id:
                            prompt_parts = []
                            if effective_sys_prompt:
                                prompt_parts.append(f"[系统指令: {effective_sys_prompt}]")
                            prompt_parts.append(clean_text)
                            title = self._get_conversation_title(session_key)
                            logger.info("[%s] 启动新会话 (Title: %s)，使用模型 tier: %s", session_key, title, session.model)
                            rem = max(1.0, deadline - time.time())
                            full_prompt = "\n\n".join(prompt_parts)
                            if request_marker:
                                full_prompt = f"{request_marker}\n{full_prompt}"
                            args = ["new-conversation", f"--model={session.model}", f"--title={title}", full_prompt]
                            creation_options = {}
                            if self._is_summary_session(session_key) and cascade_config is not None:
                                def remember_created(cid):
                                    nonlocal active_conversation_id
                                    self._check_generation(session, generation)
                                    session.conversation_id = active_conversation_id = cid
                                    self._save_sessions()
                                # Save ownership immediately after StartCascade,
                                # before the first send can fail or be cancelled.
                                creation_options["on_created"] = remember_created
                            res = await self._guarded(session, generation, self._run_agentapi_cmd(
                                args, timeout=0 if effective_timeout <= 0 else min(rem, 60),
                                **configured, **creation_options))
                            self._check_agentapi_response(args, res)
                            cid = res.get("response", {}).get("newConversation", {}).get("conversationId")
                            if not cid:
                                raise RuntimeError(f"未在响应中获取到 conversationId: {res}")
                            session.conversation_id = active_conversation_id = cid
                            trace_step_min = 0
                        else:
                            cid = active_conversation_id = session.conversation_id
                            logger.info("[%s] 追加对话至会话 %s", session_key, cid)
                            # Read the last step before sending, so old replies
                            # cannot masquerade as this turn's completion.
                            max_step = await asyncio.to_thread(self._last_transcript_step, cid)
                            trace_step_min = max_step + 1
                            args = ["send-message", cid, wire_text]
                            rem = max(1.0, deadline - time.time())
                            send_timeout = 0 if effective_timeout <= 0 else min(rem, 60)
                            if request_marker:
                                reply = await self._guarded(session, generation, self._send_and_wait(args,
                                    send_timeout=send_timeout, wait_options={"conversation_id": cid,
                                        "expected_step_min": trace_step_min, "timeout": rem, **wait_options}, **configured))
                            else:
                                res = await self._guarded(session, generation, self._run_agentapi_cmd(args, timeout=send_timeout, **configured))
                                self._check_agentapi_response(args, res)

                        session.last_active = time.time()
                        await asyncio.to_thread(self._save_sessions)
                        rem = max(0.5, deadline - time.time())
                        if reply is None:
                            reply = await self._guarded(session, generation, self._wait_for_model_response(
                                conversation_id=cid, expected_step_min=trace_step_min, timeout=rem, **wait_options))
                        # finish may land between the poll's control check and
                        # a final log row. Honor it before releasing this CID.
                        mode = await asyncio.to_thread(stop_requested) if stop_requested else False
                        if mode and mode not in ("committed", "reported"):
                            raise ReplyDeferred(mode)
                        if request_marker:
                            reply = reply.replace(request_marker, "").strip()
                        await collect_completed_turn(cid, trace_step_min)
                        if recovery_attempted:
                            logger.info("[%s] 对话已自动重建为 %s，当前消息处理完成。", session_key, cid)
                        return reply
                    except SessionInvalidatedError:
                        raise
                    except Exception as error:
                        if not session.conversation_id or not self._conversation_is_missing(error):
                            raise
                        self._check_generation(session, generation)
                        logger.warning("[%s] 后端确认对话 %s 不存在或已删除，%s。原因: %s", session_key,
                            session.conversation_id, "自动重建并重试当前消息" if attempt == 0 else "本轮不再重复重建", error)
                        session.conversation_id = active_conversation_id = None
                        session.memory_context.clear()
                        session.chat_state.clear()
                        await asyncio.to_thread(self._save_sessions)
                        if attempt:
                            raise
                        recovery_attempted = True
                        if time.time() >= deadline:
                            raise TimeoutError("对话已失效，本轮等待时间已用完") from error
                        clean_text, memory_plan = self._prepare_memory_request(session, memory_manifest, original_text)
                        if cascade_config is not None:
                            clean_text = clean_text.replace("read_file/view_file", "qqbot_read_memory（传本轮 context_file 和清单中的 path）")

            except ReplyDeferred as done:
                if active_conversation_id:
                    if done.mode in ("finished", "wait", "rebatched"):
                        # Finishing or holding speech ends this answer without
                        # killing work already handed to independent branches.
                        await self._cancel_native_conversation(active_conversation_id, kill_background_tasks=False)
                    else:
                        await self._cancel_native_conversation(active_conversation_id)
                logger.info("[%s] 控制台已结束本轮 (%s)，释放聊天队列。", session_key, done.mode)
                await collect_completed_turn(active_conversation_id, trace_step_min)
                return ""
            except SessionInvalidatedError:
                if active_conversation_id:
                    await self._cancel_native_conversation(active_conversation_id)
                raise
            except asyncio.CancelledError:
                if active_conversation_id:
                    await self._cancel_native_conversation(active_conversation_id)
                if (session.generation == generation and not session.chat_state.get("stop_pending")
                        and not self._is_chat_session(session_key)
                        and not self._is_probe_session(session_key)
                        and not self._is_summary_session(session_key)
                        and ":view:" not in session_key):
                    self._invalidate(session)
                    await asyncio.shield(asyncio.to_thread(self._save_sessions))
                raise
            except TimeoutError as te:
                logger.error("[%s] %s: %s", session_key, "对话自动重建未完成" if recovery_attempted else "模型响应超时", te)
                if response_trace is not None and active_conversation_id:
                    response_trace.extend(await asyncio.to_thread(self._read_response_trace, active_conversation_id, trace_step_min, request_marker))
                if active_conversation_id:
                    await self._cancel_native_conversation(active_conversation_id)
                # Cancelling a slow generation does not delete its backend
                # conversation. Keep the mapping for the next message.
                if raise_on_error:
                    raise
                if recovery_attempted:
                    raise ConversationRecoveryError() from te
                raise AgentServiceTimeoutError() from te
            except ContentBlockedError:
                logger.warning("[%s] CONTENT_BLOCKED：本轮已跳过，未自动重试受阻输入。", session_key)
                if active_conversation_id:
                    await self._cancel_native_conversation(active_conversation_id)
                raise
            except AgentServiceError as error:
                if isinstance(error, RepeatedModelOutputError) and active_conversation_id:
                    await self._cancel_native_conversation(active_conversation_id, kill_background_tasks=False)
                logger.warning("[%s] 本轮等待已结束（%s）；原会话已保留，停止未确认时暂停复用。", session_key, error.code)
                if response_trace is not None and active_conversation_id:
                    response_trace.extend(await asyncio.to_thread(self._read_response_trace, active_conversation_id, trace_step_min, request_marker))
                raise
            except Exception as e:
                logger.error("[%s] %s: %s", session_key, "对话自动重建失败" if recovery_attempted else "请求异常", e, exc_info=True)
                if response_trace is not None and active_conversation_id:
                    response_trace.extend(await asyncio.to_thread(self._read_response_trace, active_conversation_id, trace_step_min, request_marker))
                if active_conversation_id and (self._is_probe_session(session_key)
                        or self._is_work_session(session_key) and ":view:" in session_key):
                    # A one-use inspection has no continuation. Stop an
                    # uncertain invocation before its finally block archives it.
                    await self._cancel_native_conversation(active_conversation_id)
                # A temporary service/model failure is not evidence that this
                # conversation vanished. Only an explicit missing result above
                # authorizes replacing its ID.
                if raise_on_error:
                    raise
                if recovery_attempted:
                    raise ConversationRecoveryError() from e
                raise AgentServiceError() from e
            finally:
                if single_response and active_conversation_id:
                    # A DONE planner row need not stop the server executor.
                    # Summaries own no background work; always end this invocation.
                    await self._cancel_native_conversation(active_conversation_id)


# -*- coding: utf-8 -*-
"""Antigravity AgentAPI RPC transport, streaming/polling, and native retrieval mixin."""
from __future__ import annotations

import importlib
import json
import logging
import os
import re
import sys
from pathlib import Path
from typing import Optional

import aiohttp

from antigravity_discovery import loopback_port
from antigravity_errors import (
    AgentAPIConnectionRefusedError,
    AgentServiceBusyError,
    AgentServiceError,
    AgentServiceTimeoutError,
    ContentBlockedError,
    ConversationMissingError,
    InvalidMediaError,
    RepeatedModelOutputError,
    ReplyDeferred,
    SessionInvalidatedError,
    StopUnconfirmedError,
    UserSession,
    native_session_key,
)

logger = logging.getLogger("AntigravityClient")


def _ag():
    return sys.modules.get("antigravity_client") or importlib.import_module("antigravity_client")


class AntigravityRpcMixin:
    """RPC transport, status polling, cancellation, and native retrieval for AntigravityClient."""

    async def _refresh_connection(self, failed_credentials, deadline) -> bool:
        """Share rediscovery across groups; never replace a configured remote host."""
        if self._loopback_port(failed_credentials[0]) is None:
            return False
        async with self._reconnect_lock:
            current = (self.ls_address, self.csrf_token, self._connection_generation)
            if current != failed_credentials:
                return True
            now = _ag().time.monotonic()
            if self._last_discovery_failure is not None and now - self._last_discovery_failure < 2.0:
                return False
            budget = min(12.0, deadline - now)
            if budget <= 0:
                raise TimeoutError("AgentAPI 重连等待超时")
            logger.warning("Antigravity 本地连接被拒绝，正在重新发现服务地址；保留所有会话。")
            try:
                address, token = await _ag().asyncio.wait_for(_ag().asyncio.to_thread(
                    self._discover_ls_credentials, refresh=True, timeout=budget), timeout=budget)
            except TimeoutError:
                self._last_discovery_failure = _ag().time.monotonic()
                raise
            if not address or not token:
                self._last_discovery_failure = _ag().time.monotonic()
                return False
            self.ls_address, self.csrf_token = address, token
            self._connection_generation += 1
            self._last_discovery_failure = None
            logger.info("Antigravity 本地连接已更新: %s；将重试原请求。", address)
            return True

    async def _run_agentapi_cmd(self, args: list[str], timeout: Optional[float] = None, *, cascade_config=None,
                                on_created=None) -> dict:
        """Retry one refused initial dial within the original command deadline."""
        seconds = float(self.timeout_seconds) if timeout is None else float(timeout)
        deadline = _ag().time.monotonic() + seconds if seconds > 0 else float("inf")

        def remaining():
            if seconds <= 0:
                return 0
            budget = deadline - _ag().time.monotonic()
            if budget <= 0:
                raise TimeoutError("AgentAPI 请求等待超时")
            return budget

        failed_credentials = (self.ls_address, self.csrf_token, self._connection_generation)
        configured = {"cascade_config": cascade_config} if cascade_config is not None else {}
        created = False
        if on_created is not None:
            def remember_created(cid):
                nonlocal created
                created = True
                on_created(cid)
            configured["on_created"] = remember_created
        try:
            return await self._run_agentapi_cmd_once(args, timeout=remaining(), env=self._get_process_env(), **configured)
        except AgentAPIConnectionRefusedError:
            if created:
                # StartCascade already succeeded. Replaying new-conversation
                # after a refused send would leave the first organizer behind.
                raise
            recovered = await _ag().asyncio.wait_for(self._refresh_connection(failed_credentials, deadline),
                timeout=None if seconds <= 0 else remaining())
            if not recovered:
                raise
        # EOF, RPC timeouts and other ambiguous failures are never replayed.
        return await self._run_agentapi_cmd_once(args, timeout=remaining(), env=self._get_process_env(), **configured)

    async def _run_agentapi_cmd_once(self, args: list[str], timeout: Optional[float] = None, *, env=None,
                                     cascade_config=None, on_created=None) -> dict:
        """异步执行 agentapi 子命令，严格受 timeout 约束并在超时或取消时回收子进程"""
        if cascade_config is not None:
            from agent_transport import configured_command
            options = {"on_created": on_created} if on_created is not None else {}
            return await configured_command(self, args, cascade_config, timeout=timeout,
                env=self._get_process_env() if env is None else env, **options)
        if not self._executable:
            raise RuntimeError("Antigravity 可执行文件未定位")

        cmd = [self._executable]
        # 如果是 language_server.exe，需要先跟上 'agentapi' 子命令
        if self._executable.lower().endswith("language_server.exe"):
            cmd.append("agentapi")
        cmd.extend(args)

        env = self._get_process_env() if env is None else env
        cmd_timeout = timeout if timeout is not None else float(self.timeout_seconds)
        if cmd_timeout == 0:
            cmd_timeout = None

        proc = await _ag().asyncio.create_subprocess_exec(
            *cmd,
            stdout=_ag().asyncio.subprocess.PIPE,
            stderr=_ag().asyncio.subprocess.PIPE,
            env=env
        )

        try:
            stdout, stderr = await _ag().asyncio.wait_for(proc.communicate(), timeout=cmd_timeout)
        except (_ag().asyncio.TimeoutError, TimeoutError):
            try:
                proc.kill()
                await _ag().asyncio.wait_for(proc.wait(), timeout=2.0)
            except (OSError, _ag().asyncio.TimeoutError) as kill_err:
                logger.debug("AgentAPI timeout process cleanup skipped: %s", kill_err)
            raise TimeoutError(f"AgentAPI 子进程执行超时 ({cmd_timeout} 秒)")
        except (_ag().asyncio.CancelledError, Exception):
            try:
                proc.kill()
                await _ag().asyncio.wait_for(proc.wait(), timeout=2.0)
            except (OSError, _ag().asyncio.TimeoutError) as kill_err:
                logger.debug("AgentAPI cancel process cleanup skipped: %s", kill_err)
            raise

        out_str = stdout.decode("utf-8", errors="replace").strip()
        err_str = stderr.decode("utf-8", errors="replace").strip()

        if proc.returncode != 0:
            detailed_err = err_str or out_str or f"Unknown error (code {proc.returncode})"
            for s in (out_str, err_str):
                try:
                    err_json = json.loads(s)
                    if "error" in err_json:
                        detailed_err = err_json["error"]
                        break
                except (ValueError, TypeError) as parse_err:
                    logger.debug("Non-JSON AgentAPI error output: %s", parse_err)
            message = f"AgentAPI 执行失败 (code {proc.returncode}): {detailed_err}"
            if self._content_is_blocked(detailed_err):
                raise ContentBlockedError(detailed_err)
            # Match an initial OS-level dial failure, not arbitrary Unavailable
            # errors which may occur after the server accepted the message.
            refused = re.search(
                r'^rpc error:\s*code\s*=\s*Unavailable\s+desc\s*=\s*connection error:\s*desc\s*=\s*["\']?'
                r'transport:\s*Error while dialing:\s*dial tcp(?:4|6)?\s+(\S+):\s*connect(?:ex)?:'
                r'[^\r\n]*(?:connection refused|actively refused)', str(detailed_err).strip(), re.IGNORECASE)
            target_port = self._loopback_port(refused.group(1)) if refused else None
            if target_port is not None and target_port == self._loopback_port(env.get("ANTIGRAVITY_LS_ADDRESS")):
                raise AgentAPIConnectionRefusedError(message)
            raise RuntimeError(message)

        try:
            response = json.loads(out_str)
        except json.JSONDecodeError:
            raise RuntimeError(f"AgentAPI 返回无效 JSON: {out_str[:200]}")
        self._check_agentapi_response(args, response)
        return response

    async def _ensure_conversation_present(self, conversation_id, *, timeout=5):
        """Only a confirmed missing result permits rebuilding a stalled chat."""
        args = ["get-conversation-metadata", conversation_id]
        try:
            response = await self._run_agentapi_cmd(args, timeout=timeout)
            self._check_agentapi_response(args, response)
        except Exception as error:
            if self._conversation_is_missing(error):
                raise ConversationMissingError(conversation_id, str(error)) from error
            # Slow logs, a refused connection or an unsupported older metadata
            # command are not evidence that a conversation was deleted.
            logger.debug("[%s] 对话存在性暂未确认: %s", conversation_id, error)

    async def _retry_run_status(self, conversation_id, *, timeout=5):
        """Read native executor state; neither resume nor resubmit the input."""
        deadline = _ag().time.monotonic() + timeout
        for can_reconnect in (True, False):
            address, token = self.ls_address, self.csrf_token
            remaining = deadline - _ag().time.monotonic()
            if not address or not token or remaining <= 0:
                return None
            credentials = (address, token, self._connection_generation)
            url = f"http://{address}/exa.language_server_pb.LanguageServerService/GetCascadeTrajectory"
            try:
                async with aiohttp.ClientSession(trust_env=False, timeout=aiohttp.ClientTimeout(total=remaining)) as http:
                    async with http.post(url, json={"cascadeId": conversation_id},
                            headers={"X-Codeium-Csrf-Token": token}) as response:
                        result = await response.json()
                        if isinstance(result, dict) and self._conversation_is_missing(
                                result.get("error") or result.get("message") or ""):
                            raise ConversationMissingError(conversation_id)
                        response.raise_for_status()
                        if not isinstance(result, dict):
                            return None
                        from agent_transcript import native_diagnostic_rows
                        diagnostic = native_diagnostic_rows(result.get("trajectory") or {})
                        return {"status": result.get("status"), "numTotalSteps": result.get("numTotalSteps"),
                                **({"diagnostic_rows": diagnostic} if diagnostic else {})}
            except ConversationMissingError:
                raise
            except Exception as error:
                logger.debug("[%s] 后端重试状态暂未确认: %s", conversation_id, type(error).__name__)
                if not can_reconnect or not isinstance(error, aiohttp.ClientConnectorError):
                    return None
                if not (isinstance(error.os_error, ConnectionRefusedError)
                        or getattr(error.os_error, "winerror", None) == 10061):
                    return None
                try:
                    refreshed = await _ag().asyncio.wait_for(self._refresh_connection(credentials, deadline),
                        timeout=max(0.0, deadline - _ag().time.monotonic()))
                except TimeoutError:
                    return None
                if not refreshed:
                    return None
        return None

    async def _wait_for_model_response(
        self,
        conversation_id: str,
        expected_step_min: int = 1,
        timeout: Optional[float] = None,
        native_only: bool = False,
        allow_empty_response: bool = False,
        request_marker: str = "",
        stop_requested=None,
        single_response: bool = False,
    ) -> str:
        """Follow this input's response; file IO and presence checks never block polling."""
        from agent_transcript import TranscriptReader, final_text, select_request_rows
        timeout = self.timeout_seconds if timeout is None else timeout
        timeout = float("inf") if timeout == 0 else timeout
        transcript_path = os.path.join(
            self._brain_dir,
            conversation_id,
            ".system_generated",
            "logs",
            "transcript.jsonl"
        )

        reader = TranscriptReader(transcript_path, minimum=expected_step_min)
        full_reader = TranscriptReader(Path(transcript_path).with_name("transcript_full.jsonl"), minimum=expected_step_min) if single_response else None
        start_time = _ag().time.monotonic()
        empty_state, empty_since = None, None
        observed_state = -1
        last_progress = start_time
        next_presence_check = last_progress + self._CONVERSATION_CHECK_DELAY
        presence_task = None
        presence_revision = None
        logged_retries = set()
        native_rows = []
        try:
            while _ag().time.monotonic() - start_time < timeout:
                mode = await _ag().asyncio.to_thread(stop_requested) if stop_requested else False
                # Submitting output is not cancellation. Later tools and their
                # receipts must finish before the native invocation is sealed.
                if mode and mode not in ("committed", "reported"):
                    raise ReplyDeferred(mode)
                try:
                    all_rows = await _ag().asyncio.to_thread(reader.read)
                    if full_reader is not None:
                        complete_rows = await _ag().asyncio.to_thread(full_reader.read)
                        if complete_rows:
                            all_rows = complete_rows
                except OSError as error:
                    logger.debug("读取日志文件暂态失败: %s", error)
                    all_rows = []
                if reader.revision != observed_state:
                    observed_state, last_progress = reader.revision, _ag().time.monotonic()
                run_status = None
                if presence_task and presence_task.done():
                    run_status = await presence_task
                    presence_task = None
                    next_presence_check = _ag().time.monotonic() + self._CONVERSATION_CHECK_INTERVAL
                    if isinstance(run_status, dict) and run_status.get("status") == "CASCADE_RUN_STATUS_IDLE":
                        native_rows = run_status.get("diagnostic_rows") or []
                if native_rows:
                    from agent_transcript import step_index
                    # Native errors can be missing permanently from both log
                    # files. Merge by step so request boundaries still apply.
                    merged = {step_index(row): row for row in all_rows}
                    for row in native_rows:
                        if step_index(row) >= expected_step_min and (row.get("type") in ("SYSTEM_ERROR", "ERROR_MESSAGE")
                                or step_index(row) not in merged):
                            merged[step_index(row)] = row
                    all_rows = [merged[index] for index in sorted(merged)]
                rows, found, interrupted = select_request_rows(all_rows, expected_step_min, request_marker)
                if found and request_marker and stop_requested and not interrupted:
                    from agent_transcript import has_pending_tool_calls, repeated_model_output
                    if (repeated_model_output(rows, long_idle=_ag().time.monotonic() - start_time >= 60)
                            and not has_pending_tool_calls(rows)):
                        if mode == "reported":
                            raise ReplyDeferred("finished")
                        raise RepeatedModelOutputError()
                if single_response:
                    first = next((index for index, row in enumerate(rows) if row.get("type") == "PLANNER_RESPONSE"
                        and row.get("source") == "MODEL" and row.get("status") == "DONE" and not row.get("tool_calls")
                        and str(row.get("content") or "").strip()), None)
                    rows = rows[:first + 1] if first is not None else rows
                if request_marker and not found:
                    # The service can reject an invocation before logging its
                    # input. Only explicit missing/block errors are actionable.
                    from agent_transcript import step_index
                    for row in all_rows:
                        if step_index(row) < expected_step_min or row.get("type") not in ("SYSTEM_ERROR", "ERROR_MESSAGE"):
                            continue
                        detail = row.get("error") or row.get("message") or row.get("content") or ""
                        reason = self._content_block_reason(row)
                        if reason or self._content_is_blocked(detail):
                            raise ContentBlockedError(reason or detail)
                        if self._conversation_is_missing(detail):
                            raise ConversationMissingError(conversation_id, str(detail))
                retry_index = -1
                retry_detail = ""
                for index, row in enumerate(rows):
                    kind, status = row.get("type"), row.get("status")
                    detail = row.get("error") or row.get("message") or row.get("content") or ""
                    if kind == "PLANNER_RESPONSE" and row.get("source") == "MODEL" and self._is_policy_notice(row.get("content", "")):
                        raise ContentBlockedError(row["content"])
                    reason = self._content_block_reason(row)
                    if reason:
                        raise ContentBlockedError(reason)
                    if kind in ("SYSTEM_ERROR", "ERROR_MESSAGE"):
                        if self._content_is_blocked(detail):
                            raise ContentBlockedError(detail)
                        if self._invalid_media(detail):
                            raise InvalidMediaError(detail)
                        if self._conversation_is_missing(detail):
                            raise ConversationMissingError(conversation_id, str(detail))
                        if self._retryable_attempt_error(row):
                            retry_index, retry_detail = index, str(detail)
                            signature = (row.get("step_index"), retry_detail)
                            if signature not in logged_retries:
                                logger.warning("[%s] 后端单次尝试失败，保留当前回复轮次等待重试: %s",
                                               conversation_id, retry_detail)
                                logged_retries.add(signature)
                            continue
                        raise RuntimeError(f"Gemini 本轮生成被服务终止，未取得有效回复。{detail}")
                    if (status in ("ERROR", "FAILED") and kind not in ("GENERIC", "TOOL_RESULT", "TOOL_RESPONSE")
                            and row.get("source") != "TOOL"):
                        if self._content_is_blocked(detail):
                            raise ContentBlockedError(detail)
                        raise RuntimeError(f"Gemini 模型响应失败: {detail or 'Model generation failed'}")
                    if native_only:
                        from native_retrieval import is_native_tool
                        if any(not is_native_tool(str(call.get("name", ""))) for call in row.get("tool_calls", [])):
                            await self._cancel_native_conversation(conversation_id)
                            raise RuntimeError("反重力尝试使用非原生检索工具，已取消；请检查原生网页/浏览器工具是否可用。")
                if single_response:
                    # A one-shot summary ends at its first complete response.
                    # Later autonomous continuation must not overwrite that JSON.
                    latest = next((row for row in reversed(rows) if row.get("type") == "PLANNER_RESPONSE"
                        and row.get("source") == "MODEL"), {})
                    if "content" in (latest.get("truncated_fields") or []):
                        raise RuntimeError("摘要正文日志被截断，尚无完整结果；已停止生成并保留原始资料。")
                # A pre-error progress final cannot finish a later failed
                # attempt. Only output after the most recent retry counts.
                completion_rows = rows[retry_index + 1:] if retry_index >= 0 else rows
                content = final_text(completion_rows, combine=bool(request_marker) and not single_response) if found else None
                if content is not None:
                    if content or (allow_empty_response and retry_index < 0):
                        logger.info("[%s] 已读取本轮正文: %d 字，监听 %.2f 秒，输入已绑定=%s", conversation_id,
                                    len(content), _ag().time.monotonic() - start_time, bool(request_marker))
                        return content
                    if retry_index >= 0:
                        pass  # An error followed by empty output is not silence.
                    elif reader.revision != empty_state:
                        empty_state, empty_since = reader.revision, _ag().time.monotonic()
                    elif _ag().time.monotonic() - empty_since >= 5:
                        raise RuntimeError("Gemini 本轮返回空回复，未取得有效结果。")
                if interrupted:
                    raise RuntimeError("Gemini 本轮回复被另一条输入打断，未取得有效结果。")
                if (retry_index >= 0 and isinstance(run_status, dict)
                        and run_status.get("status") == "CASCADE_RUN_STATUS_IDLE"
                        and presence_revision == reader.revision):
                    from agent_transcript import step_index
                    total = run_status.get("numTotalSteps")
                    latest_step = max((step_index(row) for row in all_rows), default=-1)
                    # Executor completion can precede the final log write.
                    # Do not let a status snapshot discard those pending rows.
                    if total is None or isinstance(total, int) and total <= latest_step + 1:
                        if re.search(r"\b(?:503|UNAVAILABLE)\b|no capacity", retry_detail, re.I):
                            raise AgentServiceBusyError()
                        raise AgentServiceError()
                now = _ag().time.monotonic()
                if (presence_task is None and now >= next_presence_check
                        and now - last_progress >= self._CONVERSATION_CHECK_DELAY):
                    remaining = timeout - (now - start_time)
                    if remaining <= 0:
                        break
                    presence_revision = reader.revision
                    async def probe():
                        status = await self._retry_run_status(conversation_id, timeout=min(5, remaining))
                        if status is None and retry_index < 0:
                            await self._ensure_conversation_present(conversation_id, timeout=min(5, remaining))
                        return status
                    presence_task = _ag().asyncio.create_task(probe())
                await _ag().asyncio.sleep(0.1)
            raise TimeoutError(f"等待 Gemini 模型回复超时 ({timeout} 秒)")
        finally:
            if presence_task:
                presence_task.cancel()
                await _ag().asyncio.gather(presence_task, return_exceptions=True)

    async def _send_and_wait(self, args, *, send_timeout, wait_options, cascade_config=None):
        """For a known CID, a bound completed response is stronger than a slow RPC exit."""
        configured = {"cascade_config": cascade_config} if cascade_config is not None else {}
        sender = _ag().asyncio.create_task(self._run_agentapi_cmd(args, timeout=send_timeout, **configured))
        waiter = _ag().asyncio.create_task(self._wait_for_model_response(**wait_options))
        started = _ag().time.monotonic()
        try:
            done, _ = await _ag().asyncio.wait((sender, waiter), return_when=_ag().asyncio.FIRST_COMPLETED)
            if sender in done:
                self._check_agentapi_response(args, await sender)
                logger.info("[%s] 输入回执 %.2f 秒", args[1], _ag().time.monotonic() - started)
            reply = await waiter
            if sender.done():
                self._check_agentapi_response(args, await sender)
            else:
                # The logged marker proves acceptance. Reap only our local
                # command process; never resend a possibly accepted QQ input.
                logger.info("[%s] 正文已完成，结束本地命令回执等待（%.2f 秒）", args[1], _ag().time.monotonic() - started)
            return reply
        finally:
            for task in (sender, waiter):
                if not task.done():
                    task.cancel()
            await _ag().asyncio.gather(sender, waiter, return_exceptions=True)

    async def _confirm_native_idle(self, conversation_id, *, timeout=2.0, retry_stop=None):
        """Confirm stop without resending input; unknown remains unknown."""
        deadline = _ag().time.monotonic() + timeout
        while True:
            remaining = deadline - _ag().time.monotonic()
            if remaining <= 0:
                return False
            try:
                state = await _ag().asyncio.wait_for(self._retry_run_status(conversation_id, timeout=remaining), remaining)
            except ConversationMissingError:
                return True
            except Exception:
                return False
            status = state.get("status") if isinstance(state, dict) else None
            if status == "CASCADE_RUN_STATUS_IDLE":
                return True
            if status == "CASCADE_RUN_STATUS_RUNNING" and retry_stop is not None:
                return await retry_stop()
            if state is None and not (self.ls_address and self.csrf_token):
                return False
            remaining = deadline - _ag().time.monotonic()
            if remaining <= 0:
                return False
            await _ag().asyncio.sleep(min(.2, remaining))

    async def _cancel_native_conversation(self, conversation_id: str, *, kill_background_tasks=True):
        """Request cancellation and quarantine an owned CID until confirmed idle."""
        owners = [(key, session, session.generation) for key, session in self._sessions.items()
                  if session.conversation_id == conversation_id]
        def update(pending):
            changed = False
            for key, session, generation in owners:
                if (self._sessions.get(key) is not session or session.generation != generation
                        or session.conversation_id != conversation_id):
                    continue
                if pending:
                    session.chat_state["stop_pending"] = conversation_id
                elif session.chat_state.get("stop_pending") == conversation_id:
                    session.chat_state.pop("stop_pending", None)
                changed = True
            if changed:
                self._save_sessions()
        update(True)
        if self.ls_address and self.csrf_token:
            url = f"http://{self.ls_address}/exa.language_server_pb.LanguageServerService/CancelCascadeInvocation"
            try:
                async with aiohttp.ClientSession(trust_env=False, timeout=aiohttp.ClientTimeout(total=2)) as http:
                    async with http.post(url, json={"cascadeId": conversation_id, "killBackgroundTasks": kill_background_tasks,
                                                   "notifyParent": False}, headers={"X-Codeium-Csrf-Token": self.csrf_token}) as response:
                        response.raise_for_status()
            except Exception:
                logger.warning("[%s] 停止请求未获回执，继续确认执行状态。", conversation_id)
        confirmed = await self._confirm_native_idle(conversation_id)
        if confirmed:
            update(False)
        else:
            logger.warning("[%s] 停止未确认，原会话暂时隔离。", conversation_id)
        return confirmed

    async def _resolve_pending_stop(self, session, generation, conversation_id):
        def check_owner():
            self._check_generation(session, generation)
            if self._sessions.get(session.session_key) is not session or session.conversation_id != conversation_id:
                raise SessionInvalidatedError("会话在确认停止期间已变化。")

        async def retry_stop():
            check_owner()
            if session.chat_state.get("stop_pending") != conversation_id:
                return False
            # Older pending records only identify the CID. Preserve background
            # tasks in case the original stop was for an interrupted chat turn.
            return await self._cancel_native_conversation(conversation_id, kill_background_tasks=False)

        # The status read may need to rediscover a restarted local server.
        confirmed = await self._confirm_native_idle(conversation_id, timeout=5.0, retry_stop=retry_stop)
        check_owner()
        if confirmed is not True:
            raise StopUnconfirmedError()
        if session.chat_state.get("stop_pending") == conversation_id:
            session.chat_state.pop("stop_pending")
            self._save_sessions()

    def _last_transcript_step(self, conversation_id):
        from agent_transcript import TranscriptReader
        path = Path(self._brain_dir) / conversation_id / ".system_generated/logs/transcript.jsonl"
        try:
            rows = TranscriptReader(path, minimum=-1).read()
        except OSError:
            return -1
        steps = [-1]
        for row in rows:
            try:
                steps.append(int(row.get("step_index", -1)))
            except (TypeError, ValueError):
                continue
        return max(steps)

    def _read_response_trace(self, conversation_id: str, expected_step_min: int, request_marker="") -> list[dict]:
        path = os.path.join(self._brain_dir, conversation_id, ".system_generated", "logs", "transcript.jsonl")
        rows = []
        try:
            with open(path, "r", encoding="utf-8") as stream:
                for line in stream:
                    try:
                        row = json.loads(line)
                        if row.get("step_index", -1) >= expected_step_min:
                            rows.append(row)
                    except (ValueError, AttributeError, TypeError):
                        continue
        except OSError as exc:
            logger.debug("Failed reading transcript %s: %s", path, exc)
        if request_marker:
            from agent_transcript import select_request_rows
            rows, _, _ = select_request_rows(rows, expected_step_min, request_marker)
        return rows

    _native_session_key = staticmethod(native_session_key)

    async def native_retrieve(self, session_key: str, task: str, *, timeout: Optional[float] = 0,
                              require_page: bool = True):
        """Run autonomous retrieval in a persistent work folder, untimed by default."""
        from pathlib import Path
        import uuid
        from agent_work import run_agent_work
        from native_retrieval import NATIVE_RETRIEVAL_PROMPT, NativeRetrievalResult
        from media_downloader import MediaError

        parent = self.get_or_create_session(session_key)
        generation = parent.generation
        key = self._native_session_key(session_key)
        native = self.get_or_create_session(key)
        if native.model != parent.model:
            self._invalidate(native)
            native.model = parent.model
        directory = Path(self.sessions_file).parent / "agent_work" / uuid.uuid4().hex
        trace = []
        async def ask(message, turn_trace, seconds):
            return await self._guarded(parent, generation, self.chat(key, message,
                system_prompt=NATIVE_RETRIEVAL_PROMPT, raise_on_error=True,
                timeout=seconds, response_trace=turn_trace))
        def validate(data, work_trace):
            evidence = NativeRetrievalResult.from_trace(json.dumps(data, ensure_ascii=False), work_trace)
            evidence.verify(require_page=require_page)
            return evidence
        try:
            _, result = await run_agent_work(ask, NATIVE_RETRIEVAL_PROMPT + "\n" + task,
                directory, trace, validate, timeout=timeout,
                check_current=lambda: self._check_generation(parent, generation))
        except TimeoutError:
            self._check_generation(parent, generation)
            if require_page:
                raise
            partial = NativeRetrievalResult.from_trace("", trace)
            try:
                partial.verify(require_page=False)
            except MediaError:
                raise TimeoutError("指定等待时间结束，尚无可用来源；已有工作已保存。") from None
            return partial
        logger.info("[%s] 已验证原生检索工具: %s，公开链接 %d 个", session_key,
                    ", ".join(sorted(result.tools)), len(result.urls))
        return result


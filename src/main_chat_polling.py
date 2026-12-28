# -*- coding: utf-8 -*-
"""Background broker polling, plugin dispatch, result queueing, and watch loop for MainChat."""
from __future__ import annotations

import asyncio
import contextlib
import json
import logging
from pathlib import Path
import time

from chat_transport import supports_send_action
from console_tools.broker import TASK_TYPES
from infra_io import atomic_json
import main_chat_live
import main_chat_tasks
from runtime_control import generation_is_current

logger = logging.getLogger("MainChat")


class MainChatPollingMixin:
    """Broker polling, background task watching, v2.1 plugin ticks, and live/activity delegates."""

    async def poll(self):
        backend = self.client.app_config.model_backend
        if backend.backend != "web_gemini_manual":
            await self.agents.poll()
        from console_tools.work_permissions import authorize_work, current_work_context
        for request in self.broker.active(self.namespace):
            if request["state"] not in ("queued", "running"):
                continue
            context = current_work_context(self.client.app_config.bot,
                self.broker.context(request["token"], allow_expired=True))
            try:
                authorize_work(request["kind"], context, json.loads(request["result"]))
            except PermissionError as error:
                self.broker.update(request["id"], "cancel_requested",
                    {**json.loads(request["result"]), "success": False, "error": str(error)})
        for request in self.broker.cancellations(self.namespace):
            delivering = self.delivery_tasks.get(request["id"])
            if delivering and not delivering.done():
                delivering.cancel()
            result = json.loads(request["result"])
            if result.get("runtime_job_id") and self.client._runtime:
                self.client._runtime.cancel(job_id=result["runtime_job_id"], scope=request["scope"])
            plan = result.get("delivery", {})
            pending = plan.get("outbox_ids") or ([plan["outbox_id"]] if plan.get("outbox_id") else [])
            if pending and self.client._text_outbox:
                from messaging import SendError
                for identity in pending:
                    row = self.client._runtime.store.db.execute("SELECT state FROM outbox WHERE id=?", (identity,)).fetchone()
                    if row and row[0] == "pending":
                        self.client._text_outbox._finish(identity, "cancelled", SendError("该任务已取消。"))
            self.broker.update(request["id"], "cancelled")
        for request in self.broker.pending(self.namespace):
            try:
                context = self.broker.context(request["token"])
            except ValueError:
                self.broker.update(request["id"], "cancelled")
                continue
            if not self.work_ready(request["token"]):
                continue
            if context.get("self_directed") and (
                    backend.backend == "web_gemini_manual"
                    or not (self.client.app_config.bot.self_activity_enabled
                            and self.client.app_config.bot.autonomous_enabled)):
                self.broker.update(request["id"], "cancelled")
                continue
            if request["kind"] == "sticker" and context.get("turn_managed"):
                if self.broker.reply_control(request["token"]).get("mode") != "sealed":
                    continue
                with self.broker.connect() as db:
                    if db.execute("SELECT 1 FROM outgoing WHERE token=? AND state IN ('staged','sending')",
                                  (request["token"],)).fetchone():
                        continue
            if request["kind"] == "sticker" and supports_send_action(self.client) and not self.client._is_ws_connected():
                if time.time() - request["created"] > self.client.app_config.stickers.expire_seconds:
                    self.broker.update(request["id"], "cancelled", {"error": "表情包排队过期，未补发。"})
                continue
            ctx = self.request_contexts.get(request["token"])
            if ctx is None and context.get("self_directed"):
                from dataclasses import replace
                source = self.context_for(context["session_key"], context["scope"])
                if source:
                    ctx = replace(source, sender_id=context["sender_id"], message_id="",
                                  text=request["task"], proactive_event=False, reply_supersedable=False)
            if ctx is None:
                # OneBot can resume persisted handoffs. Official replies need a
                # fresh SDK reply context, so their files stay ready for pickup.
                if not supports_send_action(self.client):
                    continue
                ctx = self.client._make_media_context(session_key=context["session_key"], user_id=context["sender_id"],
                    conversation_id=context["conversation_id"], message_id=context["source_message_id"],
                    text=request["task"], is_group=context["is_group"], received_at=context["received_at"])
            if not generation_is_current(self.client.ai, context["session_key"], context["generation"]) or not ctx.guard():
                self.broker.update(request["id"], "cancelled")
                continue
            context = current_work_context(self.client.app_config.bot, context)
            try:
                authorize_work(request["kind"], context, json.loads(request["result"]))
            except PermissionError as error:
                self._persist_result(request, context, {"type": "task_result", "request_id": request["id"],
                    "source_message_id": ctx.message_id, "success": False, "error": str(error)})
                continue
            from conversation_runtime import EventContext
            event = EventContext(ctx.scope, ctx.message_id, ctx.received_at, "work", ctx.owner)
            try:
                job = self.client._get_runtime().submit_work(event, request["task"],
                    lambda r=request, c=ctx, meta=context: self._execute(r, c, meta), ctx.guard)
            except Exception as error:
                from messaging import SendError
                if not isinstance(error, SendError):
                    raise
                continue
            self.broker.update(request["id"], "queued", {**json.loads(request["result"]), "runtime_job_id": job})
        for request in self.broker.active(self.namespace):
            if request["state"] != "ready" or request["id"] in self.result_pending or time.time() < self.retry_after.get(request["id"], 0):
                continue
            payload = json.loads(request["result"] or "{}")
            plan = payload.get("delivery") or {}
            if payload.get("main_reviewed") and not plan.get("approved_by"):
                continue
            rt_id = payload.get("runtime_job_id")
            if rt_id and hasattr(self.client, "_get_runtime"):
                rt = self.client._get_runtime()
                if rt:
                    rt_job = rt.store.db.execute("SELECT state FROM work WHERE id=?", (rt_id,)).fetchone()
                    if rt_job and rt_job[0] == "cancelled":
                        self.broker.update(request["id"], "cancelled")
                        continue
            media_job_id = (payload.get("result") or {}).get("job_id") or payload.get("job_id")
            if media_job_id and hasattr(self.client, "_get_media_service"):
                srv = self.client._get_media_service()
                if srv:
                    try:
                        with srv.store.connect() as sdb:
                            m_row = sdb.execute("SELECT state FROM jobs WHERE id=?", (media_job_id,)).fetchone()
                        if m_row and m_row[0] == "cancelled":
                            self.broker.update(request["id"], "cancelled")
                            continue
                    except Exception as exc:
                        logger.debug("Media job cancellation check skipped for %s: %s", media_job_id, exc)
            try:
                metadata = self.broker.context(request["token"], allow_expired=True)
            except ValueError:
                self.broker.update(request["id"], "cancelled")
                continue
            if not generation_is_current(self.client.ai, metadata["session_key"], metadata["generation"]):
                self.broker.update(request["id"], "cancelled")
                continue

            # OneBot delivery always belongs to the task's original source.
            if supports_send_action(self.client):
                ctx = self.client._make_media_context(session_key=metadata["session_key"], user_id=metadata["sender_id"],
                    conversation_id=metadata["conversation_id"], message_id=metadata["source_message_id"],
                    text=request["task"], is_group=metadata["is_group"], received_at=metadata["received_at"])
            else:
                # A fresh official message renews the platform window. Keep its
                # shared sequence allocator instead of copying/resetting it.
                ctx = self.context_for(metadata["session_key"], metadata["scope"])
            if ctx is not None and ctx.guard():
                try:
                    ctx.check_reply_available()
                except Exception:
                    continue
                self._queue_result(request, ctx, metadata)
        await self._poll_v21_plugins()

    async def _poll_v21_plugins(self):
        now = time.time()
        if now - getattr(self, "_v21_last_tick", 0.0) < 15.0:
            return
        self._v21_last_tick = now
        try:
            import v21_runtime
            v21 = v21_runtime.for_client(self.client)
            if v21 is None:
                return
            for item in v21.tick_idle(now=now):
                scope = str(item.get("scope") or "")
                text = str(item.get("text") or "").strip()
                if not scope or not text:
                    continue
                if supports_send_action(self.client) and getattr(self.client, "_is_ws_connected", lambda: False)():
                    from messaging import OutboundText
                    parts = scope.split(":")
                    if len(parts) >= 2 and parts[-2] == "group":
                        await self.client.send_group_message(parts[-1], OutboundText(text))
                    elif len(parts) >= 2 and parts[-2] in ("private", "c2c"):
                        await self.client.send_private_message(parts[-1], OutboundText(text))
        except Exception as exc:
            logger.debug("v21 idle plugin tick skipped: %s", exc)

    async def _execute(self, request, ctx, metadata):
        return await main_chat_tasks.execute_console_request(self, request, ctx, metadata)

    async def _task_inputs(self, request, ctx, metadata, compatibility):
        return await main_chat_tasks.task_inputs(self, request, ctx, metadata, compatibility)

    def _persist_result(self, request, metadata, payload, *, state="ready"):
        path = self.directory(metadata["session_key"]) / ("result-" + request["id"] + ".json")
        atomic_json(path, payload)
        payload["full_result_file"] = str(path)
        self.broker.update(request["id"], state, payload)
        self.notify_delivery_wakeup()

    async def _persist_result_async(self, request, metadata, payload, *, state="ready"):
        await asyncio.to_thread(self._persist_result, request, metadata, payload, state=state)

    def _queue_result(self, request, ctx, metadata):
        """Serialize completed workers back through the original main chat."""
        if request["id"] in self.result_pending or self.closed:
            return self.delivery_tasks.get(request["id"])
        backend = self.client.app_config.model_backend
        current = self.broker.record(request["id"])
        if (backend.backend == "web_gemini_manual" and
                not (json.loads(current["result"] or "{}").get("delivery") or {}).get("approved_by")):
            return None
        runtime = self.client._get_runtime()
        self.result_pending.add(request["id"])

        async def deliver():
            review_task = None
            try:
                row = self.broker.record(request["id"])
                payload = json.loads(row["result"])
                if not (payload.get("delivery") or {}).get("approved_by"):
                    from conversation_runtime import EventContext
                    finished = asyncio.get_running_loop().create_future()
                    async def process_review():
                        try:
                            current = self.broker.record(request["id"])
                            if current["state"] != "ready" or not ctx.guard():
                                return
                            result = json.loads(current["result"])
                            detail = result.get("result") or {}
                            command_result = bool(self.broker.command_result_text(request["kind"], result))
                            event = {"type": "task_result", "request_id": request["id"],
                                "command_result": command_result,
                                "task": request["task"], "success": result.get("success", False),
                                "answer": detail.get("answer") or result.get("error", ""), "sources": detail.get("sources", []),
                                "files": detail.get("files", []), "error": result.get("error", ""),
                                "full_result_file": result.get("full_result_file", "")}
                            async with self.client._reply_turn(metadata["session_key"], ctx):
                                raw = await self.client._main_chat(metadata["session_key"], json.dumps(event, ensure_ascii=False),
                                                                   media_context=ctx, internal_agent=True)
                                from prompt_builder import parse_ai_decision_and_reply
                                decision = parse_ai_decision_and_reply(raw)
                                if decision.should_reply:
                                    persona = self.client.personas.get_active_persona()
                                    spoken = await self.client._send_decision_messages(decision, ctx, persona.name)
                                    if spoken:
                                        self.client._record_console_text(ctx, persona.name, spoken)
                                latest = self.broker.record(request["id"])
                                if latest["state"] == "ready":
                                    payload = json.loads(latest["result"])
                                    payload["main_reviewed"] = True
                                    self.broker.update(request["id"], "ready", payload)
                                    if (payload.get("delivery") or {}).get("approved_by"):
                                        await self.client._deliver_console_result(request["id"], ctx, metadata)
                        except BaseException as error:
                            if not finished.done():
                                finished.set_exception(error)
                            raise
                        finally:
                            if not finished.done():
                                finished.set_result(None)
                    async def review():
                        nonlocal review_task
                        if finished.cancelled():
                            return
                        review_task = asyncio.create_task(process_review())
                        try:
                            await review_task
                        except asyncio.CancelledError:
                            # Cancelling one delivery must not kill the inbox
                            # worker or discard the following user messages.
                            if asyncio.current_task().cancelling():
                                raise
                    runtime.submit_chat(EventContext(ctx.scope, ctx.message_id, ctx.received_at,
                        "result", ctx.owner), review, directed=True)
                    await finished
                    return  # Review and its approved delivery used one reply turn.
                latest = self.broker.record(request["id"])
                if latest["state"] == "ready" and (json.loads(latest["result"]).get("delivery") or {}).get("approved_by"):
                    await self.client._deliver_console_result(request["id"], ctx, metadata)
            except asyncio.CancelledError:
                if review_task and not review_task.done():
                    review_task.cancel()
                    await asyncio.gather(review_task, return_exceptions=True)
                raise
            except Exception:
                logger.exception("主代理结果交付暂不可用，成果保留供重试: %s", request["id"])
            finally:
                self.result_pending.discard(request["id"])
                self.delivery_tasks.pop(request["id"], None)
                if self.broker.record(request["id"])["state"] == "ready":
                    self.retry_after[request["id"]] = time.time() + 30
                else:
                    self.retry_after.pop(request["id"], None)
        task = asyncio.create_task(deliver())
        self.delivery_tasks[request["id"]] = task
        return task

    async def _watch(self):
        last_prompt_sync = 0.0
        last_housekeep = time.monotonic()
        while not self.closed:
            had_activity = False
            try:
                await self.poll()
                now_mono = time.monotonic()
                backend = self.client.app_config.model_backend
                if backend.backend == "web_gemini_manual":
                    if now_mono - last_prompt_sync >= 2.0:
                        last_prompt_sync = now_mono
                        if hasattr(self.client, "sync_system_prompt"):
                            self.client.sync_system_prompt()
                else:
                    await self.schedule_learning()
                    await self.schedule_activity_reviews()
                    await self.schedule_self_activity()
                    self.publish_live_heartbeat()
                    if self.live_schedule_task is None or self.live_schedule_task.done():
                        self.live_schedule_task = asyncio.create_task(self.schedule_live_events())
                    await self.schedule_live_output()
                    await self.schedule_identity_maintenance()
                    await self.recall_idle()
                    if now_mono - last_prompt_sync >= 2.0:
                        last_prompt_sync = now_mono
                        if hasattr(self.client, "sync_system_prompt"):
                            self.client.sync_system_prompt()
                    from agent_core.runtime import for_client
                    runtime = for_client(self.client)
                    if runtime:
                        await runtime.tick()
                    from broadcast_commands import tick_client
                    await tick_client(self.client)

                if now_mono - last_housekeep >= 1800.0:
                    last_housekeep = now_mono
                    try:
                        if hasattr(self.broker, "prune_stale"):
                            await asyncio.to_thread(self.broker.prune_stale)
                        rt = getattr(self.client, "_runtime", None)
                        if rt is not None and getattr(rt, "store", None) is not None and hasattr(rt.store, "prune_stale"):
                            await asyncio.to_thread(rt.store.prune_stale)
                    except Exception:
                        logger.debug("MainChat periodic housekeep skipped", exc_info=True)
                had_activity = bool(self.delivery_tasks)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("控制台后台调度暂不可用，下轮重试")
            await asyncio.sleep(0.15 if had_activity else 0.5)

    def publish_live_heartbeat(self):
        main_chat_live.publish_live_heartbeat(self)

    def live_run_current(self, run):
        return main_chat_live.live_run_current(self, run)

    async def live_available(self):
        return await main_chat_live.live_available(self)

    async def schedule_live_events(self):
        await main_chat_live.schedule_live_events(self)

    async def schedule_live_output(self):
        await main_chat_live.schedule_live_output(self)

    @staticmethod
    def activity_signature(feedback):
        return main_chat_tasks.activity_signature(feedback)

    def activity_feedback(self, session_key, scope, controllers=False, only_ids=None):
        return main_chat_tasks.activity_feedback(self, session_key, scope, controllers=controllers, only_ids=only_ids)

    async def schedule_activity_reviews(self):
        await main_chat_tasks.schedule_activity_reviews(self)

    async def _schedule_activity_reviews(self):
        await main_chat_tasks._schedule_activity_reviews(self)

    async def schedule_self_activity(self):
        await main_chat_tasks.schedule_self_activity(self)

    async def schedule_learning(self):
        await main_chat_tasks.schedule_learning(self)

    async def schedule_identity_maintenance(self):
        await main_chat_tasks.schedule_identity_maintenance(self)

    async def recall_idle(self):
        await main_chat_tasks.recall_idle(self)

    async def _recall(self, key, generation):
        await main_chat_tasks.run_idle_recall(self, key, generation)

    async def close(self):
        self.closed = True
        if self.rpc_server is not None:
            self.rpc_server.close()
            self.rpc_server = None
        if self.webchat:
            await self.webchat.close()
        if self.worker:
            self.worker.cancel()
            await asyncio.gather(self.worker, return_exceptions=True)
        for task in (self.live_task, self.live_schedule_task, self.live_output_task):
            if task and not task.done(): task.cancel()
        await asyncio.gather(*(task for task in (self.live_task, self.live_schedule_task, self.live_output_task) if task), return_exceptions=True)
        if self.live_audio: await self.live_audio.close()
        await self.agents.close()
        runtime = getattr(self.client, "_actor_runtime", None)
        if runtime:
            await runtime.close()
        import sys
        if (
            "broadcast_host" in sys.modules
            or getattr(self.client, "_broadcast_signature", "")
            or getattr(getattr(self.client.app_config, "bilibili", None), "enabled", False)
        ):
            from broadcast_host import stop_server as stop_broadcast
            stop_broadcast(str(Path(getattr(self.client, "config_path", "config.yaml")).resolve()))
        vtuber_cfg = getattr(self.client.app_config, "vtuber", None)
        if vtuber_cfg is not None and ("vtuber_host" in sys.modules or getattr(vtuber_cfg, "enabled", False)):
            from vtuber_host import stop_server as stop_avatar
            stop_avatar(vtuber_cfg)
        tasks = [*self.recall_tasks.values(), *self.startup_tasks.values(), *self.delivery_tasks.values(),
                 *self.activity_review_tasks.values(), *self.self_activity_tasks.values(), *self.identity_tasks.values()]
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

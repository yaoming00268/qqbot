# -*- coding: utf-8 -*-
"""Chat turn delivery, broker flush polling, and context issuance mixin for MainChat."""
from __future__ import annotations

import asyncio
import contextlib
import hashlib
import json
import logging
import os
from pathlib import Path
import time
import uuid

from antigravity_client import SessionInvalidatedError
from console_tools.broker import TASK_TYPES
from console_tools.contracts import invocation
from infra_io import atomic_json, atomic_write_text, sha256_bytes
from main_chat_tasks import web_work_route as _web_work_route
from runtime_control import generation_is_current, session_generation

logger = logging.getLogger("MainChat")


class MainChatDeliveryMixin:
    """Context token issuance, delivery wakeup coordination, and chat command dispatch."""

    def issue_chat_context(self, ctx, session_key, memory_manifest=None, *, speech_check_required=False, emotion_analysis=False, sender_name="", ack_before_work=False):
        """Bind public CLI capabilities to real transport messages and persona."""
        client = self.client
        sources = list(client._chat_turns.groups.get(ctx.scope, {}).values())[-100:]
        sources += ctx.reply_sources
        if ctx.message_id and not any(row.get("id") == ctx.message_id for row in sources):
            sources.append({"id": ctx.message_id, "sender_id": ctx.sender_id,
                            "text": ctx.text, "received_at": ctx.received_at})
        sources = [{key: value for key, value in row.items() if key != "label"} for row in sources]
        sources = list({str(row["id"]): row for row in sources if row.get("id")}.values())
        service = client._get_media_service()
        output_root = Path(service.config.cache_dir).resolve() / "console" / hashlib.sha256(
            (ctx.scope + ":" + session_key).encode()).hexdigest()[:20]
        output_dir = output_root / hashlib.sha256(ctx.message_id.encode()).hexdigest()[:24]
        output_dir.mkdir(parents=True, exist_ok=True)
        received_root = Path(service.config.cache_dir).resolve() / "received" / hashlib.sha256(ctx.scope.encode()).hexdigest()[:20]
        from voice_service import voice_context
        from voice_live import current_voice
        voice_config = current_voice(client)
        payload = {"namespace": self.namespace, "scope": ctx.scope, "session_key": session_key,
            "voice_config": voice_config.model_dump(), "voice": voice_context(voice_config),
            "voice_config_path": str(Path(getattr(client, "config_path", "config.yaml")).resolve()),
            "reply_tag_protocol": getattr(client.app_config.bot, "reply_tag_protocol", "auto"),
            "tag_profile_custom": dict(getattr(client.app_config.webchat, "tag_profile_custom", {}) or {}),
            "transport": ctx.transport, "turn_managed": True, "reply_slots": max(0, 5 - ctx.sequence),
            "generation": session_generation(client.ai, session_key), "source_message_id": ctx.message_id,
            "sender_id": ctx.sender_id, "is_group": ctx.is_group, "conversation_id": ctx.conversation_id,
            "is_master": client.app_config.bot.is_master(ctx.conversation_id if ctx.is_group else "", ctx.sender_id),
            "is_admin": client.app_config.bot.is_admin(ctx.conversation_id if ctx.is_group else "", ctx.sender_id, ctx.sender_role),
            "sender_role": ctx.sender_role, "mentioned_user_ids": ctx.mentioned_user_ids,
            "input_images": ctx.quoted_images, "reply_char_limit": 0 if emotion_analysis else client.app_config.bot.reply_char_limit,
            "quoted_message_id": ctx.quoted_message_id,
            "main_agent": True, "emotion_analysis": emotion_analysis,
            "stream_replies": True, "ack_before_work": ack_before_work or speech_check_required and not emotion_analysis,
            "memory_files": [item["path"] for item in (memory_manifest or {}).get("files", [])],
            "agent_notice_ids": [row["seq"] for row in self.agents.pending(session_key)],
            "received_at": ctx.received_at, "source_text": ctx.text, "reply_sources": sources,
            "speech_check_required": speech_check_required, "speech_current_messages": ctx.reply_sources,
            "search_enabled": client.app_config.bot.search_enabled, "bot_id": str(getattr(client, "self_id", "") or
                getattr(getattr(getattr(getattr(client, "_connection", None), "state", None), "robot", None), "member_openid", "") or
                getattr(getattr(getattr(getattr(client, "_connection", None), "state", None), "robot", None), "id", "")),
            "runtime_database": str(Path(client.app_config.bot.runtime_database_path).resolve()),
            "proactive_event": ctx.proactive_event,
            "self_activity_config": {"enabled": client.app_config.bot.self_activity_enabled
                and client.app_config.bot.autonomous_enabled},
            "work_permissions": client.app_config.bot.get_work_permissions(
                ctx.conversation_id if ctx.is_group else "").model_dump(),
            "sticker_config": {**client.app_config.stickers.model_dump(), "directory": str(Path(client.app_config.stickers.directory).resolve())},
            "sandbox_config": {**client.app_config.sandbox.model_dump(), "directory": str(Path(client.app_config.sandbox.directory).resolve())},
            "output_dir": str(output_dir), "artifact_roots": [str(output_root), str(received_root),
                str(self.directory(session_key) / "agents"),
                *[str(Path(root).resolve()) for root in client.app_config.media.local_library_roots]]}
        from agent_core.runtime import for_client
        from bot_identity import bind
        payload.update(bind(client, session_key))
        from broadcast_commands import context_binding as broadcast_binding
        if (getattr(getattr(client.app_config, "bilibili", None), "enabled", False)
                or getattr(getattr(client.app_config, "vtuber", None), "enabled", False)):
            payload.update(broadcast_binding(payload["voice_config_path"], is_master=payload["is_master"]))
        from exploration import configuration
        payload["exploration_config"] = configuration(self, session_key, source=ctx)
        from conversation_routing import source_binding
        payload["conversation_binding"] = source_binding(client, ctx)
        self.identity.observe(payload["identity_owner"], ctx.scope, ctx.sender_id, sender_name or getattr(ctx, "sender_name", ""))
        runtime = for_client(client)
        if runtime:
            from persona_isolation import persona_for, session_group
            payload.update(runtime.chat_context(self.namespace, session_key,
                persona_for(client, session_group(session_key), session_key), ctx, self.broker))
        context_file = self.broker.issue_context(payload, self.directory(session_key) / "contexts")
        token = json.loads(Path(context_file).read_text(encoding="utf-8"))["token"]
        payload = self.broker.context(token)
        self.requests[context_file] = ctx
        self.request_contexts[token] = ctx
        if not ctx.proactive_event:
            self.remember_context(session_key, ctx)
        while len(self.requests) > 512:
            self.requests.pop(next(iter(self.requests)))
        while len(self.request_contexts) > 512:
            self.request_contexts.pop(next(iter(self.request_contexts)))
        return context_file, token, payload

    def work_ready(self, token):
        try:
            context = self.broker.context(token, allow_expired=True)
        except ValueError:
            return False
        token = context.get("ack_token") or token
        if not context.get("ack_before_work"):
            return True
        mode = self.broker.reply_control(token).get("mode")
        if mode in ("wait", "sealed", "finished") and not self.broker.output_pending(token):
            return True
        with self.broker.connect() as db:
            committed = db.execute("SELECT 1 FROM reply_batches WHERE token=? LIMIT 1", (token,)).fetchone()
        return bool(committed) and not self.broker.output_pending(token)

    def notify_delivery_wakeup(self) -> None:
        event = self._delivery_event
        loop = self._delivery_loop
        if event is None or loop is None or loop.is_closed():
            return
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is loop:
            event.set()
        else:
            with contextlib.suppress(RuntimeError):
                loop.call_soon_threadsafe(event.set)

    def _broker_mtime_token(self):
        db_path = Path(self.broker.path)
        wal_path = db_path.with_name(db_path.name + "-wal")
        db_mtime = db_path.stat().st_mtime_ns if db_path.exists() else 0
        wal_mtime = wal_path.stat().st_mtime_ns if wal_path.exists() else 0
        return (db_mtime, wal_mtime)

    def _fetch_delivery_flush_state(self, console_token: str, scope: str):
        commands = self.broker.committed_messages(console_token)
        with self.broker.connect() as db:
            deliveries = db.execute(
                "SELECT id FROM requests WHERE namespace=? AND scope=? AND state='ready' "
                "AND json_extract(result,'$.delivery.approved_by')=? ORDER BY created",
                (self.namespace, scope, console_token),
            ).fetchall()
        delivery_ids = [row["id"] for row in deliveries]
        ctx_meta = self.broker.context(console_token) if delivery_ids else None
        return commands, delivery_ids, ctx_meta

    async def _chat_with_delivery(self, key, prompt, *, ctx=None, **options):
        """Keep the model active while committed speech reaches the transport.

        This runs inside the owner's reply-queue lease, so sending does not
        reacquire it from a child task or interleave another conversation turn.
        """
        natural_message = options.pop("natural_message", False)
        if ctx is None:
            return await self.client.ai.chat(key, prompt, **options)
        from persona_isolation import persona_for, session_group
        from conversation_runtime import current_event
        active = current_event.get()
        natural = bool(natural_message and active and active.batchable and active.scope == ctx.scope
                       and active.message_id == ctx.message_id)
        if natural:
            active.text = ctx.text
            for row in active.batch:
                if row.get("id") == ctx.message_id:
                    row["text"] = ctx.text
            active.reply_generating = True
        name = persona_for(self.client, session_group(key), key).name
        attempted_deliveries = set()
        loop = asyncio.get_running_loop()
        if self._delivery_event is None or self._delivery_loop is not loop:
            self._delivery_event = asyncio.Event()
            self._delivery_loop = loop
        runtime = getattr(self.client, "_runtime", None)
        if runtime is not None and getattr(runtime, "on_chat_activity", None) is None:
            runtime.on_chat_activity = self.notify_delivery_wakeup
        last_mtime_token = None

        async def flush(force: bool = False):
            nonlocal last_mtime_token
            if natural and self.client._rebatch_reply_if_needed(ctx):
                return
            woke = self._delivery_event.is_set()
            if woke:
                self._delivery_event.clear()
            cur_mtime = self._broker_mtime_token()
            if not force and not woke and cur_mtime == last_mtime_token:
                return
            last_mtime_token = cur_mtime
            commands, delivery_ids, ctx_meta = await asyncio.to_thread(
                self._fetch_delivery_flush_state, ctx.console_token, ctx.scope
            )
            if commands:
                saved = ctx.cli_messages
                ctx.cli_messages = commands
                ctx.cli_streamed = True
                try:
                    text = await self.client._send_decision_batch(None, ctx, name)
                    if text:
                        ctx.cli_sent_texts.append(text)
                finally:
                    ctx.cli_messages = saved
                await self.poll()
            for req_id in delivery_ids:
                if req_id in attempted_deliveries:
                    continue
                attempted_deliveries.add(req_id)
                try:
                    await self.client._deliver_console_result(req_id, ctx, ctx_meta)
                except Exception:
                    logger.exception("已批准成果的即时交付未完成，保留回执供结果队列处理: %s", req_id)

        model = asyncio.ensure_future(self.client.ai.chat(key, prompt, **options))
        try:
            while not model.done():
                await flush()
                if not model.done():
                    wake_task = asyncio.create_task(self._delivery_event.wait())
                    try:
                        await asyncio.wait({model, wake_task}, timeout=0.15, return_when=asyncio.FIRST_COMPLETED)
                    finally:
                        if not wake_task.done():
                            wake_task.cancel()
                            with contextlib.suppress(asyncio.CancelledError):
                                await wake_task
            try:
                return await model
            except SessionInvalidatedError:
                if natural:
                    active.rebatch_requested = False
                raise
            except Exception:
                if not (natural and active.rebatch_requested):
                    raise
                return ""
            finally:
                await flush(force=True)
        finally:
            if not model.done():
                model.cancel()
            await asyncio.gather(model, return_exceptions=True)
            if natural:
                active.reply_generating = False
                if active.rebatch_requested:
                    def _load_interrupted():
                        with self.broker.connect() as db:
                            return [
                                {
                                    "id": row["id"],
                                    "state": row["state"],
                                    "text": json.loads(row["receipt"]).get("sent_text", json.loads(row["payload"])["text"]),
                                }
                                for row in db.execute(
                                    "SELECT id,state,payload,receipt FROM outgoing WHERE token=? "
                                    "AND state IN ('accepted','queued','unknown','sending') ORDER BY created,rowid",
                                    (ctx.console_token,),
                                )
                            ]
                    delivered = await asyncio.to_thread(_load_interrupted)
                    active.interrupted_replies.append({"source_message_id": ctx.message_id, "messages": delivered})

    async def submit_chat_command(self, ctx, text):
        from console_tools.chat_commands import submit_command
        from console_tools.files import file_error
        key = self.client._chat_session_key(ctx.ai_session_key)
        from console_tools.chat_commands import parse_command, WORK
        try:
            parsed = parse_command(text)
        except (ValueError, PermissionError):
            parsed = None  # submit_command below produces the scoped error.
        needs_ack = bool(parsed and parsed.name in WORK - {"next", "library", "groupfile", "pick"})
        context_file, token, metadata = self.issue_chat_context(ctx, key, ack_before_work=needs_ack)
        try:
            receipt = submit_command(self.broker, token, text)
        except (ValueError, PermissionError) as error:
            # Invalid commands also enter the result queue; they never become
            # arbitrary shell instructions or direct transport messages.
            receipt = self.broker._enqueue(token, metadata, "command_error", text, file_error(error))
        row = self.broker.record(receipt["id"])
        command_data = json.loads(row["result"])
        command = command_data.get("command", "")
        direct_kind = row["kind"] == "command_error"
        direct_media = row["kind"] == "media_command" and command in ("library", "groupfile", "pick", "next")
        if row["kind"] == "generate_image":
            provider = command_data.get("provider") or self.client.app_config.media.image_generation_provider
            direct_media = provider in ("api", "gemini_web")
        elif row["kind"] == "generate_video":
            provider = command_data.get("provider") or self.client.app_config.media.video_generation_provider
            direct_media = provider == "gemini_web"
        direct_control = row["kind"] == "bot_command" and command != "emotion"
        readonly_direct_control = row["kind"] == "bot_command" and command in (
            "help", "media", "status", "skills", "boost", "memory", "tasks"
        )
        backend = self.client.app_config.model_backend
        web_mode = backend.backend == "web_gemini_manual"
        direct_mode = web_mode or not getattr(self.client.ai, "supports_console_tools", True)
        readonly_direct_media = row["kind"] == "media_command" and command in ("library", "groupfile", "pick", "next")
        agy_direct_deterministic = (
            backend.backend == "agy_cli"
            and getattr(getattr(self.client.app_config, "agy_cli", None), "direct_deterministic_commands", True)
            and (direct_kind or readonly_direct_media or readonly_direct_control)
        )
        web_route = _web_work_route(row, command_data, ctx.quoted_images) if web_mode else ""
        direct_web = web_route or command_data.get("provider") == "gemini_web"
        if (direct_mode and (direct_kind or direct_media or direct_control or direct_web)) or agy_direct_deterministic:
            command_data["delivery"] = {"approved_by": token, "mode": "main_agent",
                                        "text": "", "reply_to": "", "mention": ""}
            self.broker.update(row["id"], row["state"], command_data)
            if needs_ack and (direct_kind or web_route == "unavailable"):
                self.broker.finish_turn(token)
        long_command = row["kind"] in ("search", "generate_image", "generate_video", "image", "video", "file", "task", "code", "process") or command in WORK - {"next", "library", "groupfile", "pick"}
        if long_command and web_route != "unavailable":
            # Explicit work commands need no model invocation just to say that
            # preparation is starting. Use the same transactional send path.
            async with self.client._reply_turn(key, ctx):
                ctx.console_token = token
                self.broker.reply(token, ["收到，我在准备了，完成后把结果发来。"], request_key="command-ack", finish=True)
                ctx.cli_messages = self.broker.committed_messages(token)
                from persona_isolation import persona_for, session_group
                name = persona_for(self.client, session_group(key), key).name
                spoken = await self.client._send_decision_batch(None, ctx, name)
                if spoken:
                    self.client._record_console_text(ctx, name, spoken)
                ctx.cli_messages = []
        self.start()
        await self.poll()
        return receipt

    async def interrupt_background(self, session_key, *, foreground=False):
        """Yield silent housekeeping before foreground input waits for a turn."""
        mappings = [self.startup_tasks, self.recall_tasks]
        if foreground:
            mappings += [self.activity_review_tasks, self.self_activity_tasks, self.agents.review_tasks]
        for mapping in mappings:
            task = mapping.get(session_key)
            if task and task is not asyncio.current_task() and not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)


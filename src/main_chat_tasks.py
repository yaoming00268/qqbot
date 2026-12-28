# -*- coding: utf-8 -*-
"""Background scheduling, task execution, and idle maintenance extracted from main_chat.py."""
from __future__ import annotations

import asyncio
from dataclasses import replace
import json
import logging
from pathlib import Path
import re
import shutil
import sys
import time

from antigravity_client import SessionInvalidatedError
from console_tools.broker import TASK_TYPES
from console_tools.contracts import invocation
from infra_io import sha256_bytes
from runtime_control import finish_thread, generation_is_current, session_generation

logger = logging.getLogger("MainChat")

SELF_ACTIVITY_WAIT_LIMIT = 3


def _session_generation(ai, key: str) -> int:
    mc = sys.modules.get("main_chat")
    fn = getattr(mc, "session_generation", None) if mc is not None else None
    return (fn or session_generation)(ai, key)


def _generation_is_current(ai, key: str, expected: int) -> bool:
    mc = sys.modules.get("main_chat")
    fn = getattr(mc, "generation_is_current", None) if mc is not None else None
    return (fn or generation_is_current)(ai, key, expected)


def web_turn_context(ctx, event, batch) -> str:
    speaker = str((event or {}).get("sender") or ("群友" if ctx.is_group else "对方"))[:80]
    scene = "群聊" if ctx.is_group else "私聊"
    lines = [f"{scene} · {speaker}"]
    previous = [
        f"{str(row.get('sender_name') or '群友')[:80]}：{str(row.get('text') or '')[:280]}"
        for row in batch
        if row.get("id") != ctx.message_id and row.get("text")
    ]
    if previous:
        lines.extend(previous[-5:])
    return "\n".join(lines)


def web_work_route(request, payload, images) -> str:
    kind = request["kind"]
    provider = payload.get("provider")
    if kind in ("search", "task", "process") and provider in (None, "", "gemini_web") and not payload.get("model"):
        return "embedded_text"
    if kind == "file" and images:
        from media_router import parse_media_intent
        intent = parse_media_intent(request["task"])
        if intent and intent.operation == "quote" and intent.as_file:
            return "quoted_files"
    if kind in ("search", "image", "video", "file", "task", "code", "process", "command") and provider != "gemini_web":
        return "unavailable"
    return ""


def web_task_notice(plan, text):
    # Generated text cannot create a QQ mention.
    body = re.sub(r"<(?=@|qqbot-at-(?:user|everyone)\b)", "<\u200b", str(text))
    return {**plan, "text": body.strip()}


def _collect_cleanup_items(broker, namespace: str, warned: set[str]):
    items = []
    with broker.connect() as db:
        rows = db.execute(
            "SELECT id,kind,state,result FROM requests WHERE namespace=? "
            "AND result LIKE '%agent_session_key%'",
            (namespace,),
        ).fetchall()
    for row in rows:
        try:
            payload = json.loads(row["result"])
            if not isinstance(payload, dict):
                continue
            if payload.get("success") is True and isinstance(payload.get("result"), dict):
                data = payload["result"]
                job_id = data.get("job_id")
                if not isinstance(job_id, str) or not job_id:
                    continue
                agent_key = "__work__:task:" + job_id
                archive = data.get("archive")
            elif row["kind"] == "sandbox_play" and row["state"] == "completed" and payload.get("full_result_file"):
                data = payload
                agent_key = "__work__:task:sandbox:" + row["id"]
                archive = data["full_result_file"]
            else:
                continue
            if not archive:
                continue
            path = Path(archive)
            saved = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(saved, dict) or saved.get("state") in ("paused", "running", "failed", "cancelled"):
                continue
            completed_at = min(saved.get("completed_at", path.stat().st_mtime), path.stat().st_mtime)
            items.append((agent_key, str(path), completed_at))
        except (OSError, ValueError, TypeError) as exc:
            row_id = str(row["id"]) if "id" in row.keys() else "unknown"
            if row_id not in warned:
                if len(warned) >= 512:
                    warned.clear()
                warned.add(row_id)
                logger.warning("已完成任务 (%s) 的清理记录不可用 (%s)，保留原会话。", row_id, exc)
            else:
                logger.debug("跳过已告警的不可用清理记录 (%s): %s", row_id, exc)
    return items


async def prepare_cleanup(coord) -> None:
    """Recover cleanup from saved successes, including results awaiting delivery."""
    ai = coord.client.ai
    from activity_memory import flush_activity_memories
    await flush_activity_memories(coord)
    if coord.client.app_config.bot.memory_enabled:
        await coord.client.memory_mgr.summarize_and_save_session(ai, recover_only=True)
    if not hasattr(ai, "queue_work_cleanup"):
        return
    try:
        ai.queue_probe_cleanup()
        warned = getattr(coord, "_warned_cleanup_ids", None)
        if warned is None:
            warned = set()
            coord._warned_cleanup_ids = warned
        items = await asyncio.to_thread(_collect_cleanup_items, coord.broker, coord.namespace, warned)
        for agent_key, archive_str, completed_at in items:
            ai.queue_work_cleanup(agent_key, archive_str, completed_at=completed_at)
        ai.tick_archives()
    except Exception:
        logger.exception("启动会话清理未完成，已保留结果和会话")


async def prepare_session(coord, key: str) -> None:
    try:
        async with coord.locks.setdefault(key, asyncio.Lock()):
            path, _, _ = await finish_thread(coord.rules, key, coord.system_for(key))
            coord.client.ai.get_or_create_session(key).chat_state["rules_file"] = str(path)
            from persona_isolation import identity, persona_for, session_group
            from bot_identity import archive_ready, scope_for
            group = session_group(key)
            if group and coord.client.app_config.bot.memory_enabled:
                persona = persona_for(coord.client, group, key)
                owner = identity(coord.client, persona)
                manager = coord.client.memory_mgr.manager(group, persona=persona)
                memory = await finish_thread(manager.get_group_memory, group)
                for person in memory.participants.values():
                    await finish_thread(coord.identity.observe, owner, scope_for(coord.client, group), person.openid, person.nickname)
                latest = Path(manager.storage_dir) / ("group_" + "".join(c for c in group if c.isalnum() or c in "-_") + ".summary.json")
                if latest.exists():
                    await finish_thread(archive_ready, coord.client, owner, group, latest)
            await asyncio.to_thread(coord.client.ai._save_sessions)
    except asyncio.CancelledError:
        raise
    except Exception:
        logger.warning("主会话 %s 本地规则准备未完成，下一条消息会继续加载。", key)


async def task_inputs(coord, request, ctx, metadata, compatibility):
    from console_files import receive_qq_file
    from media_downloader import contained_path
    file_ids = compatibility.get("input_file_ids")
    if file_ids is None:  # queued records from older versions
        file_ids = coord.broker.task_inputs(request["token"], request["task"], request["kind"])["input_file_ids"]
    inputs = [
        await receive_qq_file(coord.client, coord.broker, request["token"], identity, ctx)
        for identity in file_ids
    ]
    seen = {str(Path(item["local_path"]).resolve()) for item in inputs}
    for image in metadata.get("input_images") or []:
        path = image.get("local_path")
        if path and image.get("capture_mode") != "unavailable":
            verified = contained_path(path, ["data/cache/images", coord.client.app_config.media.cache_dir])
            if str(verified) not in seen:
                inputs.append({"local_path": str(verified), "name": verified.name})
                seen.add(str(verified))
    return inputs


async def execute_console_request(coord, request, ctx, metadata):
    from skills.base import SkillContext, SkillResult
    from skills.task_skills import RunTaskSkill
    compatibility = json.loads(request["result"])
    runtime_id = json.loads(coord.broker.record(request["id"])["result"]).get("runtime_job_id")
    coord.broker.update(request["id"], "running")
    try:
        from console_tools.work_permissions import authorize_work, current_work_context
        metadata = current_work_context(coord.client.app_config.bot, metadata)
        authorize_work(request["kind"], metadata, compatibility)
        backend = coord.client.app_config.model_backend
        images = metadata.get("input_images") or ctx.quoted_images
        web_mode = backend.backend == "web_gemini_manual"
        web_route = web_work_route(request, compatibility, images) if web_mode else ""
        if web_route == "unavailable":
            raise RuntimeError("当前网页聊天模式未启用后台代理，此任务不可用。")
        if request["kind"] == "bot_command" and compatibility.get("command") == "emotion":
            from emotion_analysis import run_emotion
            return await run_emotion(coord, request, ctx, metadata)
        if request["kind"] in ("sticker", "sandbox_play"):
            from companion_tasks import play_game, send_sticker
            operation = send_sticker if request["kind"] == "sticker" else play_game
            return await operation(coord, request, ctx, metadata)
        worker_ctx = replace(
            ctx,
            ai_session_key="__work__:" + metadata["session_key"],
            message_id=ctx.message_id + ":console:" + request["id"],
        )
        if web_route == "quoted_files":
            worker_ctx.quoted_images = images
        skill_context = SkillContext(
            worker_ctx.ai_session_key,
            ctx.conversation_id,
            ctx.sender_id,
            is_group=ctx.is_group,
            is_master=metadata.get("is_master", False),
            app_config=coord.client.app_config,
            media_context=worker_ctx,
            media_service=coord.client._get_media_service(),
            ai_client=coord.client.ai,
        )
        inputs = await coord._task_inputs(request, ctx, metadata, compatibility) if request["kind"] in TASK_TYPES else []
        if request["kind"] == "receive_file":
            from console_files import receive_qq_file
            received = await receive_qq_file(coord.client, coord.broker, request["token"], compatibility["file_id"], ctx)
            payload = {
                "success": True,
                "received_files": [received],
                "runtime_job_id": runtime_id,
                "request_id": request["id"],
                "source_message_id": ctx.message_id,
            }
            await coord._persist_result_async(request, metadata, payload, state="completed")
            return SkillResult(True, "文件已接收。", data=payload, reply_handled=True)
        elif request["kind"] == "web_task":
            result = await _execute_web_task(coord, request, ctx, metadata, images, skill_context)
        elif request["kind"] == "singing":
            from singing_commands import execute_singing
            result = await execute_singing(coord, request, ctx, metadata, compatibility, skill_context)
        elif request["kind"] == "send_files":
            result = await RunTaskSkill().deliver_files(
                compatibility["files"], skill_context, roots=metadata["artifact_roots"],
            )
        elif compatibility.get("legacy_skill") in ("group_slang", "send_file"):
            params = compatibility.get("params") or {}
            if compatibility["legacy_skill"] == "group_slang":
                from skills.slang_skills import GroupSlangSkill
                lookup = await GroupSlangSkill().execute(params, skill_context)
                if not lookup.success:
                    raise ValueError(lookup.message)
                answer = lookup.message
            else:
                answer = str(params.get("content") or "")
            result = await RunTaskSkill().deliver_text(
                answer, skill_context, task=request["task"], data={"defer_to_console": True},
            )
        elif request["kind"] in ("bot_command", "command_error"):
            from console_tools.chat_commands import execute_control
            answer = execute_control(coord, request, ctx, metadata) if request["kind"] == "bot_command" else compatibility["error"]
            from persona_isolation import effective_persona, persona_scope, scoped_session, session_group
            from conversation_routing import source_base
            source_key = source_base(coord.client, ctx.conversation_id, ctx.is_group)
            new_persona = effective_persona(coord.client, key=source_key)
            key = scoped_session(coord.client, source_key, new_persona)
            with persona_scope(coord.client, session_group(source_key), key=source_key, persona=new_persona):
                ctx = coord.client._make_media_context(
                    session_key=key,
                    user_id=ctx.sender_id,
                    conversation_id=ctx.conversation_id,
                    message_id=ctx.message_id,
                    text=ctx.text,
                    is_group=ctx.is_group,
                    received_at=ctx.received_at,
                    reply=ctx.send_text,
                )
            metadata = {**metadata, "session_key": key, "generation": _session_generation(coord.client.ai, key)}
            coord.remember_context(key, ctx)
            with coord.broker.connect() as db:
                db.execute("UPDATE contexts SET payload=? WHERE token=?", (json.dumps(metadata, ensure_ascii=False), request["token"]))
            result = SkillResult(
                request["kind"] != "command_error",
                answer,
                data={"answer": answer, "files": []},
                reply_handled=True,
            )
        elif request["kind"] == "media_command":
            from console_media import prepare_media_command
            result = await prepare_media_command(request, skill_context)
        elif web_route == "embedded_text":
            from skills.gemini_web import run_embedded_text_task
            result = await run_embedded_text_task(coord, request, ctx, metadata, inputs)
        elif web_route == "quoted_files":
            from console_media import prepare_quoted_files
            result = await prepare_quoted_files(skill_context)
        elif request["kind"] in ("generate_image", "generate_video"):
            from skills.image_generation import GenerateImageSkill
            from skills.video_generation import GenerateVideoSkill
            try:
                params = json.loads(request["task"])
            except ValueError:
                params = {"prompt": request["task"]}
            if not isinstance(params, dict):
                params = {"prompt": request["task"]}
            generation_skill = GenerateImageSkill() if request["kind"] == "generate_image" else GenerateVideoSkill()
            result = await generation_skill.execute(
                {
                    **params,
                    **{key: compatibility[key] for key in ("provider", "model") if key in compatibility},
                    "_input_files": inputs,
                    "_defer_delivery": True,
                },
                skill_context,
            )
        elif compatibility.get("provider") == "gemini_web":
            from skills.gemini_web import GeminiWebTaskSkill
            result = await GeminiWebTaskSkill().execute(
                {
                    "task": request["task"],
                    "model": compatibility.get("model", ""),
                    "_requires_network": request["kind"] == "search",
                    "_input_files": inputs,
                    "_defer_delivery": True,
                },
                skill_context,
            )
        elif request["kind"] in ("code", "process"):
            result = await RunTaskSkill().execute(
                {
                    "task": request["task"],
                    "output_kind": "auto",
                    "_code": request["kind"] == "code",
                    "_boost": request["kind"] == "code",
                    "_process": request["kind"] == "process",
                    "_input_files": inputs,
                    "_requires_tools": True,
                    "_defer_delivery": True,
                },
                skill_context,
            )
        elif request["kind"] == "file" and worker_ctx.quoted_images:
            from media_router import parse_media_intent
            intent = parse_media_intent(request["task"])
            if intent and intent.operation == "quote" and intent.as_file:
                from console_media import prepare_quoted_files
                result = await prepare_quoted_files(skill_context)
            else:
                result = await RunTaskSkill().execute(
                    {"task": request["task"], "output_kind": "file", "_input_files": inputs, "_defer_delivery": True},
                    skill_context,
                )
        else:
            result = await RunTaskSkill().execute(
                {
                    "task": request["task"],
                    "output_kind": request["kind"] if request["kind"] in ("image", "video", "file") else "auto",
                    "_requires_network": request["kind"] in ("search", "image", "video"),
                    "_requires_tools": request["kind"] == "command",
                    "_input_files": inputs,
                    "_defer_delivery": True,
                },
                skill_context,
            )
        direct_mode = web_mode or not getattr(coord.client.ai, "supports_console_tools", True)
        plan = compatibility.get("delivery")
        if plan and request["kind"] not in ("bot_command", "command_error", "media_command"):
            if direct_mode:
                plan = web_task_notice(plan, (result.data or {}).get("answer") or result.message)
            elif not result.success and not str(plan.get("text") or "").strip():
                plan = web_task_notice(plan, result.message or "后台任务执行失败，请查看日志。")
        payload = {
            "type": "task_result",
            "request_id": request["id"],
            "source_message_id": ctx.message_id,
            "runtime_job_id": runtime_id,
            "task": request["task"],
            "success": result.success,
            "result": result.data or {},
            "error": "" if result.success else result.message,
            **({"delivery": plan} if plan else {}),
        }
        await coord._persist_result_async(request, metadata, payload)
        delivery = coord._queue_result(request, ctx, metadata)
        if delivery:
            await delivery
        outcome = coord.broker.record(request["id"])["state"]
        result.data = {
            **(result.data or {}),
            "state": "ready" if outcome == "ready" else "unknown" if outcome == "unknown" else "completed",
        }
        return result
    except asyncio.CancelledError:
        if not coord.closed and coord.broker.record(request["id"])["state"] != "unknown":
            coord.broker.update(request["id"], "cancelled")
        raise
    except Exception as error:
        if (
            request["kind"] in ("sticker", "sandbox_play")
            or request["kind"] == "bot_command"
            and compatibility.get("command") == "emotion"
        ):
            row = coord.broker.record(request["id"])
            if row["state"] not in ("unknown", "cancelled", "failed"):
                from messaging import SendUnknown
                state = "failed"
                if request["kind"] == "bot_command":
                    if isinstance(error, SessionInvalidatedError) or not ctx.guard():
                        state = "cancelled"
                    elif isinstance(error, SendUnknown):
                        state = "unknown"
                coord.broker.update(request["id"], state, {**json.loads(row["result"] or "{}"), "error": str(error)})
            logger.warning("%s 任务未完成，记录已保留：%s", request["kind"], error)
            return SkillResult(False, str(error), reply_handled=True)
        if request["kind"] in ("receive_file", "send_files"):
            from console_tools.files import file_error
            payload = {**file_error(error), "success": False, "runtime_job_id": runtime_id}
            await coord._persist_result_async(request, metadata, payload, state="failed")
            return SkillResult(False, str(error), data=payload, reply_handled=True)
        plan = compatibility.get("delivery")
        direct_mode = (
            coord.client.app_config.model_backend.backend == "web_gemini_manual"
            or not getattr(coord.client.ai, "supports_console_tools", True)
        )
        if plan and (direct_mode or not str(plan.get("text") or "").strip()):
            plan = web_task_notice(plan, str(error) or "后台任务执行失败，请查看日志。")
        payload = {
            "type": "task_result",
            "request_id": request["id"],
            "source_message_id": ctx.message_id,
            "runtime_job_id": runtime_id,
            "task": request["task"],
            "success": False,
            "error": str(error),
            **({"delivery": plan} if plan else {}),
        }
        await coord._persist_result_async(request, metadata, payload)
        coord._queue_result(request, ctx, metadata)
        return SkillResult(False, "后台任务失败，结果已保存在控制台。", data=payload)


async def _execute_web_task(coord, request, ctx, metadata, images, skill_context):
    """Execute `web-task` requests directly through `gemini-web-mcp` (zero legacy Playwright/DOM)."""
    from providers.gemini_web_worker import (
        GeminiWebWorkerBridge,
        capability_to_worker_spec,
        extract_worker_output,
    )
    from skills.task_skills import RunTaskSkill

    try:
        spec_args = json.loads(request.get("task") or "{}")
    except (ValueError, TypeError):
        spec_args = {"capability": "task", "prompt": str(request.get("task") or "")}

    attachments: list[str] = []
    image_files: list[str] = []
    _image_exts = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp"}
    for fitem in (spec_args.get("files") or []):
        raw_fpath = fitem.get("path") if isinstance(fitem, dict) else fitem
        if isinstance(raw_fpath, str) and raw_fpath.strip():
            cand = Path(raw_fpath)
            if not cand.is_file() and not cand.is_absolute() and metadata.get("output_dir"):
                cand = Path(metadata["output_dir"]) / raw_fpath
            if cand.is_file():
                resolved = str(cand.resolve())
                if cand.suffix.lower() in _image_exts:
                    if resolved not in image_files:
                        image_files.append(resolved)
                elif resolved not in attachments:
                    attachments.append(resolved)
    for img in (images or []):
        lpath = str(img.get("local_path") or img.get("path") or "").strip()
        if lpath and Path(lpath).is_file() and lpath not in image_files:
            image_files.append(lpath)

    capability = str(spec_args.get("capability") or "task")
    prompt = str(spec_args.get("prompt") or "").strip()
    explicit_model = str(spec_args.get("model") or "").strip()
    task_mode, chosen_model = capability_to_worker_spec(capability, explicit_model)
    raw_to = spec_args.get("timeout")
    wait_timeout = None
    try:
        if raw_to is not None and float(raw_to) > 0:
            wait_timeout = int(max(15.0, min(1800.0, float(raw_to))))
    except (TypeError, ValueError):
        wait_timeout = None

    worker_cfg = getattr(coord.client.app_config, "gemini_web_worker", None)
    bridge = GeminiWebWorkerBridge(worker_cfg)
    try:
        res = await bridge.submit_subtask(
            prompt,
            title=f"qqbot:{capability}:{str(request.get('id') or '')[:10]}",
            task_mode=task_mode,
            model=chosen_model,
            attachments=attachments or None,
            images=image_files or None,
            keep_context=False,
            auto_delete_on_collect=True,
            drive_output="auto",
            wait=True,
            wait_timeout_secs=wait_timeout,
        )
        rec = res.get("data") if isinstance(res, dict) else {}
        if not isinstance(rec, dict):
            raise RuntimeError("gemini-web-mcp 返回空任务结果。")
        state = str(rec.get("state") or "").lower()
        if state in ("login_required", "challenge_required"):
            raise RuntimeError(f"Gemini Web 需要用户登录或验证（{state}），请执行 /worker login。")
        if state in ("failed", "rate_limited"):
            raise RuntimeError(f"gemini-web-mcp 任务失败（{state}）: {rec.get('error') or '未知错误'}")
        if state in ("queued", "running", "in_progress"):
            raise RuntimeError(f"gemini-web-mcp 任务仍在执行中（{state}），等待已超时。")
        answer = extract_worker_output(rec)
        if not answer:
            import inspect
            resolver = getattr(bridge, "resolve_output", None)
            if inspect.iscoroutinefunction(resolver):
                answer = await resolver(rec)
    finally:
        await bridge.aclose()

    saved_media_files = []
    media_summary = []
    out_dir = Path(metadata["output_dir"])
    out_dir.mkdir(parents=True, exist_ok=True)
    for idx, mp_raw in enumerate(rec.get("media_paths") or rec.get("downloaded_files") or []):
        mp = Path(str(mp_raw))
        if not mp.is_file():
            continue
        dest = out_dir / f"web_media_{idx + 1}{mp.suffix or '.bin'}"
        if dest.resolve() != mp.resolve():
            await asyncio.to_thread(shutil.copy2, mp, dest)
        saved_media_files.append(str(dest))
        media_summary.append({"kind": "file", "saved_path": str(dest)})

    extra_data = {
        "defer_to_console": True,
        "provider": "gemini_web_mcp",
        "conv_id": str(rec.get("conv_id") or ""),
        "conversation_url": str(rec.get("conversation_url") or rec.get("gemini_url") or ""),
        "model": chosen_model,
        "media": media_summary,
    }
    if saved_media_files:
        result = await RunTaskSkill().deliver_files(
            saved_media_files,
            skill_context,
            roots=metadata["artifact_roots"],
        )
        if isinstance(result.data, dict):
            result.data.update({k: v for k, v in extra_data.items() if k != "defer_to_console"})
            if answer:
                result.data.setdefault("answer", answer)
        return result
    return await RunTaskSkill().deliver_text(
        answer or "网页端任务已完成。",
        skill_context,
        task=prompt,
        data=extra_data,
    )


def activity_signature(feedback) -> dict:
    result = {}
    for item in feedback:
        repair = item.get("recovery", {})
        result[item["request_id"]] = [
            item.get("state"),
            item.get("direction_revision"),
            item.get("applied_revision"),
            item.get("goal"),
            item.get("page", {}),
            [note["id"] for note in item.get("notes", [])],
            item.get("checkpoint"),
            [repair.get(key) for key in ("revision", "state", "code")],
        ]
    return result


def activity_feedback(coord, session_key, scope, controllers=False, only_ids=None):
    cfg = coord.client.app_config.sandbox
    if not cfg.enabled or not (Path(cfg.directory) / "sandbox.sqlite3").is_file():
        return []
    from sandbox_runtime import SandboxRuntime
    from activity_control import snapshots
    runtime = SandboxRuntime(cfg.directory)
    with runtime.connect() as db:
        sessions = db.execute(
            "SELECT request_id FROM sessions WHERE namespace=? AND scope=? "
            "AND (state IN ('running','paused','failed','interrupted') OR (state='completed' AND owner LIKE 'self:%')) "
            "ORDER BY created DESC LIMIT 8",
            (coord.namespace, scope),
        ).fetchall()
    feedback, owners = [], set()
    for row in sessions:
        request = coord.broker.record(row["request_id"])
        if not request:
            continue
        try:
            original = coord.broker.context(request["token"], allow_expired=True)
        except ValueError:
            continue
        if (
            original.get("session_key") != session_key
            or not (original.get("is_master") or original.get("self_directed"))
            or not _generation_is_current(coord.client.ai, session_key, original.get("generation", 0))
        ):
            continue
        owner = original["sender_id"]
        if owner in owners:
            continue
        owners.add(owner)
        metadata = {**original, "sandbox_config": {**cfg.model_dump(), "directory": str(runtime.root)}}
        for item in snapshots(coord.broker, metadata):
            if only_ids is not None and item["request_id"] not in only_ids:
                continue
            if controllers and item["state"] in ("running", "paused", "failed", "interrupted"):
                controller = {
                    **metadata,
                    "sandbox_session_id": item["session_id"],
                    "source_text": "",
                    "activity_controller": True,
                    "activity_target_id": item["target_id"],
                    "parent_request_id": item["request_id"],
                    "artifact_roots": [],
                    "output_dir": "",
                }
                item["controller_context_file"] = coord.broker.issue_context(
                    controller, coord.directory(session_key) / "activity_controls",
                )
                item["cli_steer"] = invocation("sandbox", "steer", context_file=item["controller_context_file"], text="替换为你决定的具体阅读方向")
                item["cli_skip"] = invocation("sandbox", "skip", context_file=item["controller_context_file"], url="https://example.com/")
                item["cli_restart"] = invocation("sandbox", "restart", context_file=item["controller_context_file"])
            feedback.append(item)
    return feedback


async def schedule_activity_reviews(coord) -> None:
    if coord.client.app_config.model_backend.backend == "web_gemini_manual":
        return
    async with coord.activity_review_scan_lock:
        await _schedule_activity_reviews(coord)


async def _schedule_activity_reviews(coord) -> None:
    now = time.monotonic()
    for key, ctx in list(coord.contexts.items()):
        if not ctx.guard():
            continue
        pending = coord.activity_review_tasks.get(key)
        if pending and not pending.done() or coord.locks.get(key, asyncio.Lock()).locked():
            continue
        if now < coord.activity_review_due.get(key, now):
            continue
        feedback = await finish_thread(coord.activity_feedback, key, ctx.scope)
        signature = coord.activity_signature(feedback)
        state = coord.client.ai.get_or_create_session(key).chat_state
        if not signature or signature == state.get("activity_feedback_seen", {}):
            coord.activity_review_due[key] = now + 5
            continue
        if key not in coord.activity_review_due:
            coord.activity_review_due[key] = now + 5
            continue
        coord.activity_review_due[key] = now + 30
        generation = _session_generation(coord.client.ai, key)

        async def review(session_key=key, scope=ctx.scope, expected=generation):
            try:
                if _generation_is_current(coord.client.ai, session_key, expected):
                    await coord.chat(
                        session_key,
                        json.dumps({"type": "activity_observation"}, ensure_ascii=False),
                        activity_scope=scope,
                        activity_review=True,
                        idle_event=True,
                    )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("阅读反馈未送入主对话，后续继续接收")

        coord.activity_review_tasks[key] = asyncio.create_task(review())


async def schedule_self_activity(coord) -> None:
    """Quiet personal time is independent of the permission to speak in a group."""
    if coord.client.app_config.model_backend.backend == "web_gemini_manual":
        return
    cfg = coord.client.app_config.bot
    enabled = cfg.self_activity_enabled and cfg.autonomous_enabled and not getattr(coord.client, "_graceful_stopped", False)
    if not enabled:
        for task in coord.self_activity_tasks.values():
            if not task.done():
                task.cancel()
        if coord.self_activity_was_enabled:
            with coord.broker.connect() as db:
                pending = db.execute(
                    "SELECT r.id FROM requests r JOIN contexts c ON r.token=c.token "
                    "WHERE r.namespace=? AND r.state IN ('submitted','queued','running') "
                    "AND json_extract(c.payload,'$.self_directed')=1",
                    (coord.namespace,),
                ).fetchall()
            for row in pending:
                coord.broker.update(row["id"], "cancel_requested")
        coord.self_activity_was_enabled = False
        return
    coord.self_activity_was_enabled = True
    from persona_isolation import session_is_active
    now = time.time()
    for key, ctx in list(coord.contexts.items()):
        task = coord.self_activity_tasks.get(key)
        from conversation_routing import background_allowed
        if not background_allowed(coord.client, ctx):
            continue
        if (
            not ctx.guard()
            or not session_is_active(coord.client, key)
            or (task and not task.done())
            or coord.locks.get(key, asyncio.Lock()).locked()
        ):
            continue
        runtime = coord.client._get_runtime()
        if runtime.closed or ctx.scope in runtime.chat_workers or runtime.inboxes.get(ctx.scope):
            continue
        state = coord.client.ai.get_or_create_session(key).chat_state
        if state.get("self_activity_wait_count", 0) >= SELF_ACTIVITY_WAIT_LIMIT:
            continue
        last_input = state.get("last_input", state.get("last_event", ctx.received_at or now))
        if now - max(last_input, state.get("last_self_attempt", 0)) < cfg.self_activity_interval_minutes * 60:
            continue
        state["last_self_attempt"] = now
        coord.client.ai._save_sessions()
        generation = _session_generation(coord.client.ai, key)

        async def reflect(session_key=key, scope=ctx.scope, expected=generation):
            try:
                if _generation_is_current(coord.client.ai, session_key, expected):
                    await coord.chat(
                        session_key,
                        json.dumps({"type": "self_activity"}, ensure_ascii=False),
                        activity_scope=scope,
                        self_activity=True,
                        idle_event=True,
                    )
                    cur_state = coord.client.ai.get_or_create_session(session_key).chat_state
                    wait_count = cur_state.get("self_activity_wait_count", 0)
                    if wait_count >= SELF_ACTIVITY_WAIT_LIMIT:
                        return
                    if wait_count > 0:
                        from exploration import ensure_exploration
                        ensure_exploration(coord, session_key)
                    await coord.poll()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("独立活动本轮结束，下次空闲再决定")

        coord.self_activity_tasks[key] = asyncio.create_task(reflect())


async def schedule_learning(coord) -> None:
    if coord.client.app_config.model_backend.backend == "web_gemini_manual":
        return
    cfg = coord.client.app_config.sandbox
    if not cfg.enabled or not cfg.autonomous_enabled or time.monotonic() < coord.sandbox_schedule_after:
        return
    coord.sandbox_schedule_after = time.monotonic() + 30
    from sandbox_runtime import SandboxRuntime
    runtime = SandboxRuntime(cfg.directory, max_actions=cfg.max_actions)
    with runtime.connect() as db:
        games = [
            dict(row)
            for row in db.execute(
                "SELECT * FROM games WHERE namespace=? AND autoplay=1 AND last_run<?",
                (coord.namespace, time.time() - cfg.interval_minutes * 60),
            )
        ]
    for game in games:
        if game["kind"] == "software" and cfg.mode != "background":
            continue
        try:
            metadata = coord.broker.context(game["source_token"], allow_expired=True)
            if not metadata.get("is_master") or not _generation_is_current(
                coord.client.ai, metadata["session_key"], metadata["generation"]
            ):
                continue
            from persona_isolation import session_is_active
            if not session_is_active(coord.client, metadata["session_key"]):
                continue
            with runtime.connect() as db:
                if db.execute("SELECT 1 FROM sessions WHERE target=? AND state='running'", (game["id"],)).fetchone():
                    continue
                with coord.broker.connect() as queue:
                    if queue.execute(
                        "SELECT 1 FROM requests WHERE namespace=? AND scope=? AND kind='sandbox_play' "
                        "AND state IN ('submitted','queued','running') AND json_extract(result,'$.target_id')=?",
                        (coord.namespace, game["scope"], game["id"]),
                    ).fetchone():
                        continue
                db.execute("UPDATE games SET last_run=? WHERE id=?", (time.time(), game["id"]))
            metadata["sandbox_config"] = {**cfg.model_dump(), "directory": str(runtime.root)}
            context_file = coord.broker.issue_context(metadata, coord.directory(metadata["session_key"]) / "contexts")
            token = json.loads(Path(context_file).read_text(encoding="utf-8"))["token"]
            goal = game["goal"] or (
                "持续浏览感兴趣的视频和帖子，记录真实观察与感受，直到主人停止。"
                if game["kind"] == "software"
                else "持续游玩已授权游戏，阅读剧情、记录感受，直到主人停止。"
            )
            coord.broker._enqueue(
                token,
                metadata,
                "sandbox_play",
                goal,
                {"target_id": game["id"], "quiet": True},
                "autoplay:" + game["id"],
            )
        except (ValueError, PermissionError):
            logger.warning("游戏 %s 自主续玩上下文不可用，等待主人重新授权。", game["id"])


async def schedule_identity_maintenance(coord) -> None:
    if coord.client.app_config.model_backend.backend == "web_gemini_manual":
        return
    if coord.closed or time.monotonic() < coord.identity_scan_after:
        return
    coord.identity_scan_after = time.monotonic() + 5
    from persona_isolation import identity, session_is_active
    owners = {identity(coord.client, preset) for preset in coord.client.personas.presets.values()}
    for row in coord.identity.pending_sessions(owners):
        key = row["session_key"]
        signature = (
            row["updated"],
            tuple(item["archive_id"] for item in coord.identity.pending(row["owner"], row["scope"])),
        )
        if (
            not session_is_active(coord.client, key)
            or coord.locks.get(key, asyncio.Lock()).locked()
            or (key in coord.identity_tasks and not coord.identity_tasks[key].done())
            or coord.identity_attempted.get(key) == signature
        ):
            continue
        coord.identity_attempted[key] = signature

        async def maintain(key=key, scope=row["scope"]):
            try:
                await coord.chat(
                    key,
                    json.dumps({"type": "memory_maintenance"}),
                    idle_event=True,
                    activity_scope=scope,
                    memory_maintenance=True,
                )
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("通讯录归档整理未完成，保留资料供下一轮继续")

        coord.identity_tasks[key] = asyncio.create_task(maintain())


async def recall_idle(coord) -> None:
    if coord.client.app_config.model_backend.backend == "web_gemini_manual":
        return
    for key, ctx in list(coord.contexts.items()):
        if not ctx.guard():
            continue
        session = coord.client.ai.get_or_create_session(key)
        state = session.chat_state
        if (
            key in coord.recalling
            or time.time() - state.get("last_event", time.time()) < coord.client.app_config.bot.idle_recall_minutes * 60
            or coord.locks.get(key, asyncio.Lock()).locked()
        ):
            continue
        from idle_memory import IdleMemory
        try:
            if not IdleMemory(coord.directory(key), session.generation).pending():
                continue
        except (OSError, ValueError):
            continue
        coord.recalling.add(key)
        coord.recall_tasks[key] = asyncio.create_task(coord._recall(key, session.generation))


async def run_idle_recall(coord, key: str, generation: int) -> None:
    from idle_memory import IdleMemory
    from memory_digest import summarize_records
    memory, snapshot = IdleMemory(coord.directory(key), generation), None
    try:
        async with coord.locks.setdefault(key, asyncio.Lock()):
            if not _generation_is_current(coord.client.ai, key, generation):
                return
            prepared = await finish_thread(memory.begin)
            if prepared is None:
                return
            snapshot, previous, records = prepared
            if not records:
                await finish_thread(memory.fail, snapshot, "empty")
                return
            summary_key = "group_summary_idle_" + sha256_bytes((coord.namespace + key).encode())[:24]
            result = await summarize_records(
                coord.client.ai,
                summary_key,
                records,
                previous=previous,
                source="main_chat",
                checkpoint_path=memory.root / "memory-work.json",
            )
            if not _generation_is_current(coord.client.ai, key, generation):
                return
            if not result["complete"] or not result["digest"]:
                await finish_thread(memory.fail, snapshot)
                return
            session = coord.client.ai.get_or_create_session(key)
            await finish_thread(memory.finish, snapshot, result["digest"], session.conversation_id)
            from bot_identity import bind
            binding = bind(coord.client, key)
            from structured_memory import timestamp
            times = [record.get("timestamp") for record in records if record.get("timestamp")]
            coord.identity.enqueue_archive(
                binding["identity_owner"],
                coord.contexts[key].scope,
                key,
                {
                    "path": str(memory.path),
                    "version": sha256_bytes(memory.path.read_bytes()),
                    **result["digest"],
                    "session_start": min(map(timestamp, times)) if times else "",
                    "session_end": max(map(timestamp, times)) if times else "",
                },
            )
            session.chat_state.update(idle_archive=str(memory.path), last_recall=time.time())
            session.chat_state.pop("recall_digest", None)
            await asyncio.to_thread(coord.client.ai._save_sessions)
    except asyncio.CancelledError:
        if snapshot:
            await finish_thread(memory.fail, snapshot, "interrupted")
        raise
    except Exception:
        if snapshot:
            await finish_thread(memory.fail, snapshot)
        logger.exception("空闲整理已停止，源记录和检查点保留，不循环重试同一批内容")
    finally:
        coord.recalling.discard(key)

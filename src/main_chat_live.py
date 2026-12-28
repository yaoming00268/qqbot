# -*- coding: utf-8 -*-
"""Live-stream scheduling and heartbeat helpers extracted from main_chat.py."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time

from chat_transport import supports_send_action
from infra_io import sha256_bytes
from runtime_control import generation_is_current, session_generation

logger = logging.getLogger("MainChat")


class LiveUnavailable(RuntimeError):
    pass


def publish_live_heartbeat(coord) -> None:
    if not supports_send_action(coord.client) or time.monotonic() < coord.live_heartbeat_after:
        return
    import psutil
    from osu_telemetry_worker import publish_latest
    coord.live_heartbeat_after = time.monotonic() + 3
    directory = coord.root.parent / "osu-live"
    directory.mkdir(parents=True, exist_ok=True)
    name = sha256_bytes(coord.namespace.encode())[:16] + ".json"
    publish_latest(
        directory / name,
        {
            "namespace": coord.namespace,
            "database": str(coord.broker.path),
            "pid": os.getpid(),
            "created": psutil.Process().create_time(),
            "heartbeat": time.time(),
        },
    )


def live_run_current(coord, run) -> bool:
    try:
        control = json.loads((coord.root.parent / "osu-live" / "control.json").read_text(encoding="utf8"))
        return (
            control.get("enabled") is True
            and control.get("stop") is not True
            and (run == "idle" or control.get("run") == run)
        )
    except (OSError, ValueError, TypeError):
        return False


async def live_available(coord) -> bool:
    """Require a fresh room response and explicit local live enablement."""
    try:
        control = json.loads((coord.root.parent / "osu-live" / "control.json").read_text(encoding="utf8"))
        if control.get("enabled") is not True or control.get("stop") is True or not coord.client.app_config.bilibili.enabled:
            return False
        from bilibili_adapter import BilibiliAdapter
        from live_events import ROOM
        info = await asyncio.wait_for(
            BilibiliAdapter(coord.client.app_config.bilibili.credentials_file).room_info(int(ROOM)),
            timeout=5,
        )
        is_live = info.get("live_status") == 1
        from osu_telemetry_worker import publish_latest
        publish_latest(
            coord.root.parent / "osu-live" / "room-status.json",
            {"state": "live" if is_live else "closed", "checked_at": time.time()},
        )
        return is_live
    except (OSError, ValueError, TypeError, asyncio.TimeoutError):
        return False
    except Exception:
        logger.warning("直播状态不可确认，保持静默。")
        return False


async def schedule_live_events(coord) -> None:
    if coord.live_task and not coord.live_task.done():
        return
    from live_events import ROOT, claim
    if not supports_send_action(coord.client):
        return
    with coord.broker.connect() as db:
        pending = db.execute(
            "SELECT 1 FROM live_events WHERE namespace=? AND state='queued' LIMIT 1",
            (coord.namespace,),
        ).fetchone()
    if not pending:
        control = coord.root.parent / "osu-live" / "control.json"
        if not control.exists() or time.monotonic() < coord.live_idle_check_after:
            return
        coord.live_idle_check_after = time.monotonic() + 30
        if not await coord.live_available():
            return
        from live_events import enqueue_idle
        if not enqueue_idle(coord.broker, coord.namespace):
            return
    elif not await coord.live_available():
        from live_events import cancel_pending
        cancel_pending(coord.broker, coord.namespace)
        return
    key = coord.client._chat_session_key(ROOT)
    generation = session_generation(coord.client.ai, key)
    event = claim(coord.broker, coord.namespace, generation)
    if not event:
        return

    async def process():
        outcome = "unknown"
        try:
            if (
                not await coord.live_available()
                or not coord.live_run_current(event["run"])
                or not generation_is_current(coord.client.ai, key, generation)
            ):
                outcome = "cancelled"
                return
            prompt = json.dumps(
                {
                    "type": "live_map_analysis" if event["kind"] == "analysis" else "live_idle",
                    "summary": json.loads(event["summary"]),
                    "instruction": "依据事实用自己的身份简短分析；闲时可依据自己的兴趣自然闲聊或静默。仅用 live-say 提交直播台词，或 wait 静默；最后 finish。禁止向 QQ 发送。",
                },
                ensure_ascii=False,
            )
            await coord.client._main_chat(
                key,
                prompt,
                idle_event=True,
                activity_scope="live:" + event["room"],
                live_event={"event_id": event["id"]},
            )
            outcome = "done"
            if event["kind"] == "idle":
                from live_events import record_idle_result
                record_idle_result(coord.broker, coord.namespace, event["id"])
        except asyncio.CancelledError:
            raise
        except LiveUnavailable:
            outcome = "cancelled"
        except Exception:
            logger.exception("直播主对话事件未确认完成，保留为 unknown。")
        finally:
            with coord.broker.connect() as db:
                db.execute("UPDATE live_events SET state=? WHERE id=? AND state='running'", (outcome, event["id"]))
                if outcome != "done":
                    db.execute("UPDATE live_outgoing SET state='cancelled' WHERE event_id=? AND state='queued'", (event["id"],))

    coord.live_task = asyncio.create_task(process())


async def schedule_live_output(coord) -> None:
    if coord.live_output_task and not coord.live_output_task.done():
        return
    with coord.broker.connect() as db:
        pending = db.execute(
            "SELECT 1 FROM live_outgoing o JOIN live_events e ON e.id=o.event_id "
            "WHERE e.namespace=? AND o.state='queued' LIMIT 1",
            (coord.namespace,),
        ).fetchone()
    if not pending:
        return
    from live_events import ROOT, ROOM
    from live_playback import OwnedAudio, drain_one

    def current(row):
        return (
            row["root"] == ROOT
            and row["room"] == ROOM
            and coord.live_run_current(row["run"])
            and generation_is_current(coord.client.ai, coord.client._chat_session_key(ROOT), row["generation"])
        )

    async def render(row):
        if coord.live_audio is None:
            from runtime_paths import application_home
            coord.live_audio = OwnedAudio(application_home(), coord.client.app_config.broadcast_voice, coord.broker.path)
        return await coord.live_audio.render(row)

    async def play(row, path):
        return await coord.live_audio.play(row, path)

    coord.live_output_task = asyncio.create_task(
        drain_one(coord.broker, coord.namespace, coord.live_available, current, render, play)
    )

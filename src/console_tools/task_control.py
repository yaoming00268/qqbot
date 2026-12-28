"""One task view for ordinary requests and individual persistent-agent mail."""
from agent_mailbox import AgentMailbox

ACTIVE_STATES = ("submitted", "queued", "running", "ready")


def _is_worker(broker, token):
    return bool(broker.context(token).get("agent_worker_id"))


def task_status(broker, token, identity):
    row = AgentMailbox(broker).task_status(token, identity)
    if row is not None:
        return row
    if _is_worker(broker, token):
        raise ValueError("未找到属于当前工作搭档的任务 ID。")
    return broker.status(token, identity)


def list_tasks(broker, token, states=(), limit=20, *, exclude=""):
    limit = min(100, max(1, int(limit)))
    rows = []
    if not _is_worker(broker, token):
        rows.extend(broker.status(token, identity) for identity in broker.list_requests(token, states, limit + bool(exclude))
                    if identity != exclude)
    rows.extend(AgentMailbox(broker).list_tasks(token, states, limit))
    return sorted(rows, key=lambda row: (row.get("created", 0), row["id"]), reverse=True)[:limit]


def cancel_task(broker, token, identity):
    row = AgentMailbox(broker).cancel_task(token, identity)
    if row is not None:
        return row
    if _is_worker(broker, token):
        raise ValueError("未找到属于当前工作搭档的任务 ID。")
    row = broker.status(token, identity)
    if row["state"] in ACTIVE_STATES:
        broker.update(identity, "cancel_requested")
    return broker.status(token, identity)


def retry_task(broker, token, identity):
    row = AgentMailbox(broker).retry_task(token, identity)
    if row is not None:
        return row
    if _is_worker(broker, token):
        raise ValueError("未找到属于当前工作搭档的任务 ID。")
    row = broker.status(token, identity)
    if row["state"] in ("cancelled", "cancel_requested", "failed", "interrupted", "paused"):
        broker.update(identity, "queued", {**(row.get("result") or {}), "retried_from": row["state"]})
        updated = broker.status(token, identity)
        updated["retried_from"] = row["state"]
        return updated
    return row

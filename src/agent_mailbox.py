"""Console-owned, durable identities and mail for reusable work agents."""
from __future__ import annotations

from collections import OrderedDict
import hashlib
import json
from pathlib import Path
import threading
import time
import uuid

from console_tools.files import outgoing_files
from console_tools.work_permissions import authorize_work

AGENT_TYPES = ("task", "search", "code", "process")
PARENT_OPERATIONS = ("create", "send", "list", "read", "status", "stop", "start", "close")

_MAIL_STATES_LOCK = threading.Lock()
_MAIL_STATES: OrderedDict[str, dict] = OrderedDict()


def _mail_signal_state(db_path: Path) -> dict:
    key = str(Path(db_path).resolve())
    with _MAIL_STATES_LOCK:
        state = _MAIL_STATES.get(key)
        if state is None:
            state = {"cond": threading.Condition(), "seq": 0}
            _MAIL_STATES[key] = state
            while len(_MAIL_STATES) > 128:
                _MAIL_STATES.popitem(last=False)
        else:
            _MAIL_STATES.move_to_end(key)
        return state


_SCHEMA_STATEMENTS = (
    """CREATE TABLE IF NOT EXISTS agents(id TEXT PRIMARY KEY, namespace TEXT, parent_key TEXT,
        generation INTEGER, scope TEXT, binding_scope TEXT DEFAULT '', name TEXT, instructions TEXT,
        task_type TEXT, state TEXT, autonomous INTEGER, created REAL, updated REAL, model TEXT DEFAULT '',
        UNIQUE(namespace,parent_key,generation,binding_scope,name))""",
    "CREATE INDEX IF NOT EXISTS agents_parent ON agents(namespace,parent_key,generation,binding_scope,state)",
    """CREATE TABLE IF NOT EXISTS agent_mail(seq INTEGER PRIMARY KEY AUTOINCREMENT, agent_id TEXT,
        direction TEXT, text TEXT, payload TEXT, state TEXT, token TEXT, request_key TEXT,
        reply_to INTEGER, seen INTEGER DEFAULT 0, created REAL,
        UNIQUE(token,direction,request_key))""",
    "CREATE INDEX IF NOT EXISTS agent_mail_queue ON agent_mail(agent_id,direction,state,seq)",
    "CREATE INDEX IF NOT EXISTS agent_mail_dedup ON agent_mail(agent_id,direction,request_key)",
)


def initialize(db):
    started_tx = False
    if not db.in_transaction:
        db.execute("BEGIN IMMEDIATE")
        started_tx = True
    try:
        for stmt in _SCHEMA_STATEMENTS:
            db.execute(stmt)
        # Give each instruction its own public task ID. The agent remains shared
        # by its parent conversation; cancelling one member's mail must not close
        # another member's queued work or the reusable agent identity.
        cols = {row[1] for row in db.execute("PRAGMA table_info(agents)")}
        if "model" not in cols:
            db.execute("ALTER TABLE agents ADD COLUMN model TEXT DEFAULT ''")
            cols.add("model")
        if "binding_scope" not in cols:
            db.execute(
                "CREATE TABLE agents_new(id TEXT PRIMARY KEY, namespace TEXT, parent_key TEXT, "
                "generation INTEGER, scope TEXT, binding_scope TEXT DEFAULT '', name TEXT, instructions TEXT, "
                "task_type TEXT, state TEXT, autonomous INTEGER, created REAL, updated REAL, model TEXT DEFAULT '', "
                "UNIQUE(namespace,parent_key,generation,binding_scope,name))"
            )
            db.execute(
                "INSERT INTO agents_new(id,namespace,parent_key,generation,scope,binding_scope,name,"
                "instructions,task_type,state,autonomous,created,updated,model) "
                "SELECT id,namespace,parent_key,generation,scope,"
                "CASE WHEN parent_key='shared_main' THEN '' ELSE COALESCE(scope,'') END,"
                "name,instructions,task_type,state,autonomous,created,updated,COALESCE(model,'') FROM agents"
            )
            db.execute("DROP TABLE agents")
            db.execute("ALTER TABLE agents_new RENAME TO agents")
            db.execute("CREATE INDEX IF NOT EXISTS agents_parent ON agents(namespace,parent_key,generation,binding_scope,state)")
        if "task_id" not in {row[1] for row in db.execute("PRAGMA table_info(agent_mail)")}:
            db.execute("ALTER TABLE agent_mail ADD COLUMN task_id TEXT")
        for row in db.execute("SELECT seq FROM agent_mail WHERE direction='to_agent' AND task_id IS NULL").fetchall():
            db.execute("UPDATE agent_mail SET task_id=? WHERE seq=?", (uuid.uuid4().hex, row[0]))
        db.execute("CREATE UNIQUE INDEX IF NOT EXISTS agent_mail_task ON agent_mail(task_id)")
        if started_tx:
            db.commit()
    except Exception:
        if started_tx and db.in_transaction:
            db.rollback()
        raise


class AgentMailbox:
    def __init__(self, broker):
        self.broker = broker

    def _notify_mail(self) -> None:
        state = _mail_signal_state(self.broker.path)
        cond = state["cond"]
        with cond:
            state["seq"] += 1
            cond.notify_all()

    @staticmethod
    def _binding_scope(context):
        return "" if context.get("session_key") == "shared_main" else str(context.get("scope") or "")

    @staticmethod
    def binding(context):
        return (
            context["namespace"],
            context["session_key"],
            context.get("generation", 0),
            AgentMailbox._binding_scope(context),
        )

    def workspace(self, agent):
        parent = hashlib.sha256((agent["namespace"] + ":" + agent["parent_key"]).encode()).hexdigest()[:24]
        return self.broker.path.parent / parent / "agents" / agent["id"]

    def agent(self, identity):
        with self.broker.connect() as db:
            row = db.execute("SELECT * FROM agents WHERE id=?", (identity,)).fetchone()
        if not row:
            raise ValueError("子代理不存在；用 agents list 查询真实 ID。")
        return dict(row)

    def _bound(self, context, identity):
        agent = self.agent(identity)
        agent_bscope = "" if agent["parent_key"] == "shared_main" else str(agent.get("scope") or "")
        if self.binding(context) != (agent["namespace"], agent["parent_key"], agent["generation"], agent_bscope):
            raise PermissionError("子代理不属于当前账号、人设、会话或会话版本。")
        if context.get("agent_worker_id") and context["agent_worker_id"] != identity:
            raise PermissionError("执行分支只能读取自己的信箱。")
        return agent

    @staticmethod
    def _admit(context, kind, autonomous):
        if kind not in AGENT_TYPES:
            raise ValueError("子代理类型只支持 task/search/code/process。")
        if autonomous:
            if not (context.get("self_activity_config") or {}).get("enabled"):
                raise PermissionError("独立活动已关闭；不能开始或继续自主任务。")
            if kind != "search":
                raise PermissionError("自主子代理只研究公开内容；游戏、登录或新能力请向主人提出。")
            policy = context.get("work_permissions") or {}
            if policy.get("access") in ("disabled", "master"):
                raise PermissionError("后台工作权限已关闭或不允许自主任务借用主人权限。")
        else:
            authorize_work(kind, context)

    @staticmethod
    def _public(agent):
        row = {key: agent[key] for key in ("id", "name", "task_type", "state", "autonomous", "updated")}
        row["model"] = agent["model"] if "model" in agent.keys() else ""
        return row

    @staticmethod
    def _require_can_dispatch(db, token):
        row = db.execute("SELECT mode FROM reply_controls WHERE token=?", (token,)).fetchone()
        if not row:
            return
        if row[0] in ("finished", "sealed"):
            from console_tools.files import ConsoleFileError
            raise ConsoleFileError("TURN_CLOSED", "本轮已经结束，不能再发送子代理消息。",
                                   "使用当前主会话事件的 context_file。")
        if row[0] in ("wait", "cancelled"):
            raise PermissionError("当前回合已关闭或放弃发言，请使用下一个事件的上下文。")

    def _resolve_agent(self, context, agent_id="", name=""):
        if agent_id:
            return self._bound(context, agent_id)
        clean_name = str(name or "").strip()
        if clean_name:
            with self.broker.connect() as db:
                row = db.execute(
                    "SELECT * FROM agents WHERE namespace=? AND parent_key=? AND generation=? AND binding_scope=? AND name=?",
                    (*self.binding(context), clean_name),
                ).fetchone()
            if row:
                return dict(row)
        raise PermissionError("子代理不存在或不属于当前主会话。")

    def operate(self, token, operation, *, agent_id="", name="", instructions="", task_type="task", text="",
                request_key="", files=None, after=0, limit=20, message_id=0, offset=0, max_chars=4000,
                finish=False, direction="", latest=False, include_staged=None, spawn_new=False, model="",
                wait_seconds=0.0):
        context = self.broker.context(token)
        worker = context.get("agent_worker_id")
        if worker:
            if operation not in ("read", "report", "message", "ask", "request_task", "close"):
                raise PermissionError("当前工作搭档只支持 read、report、message、ask、request_task 与 close 操作。")
            if agent_id and agent_id != worker:
                raise PermissionError("当前工作搭档只能操作自己的信箱和会话。")
            if name:
                own = self._bound(context, worker)
                if name.strip() != own["name"]:
                    raise PermissionError("当前工作搭档只能操作自己的信箱和会话。")
            agent_id = worker
        elif (not context.get("main_agent") or operation not in PARENT_OPERATIONS
              or context.get("sandbox_session_id") or context.get("parent_request_id")
              or context.get("activity_controller") or context.get("actor_event")
              or (operation == "create" and (context.get("proactive_event") or (
                  context.get("idle_event") and not (
                      context.get("self_activity") or context.get("autonomous_agents") or context.get("agent_event")
                  )
              )))):
            raise PermissionError("只有当前主代理能申请、联系和启停子代理。")
        if operation == "list":
            with self.broker.connect() as db:
                rows = db.execute("SELECT * FROM agents WHERE namespace=? AND parent_key=? AND generation=? AND binding_scope=? "
                    "ORDER BY updated DESC,id LIMIT ?", (*self.binding(context), limit)).fetchall()
                items = []
                for row in rows:
                    pub = self._public(row)
                    aid = row["id"]
                    pub["queued_count"] = db.execute(
                        "SELECT COUNT(*) FROM agent_mail WHERE agent_id=? AND direction='to_agent' AND state='queued'",
                        (aid,),
                    ).fetchone()[0]
                    pub["running_count"] = db.execute(
                        "SELECT COUNT(*) FROM agent_mail WHERE agent_id=? AND direction='to_agent' AND state='running'",
                        (aid,),
                    ).fetchone()[0]
                    pub["unread_count"] = db.execute(
                        "SELECT COUNT(*) FROM agent_mail WHERE agent_id=? AND direction='to_main' AND seen=0",
                        (aid,),
                    ).fetchone()[0]
                    last_msg = db.execute(
                        "SELECT seq,direction,text,state,created FROM agent_mail WHERE agent_id=? ORDER BY seq DESC LIMIT 1",
                        (aid,),
                    ).fetchone()
                    if last_msg:
                        pub["last_message"] = {
                            "seq": last_msg["seq"],
                            "direction": last_msg["direction"],
                            "state": last_msg["state"],
                            "text": (last_msg["text"] or "")[:200],
                            "created": last_msg["created"],
                        }
                    items.append(pub)
            return {"agents": items}
        if operation == "status":
            agent = self._resolve_agent(context, agent_id, name)
            aid = agent["id"]
            with self.broker.connect() as db:
                queued = db.execute(
                    "SELECT seq,task_id,text,created FROM agent_mail WHERE agent_id=? AND direction='to_agent' AND state='queued' ORDER BY seq",
                    (aid,),
                ).fetchall()
                running = db.execute(
                    "SELECT seq,task_id,text,created FROM agent_mail WHERE agent_id=? AND direction='to_agent' AND state='running' ORDER BY seq",
                    (aid,),
                ).fetchall()
                unread = db.execute(
                    "SELECT COUNT(*) FROM agent_mail WHERE agent_id=? AND direction='to_main' AND seen=0",
                    (aid,),
                ).fetchone()[0]
            return {
                **self._public(agent),
                "workspace": str(self.workspace(agent)),
                "queued": [dict(r) for r in queued],
                "running": [dict(r) for r in running],
                "unread_count": unread,
            }
        if operation == "read":
            if agent_id or (name and not worker):
                agent = self._resolve_agent(context, agent_id, name)
                agent_id = agent["id"]
            show_staged = (not worker) if include_staged is None else bool(include_staged)
            dir_filter = str(direction or "").strip()
            if dir_filter and dir_filter not in ("to_main", "to_agent"):
                raise ValueError("direction 仅支持 to_main 或 to_agent。")
            order_sql = "ORDER BY m.seq DESC LIMIT ?" if latest and not message_id else "ORDER BY m.seq LIMIT ?"
            staged_sql = "" if show_staged else "AND m.state!='staged' "
            wait_cap = 0.0 if worker else min(30.0, max(0.0, float(wait_seconds or 0.0)))
            deadline = time.monotonic() + wait_cap
            rows = []
            sig_state = _mail_signal_state(self.broker.path) if wait_cap > 0 else None
            cond = sig_state["cond"] if sig_state is not None else None
            while True:
                if sig_state is not None:
                    with cond:
                        seq_before = sig_state["seq"]
                with self.broker.connect() as db:
                    rows = db.execute(
                        "SELECT m.*,a.name FROM agent_mail m JOIN agents a ON a.id=m.agent_id "
                        "WHERE a.namespace=? AND a.parent_key=? AND a.generation=? AND a.binding_scope=? "
                        "AND (?='' OR a.id=?) AND (?='' OR m.direction=?) "
                        f"AND m.seq>? AND (?=0 OR m.seq=?) {staged_sql}{order_sql}",
                        (*self.binding(context), agent_id, agent_id, dir_filter, dir_filter, after, message_id, message_id, limit),
                    ).fetchall()
                    if latest and not message_id:
                        rows = list(reversed(rows))
                if rows:
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0 or cond is None:
                    break
                with cond:
                    if sig_state["seq"] == seq_before:
                        cond.wait(timeout=min(remaining, 0.5))
            result = []
            for row in rows:
                item = {key: row[key] for key in ("seq", "agent_id", "name", "direction", "state", "reply_to", "created")}
                end = offset + max_chars
                result.append({**item, **json.loads(row["payload"]), "text": row["text"][offset:end],
                    "truncated": end < len(row["text"]), "next_offset": end if end < len(row["text"]) else None})
            return {"messages": result, "next_after": rows[-1]["seq"] if rows else after}
        if operation == "report":
            agent = self._bound(context, agent_id)
            attachments = outgoing_files(context, files) if files else []
            with self.broker.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                # Deduplicate a retried final report even after it ended the turn.
                key = request_key or hashlib.sha256(json.dumps([text, attachments, finish], sort_keys=True).encode()).hexdigest()
                old = db.execute("SELECT seq,state FROM agent_mail WHERE token=? AND direction='to_main' AND request_key=?",
                                 (token, key)).fetchone()
                if old:
                    return dict(old)
                self.broker._require_open_turn(db, token)
                active = db.execute("SELECT * FROM agent_mail WHERE seq=? AND agent_id=? AND state IN ('queued','running')",
                                    (context["agent_input_id"], agent_id)).fetchone()
                if agent["state"] in ("closing", "closed") or not active:
                    raise PermissionError("本次子代理任务已结束或已撤销。")
                seq = db.execute("INSERT INTO agent_mail(agent_id,direction,text,payload,state,token,request_key,reply_to,created) "
                    "VALUES(?,?,?,?,?,?,?,?,?)", (agent_id, "to_main", text,
                    json.dumps({"files": attachments, "kind": "result" if finish else "progress"}, ensure_ascii=False),
                    "staged" if finish else "ready", token, key, context["agent_input_id"], time.time())).lastrowid
                if finish:
                    db.execute("INSERT OR IGNORE INTO reply_controls VALUES(?,?,?)", (token, "reported", "子代理报告已提交"))
            self._notify_mail()
            return {"seq": seq, "state": "submitted", "next_action": "done" if finish else "continue"}
        if operation in ("message", "ask", "request_task"):
            if not str(text or "").strip():
                raise ValueError("消息内容不能为空。")
            agent = self._bound(context, agent_id)
            attachments = outgoing_files(context, files) if files else []
            with self.broker.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                key = request_key or hashlib.sha256(
                    json.dumps([operation, text, attachments, task_type, name, finish], sort_keys=True).encode()
                ).hexdigest()
                old = db.execute(
                    "SELECT seq,state FROM agent_mail WHERE token=? AND direction='to_main' AND request_key=?",
                    (token, key),
                ).fetchone()
                if old:
                    return {"seq": old["seq"], "state": "submitted", "kind": operation, "next_action": "done" if finish else "continue"}
                self.broker._require_open_turn(db, token)
                if agent["state"] in ("closing", "closed"):
                    raise PermissionError("当前子代理会话已关闭，无法继续发送消息。")
                payload_obj = {"files": attachments, "kind": operation}
                if operation == "request_task":
                    payload_obj["task_type"] = task_type
                    if str(name or "").strip():
                        payload_obj["requested_name"] = str(name).strip()
                if finish:
                    payload_obj["finish"] = True
                reply_to = int(context.get("agent_input_id") or 0)
                seq = db.execute(
                    "INSERT INTO agent_mail(agent_id,direction,text,payload,state,token,request_key,reply_to,created) "
                    "VALUES(?,?,?,?,?,?,?,?,?)",
                    (agent_id, "to_main", text, json.dumps(payload_obj, ensure_ascii=False),
                     "ready", token, key, reply_to, time.time()),
                ).lastrowid
                if finish:
                    db.execute("INSERT OR IGNORE INTO reply_controls VALUES(?,?,?)", (token, "reported", "子代理消息已提交"))
            self._notify_mail()
            return {"seq": seq, "state": "submitted", "kind": operation, "next_action": "done" if finish else "continue"}
        if operation == "create":
            base_name = str(name or "").strip() or ("worker-" + uuid.uuid4().hex[:6])
            if not text.strip():
                raise ValueError("申请子代理需要首条具体任务。")
            autonomous = bool(context.get("self_activity") or context.get("autonomous_agents"))
            self._admit(context, task_type, autonomous)
            attachments = outgoing_files(context, files) if files else []
            clean_model = str(model or "").strip()
            with self.broker.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                self._require_can_dispatch(db, token)
                candidate = base_name
                old = db.execute(
                    "SELECT * FROM agents WHERE namespace=? AND parent_key=? AND generation=? AND binding_scope=? AND name=?",
                    (*self.binding(context), candidate),
                ).fetchone()
                reuse = False
                if old:
                    agent = dict(old)
                    same_role = (agent["instructions"] == instructions and agent["task_type"] == task_type
                                 and bool(agent["autonomous"]) == autonomous)
                    if not spawn_new:
                        if not same_role:
                            raise ValueError("同名子代理已存在且职责或类型不同；如需新建请传 spawn_new=true。")
                        reuse = True
                        if agent["state"] in ("closing", "closed", "paused"):
                            db.execute(
                                "UPDATE agents SET state='idle', model=CASE WHEN ?!='' THEN ? ELSE model END, updated=? WHERE id=?",
                                (clean_model, clean_model, time.time(), agent["id"]),
                            )
                            agent = dict(db.execute("SELECT * FROM agents WHERE id=?", (agent["id"],)).fetchone())
                    else:
                        suffix = 2
                        while True:
                            candidate = f"{base_name}-{suffix}"
                            exists = db.execute(
                                "SELECT 1 FROM agents WHERE namespace=? AND parent_key=? AND generation=? AND binding_scope=? AND name=?",
                                (*self.binding(context), candidate),
                            ).fetchone()
                            if not exists:
                                break
                            suffix += 1
                if not reuse:
                    identity, now = uuid.uuid4().hex, time.time()
                    ns, parent_key, generation, b_scope = self.binding(context)
                    db.execute(
                        "INSERT INTO agents(id,namespace,parent_key,generation,scope,binding_scope,name,instructions,task_type,state,autonomous,created,updated,model) "
                        "VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (identity, ns, parent_key, generation, context["scope"], b_scope, candidate, instructions, task_type,
                         "idle", int(autonomous), now, now, clean_model),
                    )
                    agent = dict(db.execute("SELECT * FROM agents WHERE id=?", (identity,)).fetchone())
                res = self._send(db, token, agent, text, attachments, request_key)
            self._notify_mail()
            return res
        agent = self._resolve_agent(context, agent_id, name)
        agent_id = agent["id"]
        if operation == "send":
            autonomous = bool(agent["autonomous"] or context.get("self_activity") or context.get("autonomous_agents"))
            if autonomous != bool(agent["autonomous"]):
                raise PermissionError("独处时只能联系自主阅读子代理，不能借用其他工作分支的权限。")
            self._admit(context, agent["task_type"], autonomous)
            attachments = outgoing_files(context, files) if files else []
            with self.broker.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                res = self._send(db, token, agent, text, attachments, request_key)
            self._notify_mail()
            return res
        if operation == "stop":
            if (context.get("self_activity") or context.get("autonomous_agents")) and not agent["autonomous"]:
                raise PermissionError("独处时不能暂停由用户安排的工作子代理。")
            with self.broker.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE agents SET state='paused',updated=? WHERE id=? AND state!='closed'", (time.time(), agent_id))
                db.execute("UPDATE agent_mail SET state='cancelled' WHERE agent_id=? AND direction='to_agent' AND state='queued'", (agent_id,))
                db.execute("UPDATE agent_mail SET state='cancel_requested' WHERE agent_id=? AND direction='to_agent' AND state='running'", (agent_id,))
            self._notify_mail()
            return {"id": agent_id, "name": agent["name"], "state": "paused"}
        if operation == "start":
            autonomous = bool(agent["autonomous"] or context.get("self_activity") or context.get("autonomous_agents"))
            if autonomous != bool(agent["autonomous"]):
                raise PermissionError("独处时只能唤醒自主阅读子代理。")
            self._admit(context, agent["task_type"], autonomous)
            attachments = outgoing_files(context, files) if files else []
            clean_model = str(model or "").strip()
            with self.broker.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                self._require_can_dispatch(db, token)
                db.execute(
                    "UPDATE agents SET state='idle', model=CASE WHEN ?!='' THEN ? ELSE model END, updated=? WHERE id=?",
                    (clean_model, clean_model, time.time(), agent_id),
                )
                agent = dict(db.execute("SELECT * FROM agents WHERE id=?", (agent_id,)).fetchone())
                if text.strip():
                    res = self._send(db, token, agent, text, attachments, request_key)
                    self._notify_mail()
                    return res
            return {"id": agent_id, "name": agent["name"], "state": "idle", "model": agent.get("model", "")}
        if operation == "close":
            if (context.get("self_activity") or context.get("autonomous_agents")) and not agent["autonomous"]:
                raise PermissionError("独处时不能结束由用户安排的工作子代理。")
            if worker and agent["state"] in ("closing", "closed"):
                return {"id": agent_id, "state": agent["state"]}
            with self.broker.connect() as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute("UPDATE agents SET state='closing',updated=? WHERE id=? AND state!='closed'", (time.time(), agent_id))
                db.execute("UPDATE agent_mail SET state='cancelled' WHERE agent_id=? AND direction='to_agent' AND state='queued'", (agent_id,))
                if worker and str(text or "").strip():
                    note_key = request_key or ("close:" + hashlib.sha256(text.encode()).hexdigest())
                    db.execute(
                        "INSERT OR IGNORE INTO agent_mail(agent_id,direction,text,payload,state,token,request_key,reply_to,created) "
                        "VALUES(?,?,?,?,?,?,?,?,?)",
                        (agent_id, "to_main", text.strip(), json.dumps({"files": [], "kind": "close"}, ensure_ascii=False),
                         "ready", token, note_key, int(context.get("agent_input_id") or 0), time.time()),
                    )
                if worker:
                    db.execute("INSERT OR IGNORE INTO reply_controls VALUES(?,?,?)", (token, "reported", "子代理已主动结束会话"))
            self._notify_mail()
            return {"id": agent_id, "state": "closed" if agent["state"] == "closed" else "closing"}
        raise ValueError("未知子代理操作。")

    def _send(self, db, token, agent, text, files, request_key):
        if not text.strip():
            raise ValueError("发给子代理的消息不能为空。")
        context = self.broker.context(token)
        notices = context.get("agent_notice_ids") or []
        # Retrying an interrupted main review must not execute the same relay
        # twice, even when the next review/real chat has a fresh context token.
        origin = "notice:" + str(min(notices)) if notices else "turn:" + hashlib.sha256(token.encode()).hexdigest()
        key = agent["id"] + ":" + origin + ":" + (request_key or hashlib.sha256(json.dumps([text, files], sort_keys=True).encode()).hexdigest())
        old = db.execute("SELECT seq,state,task_id FROM agent_mail WHERE agent_id=? AND direction='to_agent' AND request_key=?", (agent["id"], key)).fetchone()
        if old:
            return {"id": agent["id"], "name": agent["name"], "message_id": old["seq"], "task_id": old["task_id"], "state": old["state"]}
        self._require_can_dispatch(db, token)
        state = db.execute("SELECT state FROM agents WHERE id=?", (agent["id"],)).fetchone()[0]
        if state in ("closing", "closed"):
            raise PermissionError("该子代理已关闭；可用 agents start 唤醒它，或使用 spawn_new=true 新建搭档。")
        task_id = uuid.uuid4().hex
        seq = db.execute("INSERT INTO agent_mail(agent_id,direction,text,payload,state,token,request_key,created,task_id) "
            "VALUES(?,?,?,?,?,?,?,?,?)", (agent["id"], "to_agent", text, json.dumps({"files": files}, ensure_ascii=False),
            "queued", token, key, time.time(), task_id)).lastrowid
        db.execute("UPDATE agents SET state=?,updated=? WHERE id=?", ("running" if state == "running" else "queued", time.time(), agent["id"]))
        return {"id": agent["id"], "name": agent["name"], "message_id": seq, "task_id": task_id, "state": "queued", "next_action": "continue"}

    @staticmethod
    def _task_allowed(context, row):
        if not context.get("session_key"):
            return False
        if any(context.get(key) for key in ("parent_request_id", "sandbox_session_id", "activity_controller")):
            return False
        row_bscope = "" if row["parent_key"] == "shared_main" else str(row["scope"] or "")
        if AgentMailbox.binding(context) != (row["namespace"], row["parent_key"], row["generation"], row_bscope):
            return False
        if context.get("agent_worker_id"):
            return row["agent_id"] == context["agent_worker_id"]
        if row["autonomous"]:
            return bool(context.get("is_master"))
        source = json.loads(row["source_context"])
        def sender(data):
            return str(data.get("sender_id") or data.get("user_id") or data.get("owner") or "").strip()
        return bool(sender(context)) and sender(context) == sender(source)

    @staticmethod
    def _task_view(row):
        return {"id": row["task_id"], "kind": "agent", "task": row["text"][:500], "state": row["state"],
            "created": row["created"], "result": {"agent_id": row["agent_id"], "message_id": row["seq"],
                "name": row["name"], "task_type": row["task_type"], "autonomous": bool(row["autonomous"])}}

    @staticmethod
    def _task_query():
        return ("SELECT m.*,a.namespace,a.parent_key,a.generation,a.scope,a.name,a.task_type,a.autonomous,c.payload AS source_context "
                "FROM agent_mail m JOIN agents a ON a.id=m.agent_id JOIN contexts c ON c.token=m.token "
                "WHERE m.direction='to_agent' ")

    def task_status(self, token, identity):
        context = self.broker.context(token)
        with self.broker.connect() as db:
            row = db.execute(self._task_query() + "AND m.task_id=?", (identity,)).fetchone()
        if row is None:
            return None
        if not self._task_allowed(context, row):
            raise PermissionError("无权访问其他发起者、账号、人设或会话版本的子代理任务；自主任务仅主人可管理。")
        return self._task_view(row)

    def list_tasks(self, token, states=(), limit=20):
        context = self.broker.context(token)
        if not context.get("session_key"):
            return []
        with self.broker.connect() as db:
            rows = db.execute(self._task_query() + "AND a.namespace=? AND a.parent_key=? AND a.generation=? AND a.binding_scope=? "
                "ORDER BY m.created DESC,m.seq DESC", self.binding(context)).fetchall()
        return [self._task_view(row) for row in rows if self._task_allowed(context, row)
                and (not states or row["state"] in states)][:limit]

    def cancel_task(self, token, identity):
        row = self.task_status(token, identity)
        if row is None:
            return None
        with self.broker.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE agent_mail SET state=CASE WHEN state='queued' THEN 'cancelled' ELSE 'cancel_requested' END "
                "WHERE task_id=? AND state IN ('queued','running')", (identity,))
            agent_id = row["result"]["agent_id"]
            db.execute("UPDATE agents SET state=CASE "
                "WHEN EXISTS(SELECT 1 FROM agent_mail WHERE agent_id=? AND direction='to_agent' AND state IN ('running','cancel_requested')) THEN 'running' "
                "WHEN EXISTS(SELECT 1 FROM agent_mail WHERE agent_id=? AND direction='to_agent' AND state='queued') THEN 'queued' ELSE 'idle' END,updated=? "
                "WHERE id=? AND state NOT IN ('closing','closed')", (agent_id, agent_id, time.time(), agent_id))
        self._notify_mail()
        return self.task_status(token, identity)

    def retry_task(self, token, identity):
        row = self.task_status(token, identity)
        if row is None:
            return None
        prev_state = row["state"]
        agent_id = row["result"]["agent_id"]
        with self.broker.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            agent_row = db.execute("SELECT state FROM agents WHERE id=?", (agent_id,)).fetchone()
            if not agent_row or agent_row[0] in ("closing", "closed"):
                raise PermissionError("该子代理会话已关闭，请由主代理重新唤醒或新建。")
            if prev_state in ("cancelled", "cancel_requested", "failed", "interrupted", "paused"):
                db.execute("UPDATE agent_mail SET state='queued' WHERE task_id=?", (identity,))
                db.execute(
                    "UPDATE agents SET state=CASE WHEN state='running' THEN 'running' ELSE 'queued' END,updated=? "
                    "WHERE id=? AND state NOT IN ('closing','closed')",
                    (time.time(), agent_id),
                )
        self._notify_mail()
        updated = self.task_status(token, identity)
        if updated is not None:
            updated["retried_from"] = prev_state
        return updated

    def all(self, namespace):
        with self.broker.connect() as db:
            return [dict(row) for row in db.execute("SELECT * FROM agents WHERE namespace=? AND state!='closed'", (namespace,))]

    def claim(self, identity):
        with self.broker.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            agent = db.execute("SELECT state FROM agents WHERE id=?", (identity,)).fetchone()
            if not agent or agent[0] in ("closing", "closed", "paused"):
                return None
            if db.execute("SELECT 1 FROM agent_mail WHERE agent_id=? AND state='running' AND direction='to_agent'", (identity,)).fetchone():
                return None
            row = db.execute("SELECT * FROM agent_mail WHERE agent_id=? AND direction='to_agent' AND state='queued' ORDER BY seq LIMIT 1", (identity,)).fetchone()
            if not row:
                return None
            db.execute("UPDATE agent_mail SET state='running' WHERE seq=?", (row["seq"],))
            db.execute("UPDATE agents SET state='running',updated=? WHERE id=?", (time.time(), identity))
            return dict(row)

    def complete(self, agent, message, state, text, *, payload=None):
        """Complete once; a final tool report becomes visible only after verification."""
        with self.broker.connect() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT state FROM agent_mail WHERE seq=?", (message["seq"],)).fetchone()
            if not row or row[0] not in ("queued", "running", "cancel_requested"):
                return
            if row[0] == "cancel_requested":
                state, text = "cancelled", "发起者已取消这条子代理任务；工作区和历史记录已保留。"
                payload = {"code": "CANCELLED"}
            db.execute("UPDATE agent_mail SET state=? WHERE seq=?", (state, message["seq"]))
            reports = db.execute("SELECT seq FROM agent_mail WHERE agent_id=? AND reply_to=? AND state='staged'",
                                 (agent["id"], message["seq"])).fetchall()
            if state == "completed" and reports:
                for report in reports:
                    detail = json.loads(db.execute("SELECT payload FROM agent_mail WHERE seq=?", (report["seq"],)).fetchone()[0])
                    db.execute("UPDATE agent_mail SET payload=? WHERE seq=?",
                        (json.dumps({**detail, "success": True, **(payload or {})}, ensure_ascii=False), report["seq"]))
                db.execute("UPDATE agent_mail SET state='ready' WHERE agent_id=? AND reply_to=? AND state='staged'", (agent["id"], message["seq"]))
            else:
                db.execute("UPDATE agent_mail SET state='cancelled',seen=1 WHERE agent_id=? AND reply_to=? AND state='staged'", (agent["id"], message["seq"]))
                db.execute("INSERT OR IGNORE INTO agent_mail(agent_id,direction,text,payload,state,token,request_key,reply_to,created) "
                    "VALUES(?,?,?,?,?,?,?,?,?)", (agent["id"], "to_main", text,
                    json.dumps({"kind": "result", "success": state == "completed", **(payload or {})}, ensure_ascii=False),
                    "ready", message["token"], "result:" + str(message["seq"]), message["seq"], time.time()))
            waiting = db.execute("SELECT 1 FROM agent_mail WHERE agent_id=? AND direction='to_agent' AND state='queued'", (agent["id"],)).fetchone()
            db.execute("UPDATE agents SET state=CASE WHEN state IN ('closing','closed') THEN state ELSE ? END,updated=? WHERE id=?",
                       ("queued" if waiting else "idle", time.time(), agent["id"]))
        self._notify_mail()

    def recover(self, namespace):
        with self.broker.connect() as db:
            rows = db.execute("SELECT m.* FROM agent_mail m JOIN agents a ON a.id=m.agent_id "
                "WHERE a.namespace=? AND m.direction='to_agent' AND m.state IN ('running','cancel_requested')", (namespace,)).fetchall()
        for row in rows:
            self.complete(self.agent(row["agent_id"]), dict(row), "interrupted",
                "机器人重启中断了这条消息；保留工作区和子代理身份，未重复执行。需要继续时发送新消息。", payload={"code": "INTERRUPTED"})
        return [dict(row) for row in rows]

    def inbox_parents(self, namespace):
        with self.broker.connect() as db:
            return [row[0] for row in db.execute("SELECT DISTINCT a.parent_key FROM agents a JOIN agent_mail m ON a.id=m.agent_id "
                "WHERE a.namespace=? AND m.direction='to_main' AND m.state='ready' AND m.seen=0", (namespace,))]

    def pending(self, namespace, parent_key, generation, limit=20):
        with self.broker.connect() as db:
            return [dict(row) for row in db.execute("SELECT m.*,a.name,a.autonomous FROM agent_mail m JOIN agents a ON a.id=m.agent_id "
                "WHERE a.namespace=? AND a.parent_key=? AND a.generation=? AND m.direction='to_main' AND m.state='ready' "
                "AND m.seen=0 ORDER BY m.seq LIMIT ?", (namespace, parent_key, generation, limit))]

    def acknowledge(self, messages):
        with self.broker.connect() as db:
            db.executemany("UPDATE agent_mail SET seen=1 WHERE seq=? AND direction='to_main'", [(row["seq"],) for row in messages])

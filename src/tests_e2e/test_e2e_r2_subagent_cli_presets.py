"""E2E Tier 1 & Tier 2 tests for R2: Subagent Active CLI, Task Control & Presets (F2, F3, F4)."""
from __future__ import annotations

from testing_sandbox import bootstrap_test_module
bootstrap_test_module(__name__, __file__)

import json
from pathlib import Path
import re
import sqlite3

import pytest

from agent_mailbox import AgentMailbox
from console_tools.broker import ConsoleBroker
from console_tools.contracts import capabilities
from tests_e2e.conftest import get_src_root, issue_worker_context, run_cli_subprocess


PROHIBITED_RE = re.compile(r"(禁用|不可|严禁|禁止|不得)")
AI_TOOL_PHRASING_RE = re.compile(
    r"(作为\s*AI|我是\s*AI|人工智能|大语言模型|语言模型|工具调用|CLI工具|子代理工具|提示词|系统指令|模型调用)"
)

PRESET_FILES = (
    "subagent_runtime.py",
    "exploration.py",
    "skills/task_skills.py",
    "console_tools/contracts.py",
    "console_tools/MAIN.md",
    "console_tools/API.md",
    "console_tools/README.md",
    "skills/bilibili-creator/SKILL.md",
)


def _issue_master_context(broker: ConsoleBroker, ctx_dir: Path, *, scope: str = "onebot:acc:group:1001") -> tuple[Path, str]:
    ctx_file = broker.issue_context(
        {
            "namespace": "e2e",
            "scope": scope,
            "session_key": "shared_main",
            "generation": 1,
            "sender_id": "master_1",
            "is_group": True,
            "conversation_id": scope.rsplit(":", 1)[-1],
            "main_agent": True,
            "turn_managed": True,
            "is_master": True,
            "output_dir": str(ctx_dir / "master_out"),
        },
        ctx_dir,
    )
    token = json.loads(Path(ctx_file).read_text(encoding="utf-8"))["token"]
    return Path(ctx_file), token


# ---------------------------------------------------------------------------
# Tier 1: Schema, capability, and preset hygiene contracts (>= 5)
# ---------------------------------------------------------------------------


@pytest.mark.tier1
def test_r2_tier1_cli_schema_and_help_json_valid():
    """Subprocess CLI schema & help agents JSON expose active messaging and task control ops."""
    rc_s, schema_data, err_s = run_cli_subprocess(["schema"])
    assert rc_s == 0, err_s
    assert schema_data["ok"] is True
    agents_ops = set(schema_data.get("agents", {}).keys())
    assert {"read", "report", "message", "ask", "request_task", "close"} <= agents_ops
    commands = set(schema_data.get("commands", {}).keys())
    assert {"tasks", "status", "cancel", "retry"} <= commands

    rc_h, help_data, err_h = run_cli_subprocess(["help", "agents"])
    assert rc_h == 0, err_h
    assert help_data["ok"] is True
    assert {"message", "ask", "request_task", "close"} <= set(help_data.get("operations", {}).keys())


@pytest.mark.tier1
def test_r2_tier1_worker_capabilities_expose_proactive_and_task_control():
    """capabilities() for agent_worker_id allows proactive communication and task lifecycle control."""
    worker_ctx = {"agent_worker_id": "worker-1", "main_agent": False, "is_master": False}
    caps = capabilities(worker_ctx)
    assert {"read", "report", "message", "ask", "request_task", "close"} <= set(caps.get("agents", []))
    for cmd in ("tasks", "status", "cancel", "retry"):
        assert cmd in caps, f"Worker capabilities missing task control command: {cmd}"


@pytest.mark.tier1
def test_r2_tier1_preset_and_skill_files_prohibited_words_free():
    """All updated subagent/console/skill presets must contain zero stiff prohibited words."""
    src_root = get_src_root()
    hits = {}
    for rel in PRESET_FILES:
        path = src_root / rel
        assert path.is_file(), f"Missing preset file: {path}"
        text = path.read_text(encoding="utf-8")
        found = PROHIBITED_RE.findall(text)
        if found:
            hits[rel] = found
    assert not hits, f"Prohibited words found in presets: {hits}"


@pytest.mark.tier1
def test_r2_tier1_preset_and_skill_files_no_ai_tool_self_reference():
    """Presets and docs must keep natural human-like phrasing without AI/tool self-references."""
    src_root = get_src_root()
    hits = {}
    for rel in PRESET_FILES:
        text = (src_root / rel).read_text(encoding="utf-8")
        found = AI_TOOL_PHRASING_RE.findall(text)
        if found:
            hits[rel] = found
    assert not hits, f"AI/tool self-referential phrasing found in presets: {hits}"


@pytest.mark.tier1
def test_r2_tier1_presets_include_active_collaboration_guidance():
    """Subagent runtime & console docs guide active messaging, inquiry, task requests, and lifecycle control."""
    src_root = get_src_root()
    worker_rules = (src_root / "subagent_runtime.py").read_text(encoding="utf-8")
    main_md = (src_root / "console_tools" / "MAIN.md").read_text(encoding="utf-8")
    api_md = (src_root / "console_tools" / "API.md").read_text(encoding="utf-8")

    combined = "\n".join([worker_rules, main_md, api_md])
    for keyword in ("message", "ask", "request_task", "close", "cancel", "retry"):
        assert keyword in combined, f"Missing active collaboration guidance for {keyword}"


# ---------------------------------------------------------------------------
# Tier 2: Single-feature E2E subprocess CLI & SQLite state verification (>= 5)
# ---------------------------------------------------------------------------


@pytest.mark.tier2
def test_r2_tier2_worker_proactive_message_ask_request_task_cli(tmp_path: Path):
    """Worker subprocess CLI can proactively message, ask requirements, and request follow-up tasks."""
    db_path = tmp_path / "console.sqlite3"
    broker = ConsoleBroker(db_path)
    _, master_token = _issue_master_context(broker, tmp_path)
    mailbox = AgentMailbox(broker)
    worker = mailbox.operate(master_token, "create", name="线索搭档", task_type="search", text="核对日志线索")
    worker_id = worker["id"]

    w_ctx, _ = issue_worker_context(broker, tmp_path, worker_id=worker_id, input_id=worker["message_id"])

    rc1, res1, err1 = run_cli_subprocess(["agents", "message", "--context-file", str(w_ctx), "--text", "已找到第一组时间线记录，先同步过去。"])
    assert rc1 == 0 and res1["ok"] is True, (res1, err1)

    rc2, res2, err2 = run_cli_subprocess(["agents", "ask", "--context-file", str(w_ctx), "--text", "这份汇总需要附上原始时间戳吗？"])
    assert rc2 == 0 and res2["ok"] is True, (res2, err2)

    rc3, res3, err3 = run_cli_subprocess(["agents", "request_task", "--context-file", str(w_ctx), "--text", "希望能再安排核对昨天下午的归档。"])
    assert rc3 == 0 and res3["ok"] is True, (res3, err3)

    with sqlite3.connect(db_path) as conn:
        rows = conn.execute(
            "SELECT direction, text FROM agent_mail WHERE agent_id=? AND direction='to_main' ORDER BY seq ASC",
            (worker_id,),
        ).fetchall()
    joined = "\n".join(r[1] for r in rows)
    assert "第一组时间线记录" in joined
    assert "原始时间戳" in joined
    assert "昨天下午的归档" in joined


@pytest.mark.tier2
def test_r2_tier2_worker_read_report_and_self_close_cli(tmp_path: Path):
    """Worker reads assigned mail, reports final outcome, and closes its own session via CLI."""
    db_path = tmp_path / "console.sqlite3"
    broker = ConsoleBroker(db_path)
    _, master_token = _issue_master_context(broker, tmp_path)
    mailbox = AgentMailbox(broker)
    worker = mailbox.operate(master_token, "create", name="整理搭档", task_type="task", text="整理本周总结")
    worker_id = worker["id"]
    w_ctx, _ = issue_worker_context(broker, tmp_path, worker_id=worker_id, input_id=worker["message_id"])

    rc_read, res_read, err_read = run_cli_subprocess(["agents", "read", "--context-file", str(w_ctx)])
    assert rc_read == 0 and res_read["ok"] is True, (res_read, err_read)
    assert any("整理本周总结" in str(m.get("text", "")) for m in res_read.get("messages", []))

    rc_rep, res_rep, err_rep = run_cli_subprocess(
        ["agents", "report", "--context-file", str(w_ctx), "--text", "本周总结已整理完成。", "--finish", "true"]
    )
    assert rc_rep == 0 and res_rep["ok"] is True, (res_rep, err_rep)

    rc_cls, res_cls, err_cls = run_cli_subprocess(["agents", "close", "--context-file", str(w_ctx)])
    assert rc_cls == 0 and res_cls["ok"] is True, (res_cls, err_cls)
    assert res_cls.get("state") in ("closing", "closed")

    with sqlite3.connect(db_path) as conn:
        agent_row = conn.execute("SELECT state FROM agents WHERE id=?", (worker_id,)).fetchone()
    assert agent_row is not None and agent_row[0] in ("closing", "closed")


@pytest.mark.tier2
def test_r2_tier2_worker_task_control_tasks_status_cancel_retry_cli(tmp_path: Path):
    """Worker can list its tasks, inspect status, cancel a queued task, and retry it cleanly."""
    db_path = tmp_path / "console.sqlite3"
    broker = ConsoleBroker(db_path)
    _, master_token = _issue_master_context(broker, tmp_path)
    mailbox = AgentMailbox(broker)
    worker = mailbox.operate(master_token, "create", name="执行搭档", task_type="task", text="初始任务")
    worker_id = worker["id"]
    sent = mailbox.operate(master_token, "send", agent_id=worker_id, text="第二条待取消任务")
    task_id = sent.get("task_id") or f"agent:{worker_id}:{sent['message_id']}"

    w_ctx, _ = issue_worker_context(broker, tmp_path, worker_id=worker_id, input_id=worker["message_id"])

    rc_list, res_list, err_list = run_cli_subprocess(["tasks", "--context-file", str(w_ctx)])
    assert rc_list == 0 and res_list["ok"] is True, (res_list, err_list)
    listed_ids = {t.get("id") for t in res_list.get("tasks", [])}
    assert task_id in listed_ids

    rc_st, res_st, err_st = run_cli_subprocess(["status", "--context-file", str(w_ctx), "--request-id", task_id])
    assert rc_st == 0 and res_st["ok"] is True, (res_st, err_st)
    assert res_st.get("id") == task_id

    rc_can, res_can, err_can = run_cli_subprocess(["cancel", "--context-file", str(w_ctx), "--request-id", task_id])
    assert rc_can == 0 and res_can["ok"] is True, (res_can, err_can)
    assert res_can.get("state") in ("cancelled", "cancel_requested")

    rc_ret, res_ret, err_ret = run_cli_subprocess(["retry", "--context-file", str(w_ctx), "--request-id", task_id])
    assert rc_ret == 0 and res_ret["ok"] is True, (res_ret, err_ret)
    assert res_ret.get("state") in ("queued", "submitted", "running")


@pytest.mark.tier2
def test_r2_tier2_cross_worker_isolation_boundary(tmp_path: Path):
    """Worker A cannot inspect, cancel, or retry Worker B's tasks or close Worker B."""
    db_path = tmp_path / "console.sqlite3"
    broker = ConsoleBroker(db_path)
    _, master_token = _issue_master_context(broker, tmp_path)
    mailbox = AgentMailbox(broker)
    w_a = mailbox.operate(master_token, "create", name="搭档甲", task_type="task", text="任务甲")
    w_b = mailbox.operate(master_token, "create", name="搭档乙", task_type="task", text="任务乙")

    ctx_a, _ = issue_worker_context(broker, tmp_path, worker_id=w_a["id"], input_id=w_a["message_id"])
    task_b = w_b.get("task_id") or f"agent:{w_b['id']}:{w_b['message_id']}"

    for cmd in (
        ["status", "--context-file", str(ctx_a), "--request-id", task_b],
        ["cancel", "--context-file", str(ctx_a), "--request-id", task_b],
        ["retry", "--context-file", str(ctx_a), "--request-id", task_b],
    ):
        rc, res, _ = run_cli_subprocess(cmd)
        assert rc != 0 and res.get("ok") is False, f"Worker A unexpectedly accessed Worker B via {cmd}: {res}"

    # Verify Worker B's task remains untouched
    with sqlite3.connect(db_path) as conn:
        row = conn.execute("SELECT state FROM agent_mail WHERE agent_id=? AND seq=?", (w_b["id"], w_b["message_id"])).fetchone()
    assert row is not None and row[0] == "queued"


@pytest.mark.tier2
def test_r2_tier2_worker_invalid_arguments_and_missing_task_boundaries(tmp_path: Path):
    """Missing required flags or nonexistent task IDs return clean non-zero JSON error receipts."""
    db_path = tmp_path / "console.sqlite3"
    broker = ConsoleBroker(db_path)
    _, master_token = _issue_master_context(broker, tmp_path)
    mailbox = AgentMailbox(broker)
    worker = mailbox.operate(master_token, "create", name="边界搭档", task_type="task", text="基础任务")
    w_ctx, _ = issue_worker_context(broker, tmp_path, worker_id=worker["id"], input_id=worker["message_id"])

    rc_arg, res_arg, _ = run_cli_subprocess(["agents", "message", "--context-file", str(w_ctx)])
    assert rc_arg == 2 and res_arg["ok"] is False

    rc_nf, res_nf, _ = run_cli_subprocess(["status", "--context-file", str(w_ctx), "--request-id", "nonexistent-task-999"])
    assert rc_nf == 1 and res_nf["ok"] is False


@pytest.mark.tier2
def test_r2_tier2_closed_worker_rejects_further_proactive_actions(tmp_path: Path):
    """Once a worker closes its session, subsequent proactive CLI actions fail cleanly without DB corruption."""
    db_path = tmp_path / "console.sqlite3"
    broker = ConsoleBroker(db_path)
    _, master_token = _issue_master_context(broker, tmp_path)
    mailbox = AgentMailbox(broker)
    worker = mailbox.operate(master_token, "create", name="收尾搭档", task_type="task", text="收尾检查")
    w_ctx, _ = issue_worker_context(broker, tmp_path, worker_id=worker["id"], input_id=worker["message_id"])

    rc_cls, res_cls, err_cls = run_cli_subprocess(["agents", "close", "--context-file", str(w_ctx)])
    assert rc_cls == 0 and res_cls["ok"] is True, (res_cls, err_cls)

    rc_after, res_after, _ = run_cli_subprocess(["agents", "message", "--context-file", str(w_ctx), "--text", "关闭后尝试发消息"])
    assert rc_after != 0 and res_after["ok"] is False

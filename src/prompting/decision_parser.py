# -*- coding: utf-8 -*-
"""Robust AI decision & reply parser with balanced-JSON extraction and thought stripping."""
from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
import json
import re
from typing import Any, Dict, Optional


@dataclass
class AIDecisionResult:
    """AI group-chat participation decision, interaction action, and reply content."""

    should_reply: bool = False
    action: str = "none"  # "at", "quote", "both", "none", "skill"
    reply_text: str = ""
    reason: str = ""
    target_user_id: Optional[str] = None
    target_msg_id: Optional[str] = None
    skill_name: Optional[str] = None
    skill_params: Optional[Dict[str, Any]] = None
    messages: list = field(default_factory=list)
    tasks: list = field(default_factory=list)
    deliver_files: Optional[list] = None

    def format_final_message(self) -> str:
        """Assemble CQ prefix (@ and reply quote) around clean reply text."""
        clean_reply = (self.reply_text or "").strip()
        if not clean_reply:
            return ""

        prefix_parts = []
        if self.action in ("quote", "both") and self.target_msg_id and str(self.target_msg_id).strip() not in ("", "0"):
            if f"[CQ:reply,id={self.target_msg_id}]" not in clean_reply:
                prefix_parts.append(f"[CQ:reply,id={self.target_msg_id}]")

        if self.action in ("at", "both") and self.target_user_id and str(self.target_user_id).strip():
            if f"[CQ:at,qq={self.target_user_id}]" not in clean_reply:
                prefix_parts.append(f"[CQ:at,qq={self.target_user_id}]")

        if prefix_parts:
            return "".join(prefix_parts) + " " + clean_reply
        return clean_reply


def _extract_balanced_braces(text: str, start_idx: int) -> Optional[str]:
    depth = 0
    in_str = False
    escape = False
    for i in range(start_idx, len(text)):
        ch = text[i]
        if escape:
            escape = False
            continue
        if ch == "\\":
            escape = True
            continue
        if ch == '"':
            in_str = not in_str
            continue
        if not in_str:
            if ch == "{":
                depth += 1
            elif ch == "}":
                depth -= 1
                if depth == 0:
                    return text[start_idx : i + 1]
    return None


def _try_parse_json_dict(s: str) -> Optional[dict]:
    s = s.strip()
    with contextlib.suppress(ValueError, TypeError):
        data = json.loads(s)
        if isinstance(data, dict):
            return data
    with contextlib.suppress(ValueError, TypeError):
        fixed = re.sub(r",\s*([\]}])", r"\1", s)
        data = json.loads(fixed)
        if isinstance(data, dict):
            return data
    return None


def _extract_json_candidate(text: str) -> Optional[dict]:
    if not text:
        return None

    code_blocks = re.findall(r"```(?:json)?\s*([\s\S]*?)\s*```", text, re.IGNORECASE)
    for block in code_blocks:
        b = block.strip()
        parsed = _try_parse_json_dict(b)
        if parsed:
            return parsed
        idx = b.find("{")
        if idx != -1:
            snippet = _extract_balanced_braces(b, idx)
            if snippet:
                parsed = _try_parse_json_dict(snippet)
                if parsed:
                    return parsed

    for key in ('"should_reply"', "'should_reply'", '"reply"', "'reply'"):
        pos = text.find(key)
        if pos != -1:
            start_brace = text.rfind("{", 0, pos + 1)
            if start_brace != -1:
                snippet = _extract_balanced_braces(text, start_brace)
                if snippet:
                    parsed = _try_parse_json_dict(snippet)
                    if parsed:
                        return parsed

    idx = text.find("{")
    while idx != -1:
        snippet = _extract_balanced_braces(text, idx)
        if snippet:
            parsed = _try_parse_json_dict(snippet)
            if parsed and ("should_reply" in parsed or "reply" in parsed or "action" in parsed):
                return parsed
        idx = text.find("{", idx + 1)

    return None


def _strip_thought_safe(text: str) -> str:
    raw = str(text or "")
    if not raw or ("<" not in raw and "潜台词" not in raw):
        return raw.strip()
    try:
        from web_gemini_agent.tag_parser import strip_inner_thought
        cleaned, _ = strip_inner_thought(raw)
        return cleaned.strip()
    except Exception:
        return re.sub(r"<thought>[\s\S]*?</thought>", "", raw, flags=re.IGNORECASE).strip()


def parse_ai_decision_and_reply(
    raw_response: str,
    default_should_reply: bool = False,
    is_at_bot: bool = False,
    is_master: bool = False,
    default_user_id: str = "",
    default_msg_id: str = "",
) -> AIDecisionResult:
    """Parse AI response into structured participation decision and clean dialogue."""
    clean = (raw_response or "").strip()
    if not clean:
        return AIDecisionResult(should_reply=False, reason="模型返回为空")

    parsed_json = _extract_json_candidate(clean)

    if isinstance(parsed_json, dict):
        should_rep = parsed_json.get("should_reply")
        reply_content = _strip_thought_safe(
            str(parsed_json.get("reply", "") or parsed_json.get("content", "") or "")
        )
        messages = []
        for item in parsed_json.get("messages", []) if isinstance(parsed_json.get("messages"), list) else []:
            item = {"text": item} if isinstance(item, str) else item
            if not isinstance(item, dict):
                continue
            item_text = _strip_thought_safe(str(item.get("text") or item.get("reply") or ""))
            if not item_text:
                continue
            action = item.get("action", "none")
            messages.append({
                "text": item_text,
                "action": action if action in ("none", "at", "quote", "both") else "none",
                "target_user_id": str(item.get("target_user_id") or default_user_id),
                "target_msg_id": str(item.get("target_msg_id") or default_msg_id),
            })
        if messages:
            reply_content = "\n".join(item["text"] for item in messages)
        tasks = parsed_json.get("tasks") if isinstance(parsed_json.get("tasks"), list) else []
        files = parsed_json.get("deliver_files") if isinstance(parsed_json.get("deliver_files"), list) else None
        if tasks and not reply_content and should_rep is not False:
            return AIDecisionResult(should_reply=False, tasks=tasks[:3], reason="任务交给控制台后台执行")

        if should_rep is False:
            raw_action = str(parsed_json.get("action", "none") or "none").strip().lower()
            return AIDecisionResult(
                should_reply=False,
                action=raw_action or "none",
                reason=str(parsed_json.get("reason", "AI 判定不参与当前话题")),
                target_user_id=default_user_id,
                target_msg_id=default_msg_id,
                tasks=tasks[:3],
            )

        action = str(parsed_json.get("action", "none")).lower()
        if action not in ("at", "quote", "both", "none", "skill"):
            action = "at" if is_at_bot else "none"

        from skills.manager import default_skill_manager
        skill_inv = default_skill_manager.parse_skill_invocation(parsed_json)
        s_name, s_params = skill_inv if skill_inv else (None, None)

        if reply_content or s_name:
            return AIDecisionResult(
                should_reply=True,
                action=action,
                reply_text=reply_content,
                reason=str(parsed_json.get("reason", "")),
                target_user_id=default_user_id,
                target_msg_id=default_msg_id,
                skill_name=s_name,
                skill_params=s_params,
                messages=messages,
                tasks=tasks[:3],
                deliver_files=files,
            )

        return AIDecisionResult(
            should_reply=False,
            action=action,
            reason=str(parsed_json.get("reason", "JSON 响应缺少可发送正文，安全静默跳过")),
            target_user_id=default_user_id,
            target_msg_id=default_msg_id,
            tasks=tasks[:3],
            deliver_files=files,
        )

    clean = _strip_thought_safe(clean)
    if not clean:
        return AIDecisionResult(should_reply=False, reason="仅含内心潜台词，安全留白")

    quiet_markers = (
        "[PASS]", "[IGNORE]", "[不回复]", "[保持安静]", "保持沉默",
        "不参与回复", "无需插话", "不适合插话", '"should_reply": false',
    )
    if any(tag in clean for tag in quiet_markers):
        if not is_master and not is_at_bot:
            return AIDecisionResult(
                should_reply=False,
                reason="AI 明确指示保持安静",
                target_user_id=default_user_id,
                target_msg_id=default_msg_id,
            )

    if is_master or is_at_bot or default_should_reply:
        default_action = "at" if is_at_bot else "none"
        return AIDecisionResult(
            should_reply=True,
            action=default_action,
            reply_text=clean,
            target_user_id=default_user_id,
            target_msg_id=default_msg_id,
        )

    return AIDecisionResult(
        should_reply=False,
        reason="AI 未输出有效参聊决策，安全静默跳过",
        target_user_id=default_user_id,
        target_msg_id=default_msg_id,
    )

"""Adaptive model tier & thinking-effort routing for Agent and WebChat backends.

Uses cheap, low-thinking models for simple chat and formatting turns, escalating
to higher-tier models and deeper thinking effort only when stuck, retrying after
failures, or handling explicitly complex/deep tasks.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Literal, Optional

from pydantic import BaseModel, Field

ThinkingEffort = Literal["minimal", "low", "medium", "high"]
RouteTier = Literal["simple", "standard", "escalation"]

_COMPLEX_HINT_RE = re.compile(
    r"(?:架构|重构|深度分析|全面调研|详细报告|完整实现|算法证明|多步推理|调试|排查|源码审计|"
    r"root\s*cause|architecture|refactor|deep\s*research|proof|benchmark|security\s*audit)",
    re.I,
)


class ModelRoutingConfig(BaseModel):
    enabled: bool = Field(
        default=True,
        description="开启分层模型与思考强度路由：简单对话用轻量模型+低思考，卡住或复杂任务自动升级高阶模型",
    )
    simple_model: str = Field(
        default="flash_lite",
        min_length=1,
        max_length=120,
        description="简单问答、短输出与常规闲聊使用的轻量模型",
    )
    simple_thinking: ThinkingEffort = Field(
        default="low",
        description="简单任务使用的思考强度 (minimal/low/medium/high)",
    )
    standard_model: str = Field(
        default="flash",
        min_length=1,
        max_length=120,
        description="常规工具调用与中等长度任务使用的标准模型",
    )
    standard_thinking: ThinkingEffort = Field(
        default="medium",
        description="标准任务使用的思考强度 (minimal/low/medium/high)",
    )
    escalation_model: str = Field(
        default="pro",
        min_length=1,
        max_length=120,
        description="卡住、连续失败或深度复杂任务时升级调用的高阶模型",
    )
    escalation_thinking: ThinkingEffort = Field(
        default="high",
        description="高阶模型升级时使用的思考强度 (minimal/low/medium/high)",
    )
    escalate_after_failures: int = Field(
        default=2,
        ge=1,
        le=10,
        description="连续失败或卡住达到此次数后自动升级至高阶模型",
    )
    simple_char_threshold: int = Field(
        default=180,
        ge=20,
        le=4000,
        description="判定为简单输入的字数阈值（不含复杂任务关键词且无多轮工具调用）",
    )
    web_simple_model: str = Field(
        default="",
        max_length=80,
        description="可选：网页端简单对话优先切换的模型标签（留空则沿用页面当前模型）",
    )
    web_escalation_model: str = Field(
        default="",
        max_length=80,
        description="可选：网页端复杂/卡住任务升级切换的模型标签（如 Pro / Thinking）",
    )


@dataclass(frozen=True)
class RouteDecision:
    tier: RouteTier
    model: str
    thinking: ThinkingEffort
    web_model: str = ""
    reason: str = ""
    escalated: bool = False


def select_model_route(
    routing: Optional[ModelRoutingConfig],
    *,
    task_kind: str = "chat",
    text: str = "",
    failure_count: int = 0,
    stuck: bool = False,
    continuation: int = 0,
    has_tools: bool = False,
    is_complex: bool = False,
    fallback_model: str = "flash",
) -> RouteDecision:
    """Choose the cheapest sufficient model + thinking effort, escalating only when stuck or complex."""
    cfg = routing if isinstance(routing, ModelRoutingConfig) else ModelRoutingConfig()
    if not cfg.enabled:
        return RouteDecision(
            tier="standard",
            model=fallback_model or cfg.standard_model,
            thinking=cfg.standard_thinking,
            web_model="",
            reason="routing_disabled",
            escalated=False,
        )

    failures = max(0, int(failure_count or 0))
    cont = max(0, int(continuation or 0))
    clean_text = str(text or "").strip()
    kind = str(task_kind or "chat").strip().lower()

    # Escalate ONLY when genuinely stuck, repeatedly failing, or explicitly deep/complex.
    if stuck or failures >= cfg.escalate_after_failures or cont >= 2:
        reason = "stuck" if stuck else f"failures={failures}" if failures >= cfg.escalate_after_failures else f"continuation={cont}"
        return RouteDecision(
            tier="escalation",
            model=cfg.escalation_model,
            thinking=cfg.escalation_thinking,
            web_model=cfg.web_escalation_model,
            reason=reason,
            escalated=True,
        )

    if is_complex or kind in ("deep_research", "complex", "audit", "debug_escalation"):
        return RouteDecision(
            tier="escalation",
            model=cfg.escalation_model,
            thinking=cfg.escalation_thinking,
            web_model=cfg.web_escalation_model,
            reason="complex_task",
            escalated=True,
        )

    # Simple tasks & lightweight outputs -> cheap model + low thinking effort.
    looks_complex = bool(_COMPLEX_HINT_RE.search(clean_text))
    if (
        kind in ("chat", "simple", "format", "summary", "proactive", "reply", "status", "memory")
        and not has_tools
        and not looks_complex
        and cont == 0
        and failures == 0
        and len(clean_text) <= cfg.simple_char_threshold
    ):
        return RouteDecision(
            tier="simple",
            model=cfg.simple_model,
            thinking=cfg.simple_thinking,
            web_model=cfg.web_simple_model,
            reason="simple_input",
            escalated=False,
        )

    # Standard work: moderate cost & medium thinking before ever escalating.
    return RouteDecision(
        tier="standard",
        model=cfg.standard_model,
        thinking=cfg.standard_thinking,
        web_model=cfg.web_simple_model if kind == "chat" else "",
        reason="standard_task",
        escalated=False,
    )


def resolve_backend_model(backend: str, decision: RouteDecision, app_config=None) -> tuple[str, str]:
    """Map a RouteDecision to concrete (model_id, reasoning_effort) for the target backend."""
    kind = str(backend or "").strip().lower()
    if kind == "deepseek_harness":
        dsh = getattr(app_config, "deepseek_harness", None)
        aliases = getattr(dsh, "model_aliases", None) or {
            "flash": "deepseek-v4-flash",
            "pro": "deepseek-v4-pro",
            "flash_lite": "deepseek-v4-flash",
        }
        model_id = aliases.get(decision.model, decision.model)
        effort_map = {"minimal": "low", "low": "low", "medium": "medium", "high": "high"}
        return model_id, effort_map.get(decision.thinking, "medium")
    if kind == "agy_cli":
        agy = getattr(app_config, "agy_cli", None)
        aliases = getattr(agy, "model_aliases", None) or {
            "flash_lite": "gemini-4-hydrogen-low",
            "flash": "gemini-4-hydrogen-medium",
            "pro": "gemini-4-neon-high",
        }
        model_id = aliases.get(decision.model, decision.model)
        effort_map = {"minimal": "low", "low": "low", "medium": "medium", "high": "high"}
        return model_id, effort_map.get(decision.thinking, "medium")
    if kind == "antigravity":
        valid = {"flash_lite", "flash", "pro"}
        model_id = decision.model if decision.model in valid else "flash"
        return model_id, decision.thinking
    if kind in ("web_gemini_manual", "web_gemini_dom", "web"):
        return decision.web_model or decision.model, decision.thinking
    if kind == "gemini_web_worker":
        gww = getattr(app_config, "gemini_web_worker", None)
        default_mode = getattr(gww, "default_task_mode", "task")
        mode_map = {"flash_lite": "fast", "flash": default_mode, "pro": "pro"}
        return mode_map.get(decision.model, default_mode), decision.thinking
    return decision.model, decision.thinking

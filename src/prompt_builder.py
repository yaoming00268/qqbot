# -*- coding: utf-8 -*-
"""Facade re-exporting the modularized `prompting` package for full compatibility."""
from __future__ import annotations

from prompting.composer import (
    PromptContext,
    _compose_shared_user_sections,
    _slang_prompt_section,
    compose_autonomous_decision_prompt,
    compose_chat_system_prompt,
    compose_incremental_message,
    compose_system_prompt,
    compose_unified_system_prompt,
    compose_user_prompt,
    resolve_active_persona_prompt,
)
from prompting.decision_parser import (
    AIDecisionResult,
    _extract_balanced_braces,
    _extract_json_candidate,
    _strip_thought_safe,
    _try_parse_json_dict,
    parse_ai_decision_and_reply,
)
from prompting.rules import (
    CHAT_OUTPUT_RULES,
    COMPACT_COMPANION_RULE,
    COMPANION_STYLE_RULES,
    INNER_THOUGHT_PROTOCOL_RULES,
    JSON_DECISION_RULES,
    REPLY_STYLE_RULES,
    TOOL_OFFLOAD_HINT,
)
from prompting.safety import (
    _ACTION_KEYWORDS_PATTERN,
    _EXPLANATORY_PATTERNS,
    _PREACHING_PATTERNS,
    _SAFETY_RISK_PATTERNS,
    check_safety_policy_risk,
    deflect_preaching,
    is_action_description,
    is_preaching_or_canned_safety,
    strip_action_descriptions,
)

__all__ = [
    "AIDecisionResult",
    "CHAT_OUTPUT_RULES",
    "COMPACT_COMPANION_RULE",
    "COMPANION_STYLE_RULES",
    "INNER_THOUGHT_PROTOCOL_RULES",
    "JSON_DECISION_RULES",
    "PromptContext",
    "REPLY_STYLE_RULES",
    "TOOL_OFFLOAD_HINT",
    "check_safety_policy_risk",
    "compose_autonomous_decision_prompt",
    "compose_chat_system_prompt",
    "compose_incremental_message",
    "compose_system_prompt",
    "compose_unified_system_prompt",
    "compose_user_prompt",
    "deflect_preaching",
    "is_action_description",
    "is_preaching_or_canned_safety",
    "parse_ai_decision_and_reply",
    "resolve_active_persona_prompt",
    "strip_action_descriptions",
]

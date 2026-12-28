"""Advisory answer depth, asymmetric human rhythm budgeting, and anti-cliché checks (QQBot v2.1)."""
from __future__ import annotations

from dataclasses import dataclass
import re
from typing import Any, List, Optional, Sequence


_CONCISE_RE = re.compile(
    r"(?:只用|就用|用)?一句话(?:回答|说明|概括|总结|说清|就行|即可)|简短(?:点|回答|说明)|少说(?:点)|不要太长|只要结论|\b(?:briefly|short answer)\b",
    re.I,
)
_EXPANDED_RE = re.compile(
    r"详细|展开|多说|解释|分析|为什么|为何|怎么办|怎么(?:做|办|用|改|解决|设置)|如何|步骤|教程|"
    r"对比|比较|原因|建议|讲讲|聊聊|推导|举例|难受|焦虑|委屈|崩溃|压力很大|求助|"
    r"\b(?:why|how|explain|compare|steps|detail|help)\b",
    re.I,
)
_COMMAND_PREFIX_RE = re.compile(r"^\s*[/!！](?:code|search|help|remind|digest|roll|choose|fortune|poll|vote|radar|plugin|plugins|status|memory)\b", re.I)
_TRIVIAL_CHATTER_RE = re.compile(
    r"^(?:哈哈+|笑死|草+|6+|？+|\?+|确实|行吧|好耶|okk?|收到|牛逼|离谱|啊这|emmm+|哦+|嗯+|寄+|典+|乐+)[\s!！?？。.~～]*$",
    re.I,
)
_AI_CLICHE_PATTERNS = (
    re.compile(r"(?:首先|其次|再次|最后|总而言之|综上所述)[，,：:]"),
    re.compile(r"作为(?:一个|一名)?(?:AI|人工智能|语言模型|机器人助手)"),
    re.compile(r"希望(?:这|以上|我的回答)能帮(?:助)?到你"),
    re.compile(r"如果你还有(?:任何|其他)(?:问题|疑问).*随时(?:告诉|问)我"),
    re.compile(r"请注意劳逸结合|多喝温水|祝你生活愉快"),
)


def reply_style(text, messages=()):
    # Latest instructions win; unrelated earlier chatter cannot impose brevity.
    text = str(text or "")
    if _CONCISE_RE.search(text):
        return "concise"
    if _EXPANDED_RE.search(text) or len(re.findall(r"[?？]", text)) > 1 or len(text) > 240:
        return "expanded"
    return "casual"


@dataclass
class AsymmetricRhythmPlan:
    """QQBot v2.1 asymmetric rhythm budget (targeting ~80% <= 60 chars / silence in casual chat)."""
    tier: str  # "micro" (0-15), "casual_short" (15-60), "engaged" (60-180), "deep" (180+)
    target_chars_min: int
    target_chars_max: int
    max_bubbles: int
    prefer_sticker_or_skip: bool = False
    exempt_from_compression: bool = False
    prompt_hint: str = ""


def plan_reply_rhythm(
    text: str,
    messages: Sequence[Any] = (),
    *,
    mood: Optional[Any] = None,
    is_master: bool = False,
    is_command: bool = False,
    interest_hit: bool = False,
) -> AsymmetricRhythmPlan:
    """Compute human-like asymmetric length & bubble rhythm budget with anti-runaway guardrails."""
    raw = str(text or "").strip()
    style = reply_style(raw, messages)
    energy = float(getattr(mood, "energy", 0.75)) if mood is not None else 0.75
    arousal = float(getattr(mood, "arousal", 0.40)) if mood is not None else 0.40

    # Guardrail: commands and explicit master questions are exempt from short-reply compression.
    if is_command or _COMMAND_PREFIX_RE.match(raw):
        return AsymmetricRhythmPlan(
            tier="deep",
            target_chars_min=40,
            target_chars_max=1200,
            max_bubbles=4,
            exempt_from_compression=True,
            prompt_hint="命令或工具任务：准确完整交付结果，不刻意压短。",
        )

    if style == "concise":
        return AsymmetricRhythmPlan(
            tier="micro",
            target_chars_min=4,
            target_chars_max=30,
            max_bubbles=1,
            prompt_hint="对方要求简短：一两句直给结论，不废话。",
        )

    if style == "expanded" or (is_master and ("?" in raw or "？" in raw)):
        return AsymmetricRhythmPlan(
            tier="deep" if len(raw) > 80 or interest_hit else "engaged",
            target_chars_min=60,
            target_chars_max=480 if is_master else 260,
            max_bubbles=3,
            exempt_from_compression=bool(is_master),
            prompt_hint="实质提问或走心话题：把关键信息讲透，可自然分 2-3 条气泡，拒绝总分总客服腔。",
        )

    if interest_hit or arousal >= 0.72:
        return AsymmetricRhythmPlan(
            tier="engaged",
            target_chars_min=35,
            target_chars_max=160,
            max_bubbles=3,
            prompt_hint="撞到感兴趣的话题：可以多聊两句，自然分 2-3 个短气泡，带出自己的真实看法。",
        )

    if _TRIVIAL_CHATTER_RE.match(raw) or (energy < 0.38 and len(raw) <= 24):
        return AsymmetricRhythmPlan(
            tier="micro",
            target_chars_min=0,
            target_chars_max=15,
            max_bubbles=1,
            prefer_sticker_or_skip=True,
            prompt_hint="轻松刷梗或低精力时段：极短反应（0-15字）、回表情包或直接留白静默，别硬聊。",
        )

    return AsymmetricRhythmPlan(
        tier="casual_short",
        target_chars_min=10,
        target_chars_max=60,
        max_bubbles=2,
        prompt_hint="日常闲聊：控制在 15-60 字，1-2 条碎气泡，先顺着情绪接一句再自然展开，别写长段总结。",
    )


def compute_bubble_delays(
    bubbles: Sequence[str],
    *,
    energy: float = 0.75,
    min_delay: float = 1.2,
    max_delay: float = 3.5,
) -> List[float]:
    """Compute realistic typing/thinking pauses (in seconds) between consecutive reply bubbles."""
    if not bubbles:
        return []
    delays: List[float] = [0.0]
    fatigue_mult = 1.0 + max(0.0, (0.6 - float(energy))) * 0.65
    for text in bubbles[1:]:
        length = len(str(text or "").strip())
        raw_delay = (0.9 + min(length, 80) * 0.028) * fatigue_mult
        delays.append(round(max(min_delay, min(max_delay, raw_delay)), 2))
    return delays


def detect_ai_cliche(text: str) -> List[str]:
    """Detect robotic/customer-service clichés for telemetry and anti-AI-flavor QA."""
    raw = str(text or "")
    hits: List[str] = []
    for pat in _AI_CLICHE_PATTERNS:
        m = pat.search(raw)
        if m:
            hits.append(m.group(0))
    return hits

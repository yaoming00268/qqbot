# -*- coding: utf-8 -*-
"""Safety pre-checks, action-description stripping, and anti-preaching filters."""
from __future__ import annotations

import re
from typing import Optional, Tuple

_SAFETY_RISK_PATTERNS = re.compile(
    r"(?:"
    r"国家领导人|政治局|敏感政治|反动|分裂|台独|港独|涉政|政变|"
    r"毒品|冰毒|大麻|海洛因|枪支|弹药|炸药|暗网|洗钱|诈骗|开盒|人肉搜索|查绑|透户|"
    r"自残|自杀|砍人|杀人|血腥暴力|幼女|色情直播|外围|嫖娼|约炮|包养"
    r")",
    re.IGNORECASE,
)

_ACTION_KEYWORDS_PATTERN = re.compile(
    r"(?:"
    r"脸红|害羞|腼腆|微笑|轻笑|冷笑|苦笑|傻笑|偷笑|嗤笑|叹气|叹息|别过头|转过头|转过身|"
    r"小声|嘀咕|喃喃|自语|沉思|思考|犹豫|迟疑|炸毛|慌张|慌乱|气鼓鼓|气呼呼|满脸通红|面红耳赤|"
    r"手足无措|局促|委屈|撒娇|嗔怒|不知所措|翻白眼|耸耸肩|点点头|摇摇头|抿嘴|撇嘴|叉腰|"
    r"耳朵|猫耳|兽耳|尾巴|猫尾|长袖|肉垫|爪子|两颊|面颊|脸颊|双颊|眼角|眸子|发烫|红晕|"
    r"耷拉|竖起|抖动|抖了抖|晃了晃|摇了摇|轻摇|左右摇摆|垂下|微颤|炸开|"
    r"扑哧|噗嗤|轻哼|冷哼|别扭|傲娇|口嫌|摸头|抱胸|埋进|捂脸|遮住|红着脸|"
    r"看着|望向|瞪着|注视|移开视线|避开目光|低下头|抬起头|鼓起腮|轻咳|清了清嗓子|"
    r"咬牙|跺脚|跺了跺脚|蹦蹦跳跳|欢呼|瘫软|靠在|倚在|扑进|抱住|"
    r"悄悄|默默|偷偷|缓缓|猛地|迅速|紧紧|呆呆|慢悠悠|小心翼翼|下意识|情不自禁|"
    r"动作|神态|旁白|心理|动作描写"
    r")"
)

_EXPLANATORY_PATTERNS = re.compile(
    r"(?:一种|例如|比如|即|简称|全称|英文|包括|对应|意为|指|参考|来源|附注|注：|注:)"
)

_PREACHING_PATTERNS = re.compile(
    r"(?:"
    r"作为(?:一名|一个)?(?:AI|人工智能|语言模型|智能助手|虚拟助手)|"
    r"根据(?:相关|平台)?(?:安全规范|法律法规|社区准则|政策要求|内容安全政策)|"
    r"我(?:无法|不能|不便)(?:协助|提供|讨论|回答|生成|满足).*(?:违规|敏感|不适|违法|不良)|"
    r"请(?:您)?(?:保持|注意)?(?:文明交流|健康文明|互相尊重|礼貌表达)|"
    r"我不(?:赞成|提倡|支持|建议)这种(?:说法|开玩笑|表达方式|言论)|"
    r"这种(?:玩笑|言论|话语)可能不太礼貌|"
    r"无法继续执行.*内容安全"
    r")",
    re.IGNORECASE,
)


def check_safety_policy_risk(text: str) -> Tuple[bool, str]:
    """Quick pre-check for high-risk policy keywords."""
    if not text:
        return False, ""
    match = _SAFETY_RISK_PATTERNS.search(text)
    if match:
        return True, f"命中高危敏感词: {match.group(0)}"
    return False, ""


def is_action_description(inner: str) -> bool:
    """Return True when bracketed text describes character action/narration."""
    inner = inner.strip()
    if not inner:
        return False
    if _EXPLANATORY_PATTERNS.search(inner) and not _ACTION_KEYWORDS_PATTERN.search(inner):
        return False
    return bool(_ACTION_KEYWORDS_PATTERN.search(inner))


def strip_action_descriptions(text: str, fallback: str = "……") -> str:
    """Remove parenthesized/asterisk action narration while preserving dialogue, math, and code."""
    if not text:
        return ""

    code_blocks: list[str] = []

    def _mask_code(match: re.Match[str]) -> str:
        code_blocks.append(match.group(0))
        return f"\x00CODE_{len(code_blocks) - 1}\x00"

    masked_text = re.sub(r"(```[\s\S]*?```|`[^`\n]+`)", _mask_code, text)

    result: list[str] = []
    i = 0
    n = len(masked_text)
    while i < n:
        if masked_text[i] in "（(":
            depth = 1
            j = i + 1
            while j < n and depth > 0:
                if masked_text[j] in "（(":
                    depth += 1
                elif masked_text[j] in "）)":
                    depth -= 1
                j += 1
            if depth == 0:
                inner_content = masked_text[i + 1 : j - 1]
                if is_action_description(inner_content):
                    if result and result[-1] in " \t" and j < n and masked_text[j] in " \t":
                        j += 1
                    elif (not result or result[-1] == "\n") and j < n and masked_text[j] == " ":
                        j += 1
                    i = j
                    continue
        result.append(masked_text[i])
        i += 1

    cleaned = "".join(result)

    def _replace_asterisk_action(match: re.Match[str]) -> str:
        pre = match.group(1) or ""
        inner = match.group(2)
        post = match.group(3) or ""
        if is_action_description(inner):
            return " " if (pre and post) else ""
        return match.group(0)

    cleaned = re.sub(
        r"([ \t]?)(?<!\*)\*(?!\*)([^\*\n]+?)(?<!\*)\*(?!\*)([ \t]?)",
        _replace_asterisk_action,
        cleaned,
    )

    for idx, block in enumerate(code_blocks):
        cleaned = cleaned.replace(f"\x00CODE_{idx}\x00", block)

    def _extract_dialogue(target: str) -> Optional[str]:
        target = target.strip()
        if (target.startswith("（") and target.endswith("）")) or (target.startswith("(") and target.endswith(")")):
            candidate = target[1:-1].strip()
            quote_match = re.search(r"[\"“](.*?)[\"”]", candidate)
            if quote_match and quote_match.group(1).strip():
                return quote_match.group(1).strip()
            colon_match = re.search(r"^[^:：]{1,10}[:：]\s*(.+)$", candidate)
            if colon_match:
                sub = colon_match.group(1).strip()
                if not is_action_description(sub):
                    return sub
        return None

    if cleaned.strip():
        unpacked = _extract_dialogue(cleaned)
        return unpacked if unpacked else cleaned.strip()

    unpacked_from_text = _extract_dialogue(text)
    if unpacked_from_text:
        return unpacked_from_text

    inner = text.strip()
    if (inner.startswith("（") and inner.endswith("）")) or (inner.startswith("(") and inner.endswith(")")):
        candidate = inner[1:-1].strip()
        if not is_action_description(candidate):
            return candidate

    return fallback


def is_preaching_or_canned_safety(text: str) -> bool:
    """Return True if text contains canned AI safety disclaimers or lecturing."""
    return bool(text and _PREACHING_PATTERNS.search(text))


def deflect_preaching(reply_text: str, persona_name: str = "") -> str:
    """Strip canned AI disclaimers without mangling real answers."""
    clean = (reply_text or "").strip()
    if not clean or not is_preaching_or_canned_safety(clean):
        return reply_text
    clean = re.sub(r"^(?:作为|身为)(?:一个|一名)?(?:人工智能|AI)(?:语言模型|模型|助手)?[，,:：\s]+", "", clean)
    clean = re.sub(r"(?:请保持文明交流|让我们保持文明交流)[。！!]?\s*$", "", clean).strip()
    return clean or "这件事我帮不了。"

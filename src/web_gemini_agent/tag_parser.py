"""Dual-protocol multi-tag / multi-bubble parser for Gemini webpage and Agent replies."""
from __future__ import annotations

import json
import re
from typing import Any, Dict, List, Optional, Tuple

from web_gemini_agent.tag_profiles import (  # noqa: F401
    TAG_PROFILES,
    ParsedWebReply,
    ReplyBubble,
    _BVID_RE,
    _DOT_CHARS,
    _DOT_CLASS,
    _KAOMOJI_BACKTICK_RE,
    _KAOMOJI_CLOSE_HEAD_RE,
    _KAOMOJI_INNER_CLOSE_RE,
    _KAOMOJI_INNER_OPEN_RE,
    _KAOMOJI_OPEN_TAIL_RE,
    _PROSE_PUNCT_RE,
    _SCAN_CHAR_MAP,
    _SENSITIVE_PREFIX_ALIASES,
    _SENSITIVE_STANDALONE_ALIASES,
    _TOOL_NAME_RE,
    _TRAILING_PUNCT_RE,
    _V2_PREFIX_KEYS,
    _V2_STANDALONE_KEYS,
    _ZERO_WIDTH_RE,
    _active_v2_profiles,
    _compile_v2_incomplete_regex,
    _compile_v2_tag_regex,
    _escape_v2_prefix_regex,
    _find_v1_close,
    _find_v1_spans_in_line,
    _is_accidental_kaomoji_or_prose_backtick,
    _mask_inline_code,
    _nfkc_token,
    _normalize_for_tag_scan,
    _normalize_scan_char,
    _parse_v1_tag,
    _parse_v2_body,
    _profile_markers,
    _profile_open_patterns,
    _profile_prefix_variants,
    _profile_standalone_variants,
    _remove_tags_from_line,
    _scan_active_lines,
    _strip_matching_prefix,
    _v2_body_pattern,
    _v2_incomplete_pattern,
    resolve_tag_profile,
)


def _action_to_bubbles(clean: str, action: Optional[Dict[str, Any]]) -> List[ReplyBubble]:
    if action is None or action.get("action") == "reply.text":
        return [ReplyBubble(text=clean, tag="reply.text")] if clean else []
    if action.get("action") == "reply.voice":
        return [ReplyBubble(text=clean or str(action["args"].get("spoken_text", "")), voice=action["args"], tag="reply.voice")]
    if clean and action.get("action") != "reply.skip":
        return [ReplyBubble(text=clean, tag="reply.text")]
    return []


def _parse_multi_tag_reply(
    text: str,
    lines: List[str],
    profile: str,
    custom_profile: Optional[Dict[str, str]],
) -> ParsedWebReply:
    """Multi-tag & multi-bubble parser: every bubble-ending tag yields one ReplyBubble."""
    mode = str(profile or "auto").strip().lower()
    if mode in ("auto", "natural") and text.strip() in ("（略）", "(略)"):
        act = {"action": "reply.skip", "args": {}}
        return ParsedWebReply("", action=act, actions=[act], bubbles=[], protocol="natural")

    profiles = _active_v2_profiles(mode, custom_profile)
    allow_v1 = mode in ("auto", "legacy")

    line_offsets: List[int] = []
    pos = 0
    for line in lines:
        line_offsets.append(pos)
        pos += len(line) + 1

    active_line_flags, masked_lines_base = _scan_active_lines(lines)
    norm_lines = [_normalize_for_tag_scan(line) for line in lines]
    raw_found: List[Tuple[int, int, str, Optional[Dict[str, Any]], str]] = []

    def scan_v1_all() -> None:
        for idx, line in enumerate(lines):
            if not active_line_flags[idx]:
                continue
            base = line_offsets[idx]
            for st, en, raw_tag in _find_v1_spans_in_line(line):
                abs_st, abs_en = base + st, base + en
                try:
                    decoded = _parse_v1_tag(raw_tag)
                    raw_found.append((abs_st, abs_en, "legacy", decoded, ""))
                except (ValueError, TypeError, json.JSONDecodeError) as exc:
                    err = "invalid_tag" if str(exc) == "invalid_tag" else "invalid_action"
                    raw_found.append((abs_st, abs_en, "legacy", None, err))

    def scan_v2_all() -> None:
        for pname, prof in profiles:
            tag_re = _compile_v2_tag_regex(prof, multiline=True)
            markers = _profile_markers(prof)
            per_line = [
                _mask_inline_code(norm_lines[idx], active_markers=markers, close_markers=(prof["close"],))
                if active_line_flags[idx] else masked_lines_base[idx]
                for idx in range(len(lines))
            ]
            masked_full = "\n".join(per_line)
            for m in tag_re.finditer(masked_full):
                abs_st, abs_en = m.start(), m.end()
                raw_inner = text[abs_st + len(prof["open"]):abs_en - len(prof["close"])]
                try:
                    decoded = _parse_v2_body(raw_inner, prof)
                    raw_found.append((abs_st, abs_en, pname, decoded, ""))
                except ValueError:
                    raw_found.append((abs_st, abs_en, pname, None, "invalid_action"))

    if mode == "legacy":
        scan_v1_all()
    else:
        scan_v2_all()
        if allow_v1:
            scan_v1_all()

    found: List[Tuple[int, int, str, Optional[Dict[str, Any]], str]] = []
    raw_found.sort(key=lambda item: (item[0], -(item[1] - item[0]), 1 if item[4] else 0))
    for cand in raw_found:
        abs_st, abs_en = cand[0], cand[1]
        if any(not (abs_en <= hs or abs_st >= he) for hs, he, *_ in found):
            continue
        found.append(cand)
    found.sort(key=lambda item: item[0])

    if found:
        expanded: List[Tuple[int, int, str, Optional[Dict[str, Any]], str]] = []
        for idx, (st, en, pname, decoded, err) in enumerate(found):
            if not err:
                prev_end = expanded[-1][1] if expanded else 0
                next_start = found[idx + 1][0] if idx + 1 < len(found) else len(text)
                for w in ("**", "__", "~~", "*", "_"):
                    wl = len(w)
                    if st - wl < prev_end or en + wl > next_start:
                        continue
                    if text[st - wl:st] == w and text[en:en + wl] == w:
                        if wl == 1 and (
                            (st - 2 >= 0 and text[st - 2] == w)
                            or (en + 1 < len(text) and text[en + 1] == w)
                        ):
                            continue
                        st -= wl
                        en += wl
                        break
            expanded.append((st, en, pname, decoded, err))
        found = expanded

    if not found:
        clean = _KAOMOJI_BACKTICK_RE.sub("｀", text.strip())
        bubbles = [ReplyBubble(text=clean, tag="zero")] if clean else []
        return ParsedWebReply(clean, protocol="zero", bubbles=bubbles, actions=[])

    bubbles: List[ReplyBubble] = []
    actions: List[Dict[str, Any]] = []
    errors: List[str] = []
    protocols_seen: List[str] = []
    cursor = 0
    pending_buf = ""
    pending_voice: Optional[Dict[str, Any]] = None

    def _clean_segment(raw_seg: str) -> str:
        seg = _KAOMOJI_BACKTICK_RE.sub("｀", raw_seg.strip())
        return "" if _TRAILING_PUNCT_RE.fullmatch(seg) else seg

    def _append_text_bubble(seg_text: str) -> None:
        nonlocal pending_voice
        if not seg_text:
            return
        if pending_voice is not None:
            bubbles.append(ReplyBubble(text=seg_text, voice=pending_voice, tag="reply.voice"))
            pending_voice = None
        else:
            bubbles.append(ReplyBubble(text=seg_text, tag="reply.text"))

    for tag_idx, (st, en, pname, decoded, err) in enumerate(found):
        if pname not in protocols_seen:
            protocols_seen.append(pname)
        chunk = text[cursor:st]
        cursor = en
        combined = (pending_buf + chunk) if pending_buf else chunk
        if err:
            if err not in errors:
                errors.append(err)
            pending_buf = combined
            continue
        assert decoded is not None
        act_name = decoded["action"]
        act_args = decoded["args"]
        seg = _clean_segment(combined)
        pending_buf = ""
        if act_name == "reply.voice":
            v_args = dict(act_args)
            b_text = seg or str(v_args.get("spoken_text", "") or "").strip()
            if b_text:
                pending_voice = None
                bubbles.append(ReplyBubble(text=b_text, voice=v_args, tag="reply.voice"))
            else:
                next_st = found[tag_idx + 1][0] if tag_idx + 1 < len(found) else len(text)
                following_seg = _clean_segment(text[en:next_st])
                if not following_seg and bubbles and bubbles[-1].voice is None and not pending_voice:
                    bubbles[-1].voice = v_args
                    bubbles[-1].tag = "reply.voice"
                else:
                    pending_voice = v_args
            actions.append(decoded)
        elif act_name == "reply.text":
            _append_text_bubble(seg)
        else:
            _append_text_bubble(seg)
            actions.append(decoded)

    _append_text_bubble(_clean_segment(pending_buf + text[cursor:]))
    clean_text = "\n\n".join(b.text for b in bubbles if b.text).strip()

    non_voice_non_growth = [a for a in actions if a.get("action") not in ("reply.voice", "preset.growth")]
    growth_acts = [a for a in actions if a.get("action") == "preset.growth"]
    primary_action: Optional[Dict[str, Any]] = (
        non_voice_non_growth[0] if non_voice_non_growth
        else growth_acts[0] if growth_acts
        else actions[0] if actions
        else None
    )
    if primary_action and primary_action.get("action") == "reply.skip" and not bubbles:
        clean_text = ""

    return ParsedWebReply(
        clean_text=clean_text,
        action=primary_action,
        errors=errors,
        protocol=protocols_seen[0] if protocols_seen else "zero",
        bubbles=bubbles,
        actions=actions,
    )


def _parse_v2_reply(text: str, lines: List[str], profile_mode: str, custom_profile: Optional[Dict[str, str]]) -> Optional[ParsedWebReply]:
    profiles = _active_v2_profiles(profile_mode, custom_profile)
    if not profiles:
        return None
    if profile_mode in ("auto", "natural") and text.strip() in ("（略）", "(略)"):
        act = {"action": "reply.skip", "args": {}}
        return ParsedWebReply("", action=act, actions=[act], bubbles=[], protocol="natural")

    active_flags, _ = _scan_active_lines(lines)
    norm_lines = [_normalize_for_tag_scan(line) for line in lines]
    first_error: Optional[ParsedWebReply] = None
    last_nonempty = max((i for i, l in enumerate(lines) if l.strip()), default=-1)

    for pname, prof in profiles:
        tag_re = _compile_v2_tag_regex(prof)
        markers = _profile_markers(prof)
        candidates: List[Tuple[int, int, int, str]] = []
        for index, line in enumerate(lines):
            if not active_flags[index]:
                continue
            masked = _mask_inline_code(norm_lines[index], active_markers=markers, close_markers=(prof["close"],))
            for m in tag_re.finditer(masked):
                raw_inner = line[m.start() + len(prof["open"]):m.end() - len(prof["close"])]
                candidates.append((index, m.start(), m.end(), raw_inner))
        if not candidates:
            continue
        by_line: Dict[int, List[Tuple[int, int]]] = {}
        for idx, st, en, _ in candidates:
            by_line.setdefault(idx, []).append((st, en))
        clean_lines: List[str] = []
        for i, line in enumerate(lines):
            if i not in by_line:
                clean_lines.append(line)
                continue
            parts: List[str] = []
            cur = 0
            spans = by_line[i]
            for s_idx, (st, en) in enumerate(spans):
                parts.append(line[cur:st])
                cur = en
                if s_idx + 1 == len(spans) and _TRAILING_PUNCT_RE.fullmatch(line[cur:]):
                    cur = len(line)
            parts.append(line[cur:])
            cleaned_line = ''.join(parts).rstrip()
            if cleaned_line.strip():
                clean_lines.append(cleaned_line)
        clean = '\n'.join(clean_lines).strip()
        c_line, _c_start, c_end, raw_inner = candidates[-1]
        if len(candidates) != 1 or c_line != last_nonempty or not _TRAILING_PUNCT_RE.fullmatch(lines[c_line][c_end:]):
            if first_error is None:
                first_error = ParsedWebReply(clean, errors=['multiple_or_nonfinal_tags'], protocol=pname)
            continue
        try:
            action = _parse_v2_body(raw_inner, prof)
        except ValueError:
            if first_error is None:
                first_error = ParsedWebReply(clean, errors=['invalid_action'], protocol=pname)
            continue
        if action["action"] == "reply.text":
            return ParsedWebReply(clean, action=None, protocol=pname, bubbles=_action_to_bubbles(clean, None), actions=[])
        return ParsedWebReply(clean, action=action, protocol=pname, bubbles=_action_to_bubbles(clean, action), actions=[action])
    return first_error


_INNER_THOUGHT_BLOCK_RE = re.compile(
    r"(?:<thought>([\s\S]*?)</thought>|<内心>([\s\S]*?)</内心>|【潜台词[·:：]([\s\S]*?)】)",
    re.IGNORECASE,
)
_UNCLOSED_THOUGHT_RE = re.compile(r"<(?:thought|内心)>(?![\s\S]*</(?:thought|内心)>)[\s\S]*$", re.IGNORECASE)


def strip_inner_thought(raw_text: str) -> Tuple[str, str]:
    """Extract and strip private <thought>...</thought> monologue outside fenced and inline code."""
    src = str(raw_text or "")
    if not src or ("<" not in src and "潜台词" not in src):
        return src, ""
    fences: List[str] = []

    def _mask_fence(m: re.Match) -> str:
        fences.append(m.group(0))
        return f"\x00FENCE_{len(fences) - 1}\x00"

    masked = re.sub(r"```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]+`", _mask_fence, src)
    thoughts: List[str] = []

    def _collect(m: re.Match) -> str:
        body = (m.group(1) or m.group(2) or m.group(3) or "").strip()
        if body:
            thoughts.append(body)
        return ""

    cleaned = _INNER_THOUGHT_BLOCK_RE.sub(_collect, masked)
    unclosed = _UNCLOSED_THOUGHT_RE.search(cleaned)
    if unclosed:
        tail = re.sub(r"^<(?:thought|内心)>", "", unclosed.group(0), flags=re.IGNORECASE).strip()
        if tail:
            thoughts.append(tail)
        cleaned = cleaned[: unclosed.start()]

    for idx, block in enumerate(fences):
        cleaned = cleaned.replace(f"\x00FENCE_{idx}\x00", block)
    return cleaned.strip(), " / ".join(thoughts)


def parse_tagged_reply(
    raw_text: str,
    *,
    profile: str = "auto",
    custom_profile: Optional[Dict[str, str]] = None,
) -> ParsedWebReply:
    """Parse multi-tag / multi-bubble replies (N end tags -> N bubbles) for both Web and Agent."""
    return parse_web_reply(raw_text, profile=profile, custom_profile=custom_profile, multi_tag=True)


def parse_web_reply(
    raw_text: str,
    *,
    profile: str = "auto",
    custom_profile: Optional[Dict[str, str]] = None,
    multi_tag: bool = False,
) -> ParsedWebReply:
    """Parse V1 versioned tags or V2 stealth natural tags from Gemini webpage or Agent replies."""
    text = _ZERO_WIDTH_RE.sub("", str(raw_text)).replace('\r\n', '\n').replace('\r', '\n')
    if len(text.encode('utf-8')) > 65536:
        return ParsedWebReply('', errors=['reply_too_large'])
    text, extracted_thought = strip_inner_thought(text)
    lines = text.splitlines()
    if multi_tag:
        res = _parse_multi_tag_reply(text, lines, profile, custom_profile)
        res.inner_thought = extracted_thought
        return res

    active_flags, _ = _scan_active_lines(lines)
    candidates = []
    for index, line in enumerate(lines):
        if not active_flags[index]:
            continue
        stripped = line.lstrip()
        target = stripped if stripped.startswith('[[QQBOT:') else line
        is_standalone = stripped.startswith('[[QQBOT:')
        masked = _mask_inline_code(target)
        starts = [m.start() for m in re.finditer(r'\[\[QQBOT:', masked)]
        for idx, pos in enumerate(starts):
            end = starts[idx + 1] if idx + 1 < len(starts) else len(target)
            candidates.append((index, target[pos:end].strip(), is_standalone))
    if not candidates:
        v2 = _parse_v2_reply(text, lines, profile, custom_profile)
        if v2 is not None:
            v2.inner_thought = extracted_thought
            return v2
        clean = text.strip()
        bubbles = [ReplyBubble(text=clean, tag="zero")] if clean else []
        return ParsedWebReply(clean, protocol="zero", bubbles=bubbles, inner_thought=extracted_thought)
    last = max((i for i, line in enumerate(lines) if line.strip()), default=-1)
    candidate_lines = {item[0] for item in candidates}
    clean_lines = []
    for i, line in enumerate(lines):
        if i not in candidate_lines:
            clean_lines.append(line)
        else:
            stripped_line = _remove_tags_from_line(line)
            if stripped_line.strip():
                clean_lines.append(stripped_line)
    clean = '\n'.join(clean_lines).strip()
    index, tag_line, _standalone = candidates[-1]
    if len(candidates) != 1 or index != last:
        return ParsedWebReply(clean, errors=['multiple_or_nonfinal_tags'], protocol="legacy", inner_thought=extracted_thought)
    try:
        payload = _parse_v1_tag(tag_line)
    except ValueError as exc:
        err = 'invalid_tag' if str(exc) == 'invalid_tag' else 'invalid_action'
        return ParsedWebReply(clean, errors=[err], protocol="legacy", inner_thought=extracted_thought)
    except (TypeError, json.JSONDecodeError):
        return ParsedWebReply(clean, errors=['invalid_action'], protocol="legacy", inner_thought=extracted_thought)
    if payload['action'] == 'reply.text':
        return ParsedWebReply(clean, protocol="legacy", bubbles=_action_to_bubbles(clean, None), inner_thought=extracted_thought)
    return ParsedWebReply(clean, action=payload, protocol="legacy", bubbles=_action_to_bubbles(clean, payload), actions=[payload], inner_thought=extracted_thought)


def _tail_outside_code_and_quotes(
    raw_text: str,
    *,
    active_markers: Tuple[str, ...],
    close_markers: Tuple[str, ...],
) -> str:
    """Extract the tail outside fenced code blocks, blockquotes, and inline code spans."""
    lines = str(raw_text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    active_flags, _ = _scan_active_lines(lines)
    kept = [
        _mask_inline_code(_normalize_for_tag_scan(line), active_markers=active_markers, close_markers=close_markers)
        for line, active in zip(lines, active_flags)
        if active
    ]
    return "\n".join(kept)


def detect_incomplete_tail(
    raw_text: str,
    *,
    profile: str = "auto",
    custom_profile: Optional[Dict[str, str]] = None,
) -> bool:
    """Return True if raw_text appears to end with an unclosed streaming V1/V2 tag."""
    raw_clean = _ZERO_WIDTH_RE.sub("", str(raw_text or ""))
    profiles = _active_v2_profiles(profile, custom_profile)
    markers = ("[[QQBOT:",) + tuple(m for _, prof in profiles for m in _profile_markers(prof))
    closers = ("]]",) + tuple(dict.fromkeys(prof["close"] for _, prof in profiles))
    cleaned = _tail_outside_code_and_quotes(raw_clean, active_markers=markers, close_markers=closers)
    if not cleaned.strip():
        return False
    if _UNCLOSED_THOUGHT_RE.search(cleaned):
        return True
    if re.search(r'\[\[QQBOT:(?![^\]]*\]\])[\s\S]*$', cleaned):
        return True
    last_line = cleaned.rstrip("\n").rsplit("\n", 1)[-1]
    tail_block = cleaned.rstrip("\n").rsplit("\n\n", 1)[-1]
    for _pname, prof in profiles:
        if _compile_v2_incomplete_regex(prof).search(last_line):
            return True
        if "\n" in tail_block and _compile_v2_incomplete_regex(prof, multiline=True).search(tail_block):
            return True
    return False


def export_plugin_tag_rules(
    protocol_mode: str = "compact",
    custom_profile: Optional[Dict[str, str]] = None,
    *,
    allow_zero_tag: bool = True,
) -> Dict[str, Any]:
    """Export regex rule payloads consumed dynamically by gemini_page_plugin.js."""
    mode = str(protocol_mode or "compact").strip().lower()
    profiles = [] if mode == "legacy" else _active_v2_profiles(mode, custom_profile)
    terminal_patterns: List[str] = []
    incomplete_patterns: List[str] = []
    if mode in ("legacy", "auto"):
        terminal_patterns.append(r'\[\[QQBOT:1\s+\{.*\}\]\][。．.!！?？；;，,\s]*$')
        incomplete_patterns.append(r'\[\[QQBOT:(?![^\]]*\]\])[\s\S]*$')
    for pname, prof in profiles:
        op = re.escape(prof["open"])
        cl = re.escape(prof["close"])
        body = _v2_body_pattern(prof, multiline=True)
        prefix_tokens = [
            _escape_v2_prefix_regex(v)
            for k in _V2_PREFIX_KEYS
            for v in sorted(_profile_prefix_variants(prof, k), key=len, reverse=True)
        ]
        standalone_tokens = [
            re.escape(v)
            for k in _V2_STANDALONE_KEYS
            for v in _profile_standalone_variants(prof, k)
        ]
        prefixes = "|".join(dict.fromkeys(prefix_tokens))
        standalones = "|".join(dict.fromkeys(standalone_tokens))
        terminal_patterns.append(
            f"{op}[ \\t]*(?:{standalones}|(?:{prefixes}){body})[ \\t]*{cl}[。．.!！?？；;，,\\s]*$"
        )
        incomplete_patterns.append(_v2_incomplete_pattern(prof, include_skip=True, multiline=True))
        if pname == "natural":
            terminal_patterns.append(r"^[（(]略[）)][。．.!！?？；;，,\s]*$")
    protect = []
    if mode in ("legacy", "auto"):
        protect.append("[[QQBOT:")
    protect.extend(dict.fromkeys(m for _, prof in profiles for m in _profile_markers(prof)))
    return {
        "protocol_mode": mode,
        "allow_zero_tag": bool(allow_zero_tag),
        "terminal_patterns": terminal_patterns,
        "incomplete_patterns": incomplete_patterns,
        "protect_markers": protect,
    }


def format_stealth_hint(
    protocol_mode: str = "compact",
    *,
    custom_profile: Optional[Dict[str, str]] = None,
    allow_skip: bool = False,
    allow_task: bool = False,
    voice_emotions: Optional[List[str]] = None,
    voice_character: str = "",
    voice_language: str = "ja",
    lookup_bvid: str = "",
    allow_memory: bool = False,
    allow_agent: bool = False,
    allow_growth: bool = True,
    agent_tools: Optional[List[str]] = None,
    allow_zero_tag: bool = True,
    soft_reply_chars: int = 0,
    reply_limit: int = 0,
    web_skill_name: str = "",
) -> str:
    """Build a compact (<=3 lines) zero-QQBOT hint for stealth command turns."""
    prof = resolve_tag_profile(protocol_mode, custom_profile)
    op, cl, sep = prof["open"], prof["close"], prof["sep"]
    vlang = str(voice_language or "ja").strip().lower()
    if vlang not in ("ja", "zh", "en", "mixed"):
        vlang = "ja"
    notes: List[str] = []
    if web_skill_name:
        dynamic: List[str] = []
        if voice_emotions:
            emos = "/".join(voice_emotions[:8])
            char_note = f"({voice_character})" if voice_character else ""
            if vlang == "ja":
                dynamic.append(f"语音{char_note}[ja纯假名]{op}{prof['voice']}情绪{sep}假名台词{cl}:{emos}")
            elif vlang == "zh":
                dynamic.append(f"语音{char_note}[zh]{op}{prof['voice']}情绪{sep}台词{cl}:{emos}")
            elif vlang == "en":
                dynamic.append(f"语音{char_note}[en]{op}{prof['voice']}情绪{sep}台词{cl}:{emos}")
            else:
                dynamic.append(f"语音{char_note}[mixed:[ja]/[zh]/[en]]{op}{prof['voice']}情绪{sep}台词{cl}:{emos}")
        if lookup_bvid:
            dynamic.append(f"可查BV({op}{prof['bili']}{lookup_bvid}{cl})")
        if allow_skip:
            dynamic.append(f"可静默:{op}{prof['skip']}{cl}")
        if dynamic:
            notes.append("本轮动态参数：" + "；".join(dynamic) + "。")
        guide = soft_reply_chars or reply_limit
        if guide:
            notes.append(f"语气自然简洁，建议约 {guide} 字内。")
        return "\n".join(notes)

    if allow_zero_tag:
        notes.append(f"普通回复直接说正文即可；需分多条泡泡发送时，每条句尾加 {op}{prof['end']}{cl}。")
    else:
        notes.append(f"每条消息泡泡句尾加 {op}{prof['end']}{cl}（几个结束标签即发送几条泡泡）。")
    actions: List[str] = []
    if allow_skip:
        actions.append(f"不插话只发 {op}{prof['skip']}{cl}")
    if voice_emotions:
        emos = "/".join(voice_emotions[:8])
        char_note = f"({voice_character})" if voice_character else ""
        if vlang == "ja":
            actions.append(
                f"发语音{char_note}[语言:ja]句尾必须加 {op}{prof['voice']}情绪{sep}日语假名台词{cl}"
                f"（朗读台词须严格用平/片假名如 おにいちゃん、だいすき！，严禁中文或生僻汉字；可用:{emos}）"
            )
        elif vlang == "zh":
            actions.append(
                f"发语音{char_note}[语言:zh]句尾加 {op}{prof['voice']}情绪{cl} 或 {op}{prof['voice']}情绪{sep}中文台词{cl}（可用:{emos}）"
            )
        elif vlang == "en":
            actions.append(
                f"发语音{char_note}[语言:en]句尾加 {op}{prof['voice']}情绪{sep}英文台词{cl}（可用:{emos}）"
            )
        else:
            actions.append(
                f"发语音{char_note}[语言:mixed]句尾加 {op}{prof['voice']}情绪{sep}台词{cl}"
                f"（支持[ja]假名[/ja][zh]中文[/zh][en]英文[/en]，[ja]段须纯假名；可用:{emos}）"
            )
    if allow_task:
        actions.append(f"深度查资料/长文委派新对话 {op}{prof['task']}标题{sep}任务指令{cl}")
    if allow_agent and agent_tools:
        tools_str = "/".join(agent_tools[:8])
        actions.append(f"调本地工具/Agent({tools_str}) {op}{prof['agent']}工具名{sep}参数{cl} 或 {op}{prof['cli']}命令{sep}参数{cl}")
    if allow_memory:
        actions.append(f"查长期记忆 {op}{prof['memory']}关键词{cl}")
    if allow_growth:
        actions.append(f"预设成长记录 {op}{prof['growth']}观察依据{sep}成长改进{cl}")
    if lookup_bvid:
        actions.append(f"查该视频 {op}{prof['bili']}{lookup_bvid}{cl}")
    if actions:
        notes.append("特殊动作（纯文本，可与多条泡泡共存）：" + "；".join(actions) + "。")
    guide = soft_reply_chars or reply_limit
    if guide:
        notes.append(f"语气自然简洁，建议约 {guide} 字内。")
    return "\n".join(notes)

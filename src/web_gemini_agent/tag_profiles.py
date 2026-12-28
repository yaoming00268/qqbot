"""Tag profile definitions, normalization, masking, and single-tag payload decoders."""
from __future__ import annotations

from dataclasses import dataclass, field
import json
import re
from typing import Any, Dict, List, Optional, Tuple
import unicodedata


@dataclass
class ReplyBubble:
    text: str
    voice: Optional[Dict[str, Any]] = None
    tag: str = "reply.text"


@dataclass
class ParsedWebReply:
    clean_text: str
    action: Optional[Dict[str, Any]] = None
    errors: List[str] = field(default_factory=list)
    protocol: str = "none"
    bubbles: List[ReplyBubble] = field(default_factory=list)
    actions: List[Dict[str, Any]] = field(default_factory=list)
    inner_thought: str = ""


_TRAILING_PUNCT_RE = re.compile(r'^[。．.!！?？；;，,\s]*$')
_BVID_RE = re.compile(r'^BV[0-9A-Za-z]{10}$')
_TOOL_NAME_RE = re.compile(r'^[A-Za-z0-9_.\-]{1,48}$')

_V2_PREFIX_KEYS = ("voice", "task", "agent", "cli", "web", "memory", "bili", "growth")
_V2_STANDALONE_KEYS = ("end", "skip")

_SENSITIVE_STANDALONE_ALIASES: Dict[str, Tuple[str, ...]] = {
    "end": ("end", "END", "完", "结束", "泡泡结束"),
    "skip": ("静默", "略", "skip", "SKIP", "pass", "不插话", "保持安静"),
}
_SENSITIVE_PREFIX_ALIASES: Dict[str, Tuple[str, ...]] = {
    "voice": ("v:", "v：", "voice:", "voice：", "语音:", "语音：", "语音·", "语·", "语:", "语：", "emotion:", "emotion：", "情绪:", "情绪："),
    "task": ("t:", "t：", "task:", "task：", "任务:", "任务：", "任务·", "独立任务:", "独立任务：", "查·", "查:", "查：", "委派:", "委派："),
    "agent": ("a:", "a：", "agent:", "agent：", "代理:", "代理：", "办·", "办:", "办："),
    "cli": ("cli:", "cli：", "cmd:", "cmd：", "命令:", "命令：", "令·", "令:", "令："),
    "web": ("w:", "w：", "web:", "web：", "网页:", "网页：", "网·", "网:", "网："),
    "memory": ("m:", "m：", "mem:", "mem：", "memory:", "memory：", "查记忆:", "查记忆：", "查记忆·", "记忆:", "记忆：", "记忆·", "回忆:", "回忆：", "检索:", "检索：", "忆·", "忆:", "忆：", "记·"),
    "bili": ("b:", "b：", "bili:", "bili：", "bv:", "bv：", "番·", "番:", "番："),
    "growth": ("g:", "g：", "growth:", "growth：", "preset:", "preset：", "成长:", "成长：", "成长·", "预设成长:", "预设成长：", "预设成长·", "长·", "长:", "长："),
}

TAG_PROFILES: Dict[str, Dict[str, str]] = {
    "compact": {
        "open": "[",
        "close": "]",
        "sep": "|",
        "end": "end",
        "skip": "静默",
        "voice": "v:",
        "task": "t:",
        "agent": "a:",
        "cli": "cli:",
        "web": "w:",
        "memory": "m:",
        "bili": "b:",
        "growth": "g:",
    },
    "natural": {
        "open": "【",
        "close": "】",
        "sep": "｜",
        "end": "完",
        "skip": "略",
        "voice": "语·",
        "task": "查·",
        "agent": "办·",
        "cli": "令·",
        "web": "网·",
        "memory": "忆·",
        "bili": "番·",
        "growth": "长·",
    },
}


def resolve_tag_profile(protocol_mode: str = "compact", custom_profile: Optional[Dict[str, str]] = None) -> Dict[str, str]:
    """Return a validated delimiter/prefix profile dictionary for V2 tags."""
    mode = str(protocol_mode or "compact").strip().lower()
    if mode == "natural":
        base = dict(TAG_PROFILES["natural"])
    else:
        base = dict(TAG_PROFILES["compact"])
    if mode == "custom" and isinstance(custom_profile, dict):
        for key in base:
            value = custom_profile.get(key)
            if isinstance(value, str) and value.strip():
                cleaned = value.strip()[:16]
                if "qqbot" not in cleaned.lower():
                    base[key] = cleaned
    return base


def _profile_standalone_variants(profile: Dict[str, str], key: str) -> Tuple[str, ...]:
    primary = profile[key]
    aliases = _SENSITIVE_STANDALONE_ALIASES.get(key, ())
    return tuple(dict.fromkeys((primary, *aliases)))


def _profile_prefix_variants(profile: Dict[str, str], key: str) -> Tuple[str, ...]:
    primary = profile[key]
    aliases = _SENSITIVE_PREFIX_ALIASES.get(key, ())
    return tuple(dict.fromkeys((primary, *aliases)))


def _profile_markers(profile: Dict[str, str]) -> Tuple[str, ...]:
    return tuple(
        profile["open"] + v
        for k in (*_V2_STANDALONE_KEYS, *_V2_PREFIX_KEYS)
        for v in (
            _profile_standalone_variants(profile, k)
            if k in _V2_STANDALONE_KEYS
            else _profile_prefix_variants(profile, k)
        )
    )


def _profile_open_patterns(profile: Dict[str, str]) -> List[str]:
    op = re.escape(profile["open"])
    prefixes: List[str] = []
    for k in _V2_STANDALONE_KEYS:
        prefixes.extend(re.escape(p) for p in _profile_standalone_variants(profile, k))
    for k in _V2_PREFIX_KEYS:
        prefixes.extend(re.escape(p) for p in _profile_prefix_variants(profile, k))
    return [op + p for p in dict.fromkeys(prefixes)]


_DOT_CHARS = "·・•‧∙⋅"
_DOT_CLASS = f"[{_DOT_CHARS}]"
_ZERO_WIDTH_RE = re.compile(r'[\u200b\u200c\u200d\ufeff\u2060\u00ad]')
_KAOMOJI_OPEN_TAIL_RE = re.compile(r'(?:\(|（)[#·・;；*=_^´｀ノ\-~]{0,4}$')
_KAOMOJI_CLOSE_HEAD_RE = re.compile(r'^[ωдД▽∇_·・´｀;；*^~-]{0,4}[)）]')
_KAOMOJI_INNER_CLOSE_RE = re.compile(r'^[дДω▽∇_´｀・·;；]{1,4}[)）]')
_KAOMOJI_INNER_OPEN_RE = re.compile(r'(?:\(|（)[#·・;；*=_^´｀ノ\-~]{0,3}$')
_KAOMOJI_BACKTICK_RE = re.compile(r'(?<=[\(（#·・;；])`(?=[дДω▽∇_´｀・·\)）])')
_PROSE_PUNCT_RE = re.compile(r'[，。！？、……]')
_SCAN_CHAR_MAP = {
    '〖': '【',
    '〚': '【',
    '〗': '】',
    '〛': '】',
    '［': '[',
    '］': ']',
    '｜': '|',
    '│': '|',
    '¦': '|',
    '：': ':',
    '∙': '·',
    '⋅': '·',
    '•': '·',
    '‧': '·',
    '・': '·',
}


def _normalize_scan_char(ch: str) -> str:
    """Normalize stylized/variant tag chars 1-to-1 so character offsets remain exact."""
    if ord(ch) < 128:
        return ch
    mapped = _SCAN_CHAR_MAP.get(ch)
    if mapped is not None:
        return mapped
    nk = unicodedata.normalize("NFKC", ch)
    if len(nk) == 1 and (
        ('0' <= nk <= '9') or ('A' <= nk <= 'Z') or ('a' <= nk <= 'z') or nk in ':|[]-_.'
    ):
        return nk
    return ch


def _normalize_for_tag_scan(text: str) -> str:
    """Return a length-preserving normalized string for position-aligned tag scanning."""
    if not text or text.isascii():
        return text
    return ''.join(_normalize_scan_char(ch) for ch in text)


def _nfkc_token(value: Any) -> str:
    """Normalize stylized Unicode font tokens (e.g. mathematical bold) into canonical text."""
    return unicodedata.normalize("NFKC", _ZERO_WIDTH_RE.sub("", str(value or ""))).strip()


def _escape_v2_prefix_regex(variant: str) -> str:
    """Escape a V2 prefix variant while tolerating optional spaces and lookalike middle dots."""
    if len(variant) >= 2 and variant[-1] in (_DOT_CHARS + ":："):
        head = re.escape(variant[:-1])
        sep = _DOT_CLASS if variant[-1] in _DOT_CHARS else re.escape(variant[-1])
        return f"{head}[ \\t]*{sep}"
    return re.escape(variant)


def _v2_body_pattern(profile: Dict[str, str], *, multiline: bool = False) -> str:
    """Build a deterministic inner payload pattern allowing balanced nested pairs."""
    op_raw = profile["open"]
    cl_raw = profile["close"]
    op = re.escape(op_raw)
    cl = re.escape(cl_raw)
    if multiline:
        if len(cl_raw) == 1:
            if len(op_raw) == 1 and op_raw != cl_raw:
                plain = f"(?:[^{op}{cl}\\r\\n]|\\n(?!\\n))"
                return f"(?:{op}(?:{op}{plain}*{cl}|{plain})*{cl}|{plain})+"
            not_cl = f"(?:[^{cl}\\r\\n]|\\n(?!\\n))"
            return f"{not_cl}+"
        return f"(?:(?!{cl})(?:[^\\r\\n]|\\n(?!\\n)))+"
    if len(cl_raw) == 1:
        if len(op_raw) == 1 and op_raw != cl_raw:
            plain = f"[^{op}{cl}\\r\\n]"
            return f"(?:{op}(?:{op}{plain}*{cl}|{plain})*{cl}|{plain})+"
        not_cl = f"[^{cl}\\r\\n]"
        return f"{not_cl}+"
    return f"(?:(?!{cl})[^\\r\\n])+"


def _v2_incomplete_pattern(profile: Dict[str, str], *, include_skip: bool = True, multiline: bool = False) -> str:
    """Build a streaming-incomplete regex that handles nested balanced pairs."""
    op_raw = profile["open"]
    cl_raw = profile["close"]
    op = re.escape(op_raw)
    cl = re.escape(cl_raw)
    standalones = _V2_STANDALONE_KEYS if include_skip else ("end",)
    tokens: List[str] = []
    for k in standalones:
        tokens.extend(re.escape(p) for p in _profile_standalone_variants(profile, k))
    for k in _V2_PREFIX_KEYS:
        tokens.extend(_escape_v2_prefix_regex(p) for p in _profile_prefix_variants(profile, k))
    prefixes = "|".join(dict.fromkeys(tokens))
    if multiline:
        if len(cl_raw) == 1:
            if len(op_raw) == 1 and op_raw != cl_raw:
                plain = f"(?:[^{op}{cl}\\r\\n]|\\n(?!\\n))"
                return f"{op}[ \\t]*(?:{prefixes})(?:{op}(?:{op}{plain}*{cl}|{plain})*{cl}|{plain})*(?:{op}{plain}*)?$"
            return f"{op}[ \\t]*(?:{prefixes})(?:[^{cl}\\r\\n]|\\n(?!\\n))*$"
        return f"{op}[ \\t]*(?:{prefixes})(?:(?!{cl})(?:[^\\r\\n]|\\n(?!\\n)))*$"
    if len(cl_raw) == 1:
        if len(op_raw) == 1 and op_raw != cl_raw:
            plain = f"[^{op}{cl}\\r\\n]"
            return f"{op}[ \\t]*(?:{prefixes})(?:{op}(?:{op}{plain}*{cl}|{plain})*{cl}|{plain})*(?:{op}{plain}*)?$"
        return f"{op}[ \\t]*(?:{prefixes})[^{cl}\\r\\n]*$"
    return f"{op}[ \\t]*(?:{prefixes})(?:(?!{cl})[^\\r\\n])*$"


def _compile_v2_tag_regex(profile: Dict[str, str], *, multiline: bool = False) -> re.Pattern:
    op = re.escape(profile["open"])
    cl = re.escape(profile["close"])
    body = _v2_body_pattern(profile, multiline=multiline)
    branches: List[str] = []
    for k in _V2_STANDALONE_KEYS:
        for variant in _profile_standalone_variants(profile, k):
            branches.append(re.escape(variant))
    for k in _V2_PREFIX_KEYS:
        for variant in sorted(_profile_prefix_variants(profile, k), key=len, reverse=True):
            branches.append(f"{_escape_v2_prefix_regex(variant)}{body}")
    inner = "(?:" + "|".join(dict.fromkeys(branches)) + ")"
    return re.compile(f"{op}[ \\t]*({inner})[ \\t]*{cl}")


def _compile_v2_incomplete_regex(profile: Dict[str, str], *, multiline: bool = False) -> re.Pattern:
    return re.compile(_v2_incomplete_pattern(profile, include_skip=True, multiline=multiline))


def _is_accidental_kaomoji_or_prose_backtick(
    line: str,
    idx: int,
    close: int,
    inner: str,
    markers: Tuple[str, ...],
) -> bool:
    """Detect accidental single-backtick spans caused by kaomojis."""
    before = line[:idx]
    after = line[close + 1:]
    stripped_inner = inner.strip()
    if (
        _KAOMOJI_OPEN_TAIL_RE.search(before)
        or _KAOMOJI_CLOSE_HEAD_RE.match(after)
        or _KAOMOJI_INNER_CLOSE_RE.match(stripped_inner)
        or _KAOMOJI_INNER_OPEN_RE.search(stripped_inner)
    ):
        return True
    if (
        any(m in inner for m in markers)
        and not stripped_inner.startswith(("[", "【", "〖", "〚", "［", "[["))
        and _PROSE_PUNCT_RE.search(inner)
    ):
        return True
    return False


def _mask_inline_code(
    line: str,
    *,
    active_markers: Optional[Tuple[str, ...]] = None,
    close_markers: Optional[Tuple[str, ...]] = None,
) -> str:
    """Replace inline backtick code spans with spaces while keeping indices aligned."""
    markers = active_markers or ("[[QQBOT:",)
    closers = close_markers or ("]]", "]", "】")
    chars = list(line)
    idx = 0
    length = len(line)
    while idx < length:
        if line[idx] != '`':
            idx += 1
            continue
        run_end = idx
        while run_end < length and line[run_end] == '`':
            run_end += 1
        tick_len = run_end - idx
        delim = '`' * tick_len
        search = run_end
        close = -1
        while search < length:
            pos = line.find(delim, search)
            if pos == -1:
                break
            before_ok = pos == 0 or line[pos - 1] != '`'
            after_ok = pos + tick_len == length or line[pos + tick_len] != '`'
            if before_ok and after_ok:
                close = pos
                break
            search = pos + 1
        if close == -1:
            idx = run_end
            continue
        inner = line[run_end:close]
        if tick_len == 1 and _is_accidental_kaomoji_or_prose_backtick(line, idx, close, inner, markers):
            idx = close + tick_len
            continue
        if (
            any(m in inner for m in markers)
            and not any(c in inner for c in closers)
            and any(c in line[close + tick_len:] for c in closers)
        ):
            idx = run_end
            continue
        for pos in range(idx, close + tick_len):
            chars[pos] = ' '
        idx = close + tick_len
    return ''.join(chars)


def _scan_active_lines(lines: List[str]) -> Tuple[List[bool], List[str]]:
    """Mark lines outside fenced code blocks and blockquotes, returning (active_flags, blanked_base)."""
    fence = None
    active_flags: List[bool] = []
    blanked: List[str] = []
    for line in lines:
        stripped = line.lstrip()
        fmatch = re.match(r'^(`{3,}|~{3,})', stripped)
        if fmatch:
            marker = fmatch.group(1)
            if fence is None:
                fence = marker
            elif marker[0] == fence[0] and len(marker) >= len(fence):
                fence = None
            active_flags.append(False)
            blanked.append(' ' * len(line))
            continue
        if fence is not None or stripped.startswith('>'):
            active_flags.append(False)
            blanked.append(' ' * len(line))
            continue
        active_flags.append(True)
        blanked.append(line)
    return active_flags, blanked


def _remove_tags_from_line(line: str) -> str:
    """Remove unquoted [[QQBOT:...]] segments outside inline code from a line."""
    masked = _mask_inline_code(line)
    positions = [match.start() for match in re.finditer(r'\[\[QQBOT:', masked)]
    if not positions:
        return line
    result = []
    cursor = 0
    for idx, start in enumerate(positions):
        if start < cursor:
            continue
        result.append(line[cursor:start])
        next_start = positions[idx + 1] if idx + 1 < len(positions) else len(line)
        close = masked.rfind(']]', start, next_start)
        if close == -1:
            cursor = next_start
        else:
            cursor = close + 2
            if idx + 1 == len(positions) and _TRAILING_PUNCT_RE.fullmatch(line[cursor:]):
                cursor = len(line)
    result.append(line[cursor:])
    return ''.join(result).rstrip()


def _parse_v1_tag(tag_text: str) -> Dict[str, Any]:
    """Decode and strictly validate one V1 [[QQBOT:1 {...}]] tag."""
    match = re.fullmatch(r'\[\[QQBOT:1\s+(\{.*\})\]\][。．.!！?？；;，,]*', tag_text.strip())
    if not match or len(tag_text.encode('utf-8')) > 8192:
        raise ValueError('invalid_tag')

    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError('duplicate key')
            result[key] = value
        return result

    payload = json.loads(match.group(1), object_pairs_hook=pairs)
    if not isinstance(payload, dict) or set(payload) != {'action', 'args'} or not isinstance(payload['args'], dict):
        raise ValueError('invalid_action')
    action_name = payload['action']
    args = payload['args']
    if action_name == 'reply.text' and args == {}:
        return {'action': 'reply.text', 'args': {}}
    if action_name == 'reply.skip' and args == {}:
        return {'action': 'reply.skip', 'args': {}}
    if action_name == 'reply.voice':
        if (set(args) not in ({'emotion'}, {'emotion', 'spoken_text'})
                or not isinstance(args['emotion'], str) or not 0 < len(args['emotion']) <= 100
                or ('spoken_text' in args and (not isinstance(args['spoken_text'], str)
                                                or len(args['spoken_text']) > 4000))):
            raise ValueError('invalid_action')
        return {'action': 'reply.voice', 'args': dict(args)}
    if action_name == 'task.run':
        if (set(args) not in ({'instruction'}, {'instruction', 'title'})
                or not isinstance(args['instruction'], str)
                or not 0 < len(args['instruction'].strip()) <= 4000
                or ('title' in args and (not isinstance(args['title'], str)
                                         or len(args['title'].strip()) > 200))):
            raise ValueError('invalid_action')
        normalized_args = {'instruction': args['instruction'].strip()}
        if 'title' in args and args['title'].strip():
            normalized_args['title'] = args['title'].strip()
        return {'action': 'task.run', 'args': normalized_args}
    if action_name == 'agent.run':
        if (set(args) not in ({'tool'}, {'tool', 'query'})
                or not isinstance(args['tool'], str) or not _TOOL_NAME_RE.fullmatch(args['tool'].strip())
                or ('query' in args and (not isinstance(args['query'], str) or len(args['query']) > 4000))):
            raise ValueError('invalid_action')
        normalized_args = {'tool': args['tool'].strip()}
        if 'query' in args and args['query'].strip():
            normalized_args['query'] = args['query'].strip()
        return {'action': 'agent.run', 'args': normalized_args}
    if action_name == 'cli.run':
        if (set(args) not in ({'command'}, {'command', 'params'})
                or not isinstance(args['command'], str) or not _TOOL_NAME_RE.fullmatch(args['command'].strip())
                or ('params' in args and not isinstance(args['params'], (str, dict)))):
            raise ValueError('invalid_action')
        normalized_args: Dict[str, Any] = {'command': args['command'].strip()}
        if 'params' in args:
            normalized_args['params'] = args['params']
        return {'action': 'cli.run', 'args': normalized_args}
    if action_name == 'web.tool':
        if (set(args) not in ({'tool'}, {'tool', 'prompt'})
                or not isinstance(args['tool'], str) or not _TOOL_NAME_RE.fullmatch(args['tool'].strip())
                or ('prompt' in args and (not isinstance(args['prompt'], str) or len(args['prompt']) > 4000))):
            raise ValueError('invalid_action')
        normalized_args = {'tool': args['tool'].strip()}
        if 'prompt' in args and args['prompt'].strip():
            normalized_args['prompt'] = args['prompt'].strip()
        return {'action': 'web.tool', 'args': normalized_args}
    if action_name == 'memory.query':
        if (set(args) != {'query'} or not isinstance(args['query'], str)
                or not 0 < len(args['query'].strip()) <= 400):
            raise ValueError('invalid_action')
        return {'action': 'memory.query', 'args': {'query': args['query'].strip()}}
    if (action_name == 'bili.lookup' and set(args) == {'bvid'}
            and isinstance(args['bvid'], str) and _BVID_RE.fullmatch(args['bvid'])):
        return {'action': 'bili.lookup', 'args': {'bvid': args['bvid']}}
    if action_name == 'preset.growth':
        if (not isinstance(args, dict)
                or not set(args).issubset({'observation', 'proposal', 'lesson', 'text', 'reason'})
                or not any(isinstance(args.get(k), str) and args.get(k).strip() for k in ('proposal', 'text', 'observation'))):
            raise ValueError('invalid_action')
        proposal = str(args.get('proposal') or args.get('text') or args.get('observation') or '').strip()
        observation = str(args.get('observation') or args.get('reason') or proposal).strip()
        lesson = str(args.get('lesson') or '').strip()
        if not 0 < len(proposal) <= 1200 or len(observation) > 1200 or len(lesson) > 1200:
            raise ValueError('invalid_action')
        norm_growth: Dict[str, Any] = {'proposal': proposal, 'observation': observation}
        if lesson:
            norm_growth['lesson'] = lesson
        return {'action': 'preset.growth', 'args': norm_growth}
    raise ValueError('invalid_action')


def _strip_matching_prefix(text: str, profile: Dict[str, str], key: str) -> Optional[str]:
    stripped = text.lstrip()
    norm_stripped = _normalize_for_tag_scan(stripped)
    for variant in sorted(_profile_prefix_variants(profile, key), key=len, reverse=True):
        if norm_stripped.startswith(variant):
            return stripped[len(variant):].strip()
        if len(variant) >= 2 and norm_stripped[:len(variant)].lower() == variant.lower():
            return stripped[len(variant):].strip()
        if len(variant) >= 2 and variant[-1] in (_DOT_CHARS + ":："):
            head = variant[:-1]
            if norm_stripped[:len(head)].lower() == head.lower():
                after_head = norm_stripped[len(head):].lstrip(" \t")
                orig_after_head = stripped[len(head):].lstrip(" \t")
                if after_head and (
                    (variant[-1] in _DOT_CHARS and after_head[0] in _DOT_CHARS)
                    or after_head[0] == variant[-1]
                ):
                    return orig_after_head[1:].strip()
    return None


def _parse_v2_body(body: str, profile: Dict[str, str]) -> Dict[str, Any]:
    """Decode the inner payload of a V2 tag using the given profile and sensitive aliases."""
    text = body.strip()
    norm_text = _nfkc_token(text)
    sep = profile["sep"]
    seps = tuple(dict.fromkeys((sep, "|", "｜", "│", "¦")))

    def split_once(value: str) -> Tuple[str, str]:
        for delimiter in seps:
            if delimiter in value:
                head, tail = value.split(delimiter, 1)
                return head.strip(), tail.strip()
        return value.strip(), ""

    if norm_text in _profile_standalone_variants(profile, "end") or norm_text.lower() == "end":
        return {"action": "reply.text", "args": {}}
    if norm_text in _profile_standalone_variants(profile, "skip") or norm_text.lower() in ("skip", "pass"):
        return {"action": "reply.skip", "args": {}}

    rest = _strip_matching_prefix(text, profile, "voice")
    if rest is not None:
        emotion, spoken = split_once(rest)
        if not spoken:
            for delim in ("：", ":", *_DOT_CHARS):
                if delim in emotion:
                    head, tail = emotion.split(delim, 1)
                    head, tail = head.strip(), tail.strip()
                    if 0 < len(head) <= 24 and tail:
                        emotion, spoken = head, tail
                        break
        emotion = _nfkc_token(emotion)
        if not 0 < len(emotion) <= 100 or len(spoken) > 4000:
            raise ValueError("invalid voice")
        args: Dict[str, Any] = {"emotion": emotion}
        if spoken:
            args["spoken_text"] = spoken
        return {"action": "reply.voice", "args": args}

    rest = _strip_matching_prefix(text, profile, "task")
    if rest is not None:
        if not rest:
            raise ValueError("invalid task")
        first, second = split_once(rest)
        title, instruction = (first, second) if second else ("", first)
        if not 0 < len(instruction) <= 4000 or len(title) > 200:
            raise ValueError("invalid task")
        args = {"instruction": instruction}
        if title:
            args["title"] = title
        return {"action": "task.run", "args": args}

    rest = _strip_matching_prefix(text, profile, "agent")
    if rest is not None:
        if not rest:
            raise ValueError("invalid agent")
        tool_name, query = split_once(rest)
        tool_name = _nfkc_token(tool_name)
        if not _TOOL_NAME_RE.fullmatch(tool_name) or len(query) > 4000:
            raise ValueError("invalid agent")
        args = {"tool": tool_name}
        if query:
            args["query"] = query
        return {"action": "agent.run", "args": args}

    rest = _strip_matching_prefix(text, profile, "cli")
    if rest is not None:
        if not rest:
            raise ValueError("invalid cli")
        cmd_name, raw_params = split_once(rest)
        cmd_name = _nfkc_token(cmd_name)
        if not _TOOL_NAME_RE.fullmatch(cmd_name) or len(raw_params) > 4000:
            raise ValueError("invalid cli")
        args = {"command": cmd_name}
        if raw_params:
            args["params"] = raw_params
        return {"action": "cli.run", "args": args}

    rest = _strip_matching_prefix(text, profile, "web")
    if rest is not None:
        if not rest:
            raise ValueError("invalid web tool")
        tool_name, prompt = split_once(rest)
        tool_name = _nfkc_token(tool_name)
        if not _TOOL_NAME_RE.fullmatch(tool_name) or len(prompt) > 4000:
            raise ValueError("invalid web tool")
        args = {"tool": tool_name}
        if prompt:
            args["prompt"] = prompt
        return {"action": "web.tool", "args": args}

    rest = _strip_matching_prefix(text, profile, "memory")
    if rest is not None:
        query = rest.strip()
        if not 0 < len(query) <= 400:
            raise ValueError("invalid memory query")
        return {"action": "memory.query", "args": {"query": query}}

    rest = _strip_matching_prefix(text, profile, "bili")
    if rest is not None:
        bvid = _nfkc_token(rest)
        if not _BVID_RE.fullmatch(bvid):
            raise ValueError("invalid bvid")
        return {"action": "bili.lookup", "args": {"bvid": bvid}}

    rest = _strip_matching_prefix(text, profile, "growth")
    if rest is not None:
        if not rest:
            raise ValueError("invalid growth")
        first, second = split_once(rest)
        observation, proposal = (first, second) if second else (first, first)
        if not 0 < len(proposal) <= 1200 or len(observation) > 1200:
            raise ValueError("invalid growth")
        return {"action": "preset.growth", "args": {"observation": observation, "proposal": proposal}}

    raise ValueError("unknown v2 tag")


def _active_v2_profiles(profile_mode: str, custom_profile: Optional[Dict[str, str]] = None) -> List[Tuple[str, Dict[str, str]]]:
    mode = str(profile_mode or "auto").strip().lower()
    if mode == "legacy":
        return []
    if mode == "compact":
        return [("compact", resolve_tag_profile("compact"))]
    if mode == "natural":
        return [("natural", resolve_tag_profile("natural"))]
    if mode == "custom":
        return [("custom", resolve_tag_profile("custom", custom_profile))]
    result: List[Tuple[str, Dict[str, str]]] = []
    if isinstance(custom_profile, dict) and custom_profile:
        result.append(("custom", resolve_tag_profile("custom", custom_profile)))
    result.append(("compact", resolve_tag_profile("compact")))
    result.append(("natural", resolve_tag_profile("natural")))
    return result


def _find_v1_close(masked: str, line: str, start: int, limit: int) -> int:
    """Find the closing ']]' of a V1 [[QQBOT:1 {...}]] tag without swallowing later ']]' on the same line."""
    brace_start = masked.find('{', start, limit)
    if brace_start != -1:
        depth = 0
        in_str = False
        escaped = False
        idx = brace_start
        while idx < limit:
            ch = line[idx]
            if in_str:
                if escaped:
                    escaped = False
                elif ch == '\\':
                    escaped = True
                elif ch == '"':
                    in_str = False
            else:
                if ch == '"':
                    in_str = True
                elif ch == '{':
                    depth += 1
                elif ch == '}':
                    depth -= 1
                    if depth == 0:
                        close = masked.find(']]', idx + 1, limit)
                        if close != -1:
                            return close
                        break
            idx += 1
    return masked.find(']]', start + 8, limit)


def _find_v1_spans_in_line(line: str) -> List[Tuple[int, int, str]]:
    """Return non-overlapping (start, end, raw_tag) spans for [[QQBOT:...]] outside inline code."""
    masked = _mask_inline_code(line)
    starts = [m.start() for m in re.finditer(r'\[\[QQBOT:', masked)]
    spans: List[Tuple[int, int, str]] = []
    for idx, start in enumerate(starts):
        next_start = starts[idx + 1] if idx + 1 < len(starts) else len(line)
        close = _find_v1_close(masked, line, start, next_start)
        if close != -1:
            end = close + 2
            spans.append((start, end, line[start:end]))
        else:
            spans.append((start, next_start, line[start:next_start]))
    return spans

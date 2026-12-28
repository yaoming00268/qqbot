"""Pure text, tag, contact profile, and archive section normalization utilities.

Extracted from ``structured_memory.py`` to separate stateless NLP/regex
normalization from SQLite persistence and graph projection. All symbols are
re-exported by ``structured_memory`` for full backward compatibility.
"""
from __future__ import annotations

import ast
import hashlib
import json
import math
import re
from datetime import datetime, timedelta, timezone

_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff\u3005\u3040-\u30ff]{2,}")
_WORD_RE = re.compile(r"[a-z0-9_]{2,32}|[\u4e00-\u9fff\u3005\u3040-\u30ff]+", re.I)
_HASH_TAG_RE = re.compile(r"#([A-Za-z0-9_.\-\u4e00-\u9fff\u3005\u3040-\u30ff]{2,24})")
_QUOTED_TERM_RE = re.compile(r'[“"「『《【\[]([^”"」』》】\]]{2,24})[”"」』》】\]]')
_CLAUSE_SPLIT_RE = re.compile(r"[，,。、；;：:！!？?/\|\n\r\t—\-]+|\s+|(?:以及|并且|或者|还是|关于|围绕|针对|由于|导致)")
_CONJ_SPLIT_RE = re.compile(r"(?:与|和|及|跟|vs\.?)", re.I)
_NARRATIVE_PIVOT_RE = re.compile(
    r"(?:主动|被动|索求|一针见血|点破|未修|已修|修复|戏剧性|反转|爆笑|反嘲|复盘|评判|确立|探讨|讨论|总结|吐槽|调侃|引发|导致|变成|成为|"
    r"缺失排查|排查|实测|接棒|等待|总览|升级更迭|更迭|预警|预告|坚拒|化解|捍卫|诱导|坚守|报错退出|突发报错|长篇梳理|梳理|圆满谢幕|再次唤醒|正式)"
)
_MEDIA_NOUN_SPLIT_RE = re.compile(r"(?<=[\u4e00-\u9fff\u3005\u3040-\u30ff]{2})(?=(?:长截图|截图|录屏|语音包|表情包|短视频))")
_DOMAIN_HEADS = (
    "雪村奈々子", "风魔小玉", "语音接口", "语音引擎", "记忆系统", "旧版特性",
    "网页端", "控制台", "反重力", "客户端", "服务端", "机器人", "休眠仓", "新版本",
)


def _split_domain_head(seg):
    for head in _DOMAIN_HEADS:
        if seg.startswith(head) and len(seg) >= len(head) + 2:
            return [head, seg[len(head):]]
    return [seg]
_PREFIX_STRIP_RE = re.compile(r"^(?:正版|真正|所谓的|关于|围绕|针对|对于|来自|主动|被动|彻底|完全|绝对|不可撼动|再次|首次|继续|深入|全面|成功|失败|意外|突然|强烈|最高|本地|新接替|未来|深夜|真挚|深情|核心|[个条次卷项](?=[\u4e00-\u9fff]{2}))+")
_SUFFIX_STRIP_RE = re.compile(
    r"(?:的绝对自信|绝对自信|不可撼动地位确立|的不可撼动|不可撼动|地位确立|的地位|地位|的心理|的反转|的复盘|的评判|的测试|的探讨|的讨论|的总结|的确认|的确立|的回应|的反应|"
    r"确立|达成|完成|结束|开始|经过|事件|问题|情况|现象|过程|分析|总结|心理|状态|未修|已修|缺失|排查|实测|总览|预告|预警|承诺|谢幕|碎片|长篇|仪式感)$"
)
_TAG_STOPWORDS = frozenset({
    "一个", "一些", "一种", "这个", "那个", "这些", "那些", "自己", "我们", "你们", "他们", "她们",
    "群友", "大家", "开发者", "用户", "消息", "对话", "聊天", "内容", "东西", "事情", "情况", "时候",
    "因为", "所以", "但是", "然后", "如果", "虽然", "就是", "还是", "或者", "以及", "可以", "可能",
    "进行", "通过", "出现", "产生", "表示", "认为", "觉得", "看到", "听到", "出来", "起来", "下去",
    "不能", "不会", "没有", "不是", "不要", "需要", "应该", "已经", "正在", "突然", "完全", "非常",
    "绝对", "自信", "绝对自信", "不可", "撼动", "不可撼动", "地位", "确立", "地位确立", "一针", "见血",
    "一针见血", "点破", "主动", "索求", "主动索求", "未修", "戏剧", "戏剧性", "反转", "戏剧性反转",
    "爆笑", "反嘲", "爆笑反嘲", "仿其形", "难得", "其神", "正版", "本尊", "最高", "角色", "正式",
    "长篇", "碎片", "重逢", "发现", "限制", "机制", "特性", "攻击", "身份", "低俗", "脏话", "底线",
})


def _clean_short_candidate(text, max_len=8):
    s = str(text or "").strip(" \t\r\n#*`'\"“”‘’「」『』《》【】()（）[]<>·、，。：；！？-—_/")
    if not s:
        return ""
    if re.fullmatch(r"[A-Za-z0-9_.\-]{2,24}", s):
        if re.fullmatch(r"\d+", s):
            return ""
        return s
    # Strip parenthetical remarks
    s = re.sub(r"[（(][^）)]*[）)]", "", s).strip()
    s = _PREFIX_STRIP_RE.sub("", s).strip()
    if len(s) >= 4:
        s = _SUFFIX_STRIP_RE.sub("", s).strip()
    if len(s) < 2 or s in _TAG_STOPWORDS or re.fullmatch(r"\d+[个条次卷项]?", s):
        return ""
    if len(s) <= max_len:
        return s
    return ""


def _extract_concise_tags_from_phrase(phrase, max_len=8):
    """Distill a long sentence-like summary into 1-4 concise reusable query tags (2..8 chars)."""
    raw = str(phrase or "").strip()
    if not raw:
        return []
    if re.fullmatch(r"[A-Za-z0-9_.\-]{2,24}", raw):
        return [] if re.fullmatch(r"\d+", raw) else [raw]
    out = []

    def _add(cand):
        c = _clean_short_candidate(cand, max_len=max_len)
        if not c or c in out:
            return
        if any(c in existing or existing in c for existing in out if len(existing) >= 4 and len(c) >= 4):
            return
        out.append(c)

    # 1. If the raw phrase itself is already a clean concise tag, keep it directly (still splitting glued media nouns).
    stripped = re.sub(r"[（(][^）)]*[）)]", "", raw).strip(" \t\r\n#*`'\"“”‘’「」『』《》【】()（）[]")
    if (
        2 <= len(stripped) <= max_len
        and not _CLAUSE_SPLIT_RE.search(stripped)
        and "的" not in stripped
        and not _CONJ_SPLIT_RE.search(stripped)
    ):
        media_parts = [p.strip() for p in _MEDIA_NOUN_SPLIT_RE.split(stripped) if p.strip()]
        if len(media_parts) > 1:
            for mp in media_parts:
                _add(mp)
            if out:
                return out
        elif len(stripped) <= 4 or not _NARRATIVE_PIVOT_RE.search(stripped):
            _add(stripped)
            if out:
                return out

    # 2. Extract short quoted key phrases first (e.g. “本尊评判”, “睹物思人”, “语音挨骂”, “大失败”, “sakurafubuki”)
    for match in _QUOTED_TERM_RE.finditer(raw):
        q = match.group(1).strip()
        if 2 <= len(q) <= max(max_len, 16) and not _CLAUSE_SPLIT_RE.search(q):
            if re.fullmatch(r"[A-Za-z0-9_.\-]{2,24}", q) or len(q) <= max_len:
                _add(q)

    # 3. Remove parenthetical remarks and quotes (replacing with clause break so adjacent words never glue with a space)
    cleaned = re.sub(r"[（(][^）)]*[）)]", "，", raw)
    cleaned = _QUOTED_TERM_RE.sub("，", cleaned)

    def _consume_segment(seg):
        seg = seg.strip()
        if not seg:
            return
        # Split glued media nouns and domain/entity heads cleanly without arbitrary mid-word slicing.
        parts = []
        for mp in _MEDIA_NOUN_SPLIT_RE.split(seg):
            mp = mp.strip()
            if not mp:
                continue
            for dp in _split_domain_head(mp):
                dp = dp.strip()
                if dp:
                    parts.append(dp)
        for mp in parts:
            if len(mp) >= 5 and _NARRATIVE_PIVOT_RE.search(mp):
                for piece in _NARRATIVE_PIVOT_RE.split(mp):
                    piece = piece.strip()
                    if not piece:
                        continue
                    for sub_p in _split_domain_head(piece):
                        sub_p = sub_p.strip()
                        if 2 <= len(sub_p) <= max_len:
                            _add(sub_p)
                        elif len(sub_p) > max_len:
                            trimmed = _clean_short_candidate(sub_p, max_len=max_len)
                            if trimmed:
                                _add(trimmed)
                continue
            if 2 <= len(mp) <= max_len or re.fullmatch(r"[A-Za-z0-9_.\-]{2,24}", mp):
                _add(mp)
            elif len(mp) > max_len:
                trimmed = _clean_short_candidate(mp, max_len=max_len)
                if trimmed:
                    _add(trimmed)

    for clause in _CLAUSE_SPLIT_RE.split(cleaned):
        clause = clause.strip()
        if not clause:
            continue
        for sub in _CONJ_SPLIT_RE.split(clause):
            sub = sub.strip()
            if not sub:
                continue
            for part in (p.strip() for p in sub.split("的") if p.strip()):
                _consume_segment(part)

    # 4. If parenthetical remarks held the only clean tags (e.g. "语音发送未生效" or "engine.log"), mine them as fallback.
    if not out:
        for m in re.finditer(r"[（(]([^）)]+)[）)]", raw):
            for clause in _CLAUSE_SPLIT_RE.split(m.group(1)):
                _consume_segment(clause)
    return out[:4]


def compact_query_tags(value, *, fallback_text="", limit=8, max_len=8):
    """Normalize and distill raw tags/key_topics into concise, reusable query tags (2..8 chars).

    Uses round-robin selection across input items so every topic/phrase contributes its crispest
    reusable tags instead of letting the first long sentence crowd out later topics.
    """
    raw_items = []
    if isinstance(value, str):
        raw_items = [s.strip() for s in re.split(r"[,，、;|｜\n]+", value) if s.strip()]
    elif isinstance(value, (list, tuple, set)):
        for item in value:
            if isinstance(item, (str, int)) and str(item).strip():
                raw_items.append(str(item).strip())
    result = []
    seen = set()

    def _push(tag):
        t = str(tag or "").strip()
        key = t.casefold()
        is_ascii_id = bool(re.fullmatch(r"[A-Za-z0-9_.\-]{2,24}", t))
        if not t or len(t) < 2 or (not is_ascii_id and len(t) > max_len) or key in seen or t in _TAG_STOPWORDS:
            return
        # Avoid wasting a slot on a 2-char suffix/substring when a longer entity tag containing it already exists
        if not is_ascii_id and len(t) == 2 and any(t in existing and len(existing) >= 4 for existing in result):
            return
        seen.add(key)
        result.append(t)

    buckets = [_extract_concise_tags_from_phrase(item, max_len=max_len) for item in raw_items]
    max_depth = max((len(b) for b in buckets), default=0)
    for depth in range(max_depth):
        for bucket in buckets:
            if depth < len(bucket):
                _push(bucket[depth])
                if len(result) >= limit:
                    return result

    if not result and fallback_text:
        for extracted in _extract_concise_tags_from_phrase(str(fallback_text)[:160], max_len=max_len):
            _push(extracted)
            if len(result) >= limit:
                break
    return result[:limit]


def _fts_tokens(text):
    """Expand text with space-separated CJK bigrams so FTS5 unicode61 indexes Chinese substrings."""
    raw = str(text or "").strip()
    if not raw:
        return ""
    extras = []
    for run in _CJK_RUN_RE.findall(raw):
        for i in range(len(run) - 1):
            extras.append(run[i:i + 2])
    if not extras:
        return raw
    return raw + " " + " ".join(dict.fromkeys(extras))


def _fts_query_terms(query, max_terms=12):
    raw = str(query or "").strip().lower()
    if not raw:
        return []
    words = _WORD_RE.findall(raw)
    terms = []
    for word in words:
        if _CJK_RUN_RE.fullmatch(word):
            if len(word) == 2:
                terms.append(word)
            else:
                for i in range(len(word) - 1):
                    terms.append(word[i:i + 2])
        else:
            terms.append(word)
    if not terms and raw:
        terms = [raw[:32]]
    return list(dict.fromkeys(terms))[:max_terms]


def _build_fts_match(terms):
    escaped = ['"' + term.replace('"', '""') + '"' for term in terms if term]
    return " OR ".join(escaped)


def encoded(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


_DICT_TRAITS_RE = re.compile(r"""['"]traits['"]\s*:\s*['"](.+?)['"]\s*[,}]""", re.S)
_GENERIC_PORTRAIT_PREFIX_RE = re.compile(
    r"^(?:群内(?:核心|常驻|活跃)?(?:成员|用户|好友|群友)|本群(?:活跃)?成员|群聊(?:活跃)?成员|活跃群友|群友|该成员|该用户|用户|成员)(?:[（(][^）)]{1,18}[）)])?[，,、；;：:\s]*"
)
_REL_LEADIN_RE = re.compile(
    r"^(?:"
    r"(?:被[\u4e00-\u9fffA-Za-z0-9_]{1,12}(?:称作|称为|称呼为|称呼|叫做|视作)[“\"‘'「『]?[^，,；;。]{1,12}[”\"’'」』]?)"
    r"|(?:[\u4e00-\u9fffA-Za-z0-9_]{1,12}的(?:开发者|创造者|管理者|调校者|主人)(?:[（(][^）)]{1,16}[）)])?)"
    r"|(?:被其称作[“\"‘']?[^，,；;。]{1,10}[”\"’']?)"
    r")[，,、；;：:\s]*"
)
_TRANSIENT_FACT_RE = re.compile(
    r"(?:^(?:当日|当天|今天|昨晚|昨日|刚才|刚刚|前两天|此前曾因|此前|近期处于前后两周|早晨未吃|大中午|接近十一点|晚间亦发|晚间遭遇|深夜发|晚间会带着|清晨习惯道早安|上午习惯在群内|"
    r"转发了|在群内分享|在群内短暂冒泡|在群内艾特|向群内发送了|向群内分享了|预告撰写|实际向群内上传了|突发奇想|曾因好奇在群内转发|"
    r"因老师拖课|决定进餐以应对|主动请风魔小玉评价|尝试用网络反讽|面对.*被挑刺|被.*指派|被.*调侃|被.*催促|被.*无情回绝|"
    r"因Bot在后台高频整理|承担Bot运行的Token资源开销.*避免浪费|计划回归|坦言平时由于|挑刺小玉|群内吃瓜|单方面自称|发送简短消息测试))|"
    r"(?:未吃早饭|没吃早饭|吃不上午饭|按时好好吃了午饭|错过正餐|疯狂星期四|讨饭|被无情回绝|发滑稽表情|眼睛被污染了|吃屎侠|北美大豆包|病床同人梗图|配电脑.*谐音梗|开玩笑告白|玩笑告白|短暂冒泡|早安闹钟遭拒|背六级单词|遭遇突发停电|遭遇停电|再次遭到|再次被.*催促|当头棒喝|中午才起床发消息|问候早安|催促.*去睡觉|测试.*存活|当天的课程安排)"
)
_HIGH_SIGNAL_FACT_RE = re.compile(
    r"(?:哥哥|妹妹|主人|管理者|开发者|调校|调试|在校学生|学生|考研|六级|英语六级|音游|osu|pjsk|蔚蓝档案|终末地|原神|战雷|Galgame|Live2D|VTuber|"
    r"AI|大模型|Gemini|GPT|DeepSeek|Token|电脑|系统|BIOS|分区|音频|语音|歌唱|首音延迟|口癖|说话|语气|偏好|习惯|喜欢|讨厌|不喜欢|擅长|身份|约定|长期|作息|饮食|猫|创作者|写小说|角色)"
)
_GENERIC_RELATIONSHIP_RE = re.compile(
    r"^(?:群聊互动成员|群聊活跃成员|群聊成员|同群交流成员|同群成员|群内活跃成员|群内成员|活跃群友|群友)$"
)
_SIGNAL_CATEGORY_RES = (
    (1.4, re.compile(r"(?:在校学生|大学生|高中生|中学生|考研|六级|英语六级|课设|答辩|管理者|开发者|群主|创作者|一辈子|约定|长期陪伴)")),
    (1.3, re.compile(r"(?:AI|大模型|Gemini|GPT|DeepSeek|Token|架构|调度|音频|音质|降噪|首音延迟|语音功能|歌唱|Live2D|VTuber|系统|BIOS|分区|代码|编程|调试|调校)")),
    (1.2, re.compile(r"(?:音游|osu|pjsk|蔚蓝档案|终末地|原神|战雷|战舰世界|Galgame|猫忍之心|PvZ|写小说|模组|DT|8\s*星|V\s*家|DECO\*27)")),
    (0.9, re.compile(r"(?:明确表示不喜欢|不喜欢|讨厌|偏好|习惯|作息|饮食|养了.*猫|长发|短发|口癖|说话|语气)")),
)
_CORE_STOP_PHRASES = (
    "明确表示", "非常", "十分", "比较", "主要", "平时", "日常", "经常", "习惯",
    "倾向", "偏好", "喜欢", "游玩", "探讨", "认为", "表示", "以及", "并且",
    "或者", "而且", "同时", "因为", "所以", "但是", "不过", "在群内", "在群里",
    "群内", "群里", "自己", "对方", "大家", "相关", "较为", "相对", "有点",
    "一些", "一种", "一个", "这个", "那个", "进行", "通过", "使用", "利用",
    "拥有", "具备", "作品", "放松", "没意思", "更为", "厚重", "形象",
)
_REL_ROLE_FAMILIES = (
    frozenset({"哥哥", "兄长", "主人", "创造者", "开发者", "调校者", "管理者", "使用者"}),
    frozenset({"同群", "好友", "群友", "成员", "拌嘴", "调侃"}),
)


def _contact_fact_signal_score(item: str) -> float:
    score = 0.0
    for weight, pat in _SIGNAL_CATEGORY_RES:
        if pat.search(item):
            score += weight
    if score == 0.0 and _HIGH_SIGNAL_FACT_RE.search(item):
        score = 0.6
    return score


def _compact_contact_timeline(timeline: list, *, limit: int = 4, empty_limit: int = 1) -> list:
    if not isinstance(timeline, list):
        return []
    ev_entries = []
    seen_ev = set()
    latest_empty = None
    for entry in reversed(timeline):
        if not isinstance(entry, dict):
            continue
        ev = entry.get("evidence")
        ev_list = [str(x).strip() for x in ev if str(x).strip()] if isinstance(ev, list) else []
        ev_key = tuple(sorted(ev_list))
        if ev_key:
            if ev_key in seen_ev:
                continue
            seen_ev.add(ev_key)
            cleaned = dict(entry)
            if len(ev_list) > 3:
                cleaned["evidence"] = ev_list[-3:]
            ev_entries.append(cleaned)
        elif latest_empty is None:
            latest_empty = dict(entry)
            latest_empty["evidence"] = []
        elif str(entry.get("at") or "").strip() > str(latest_empty.get("at") or "").strip():
            latest_empty = dict(entry)
            latest_empty["evidence"] = []
    ev_entries.reverse()
    kept = ev_entries[-limit:] if limit > 0 else []
    if latest_empty is not None and empty_limit > 0:
        if not kept:
            kept.append(latest_empty)
        else:
            latest_ev_at = max((str(e.get("at") or "") for e in kept), default="")
            empty_at = str(latest_empty.get("at") or "")
            if empty_at and (not latest_ev_at or empty_at > latest_ev_at):
                kept.append(latest_empty)
    return kept


def extract_portrait_text(value) -> str:
    """Extract clean human-readable portrait text from a string, dict, or stringified Python/JSON dict."""
    if value is None:
        return ""
    if isinstance(value, dict):
        parts = []
        for k in ("traits", "portrait", "summary", "description", "notes", "habits"):
            v = str(value.get(k) or "").strip()
            if v and v not in parts:
                parts.append(v)
        return "；".join(parts).strip()
    raw = str(value).strip()
    if not raw:
        return ""
    if raw.startswith("{") and ("traits" in raw or "author_name" in raw or "summary" in raw):
        parsed = None
        try:
            parsed = json.loads(raw)
        except Exception:
            try:
                parsed = ast.literal_eval(raw)
            except Exception:
                parsed = None
        if isinstance(parsed, dict):
            extracted = extract_portrait_text(parsed)
            if extracted:
                return extracted
        m = _DICT_TRAITS_RE.search(raw)
        if m:
            raw = m.group(1).strip()
        else:
            raw = re.sub(r"""^\{['"]author_name['"]\s*:\s*['"][^'"]*['"]\s*,\s*['"]traits['"]\s*:\s*['"]?""", "", raw)
            raw = raw.rstrip("}'\" ")
    return raw.strip()


def _contact_item_tokens(text: str, *, strip_fillers: bool = False) -> set:
    s = str(text or "")
    if strip_fillers:
        s = re.sub(r"[（(][^）)]{1,16}[）)]", "", s)
        for ph in _CORE_STOP_PHRASES:
            s = s.replace(ph, " ")
    norm = re.sub(r"[\s，,。、；;：:！!？?（）()\[\]【】「」『』《》\"'“”‘’\-—·•]+", " ", s.lower()).strip()
    if not norm:
        return set()
    tokens = set()
    for word in _WORD_RE.findall(norm):
        if _CJK_RUN_RE.fullmatch(word):
            if len(word) <= 2:
                tokens.add(word)
            else:
                for i in range(len(word) - 1):
                    tokens.add(word[i:i + 2])
        else:
            tokens.add(word)
    return tokens or {norm[:12]}


def _extract_named_entities(text: str) -> set:
    ents = set()
    for m in re.finditer(r"[《「『“\"‘']([^》」』”\"’']{2,18})[》」』”\"’']", str(text or "")):
        ents.add(m.group(1).strip().lower())
    for m in re.finditer(r"[a-zA-Z][a-zA-Z0-9!*_.-]{2,20}", str(text or "")):
        ents.add(m.group(0).lower())
    return ents


def _strip_fact_leadin(text: str, *, rel_tokens: list | None = None) -> str:
    s = str(text or "").strip(" \t\r\n；;，,。")
    for _ in range(3):
        nxt = _REL_LEADIN_RE.sub("", s).strip(" \t\r\n；;，,。")
        if nxt == s:
            break
        s = nxt
    if not s:
        return ""
    if rel_tokens:
        clauses = [c.strip() for c in re.split(r"[，,；;]+", s) if c.strip()]
        while len(clauses) > 1:
            head_toks = _contact_item_tokens(clauses[0], strip_fillers=True)
            if head_toks and any(
                (len(head_toks & rt) / max(1, len(head_toks))) >= 0.72
                for rt in rel_tokens if rt
            ):
                clauses.pop(0)
            else:
                break
        s = "，".join(clauses).strip(" \t\r\n；;，,。")
    return s


def _relationship_role_family(text: str) -> int:
    for idx, fam in enumerate(_REL_ROLE_FAMILIES):
        if any(kw in text for kw in fam):
            return idx
    return -1


def _clean_contact_entry(raw, *, max_chars: int = 72) -> str:
    text = extract_portrait_text(raw)
    if not text:
        return ""
    text = re.sub(r"\s+", " ", text).strip(" \t\r\n；;，,。")
    text = _GENERIC_PORTRAIT_PREFIX_RE.sub("", text).strip(" \t\r\n；;，,。")
    if not text or len(text) < 2:
        return ""
    if len(text) > max_chars:
        # Prefer trimming at a natural clause boundary instead of mid-word truncation.
        cut = text[:max_chars]
        for sep in ("；", "。", "，", "、", " "):
            pos = cut.rfind(sep)
            if pos >= max(16, max_chars // 2):
                cut = cut[:pos]
                break
        text = cut.rstrip("；;，,、。 ")
    return text


def _clause_is_redundant(clause: str, kept_clauses: list) -> bool:
    c_norm = re.sub(r"[\s，,。、；;：:！!？?（）()\[\]【】「」『』《》\"'“”‘’\-—·•]+", "", clause.lower())
    if len(c_norm) < 3:
        return False
    c_toks = _contact_item_tokens(clause, strip_fillers=True)
    c_ents = _extract_named_entities(clause)
    c_neg = bool(re.search(r"(?:不喜欢|讨厌|反感|排斥|不爱|没意思)", clause))
    for prev_clause, prev_norm, prev_toks, prev_ents, prev_neg in kept_clauses:
        if c_norm == prev_norm or (len(c_norm) >= 4 and c_norm in prev_norm):
            return True
        if c_ents and (c_ents & prev_ents) and c_neg == prev_neg:
            # Same named entity + same sentiment polarity in a short clause (e.g. 不喜欢《终末地》)
            if len(c_toks) <= 8 or (c_toks and (len(c_toks & prev_toks) / max(1, min(len(c_toks), len(prev_toks)))) >= 0.45):
                return True
        if c_toks and prev_toks:
            inter = len(c_toks & prev_toks)
            min_len = min(len(c_toks), len(prev_toks))
            if inter >= 2 and min_len >= 3 and (inter / min_len) >= 0.60:
                return True
    return False


def compact_contact_items(
    items,
    *,
    kind: str = "facts",
    limit: int = 10,
    max_chars: int = 72,
    drop_transient: bool = True,
    exclude_tokens: list | None = None,
    rel_tokens: list | None = None,
) -> list:
    """Deduplicate, unwrap dict-reprs, filter one-off transient noise, and retain high-signal concise contact items."""
    if not isinstance(items, list):
        return []
    cleaned_raw = []
    for raw in items:
        if not isinstance(raw, (str, int, dict)):
            continue
        unwrapped = extract_portrait_text(raw)
        if not unwrapped:
            continue
        # Always split semicolon-separated multi-clause portraits into atomic clauses for facts,
        # and split over-long entries on semicolons for other fields.
        if kind == "facts" or len(unwrapped) > max_chars:
            parts = [p.strip() for p in re.split(r"[；;]+", unwrapped) if p.strip()]
        else:
            parts = [unwrapped]
        for part in parts:
            if kind == "facts":
                part = _strip_fact_leadin(part, rel_tokens=rel_tokens)
            entry = _clean_contact_entry(part, max_chars=max_chars)
            if entry:
                cleaned_raw.append(entry)

    if not cleaned_raw:
        return []

    # Filter out obvious transient one-off chatter from facts if durable items exist.
    durable = [it for it in cleaned_raw if not (drop_transient and kind == "facts" and _TRANSIENT_FACT_RE.search(it))]
    pool = durable if durable else cleaned_raw

    # Deduplicate exact, substring, and near-duplicate items (preferring fresher/clearer phrasing).
    # Walk newest-first so updated traits supersede older redundant versions, then restore readable order.
    deduped = []
    deduped_tokens = []
    deduped_core = []
    excluded = exclude_tokens or []
    for item in reversed(pool):
        toks = _contact_item_tokens(item)
        core = _contact_item_tokens(item, strip_fillers=True)
        if not toks:
            continue
        if any(
            (len(toks & ex) / max(1, min(len(toks), len(ex))) >= 0.72)
            or (core and len(core) >= 2 and (len(core & ex) / max(1, len(core))) >= 0.75)
            for ex in excluded if ex
        ):
            continue
        merged_idx = -1
        norm_item = re.sub(r"[\s，,。、；;：:！!？?（）()\[\]【】「」『』《》\"'“”‘’\-—·•]+", "", item.lower())
        item_rel_fam = _relationship_role_family(item) if kind == "relationships" else -1
        item_ents = _extract_named_entities(item)
        for idx, existing_toks in enumerate(deduped_tokens):
            prev_text = deduped[idx]
            prev_norm = re.sub(r"[\s，,。、；;：:！!？?（）()\[\]【】「」『』《》\"'“”‘’\-—·•]+", "", prev_text.lower())
            if norm_item == prev_norm or (len(norm_item) >= 4 and norm_item in prev_norm) or (len(prev_norm) >= 4 and prev_norm in norm_item):
                merged_idx = idx
                break
            inter = len(toks & existing_toks)
            min_len = max(1, min(len(toks), len(existing_toks)))
            union_len = max(1, len(toks | existing_toks))
            if inter >= 2 and ((min_len >= 4 and (inter / min_len) >= 0.55) or (inter / union_len) >= 0.45):
                merged_idx = idx
                break
            prev_core = deduped_core[idx]
            core_inter = len(core & prev_core)
            core_min = max(1, min(len(core), len(prev_core)))
            core_union = max(1, len(core | prev_core))
            if core_inter >= 2 and ((core_min >= 3 and (core_inter / core_min) >= 0.55) or (core_inter / core_union) >= 0.42):
                merged_idx = idx
                break
            # Relationship role-family dedup: collapse multiple descriptions of the same relationship role
            if kind == "relationships" and item_rel_fam >= 0 and item_rel_fam == _relationship_role_family(prev_text):
                if item_rel_fam == 0 or inter >= 2 or core_inter >= 1:
                    merged_idx = idx
                    break
            # Entity-anchored dedup for preferences/facts sharing 2+ named entities (e.g. 终末地 + Galgame)
            if kind in ("preferences", "facts") and len(item_ents) >= 2:
                prev_ents = _extract_named_entities(prev_text)
                if len(item_ents & prev_ents) >= 2:
                    merged_idx = idx
                    break
        if merged_idx >= 0:
            prev = deduped[merged_idx]
            prev_sig = _contact_fact_signal_score(prev)
            cur_sig = _contact_fact_signal_score(item)
            if len(item) <= max_chars and (
                (cur_sig > prev_sig + 0.35 and len(item) >= len(prev) - 4)
                or (len(item) > len(prev) + 4 and cur_sig >= prev_sig and bool(_HIGH_SIGNAL_FACT_RE.search(item)))
            ):
                deduped[merged_idx] = item
                deduped_tokens[merged_idx] = toks
                deduped_core[merged_idx] = core
            continue
        deduped.append(item)
        deduped_tokens.append(toks)
        deduped_core.append(core)

    deduped.reverse()

    # Cross-item clause dedup (preferences & facts): strip redundant sub-clauses already stated by an earlier item.
    if kind in ("preferences", "facts") and len(deduped) > 1:
        kept_clauses = []
        pruned = []
        for item in deduped:
            clauses = [c.strip() for c in re.split(r"[，,；;]+", item) if c.strip()]
            if len(clauses) > 1:
                unique_clauses = [c for c in clauses if not _clause_is_redundant(c, kept_clauses)]
                if not unique_clauses:
                    continue
                item = "，".join(unique_clauses)
            elif _clause_is_redundant(item, kept_clauses):
                continue
            pruned.append(item)
            for c in [x.strip() for x in re.split(r"[，,；;]+", item) if x.strip()]:
                cn = re.sub(r"[\s，,。、；;：:！!？?（）()\[\]【】「」『』《》\"'“”‘’\-—·•]+", "", c.lower())
                kept_clauses.append((
                    c,
                    cn,
                    _contact_item_tokens(c, strip_fillers=True),
                    _extract_named_entities(c),
                    bool(re.search(r"(?:不喜欢|讨厌|反感|排斥|不爱|没意思)", c)),
                ))
        deduped = pruned

    if len(deduped) <= limit:
        return deduped

    # Diversity-aware (MMR) selection by multi-category signal density + recency, preserving stable order.
    total = len(deduped)
    base_scores = []
    item_cores = []
    for idx, item in enumerate(deduped):
        recency = (idx + 1) / total
        sig = _contact_fact_signal_score(item)
        length_bonus = 0.35 if 8 <= len(item) <= 48 else 0.0
        base_scores.append(sig + length_bonus + recency * 0.45)
        item_cores.append(_contact_item_tokens(item, strip_fillers=True))

    selected_indices = []
    remaining = set(range(total))
    for _ in range(limit):
        best_idx = -1
        best_val = -1e9
        for idx in remaining:
            penalty = 0.0
            c_idx = item_cores[idx]
            if c_idx and selected_indices:
                max_ov = max(
                    (len(c_idx & item_cores[s]) / max(1, min(len(c_idx), len(item_cores[s]))))
                    for s in selected_indices if item_cores[s]
                )
                penalty = 1.8 * max_ov
            val = base_scores[idx] - penalty
            if val > best_val or (val == best_val and idx > best_idx):
                best_val = val
                best_idx = idx
        if best_idx < 0:
            break
        selected_indices.append(best_idx)
        remaining.remove(best_idx)
    top_set = set(selected_indices)
    return [item for idx, item in enumerate(deduped) if idx in top_set]


def compact_contact_profile(profile: dict) -> dict:
    """Compact an entire contact profile dict to reduce bloat while increasing information density."""
    if not isinstance(profile, dict):
        return {}
    out = dict(profile)
    # 0. Clean scalar portrait fields first so facts/preferences can avoid repeating them.
    for field in ("notes", "habits", "speaking_style"):
        if isinstance(out.get(field), (str, dict)):
            out[field] = _clean_contact_entry(out[field], max_chars=120)
    # 1. Compact relationships and preferences first so facts don't duplicate them.
    if isinstance(out.get("relationships"), list):
        rels = [x for x in out["relationships"] if not _TRANSIENT_FACT_RE.search(extract_portrait_text(x))]
        compacted_rels = compact_contact_items(rels or out["relationships"], kind="relationships", limit=3, max_chars=44, drop_transient=False)
        specific_rels = [r for r in compacted_rels if not _GENERIC_RELATIONSHIP_RE.fullmatch(r)]
        out["relationships"] = specific_rels if specific_rels else compacted_rels
    if isinstance(out.get("preferences"), list):
        out["preferences"] = compact_contact_items(out["preferences"], kind="preferences", limit=4, max_chars=52, drop_transient=False)
    rel_toks = [
        _contact_item_tokens(x, strip_fillers=True)
        for x in (out.get("relationships") if isinstance(out.get("relationships"), list) else [])
    ]
    exclude_toks = [
        _contact_item_tokens(x, strip_fillers=True)
        for field in ("relationships", "preferences")
        for x in (out.get(field) if isinstance(out.get(field), list) else [])
    ]
    for scalar in ("speaking_style", "habits", "notes"):
        val = out.get(scalar)
        if isinstance(val, str) and val.strip():
            exclude_toks.append(_contact_item_tokens(val, strip_fillers=True))
    if isinstance(out.get("facts"), list):
        out["facts"] = compact_contact_items(
            out["facts"],
            kind="facts",
            limit=6,
            max_chars=56,
            drop_transient=True,
            exclude_tokens=exclude_toks,
            rel_tokens=rel_toks,
        )
    if isinstance(out.get("tags"), list):
        raw_tags = out["tags"]
        compacted_tags = compact_query_tags(raw_tags, fallback_text="", limit=8, max_len=8)
        # Drop redundant shorter tag when a more specific tag contains it, or near-duplicate compound tags sharing a 2-char CJK prefix.
        dedup_tags = []
        for t in compacted_tags:
            if any(t != other and t in other and len(other) <= 8 for other in compacted_tags):
                continue
            if len(t) >= 4 and _CJK_RUN_RE.fullmatch(t) and any(
                len(prev) >= 4 and _CJK_RUN_RE.fullmatch(prev) and prev[:2] == t[:2]
                for prev in dedup_tags
            ):
                continue
            dedup_tags.append(t)
        out["tags"] = dedup_tags[:8]
    if isinstance(out.get("aliases"), list):
        out["aliases"] = list(dict.fromkeys(str(a).strip()[:32] for a in out["aliases"] if str(a).strip()))[:6]
    if isinstance(out.get("timeline"), list):
        out["timeline"] = _compact_contact_timeline(out["timeline"], limit=2, empty_limit=1)
    return out


def strings(value, limit=30, width=500):
    return list(dict.fromkeys(str(item).strip()[:width] for item in value if isinstance(item, (str, int)) and str(item).strip()))[:limit] if isinstance(value, list) else []


def timestamp(value, *, end_of_day=False):
    """Compare ISO dates, local archive dates and offset datetimes consistently."""
    if value in (None, ""):
        return ""
    if isinstance(value, (float, int)):
        date = datetime.fromtimestamp(value, timezone.utc)
    else:
        value = str(value).strip()
        date = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if end_of_day and len(value) == 10:
            date += timedelta(days=1, microseconds=-1)
    return date.astimezone(timezone.utc).isoformat(timespec="microseconds")


def known_date(value):
    try:
        normalized = timestamp(value)
        return str(value).strip() if isinstance(value, str) and normalized else normalized
    except (ValueError, TypeError, OverflowError, OSError):
        return ""


def normalize_sections(value):
    """Keep people and events as objects; never stringify structured summaries."""
    events, people, growth = [], [], []
    for row in value.get("events", [])[:80] if isinstance(value.get("events"), list) else []:
        if not isinstance(row, dict) or not (str(row.get("title", "")).strip() or row.get("id") and row.get("operation") == "delete"):
            continue
        title = str(row.get("title", "")).strip()[:200]
        summary = str(row.get("summary", ""))[:3000]
        events.append({"id": str(row.get("id", ""))[:100], "title": title,
            "summary": summary, "started_at": known_date(row.get("started_at", "")),
            "ended_at": known_date(row.get("ended_at", "")), "people": strings(row.get("people"), width=100),
            "tags": compact_query_tags(row.get("tags"), fallback_text=title or summary, limit=10, max_len=8),
            "evidence": strings(row.get("evidence")),
            "status": row.get("status") if row.get("status") in ("open", "resolved", "historical", "uncertain") else "historical",
            "operation": "delete" if row.get("operation") == "delete" else "upsert"})
    for row in value.get("people", [])[:60] if isinstance(value.get("people"), list) else []:
        if not isinstance(row, dict) or not str(row.get("user_id", "")).strip():
            continue
        person = {"user_id": str(row["user_id"])[:100], "operation": "delete" if row.get("operation") == "delete" else "upsert"}
        for field in ("facts", "preferences", "relationships", "tags", "remove_facts", "remove_preferences", "remove_relationships", "remove_tags", "evidence"):
            if field in row:
                if field.endswith("tags"):
                    person[field] = compact_query_tags(row[field], limit=8, max_len=8)
                elif field in ("facts", "preferences", "relationships"):
                    lim = 8 if field == "facts" else (6 if field == "preferences" else 5)
                    cap = 64 if field == "facts" else 52
                    person[field] = compact_contact_items(row[field], kind=field, limit=lim, max_chars=cap, drop_transient=(field == "facts"))
                else:
                    person[field] = strings(row[field], width=500)
        if isinstance(row.get("preferred_name"), str):
            person["preferred_name"] = row["preferred_name"][:120]
        people.append(person)
    for row in value.get("growth", [])[:12] if isinstance(value.get("growth"), list) else []:
        if isinstance(row, dict) and str(row.get("observation", "")).strip():
            growth.append({"observation": str(row["observation"])[:600], "lesson": str(row.get("lesson", ""))[:600],
                           "proposal": str(row.get("proposal", ""))[:600], "evidence": strings(row.get("evidence"))})
    return {"events": events, "people": people, "growth": growth}



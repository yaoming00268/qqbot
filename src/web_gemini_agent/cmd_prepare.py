"""Turn preparation and prompt/skill injection handler for WebChatRuntime."""
from __future__ import annotations

import json

from web_gemini_agent.skill_builder import (
    DEFAULT_WEB_SKILL_NAME,
    build_startup_skill_reminder,
    prepend_web_skill_invocation,
)
from web_gemini_agent.tag_parser import format_stealth_hint
from web_gemini_agent.urls import (
    GEMINI_APP_URL,
    is_gemini_gem_url,
    normalize_gemini_conversation_url as _conversation_url,
    normalize_gemini_url,
)


def handle_prepare_command(self, db, operation: str, params: dict, turn: dict) -> None:
    """Mutate ``turn`` in place for ``prepare`` / ``auto-prepare`` inside an active DB transaction."""
    if operation == 'prepare' and (turn.get('private_result') or turn.get('page_send') in ('ready', 'attempted')):
        return {'ok': False, 'error': 'invalid_state'}
    if operation == 'auto-prepare' and (turn['handoff'] != 'queued' or turn.get('page_send')):
        return {'ok': False, 'error': 'invalid_state'}
    rows = db.execute('SELECT data FROM webchat_turns WHERE namespace=? AND scope=? AND id<>?', (self.namespace, str(turn['scope']), turn['turn_id'])).fetchall()
    for row in rows:
        other = json.loads(row[0])
        if other['handoff'] in ('prepared', 'awaiting_reply', 'tool_wait'):
            if self._eligible(other):
                return {'ok': False, 'error': 'scope_busy'}
            self._cancel(other)
            self._save(db, other)
    if turn['reply'] != 'pending' or turn['pause_reason']:
        return {'ok': False, 'error': 'invalid_state'}
    private_result = turn.get('private_result')
    turn_kind = turn.get('turn_kind', 'chat')
    is_task = turn_kind == 'task'
    is_proactive = turn_kind == 'proactive' or bool(turn.get('proactive'))
    opts = self._options()
    if is_task:
        binding = None
        hint_url = turn.get('conversation_url_hint', '')
        reused_gacct = ''
        if not hint_url and opts.get('reuse_task_conversation_url'):
            chan_row = db.execute(
                "SELECT url, COALESCE(profile_alias,''), COALESCE(google_account,'') FROM webchat_url_sessions "
                "WHERE namespace=? AND scope=? AND channel=?",
                (self.namespace, str(turn['scope']), turn.get('channel') or 'task'),
            ).fetchone()
            if chan_row and _conversation_url(chan_row[0]):
                row_prof, row_gacct = chan_row[1], chan_row[2]
                turn_prof = str(turn.get('profile_alias') or '')
                turn_gacct = str(turn.get('google_account') or '')
                prof_ok = not row_prof or not turn_prof or row_prof == turn_prof
                gacct_ok = not row_gacct or not turn_gacct or row_gacct == turn_gacct
                if prof_ok and gacct_ok:
                    hint_url = chan_row[0]
                    reused_gacct = row_gacct
        turn['conversation_url'] = hint_url
        if reused_gacct and not turn.get('google_account'):
            turn['google_account'] = reused_gacct
        turn['start_url'] = GEMINI_APP_URL
        force_reinject = False
    else:
        raw_start = normalize_gemini_url(turn.get('start_url', '')) or str(turn.get('start_url', '') or '')
        if raw_start and (str(turn.get('profile_alias') or ''), raw_start) in self._inaccessible_gems:
            turn['start_url'] = ''
            turn['gem_intro'] = ''
        binding_scope = self._binding_scope(turn)
        binding = db.execute('SELECT url,version,identity,COALESCE(google_account,""),COALESCE(profile_alias,"") FROM webchat_bindings WHERE namespace=? AND scope=?', (self.namespace, binding_scope)).fetchone()
        turn_identity = self._turn_binding_identity(turn)
        turn_prof = str(turn.get('profile_alias') or '')
        turn_gacct = str(turn.get('google_account') or '')
        if binding:
            b_prof = str(binding[4] or '')
            b_gacct = str(binding[3] or '')
            prof_mismatch = bool(b_prof and turn_prof and b_prof != turn_prof)
            gacct_mismatch = bool(b_gacct and turn_gacct and b_gacct != turn_gacct)
            ident_mismatch = (binding[2] != '__manual__' and binding[2] != turn_identity)
            if prof_mismatch or gacct_mismatch or ident_mismatch:
                if operation == 'auto-prepare':
                    db.execute('DELETE FROM webchat_bindings WHERE namespace=? AND scope=?', (self.namespace, binding_scope))
                    binding = None
                else:
                    return {'ok': False, 'error': 'binding_stale'}
            elif binding[2] == '__manual__':
                db.execute(
                    'UPDATE webchat_bindings SET identity=?, profile_alias=CASE WHEN COALESCE(profile_alias,"")="" THEN ? ELSE profile_alias END WHERE namespace=? AND scope=?',
                    (turn_identity, turn_prof, self.namespace, binding_scope),
                )
                binding = (binding[0], binding[1], turn_identity, binding[3], b_prof or turn_prof)
        if not binding and private_result:
            hint_url = turn.get('conversation_url_hint', '')
            reused_gacct = ''
            if not hint_url and turn.get('channel'):
                chan_row = db.execute(
                    "SELECT url, COALESCE(profile_alias,''), COALESCE(google_account,'') FROM webchat_url_sessions "
                    "WHERE namespace=? AND scope=? AND channel=?",
                    (self.namespace, str(turn['scope']), turn['channel']),
                ).fetchone()
                if chan_row and _conversation_url(chan_row[0]):
                    row_prof, row_gacct = chan_row[1], chan_row[2]
                    prof_ok = not row_prof or not turn_prof or row_prof == turn_prof
                    gacct_ok = not row_gacct or not turn_gacct or row_gacct == turn_gacct
                    if prof_ok and gacct_ok:
                        hint_url = chan_row[0]
                        reused_gacct = row_gacct
            turn['conversation_url'] = hint_url
            if reused_gacct and not turn.get('google_account'):
                turn['google_account'] = reused_gacct
        else:
            turn['conversation_url'] = binding[0] if binding else ''
            if binding and binding[3]:
                turn['google_account'] = binding[3]
        reinject_row = (
            db.execute(
                "SELECT mode, scope FROM webchat_reinject WHERE namespace=? AND scope IN (?, '*') "
                "ORDER BY CASE WHEN scope='*' THEN 1 ELSE 0 END LIMIT 1",
                (self.namespace, str(turn['scope'])),
            ).fetchone()
            if not private_result and not is_proactive
            else None
        )
        force_reinject = bool(reinject_row)
        if force_reinject:
            turn['force_reinject'] = True
            turn['force_reinject_scope'] = reinject_row[1]
            if reinject_row[0] == 'new_chat' and binding:
                db.execute('DELETE FROM webchat_bindings WHERE namespace=? AND scope=?', (self.namespace, binding_scope))
                binding = None
                turn['conversation_url'] = ''
                turn['google_account'] = ''
    proto = opts['protocol_mode']
    turn['prompt_protocol'] = proto
    first_turn_since_startup = (
        not private_result
        and not is_task
        and not is_proactive
        and (force_reinject or str(turn['scope']) not in self._startup_skill_reminded_scopes)
    )
    use_skill = (
        bool(opts.get('web_skill_enabled'))
        and bool(opts.get('web_skill_name'))
        and opts.get('web_skill_invoke_mode', 'every_turn') != 'off'
        and not private_result
        and (
            opts.get('web_skill_invoke_mode', 'every_turn') == 'every_turn'
            or not binding
            or force_reinject
            or first_turn_since_startup
        )
    )
    active_skill = (opts['web_skill_name'] or DEFAULT_WEB_SKILL_NAME) if use_skill else ''
    if active_skill:
        turn['web_skill_name'] = active_skill
    if first_turn_since_startup and use_skill:
        turn['startup_skill_reminded'] = True
    eff_voice_emotions, eff_voice_char, _, eff_voice_lang = self._live_voice_state(turn)
    if not turn['prompt']:
        if is_task:
            task_body = str(turn.get('task_instruction') or turn['text']).strip()
            turn['prompt'] = '〔主代理委派任务〕\n' + task_body
        else:
            if binding and not force_reinject:
                prefix = ''
                # L1 soft preset binding: inject only lightweight style delta if style changed.
                if opts['soft_preset_binding'] and turn.get('style_overlay'):
                    prev_row = db.execute(
                        "SELECT data FROM webchat_turns WHERE namespace=? AND scope=? AND id<>? "
                        "AND json_extract(data,'$.reply')='accepted' ORDER BY rowid DESC LIMIT 1",
                        (self.namespace, str(turn['scope']), turn['turn_id']),
                    ).fetchone()
                    prev_style = json.loads(prev_row[0]).get('style_overlay', '') if prev_row else ''
                    if prev_style and prev_style != turn['style_overlay']:
                        prefix = '〔补充风格约定〕\n' + str(turn['style_overlay']).strip()
            elif not force_reinject and is_gemini_gem_url(turn.get('start_url', '')) and turn.get('gem_intro'):
                prefix = str(turn['gem_intro']).strip()
            else:
                prefix = str(turn['preset']).strip()
            if turn.get('startup_skill_reminded') and active_skill:
                startup_cfg = type('W', (), {
                    'protocol_mode': proto,
                    'tag_profile_custom': opts.get('custom_tag_profile') or {},
                    'allow_zero_tag_reply': opts.get('allow_zero_tag', True),
                    'web_skill_name': active_skill,
                    'allow_task_in_reminder': not is_proactive and not is_task and not private_result,
                })()
                reminder = build_startup_skill_reminder(
                    startup_cfg,
                    skill_name=active_skill,
                    voice_emotions=eff_voice_emotions,
                    voice_character=eff_voice_char,
                    voice_language=eff_voice_lang,
                    allow_skip=bool(turn.get('allow_skip', False)),
                )
                prefix = (prefix + '\n\n' + reminder).strip() if prefix else reminder
            target = turn.get('target')
            if (not private_result and not binding and turn['allow_summary'] and isinstance(target, dict)
                    and target.get('is_group') is False):
                prior = db.execute('SELECT data FROM webchat_turns WHERE namespace=? AND scope=? ORDER BY rowid DESC LIMIT 10', (self.namespace, str(turn['scope']))).fetchall()
                summary = [json.loads(row[0]) for row in reversed(prior)]
                summary = [
                    '用户：' + str(x['text']) + '\n回复：' + str(x.get('reply_text', ''))
                    for x in summary
                    if x.get('delivery') == 'accepted'
                    and x.get('summary_epoch', 0) == turn['summary_epoch']
                    and x.get('requester') == turn['requester']
                    and self._turn_same_persona(x, turn)
                ]
                if summary:
                    prefix += '\n〔已确认的往来〕\n' + '\n'.join(summary)[-2000:]
            if (not private_result and binding and turn['allow_summary'] and isinstance(target, dict)):
                recent_rows = db.execute(
                    'SELECT data FROM webchat_turns WHERE namespace=? AND scope=? AND id<>? ORDER BY rowid DESC LIMIT 12',
                    (self.namespace, str(turn['scope']), turn['turn_id']),
                ).fetchall()
                recent_tasks = []
                for row in recent_rows:
                    item = json.loads(row[0])
                    kind = item.get('turn_kind', 'chat')
                    if kind in ('chat', 'proactive') and item.get('reply') == 'accepted':
                        break
                    if (kind == 'task' and item.get('delivery') == 'accepted'
                            and item.get('summary_epoch', 0) == turn['summary_epoch']
                            and self._turn_same_persona(item, turn)
                            and (target.get('is_group') is True or item.get('requester') == turn['requester'])):
                        label_title = str(item.get('task_title') or item.get('task_instruction') or item.get('text') or '').strip()[:120]
                        body_snippet = str(item.get('reply_text') or '').strip()[:800]
                        if body_snippet:
                            recent_tasks.append(f"- 任务：{label_title}\n  结果：{body_snippet}")
                            if len(recent_tasks) >= 2:
                                break
                if recent_tasks:
                    recent_tasks.reverse()
                    prefix += '\n刚才办完的事：\n' + '\n'.join(recent_tasks)
            if not private_result and turn['allow_summary'] and self.memory:
                try:
                    snippets = self.memory(dict(turn))
                except Exception:
                    snippets = []
                if isinstance(snippets, list):
                    max_snips = int(turn.get('memory_max_snippets', 5))
                    max_chars = int(turn.get('memory_snippet_chars', 400))
                    snippets = [s[:max_chars] for s in snippets[:max_snips] if isinstance(s, str) and s.strip()]
                    if snippets:
                        prefix += '\n想起来的旧事：\n' + '\n'.join('- ' + s for s in snippets)
            action_hint = ''
            if proto == 'legacy':
                if turn['lookup_bvid']:
                    action_hint = '\n〔本轮可用动作〕\n仅在需要查询时把下列标签放在回复末行：\n[[QQBOT:1 {"action":"bili.lookup","args":{"bvid":"' + turn['lookup_bvid'] + '"}}]]'
                if eff_voice_emotions:
                    from voice_service import voice_language_instruction
                    action_hint += ('\n可选语音角色 ' + eff_voice_char + '，情绪 ' +
                        '、'.join(eff_voice_emotions) + '。' + voice_language_instruction(eff_voice_lang, concise=True) +
                        '。需要语音时在正文末行输出 '
                        '[[QQBOT:1 {"action":"reply.voice","args":{"emotion":"情绪","spoken_text":"朗读台词"}}]]。')
            context = str(turn.get('context', '')).strip()
            if context:
                prefix += '\n刚才聊到的：\n' + context
            label = (
                '' if (private_result and turn.get('ephemeral'))
                else '（帮我整理下面内容）' if private_result
                else '（群里安静了一会儿，有想聊的可以顺口说一句）' if is_proactive
                else ''
            )
            turn['prompt'] = (
                (prefix + '\n\n' + label + '\n' + str(turn['text']) + action_hint).strip()
                if label
                else (prefix + '\n\n' + str(turn['text']) + action_hint).strip()
            )
    if operation == 'auto-prepare':
        if private_result and turn.get('ephemeral'):
            turn['page_send'] = 'ready'
            turn['handoff'] = 'prepared'
            self._save(db, turn)
            return {'ok': True, 'turn': self._public(turn, True)}
        if proto != 'legacy':
            # V2 Stealth concise prompt: zero QQBOT, zero hex turn_id (when configured), <=3 lines.
            hint = format_stealth_hint(
                proto,
                custom_profile=opts.get('custom_tag_profile'),
                allow_skip=bool(turn.get('allow_skip', False)) and not is_task and not private_result,
                allow_task=(not is_task and not private_result and not is_proactive),
                voice_emotions=eff_voice_emotions if (not is_task and not private_result) else None,
                voice_character=eff_voice_char,
                voice_language=eff_voice_lang,
                lookup_bvid=turn.get('lookup_bvid', ''),
                allow_memory=(bool(self.memory_query) and opts['allow_active_memory'] and not is_task and not private_result and turn.get('allow_summary', False)),
                allow_agent=(bool(self.tool_handler) and opts['allow_agent_delegation'] and not is_task and not private_result and not is_proactive),
                agent_tools=opts.get('agent_tools') or [],
                allow_zero_tag=opts['allow_zero_tag'],
                soft_reply_chars=opts['soft_reply_chars'] if not is_task else 0,
                reply_limit=turn.get('reply_limit', 0),
                web_skill_name=active_skill,
            )
            parts = []
            if not opts['omit_turn_hash']:
                parts.append('〔本轮标识〕\n' + turn['turn_id'])
            if binding and not private_result and not is_task:
                prev_proto_row = db.execute(
                    "SELECT data FROM webchat_turns WHERE namespace=? AND scope=? AND id<>? "
                    "AND json_extract(data,'$.reply')='accepted' ORDER BY rowid DESC LIMIT 1",
                    (self.namespace, str(turn['scope']), turn['turn_id']),
                ).fetchone()
                prev_proto = json.loads(prev_proto_row[0]).get('prompt_protocol', '') if prev_proto_row else ''
                if prev_proto and prev_proto != proto:
                    parts.append(f"接下来改用 {proto} 记号，不用再发旧的 [[QQBOT:...]]。")
            if is_task:
                parts.append('请直接完成上述任务，给出准确、完整的结果正文。')
            if hint:
                parts.append(hint)
            if parts:
                turn['prompt'] += '\n\n' + '\n'.join(parts)
        else:
            if active_skill:
                if not opts['omit_turn_hash']:
                    turn['prompt'] += '\n\n〔本轮标识〕\n' + turn['turn_id']
            else:
                tag = '[[QQBOT:1 {"action":"reply.text","args":{}}]]'
                if is_task:
                    instruction = (
                        '\n\n〔本轮标识〕\n' + turn['turn_id'] +
                        '\n请直接完成上述任务，给出准确、完整、可直接发送给用户的结果正文，在句尾或最后单独一行输出 ' +
                        tag + '。标签使用纯文本，置于代码和引用之外。'
                    )
                elif private_result or is_proactive:
                    instruction = (
                        '\n\n〔本轮标识〕\n' + turn['turn_id'] +
                        '\n请先给出正常回复正文，句尾或最后单独一行输出 ' + tag +
                        '。标签使用纯文本，置于代码和引用之外。'
                    )
                else:
                    task_tag = '[[QQBOT:1 {"action":"task.run","args":{"instruction":"完整明确的任务指令","title":"简短标题"}}]]'
                    instruction = (
                        '\n\n〔本轮标识〕\n' + turn['turn_id'] +
                        '\n请先判断直接回复还是交由独立新对话执行任务：'
                        '\n- 普通回复：给出正常回复正文，句尾或最后单独一行输出 ' + tag + '（支持多个结束标签拆分为多条消息泡泡）。'
                        '\n- 独立任务（需要专门搜索、查资料、深度分析、整理长文或复杂计算时）：输出 ' + task_tag +
                        '，控制台会自动新建对话执行并将结果发回 QQ 并记入记忆库。'
                        '\n标签使用纯文本，置于代码和引用之外。'
                    )
                if turn['lookup_bvid']:
                    instruction += ' 如需本轮授权的 B 站查询，请只输出上面的 bili.lookup 标签。查询结果会返回给你，之后请给出最终回复。'
                if turn.get('allow_skip', False):
                    instruction += '\n若无需参与本轮群聊，只输出 [[QQBOT:1 {"action":"reply.skip","args":{}}]]。'
                if turn.get('reply_limit'):
                    instruction += f"\n回复正文控制在 {turn['reply_limit']} 字内。"
                turn['prompt'] += instruction
        if active_skill:
            turn['prompt'] = prepend_web_skill_invocation(turn['prompt'], active_skill)
        turn['page_send'] = 'ready'
    elif active_skill:
        turn['prompt'] = prepend_web_skill_invocation(turn['prompt'], active_skill)
    turn['handoff'] = 'prepared'


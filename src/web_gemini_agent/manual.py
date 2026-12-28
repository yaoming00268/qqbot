import asyncio
from contextlib import closing, contextmanager, suppress
import hashlib
import json
import logging
import os
import re
import secrets
import socket
import sqlite3
import threading
import time
from pathlib import Path

_logger = logging.getLogger("WebChatRuntime")

from messaging import SendError, SendUnavailable, SendUnknown
from web_gemini_agent.skill_builder import (
    DEFAULT_WEB_SKILL_NAME,
    build_startup_skill_reminder,
    prepend_web_skill_invocation,
)
from web_gemini_agent.store import (
    clean_turn_attachments,
    coalesce_queued_turn_db,
    create_task_turn_db,
    ensure_webchat_tables,
    housekeep_turns_db,
    invalidate_turns_db,
)
from web_gemini_agent.tag_parser import (
    export_plugin_tag_rules,
    format_stealth_hint,
    parse_tagged_reply,
)
from web_gemini_agent.urls import (
    GEMINI_APP_URL,
    is_gemini_app_start_url,
    is_gemini_conversation_url,
    is_gemini_gem_url,
    is_gemini_start_url,
    normalize_gemini_url,
)

_MAX_TEXT = 65536
_PAUSES = {'login_required', 'verification', 'quota', 'browser_unavailable', 'web_unavailable'}
_TERMINAL = {'accepted', 'failed', 'unknown', 'cancelled'}
_PAUSE_LABELS = {
    'login_required': 'Gemini 网页尚未登录（login_required）',
    'verification': 'Gemini 网页触发人机验证（verification）',
    'quota': 'Gemini 网页配额已耗尽或限流（quota）',
    'browser_unavailable': '内嵌浏览器或网页扩展暂不可用（browser_unavailable）',
    'web_unavailable': 'Gemini 网页端当前不可用或请求超时（web_unavailable）',
}
_ACTIVE_LOCK_OWNERS = {}


def _unlock_and_close_lock(fh, lock_key=None):
    if fh is None:
        return
    try:
        if not fh.closed:
            try:
                fh.seek(0)
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
            except OSError as exc:
                _logger.debug("Lockfile unlock skipped: %s", exc)
            fh.close()
    finally:
        if lock_key is not None and _ACTIVE_LOCK_OWNERS.get(lock_key) is fh:
            _ACTIVE_LOCK_OWNERS.pop(lock_key, None)


def _read_lock_owner(lockfile: Path) -> str:
    try:
        with open(lockfile, 'rb') as rf:
            rf.seek(1)
            raw = rf.read(512).decode('utf-8', errors='ignore').strip()
        if not raw:
            return ''
        info = json.loads(raw)
        pid = info.get('pid')
        return f'pid={pid}' if pid else ''
    except (OSError, ValueError, KeyError, TypeError) as exc:
        _logger.debug("Skipping unreadable webchat sidecar %s: %s", path, exc)
        return ''


def _sidecar(path, namespace):
    digest = hashlib.sha256(namespace.encode()).hexdigest()[:24]
    return Path(str(path) + '.webchat-' + digest + '.json')


def _conversation_url(value):
    return is_gemini_conversation_url(value)


def webchat_command(path, operation, *, namespace='', **params):
    if operation == 'accounts':
        accounts = []
        for sidecar in Path(path).parent.glob(Path(path).name + '.webchat-*.json'):
            try:
                entry = json.loads(sidecar.read_text(encoding='utf-8'))
                result = webchat_command(path, 'ping', namespace=entry['namespace'])
                if result.get('ok'):
                    accounts.append(entry['namespace'])
            except (OSError, ValueError, KeyError) as exc:
                _logger.debug("Skipping unreachable webchat sidecar %s: %s", sidecar, exc)
        return {'ok': True, 'accounts': sorted(accounts)}
    if not namespace:
        return {'ok': False, 'error': 'namespace_required'}
    try:
        entry = json.loads(_sidecar(path, namespace).read_text(encoding='utf-8'))
        if entry['namespace'] != namespace:
            raise ValueError('namespace mismatch')
        request = json.dumps({'token': entry['token'], 'operation': operation, 'params': params}, ensure_ascii=False).encode() + b'\n'
        if len(request) > 131072:
            raise ValueError('request too large')
        with socket.create_connection(('127.0.0.1', entry['port']), timeout=5) as connection:
            connection.sendall(request)
            with connection.makefile('rb') as stream:
                return json.loads(stream.readline(262144))
    except (OSError, ValueError, KeyError, json.JSONDecodeError):
        return {'ok': False, 'error': 'runtime_unavailable'}


class WebChatRuntime:
    def __init__(self, path, namespace, *, validate, deliver, lookup=None, validate_reply=None, visible=None, memory=None,
                 memory_query=None, tool_handler=None, growth_handler=None, config_provider=None, voice_context_provider=None,
                 protocol_mode='legacy', allow_zero_tag=True, omit_turn_hash=False, custom_tag_profile=None,
                 soft_preset_binding=False, max_tool_rounds=1, tool_result_mode='roundtrip',
                 allow_agent_delegation=False, agent_tools=None, allow_active_memory=False, soft_reply_chars=0):
        if not namespace:
            raise ValueError('namespace required')
        self.path = str(path)
        self.namespace = namespace
        self.validate = validate
        self.deliver = deliver
        self.lookup = lookup
        self.validate_reply = validate_reply
        self.visible = visible
        self.memory = memory
        self.memory_query = memory_query
        self.tool_handler = tool_handler
        self.growth_handler = growth_handler
        self.config_provider = config_provider
        self.voice_context_provider = voice_context_provider
        self._defaults = {
            'protocol_mode': protocol_mode,
            'allow_zero_tag': bool(allow_zero_tag),
            'omit_turn_hash': bool(omit_turn_hash),
            'custom_tag_profile': dict(custom_tag_profile) if isinstance(custom_tag_profile, dict) else {},
            'soft_preset_binding': bool(soft_preset_binding),
            'max_tool_rounds': max(1, int(max_tool_rounds or 1)),
            'tool_result_mode': tool_result_mode if tool_result_mode in ('roundtrip', 'direct') else 'roundtrip',
            'allow_agent_delegation': bool(allow_agent_delegation),
            'agent_tools': list(agent_tools) if agent_tools else [],
            'allow_active_memory': bool(allow_active_memory),
            'soft_reply_chars': max(0, int(soft_reply_chars or 0)),
            'concise_voice_tag': True,
            'paused_scopes': [],
            'web_skill_enabled': False,
            'web_skill_name': '',
            'web_skill_invoke_mode': 'every_turn',
            'auto_switch_web_mode': True,
            'reuse_task_conversation_url': False,
            'attach_inbound_media': True,
            'attachment_method': 'auto',
            'silent_browser': True,
        }
        self._startup_skill_reminded_scopes = set()
        self._inaccessible_gems = set()
        self._last_client_poll = 0.0
        self._private_checks = {}
        self._state_waiters = set()
        self._waiters_lock = threading.Lock()
        self.token = secrets.token_urlsafe(32)
        self.sidecar = _sidecar(path, namespace)
        self.lockfile = Path(str(self.sidecar) + '.lock')
        self._lock_key = (os.path.normcase(os.path.abspath(str(self.lockfile))), str(namespace))
        Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        try:
            lock_timeout = float(os.environ.get('QQBOT_WEBCHAT_LOCK_TIMEOUT', '1.5') or 1.5)
        except (TypeError, ValueError):
            lock_timeout = 1.5
        deadline = time.monotonic() + max(0.0, min(10.0, lock_timeout))
        self.owner = None
        last_exc = None
        while True:
            fh = open(self.lockfile, 'a+b')
            try:
                fh.seek(0)
                if os.name == 'nt':
                    import msvcrt
                    msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                self.owner = fh
                _ACTIVE_LOCK_OWNERS[self._lock_key] = fh
                try:
                    # Keep byte 0 locked as sentinel; store owner metadata starting at byte 1
                    # so readers on Windows can inspect pid=... despite mandatory byte-range locking.
                    fh.seek(0)
                    fh.write(b'\n')
                    fh.seek(1)
                    fh.truncate()
                    fh.write(json.dumps({'pid': os.getpid(), 'namespace': self.namespace, 'started_at': time.time()}).encode('utf-8'))
                    fh.flush()
                except OSError as exc:
                    _logger.debug("Lockfile metadata write skipped: %s", exc)
                break
            except OSError as exc:
                last_exc = exc
                fh.close()
                if time.monotonic() >= deadline:
                    owner_hint = _read_lock_owner(self.lockfile)
                    suffix = f' ({owner_hint})' if owner_hint else ''
                    raise RuntimeError(f'namespace already active{suffix}') from last_exc
                time.sleep(0.05)
        try:
            with self._db() as db:
                ensure_webchat_tables(db, create_turns=True)
                for row in db.execute('SELECT id,data FROM webchat_turns WHERE namespace=?', (namespace,)).fetchall():
                    turn = json.loads(row[1])
                    turn['verified'] = False
                    for key in ('delivery', 'action', 'receipt_delivery'):
                        if turn.get(key) == 'sending':
                            turn[key] = 'unknown'
                    self._save(db, turn)
        except BaseException:
            _unlock_and_close_lock(self.owner, self._lock_key)
            raise
    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.execute('PRAGMA busy_timeout=10000')
        db.execute('PRAGMA synchronous=NORMAL')
        try:
            with db:
                yield db
        finally:
            db.close()

    def _housekeep(self, *, max_age_seconds: float = 7 * 86400.0, keep_recent: int = 200) -> int:
        """Prune old terminal webchat_turns and checkpoint WAL to keep runtime.sqlite3 compact."""
        with self._db() as db:
            return housekeep_turns_db(db, self.namespace, max_age_seconds=max_age_seconds, keep_recent=keep_recent)

    def _notify_state_change(self) -> None:
        with self._waiters_lock:
            waiters = list(self._state_waiters)
        for loop, ev in waiters:
            if loop.is_closed():
                continue
            try:
                loop.call_soon_threadsafe(ev.set)
            except RuntimeError as exc:
                _logger.debug("State waiter notification skipped on closed loop: %s", exc)

    def _save(self, db, turn):
        db.execute('UPDATE webchat_turns SET data=? WHERE namespace=? AND id=?', (json.dumps(turn, ensure_ascii=False), self.namespace, turn['turn_id']))

    def _get(self, db, turn_id):
        row = db.execute('SELECT data FROM webchat_turns WHERE namespace=? AND id=?', (self.namespace, turn_id)).fetchone()
        return json.loads(row[0]) if row else None

    def _eligible(self, turn):
        try:
            if turn.get('private_result'):
                self._private_checks[(turn['scope'], turn['source_id'])]()
            return time.time() < turn['expires'] and bool(self.validate(dict(turn)))
        except (Exception, asyncio.CancelledError):
            return False

    def is_client_active(self, max_idle_seconds: float = 30.0) -> bool:
        return self._last_client_poll > 0.0 and (time.monotonic() - self._last_client_poll) <= max(1.0, float(max_idle_seconds))

    def client_status(self) -> dict:
        age = round(max(0.0, time.monotonic() - self._last_client_poll), 2) if self._last_client_poll > 0.0 else None
        pending = paused = 0
        try:
            with self._db() as db:
                row = db.execute(
                    "SELECT "
                    "COALESCE(SUM(CASE WHEN json_extract(data,'$.reply')='pending' AND json_extract(data,'$.handoff')!='cancelled' THEN 1 ELSE 0 END), 0), "
                    "COALESCE(SUM(CASE WHEN json_extract(data,'$.reply')='pending' AND COALESCE(json_extract(data,'$.pause_reason'),'')!='' THEN 1 ELSE 0 END), 0) "
                    "FROM webchat_turns WHERE namespace=?",
                    (self.namespace,),
                ).fetchone()
                if row:
                    pending, paused = int(row[0] or 0), int(row[1] or 0)
        except Exception as exc:
            _logger.debug('WebChatRuntime client_status db probe failed: %s', exc)
        return {
            'namespace': self.namespace,
            'pid': os.getpid(),
            'client_active': self.is_client_active(),
            'last_poll_age_seconds': age,
            'pending_turns': pending,
            'paused_turns': paused,
        }

    async def request_private(self, *, check, return_details=False, queue_timeout=0.0, max_wait=0.0, **fields):
        """Return the web output to its original task without a QQ delivery."""
        key = (fields['scope'], fields['source_id'])
        if key in self._private_checks:
            raise RuntimeError('此网页任务正在处理。')
        self._private_checks[key] = check
        turn = None
        started_mono = time.monotonic()
        queue_limit = float(queue_timeout or 0.0)
        wait_limit = float(max_wait or 0.0)
        loop = asyncio.get_running_loop()
        ev = asyncio.Event()
        waiter_entry = (loop, ev)
        with self._waiters_lock:
            self._state_waiters.add(waiter_entry)

        def _fetch_turn(tid: str):
            with self._db() as db:
                return self._get(db, tid)

        def _cancel_if_pending(tid: str):
            with self._db() as db:
                db.execute('BEGIN IMMEDIATE')
                current = self._get(db, tid)
                if current and current['reply'] == 'pending':
                    self._cancel(current)
                    self._save(db, current)

        try:
            turn = self.create_turn(**fields, private_result=True)
            while True:
                ev.clear()
                check()
                current = await asyncio.to_thread(_fetch_turn, turn['turn_id'])
                if not current or current['handoff'] == 'cancelled' or not self._eligible(current):
                    raise RuntimeError('网页任务已取消或超时，请重新发送命令。')
                if current['reply'] == 'accepted':
                    if return_details:
                        return {
                            'reply_text': current.get('reply_text', ''),
                            'conversation_url': current.get('conversation_url', ''),
                            'media': list(current.get('reply_media') or []),
                            'turn_id': current['turn_id'],
                        }
                    return current['reply_text']
                if current.get('pause_reason'):
                    reason = str(current.get('pause_reason') or 'web_unavailable')
                    detail = _PAUSE_LABELS.get(reason, f'网页端暂停（{reason}）')
                    raise RuntimeError(f'内置 Gemini 暂未完成任务：{detail}；请查看 Studio 中的网页状态。')
                elapsed = time.monotonic() - started_mono
                if queue_limit > 0.0 and current.get('handoff') == 'queued' and not self.is_client_active() and elapsed >= queue_limit:
                    raise RuntimeError(
                        f'未检测到 Studio 或浏览器扩展轮询网页端（已等待 {int(elapsed)}s），任务已取消。'
                        '请打开 QQBot Studio 并确认网页桥接/扩展已连接后重试。'
                    )
                if wait_limit > 0.0 and elapsed >= wait_limit:
                    raise RuntimeError(f'等待 Gemini 网页端响应超时（{int(elapsed)}s），任务已取消。')
                next_wake = 0.5
                if queue_limit > 0.0 and current.get('handoff') == 'queued' and not self.is_client_active():
                    next_wake = min(next_wake, max(0.02, queue_limit - elapsed))
                if wait_limit > 0.0:
                    next_wake = min(next_wake, max(0.02, wait_limit - elapsed))
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(ev.wait(), timeout=next_wake)
        finally:
            with self._waiters_lock:
                self._state_waiters.discard(waiter_entry)
            self._private_checks.pop(key, None)
            if turn:
                await asyncio.shield(asyncio.to_thread(_cancel_if_pending, turn['turn_id']))

    def _options(self):
        opts = dict(self._defaults)
        if callable(self.config_provider):
            try:
                cfg = self.config_provider()
            except Exception:
                cfg = None
            if cfg is not None:
                opts['protocol_mode'] = getattr(cfg, 'protocol_mode', opts['protocol_mode'])
                opts['allow_zero_tag'] = bool(getattr(cfg, 'allow_zero_tag_reply', opts['allow_zero_tag']))
                opts['omit_turn_hash'] = bool(getattr(cfg, 'omit_turn_hash_in_prompt', opts['omit_turn_hash']))
                custom = getattr(cfg, 'tag_profile_custom', None)
                if isinstance(custom, dict):
                    opts['custom_tag_profile'] = dict(custom)
                opts['soft_preset_binding'] = bool(getattr(cfg, 'soft_preset_binding', opts['soft_preset_binding']))
                opts['max_tool_rounds'] = max(1, int(getattr(cfg, 'max_tool_rounds', opts['max_tool_rounds']) or 1))
                opts['tool_result_mode'] = getattr(cfg, 'tool_result_mode', opts['tool_result_mode'])
                opts['allow_agent_delegation'] = bool(getattr(cfg, 'allow_agent_delegation', opts['allow_agent_delegation']))
                wl = getattr(cfg, 'agent_tool_whitelist', None)
                if isinstance(wl, list):
                    opts['agent_tools'] = [str(x) for x in wl if isinstance(x, str) and x.strip()]
                opts['allow_active_memory'] = bool(getattr(cfg, 'allow_active_memory_query', opts['allow_active_memory']))
                opts['soft_reply_chars'] = max(0, int(getattr(cfg, 'soft_reply_chars', opts['soft_reply_chars']) or 0))
                opts['concise_voice_tag'] = bool(getattr(cfg, 'concise_voice_tag', opts['concise_voice_tag']))
                paused = getattr(cfg, 'paused_scopes', None)
                if isinstance(paused, list):
                    opts['paused_scopes'] = [str(x) for x in paused if isinstance(x, str)]
                opts['web_skill_enabled'] = bool(getattr(cfg, 'web_skill_enabled', opts['web_skill_enabled']))
                opts['web_skill_name'] = str(getattr(cfg, 'web_skill_name', opts['web_skill_name']) or '').strip() or DEFAULT_WEB_SKILL_NAME
                opts['web_skill_invoke_mode'] = str(getattr(cfg, 'web_skill_invoke_mode', opts['web_skill_invoke_mode']) or 'every_turn').strip().lower()
                opts['auto_switch_web_mode'] = bool(getattr(cfg, 'auto_switch_web_mode', opts['auto_switch_web_mode']))
                opts['reuse_task_conversation_url'] = bool(getattr(cfg, 'reuse_task_conversation_url', opts['reuse_task_conversation_url']))
                opts['attach_inbound_media'] = bool(getattr(cfg, 'attach_inbound_media', opts['attach_inbound_media']))
                opts['attachment_method'] = str(getattr(cfg, 'attachment_method', opts['attachment_method']) or 'auto').strip().lower()
                opts['silent_browser'] = bool(getattr(cfg, 'silent_browser', opts['silent_browser']))
        return opts

    def _live_voice_state(self, turn):
        """Resolve live voice language/character/emotions for WebChat turns (falling back to stored turn fields)."""
        from voice_service import normalize_voice_language

        stored_emotions = list(turn.get('voice_emotions') or [])
        stored_char = str(turn.get('voice_character') or '')
        stored_descs = dict(turn.get('voice_descriptions') or {})
        stored_lang = normalize_voice_language(turn.get('voice_language') or 'ja')
        if turn.get('private_result'):
            return ([], '', {}, stored_lang)
        if callable(self.voice_context_provider):
            try:
                vc = self.voice_context_provider()
            except Exception:
                vc = None
            if isinstance(vc, dict):
                lang = normalize_voice_language(vc.get('language') or stored_lang)
                if not vc.get('enabled', True):
                    return ([], '', {}, lang)
                emotions = list(vc.get('emotions') or [])
                if not emotions and stored_emotions:
                    emotions = stored_emotions
                char = str(vc.get('character') or stored_char)
                descs = dict(vc.get('emotion_descriptions') or stored_descs)
                return (emotions, char, descs, lang)
        return (stored_emotions, stored_char, stored_descs, stored_lang)

    def create_turn(self, *, scope, session_key, generation, source_id, requester, account_alias, profile_alias, preset_version, preset, text, target, lookup_bvid='', ttl=1800, allow_summary=False, context='', allow_skip=False, voice_emotions=None, voice_character='', voice_descriptions=None, voice_language='', reply_limit=0, private_result=False, start_url='', turn_kind='chat', proactive=False, proactive_anchor_id='', proactive_nonce='', gem_intro='', task_reply_limit=0, identity_version='', style_overlay='', memory_max_snippets=5, memory_snippet_chars=400, not_before=0.0, attachments=None, web_mode='', web_tool='', web_model='', channel='', conversation_url_hint='', ephemeral=False):
        if not all(str(x) for x in (scope, session_key, source_id, requester, account_alias, profile_alias)) or not 0 < ttl <= 86400:
            raise ValueError('invalid turn')
        if turn_kind not in ('chat', 'task', 'proactive'):
            raise ValueError('invalid turn kind')
        if proactive:
            turn_kind = 'proactive'
        normalized_start = ''
        if start_url:
            if not is_gemini_start_url(start_url):
                raise ValueError('invalid start url')
            normalized_start = normalize_gemini_url(start_url)
        if len(str(text).encode()) > _MAX_TEXT or len(str(preset).encode()) > _MAX_TEXT or len(str(context).encode()) > 8192:
            raise ValueError('turn too large')
        if lookup_bvid and (not re.fullmatch(r'BV[0-9A-Za-z]{10}', lookup_bvid) or lookup_bvid not in text):
            raise ValueError('lookup must be explicit in source text')
        source_parts = [str(scope), str(source_id)]
        if isinstance(target, dict) and target.get('self_id'):
            source_parts.append(str(target['self_id']))
        if private_result:
            source_parts.append('private_result')
            lookup_bvid, allow_skip, voice_emotions = '', False, None
            normalized_start = ''
        elif turn_kind == 'proactive':
            source_parts.extend(['proactive', str(proactive_nonce or int(time.time() * 1000))])
            lookup_bvid = ''
        source = json.dumps(source_parts, ensure_ascii=False)
        turn_id = hashlib.sha256((self.namespace + '\0' + source).encode()).hexdigest()
        allow_skip = (allow_skip is True or turn_kind == 'proactive') and isinstance(target, dict) and target.get('is_group') is True
        resolved_mode = str(web_mode or ('task' if turn_kind == 'task' else 'chat')).strip().lower()
        if resolved_mode not in ('chat', 'task'):
            resolved_mode = 'task' if turn_kind == 'task' else 'chat'
        turn = dict(turn_id=turn_id, scope=scope, session_key=session_key, generation=generation, source_id=source_id, requester=requester, account_alias=account_alias, profile_alias=profile_alias, preset_version=preset_version, preset=preset, text=text, context=context, target=target, lookup_bvid=lookup_bvid, allow_summary=bool(allow_summary), allow_skip=allow_skip, expires=time.time()+ttl, handoff='queued', reply='pending', delivery='not_started', action='none', receipt_delivery='not_started', verified=False, conversation_url='', prompt='', pause_reason='', delivery_id=turn_id+':reply', action_id=turn_id+':action', receipt_delivery_id=turn_id+':lookup', turn_kind=turn_kind, web_mode=resolved_mode)
        if normalized_start:
            turn['start_url'] = normalized_start
        if web_tool:
            turn['web_tool'] = str(web_tool).strip()[:48]
        if web_model:
            turn['web_model'] = str(web_model).strip()[:80]
        if channel:
            turn['channel'] = str(channel).strip()[:64]
        if conversation_url_hint:
            hint_norm = normalize_gemini_url(conversation_url_hint)
            if _conversation_url(hint_norm):
                turn['conversation_url_hint'] = hint_norm
        if clean_atts := clean_turn_attachments(attachments):
            turn['attachments'] = clean_atts
        if gem_intro:
            turn['gem_intro'] = str(gem_intro)[:4000]
        if identity_version:
            turn['identity_version'] = str(identity_version)[:128]
        if style_overlay:
            turn['style_overlay'] = str(style_overlay)[:400]
        if not_before and float(not_before) > 0:
            turn['not_before'] = float(not_before)
        if turn_kind == 'proactive':
            turn['proactive'] = True
            if proactive_anchor_id:
                turn['proactive_anchor_id'] = str(proactive_anchor_id)
        turn['voice_emotions'] = [x for x in (voice_emotions or []) if isinstance(x, str) and 0 < len(x) <= 100][:100]
        if isinstance(voice_descriptions, dict) and voice_descriptions:
            turn['voice_descriptions'] = {str(k)[:100]: str(v)[:120] for k, v in list(voice_descriptions.items())[:100]}
        if reply_limit:
            turn['reply_limit'] = int(reply_limit)
        if task_reply_limit:
            turn['task_reply_limit'] = int(task_reply_limit)
        if memory_max_snippets != 5:
            turn['memory_max_snippets'] = max(0, min(20, int(memory_max_snippets)))
        if memory_snippet_chars != 400:
            turn['memory_snippet_chars'] = max(60, min(800, int(memory_snippet_chars)))
        if private_result:
            turn['private_result'] = True
        if ephemeral:
            turn['ephemeral'] = True
        turn['voice_character'] = str(voice_character)[:100]
        from voice_service import normalize_voice_language
        turn['voice_language'] = normalize_voice_language(voice_language) if str(voice_language or '').strip() else 'ja'
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            existing = self._get(db, turn_id)
            if existing:
                for key in ('scope', 'session_key', 'generation', 'source_id', 'requester', 'account_alias', 'profile_alias', 'preset_version', 'preset', 'text', 'target', 'lookup_bvid', 'allow_summary'):
                    if existing.get(key, '') != turn[key]:
                        raise ValueError('source conflict')
                if existing.get('allow_skip', False) != allow_skip:
                    raise ValueError('source conflict')
                return existing
            if not self._eligible(turn):
                raise ValueError('ineligible')
            if db.execute('SELECT COUNT(*) FROM webchat_turns WHERE namespace=? AND scope=?', (self.namespace, str(scope))).fetchone()[0] >= 10000:
                raise ValueError('scope limit')
            epoch = db.execute('SELECT epoch FROM webchat_epochs WHERE namespace=? AND scope=?', (self.namespace, str(scope))).fetchone()
            turn['summary_epoch'] = epoch[0] if epoch else 0
            db.execute('INSERT INTO webchat_turns VALUES (?,?,?,?,?)', (self.namespace, turn_id, source, str(scope), json.dumps(turn, ensure_ascii=False)))
        return turn

    def coalesce_queued_turn(self, scope, requester, extra_text, *, window_seconds=1.5, new_source_id='', extra_context=''):
        """Merge a rapid follow-up message from the same requester into a queued, un-prepared turn."""
        if window_seconds <= 0 or not str(extra_text or '').strip():
            return None
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            return coalesce_queued_turn_db(
                db, self.namespace, scope, requester, extra_text,
                window_seconds=window_seconds, new_source_id=new_source_id,
                extra_context=extra_context, max_text_bytes=_MAX_TEXT,
            )

    def has_pending_scope(self, scope):
        now = time.time()
        with self._db() as db:
            rows = db.execute(
                "SELECT data FROM webchat_turns WHERE namespace=? AND scope=? "
                "AND json_extract(data,'$.reply')='pending' AND json_extract(data,'$.expires')>?",
                (self.namespace, str(scope), now),
            ).fetchall()
        for row in rows:
            turn = json.loads(row[0])
            if turn.get('handoff') != 'cancelled':
                return True
        return False

    def cancel_pending_proactive(self, scope):
        cancelled = 0
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            rows = db.execute(
                "SELECT data FROM webchat_turns WHERE namespace=? AND scope=? "
                "AND json_extract(data,'$.reply')='pending' AND json_extract(data,'$.proactive')=1",
                (self.namespace, str(scope)),
            ).fetchall()
            for row in rows:
                turn = json.loads(row[0])
                if turn.get('handoff') != 'cancelled':
                    self._cancel(turn)
                    self._save(db, turn)
                    cancelled += 1
        return cancelled

    def _create_task_turn(self, db, parent_turn, instruction, title='', *, web_tool='', web_mode='task', channel='task'):
        """Atomically create a child task turn that runs in a brand-new or channel-bound Gemini conversation."""
        return create_task_turn_db(
            db, self.namespace, parent_turn, instruction, title,
            web_tool=web_tool, web_mode=web_mode, channel=channel,
        )

    def invalidate(self, scope=None):
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            invalidate_turns_db(
                db, self.namespace, scope,
                cancel_turn=self._cancel,
                on_clear_scope=self.reset_startup_skill_reminders,
            )
        self._notify_state_change()

    @staticmethod
    def _cancel(turn):
        turn['verified'] = False
        if turn['delivery'] != 'accepted':
            turn['handoff'] = 'cancelled'
        for key in ('delivery', 'action', 'receipt_delivery'):
            if turn.get(key) == 'sending':
                turn[key] = 'unknown'
            elif turn.get(key) in ('queued', 'pending', 'not_started'):
                turn[key] = 'cancelled'

    def reset_startup_skill_reminders(self, scope=None):
        """Reset startup built-in skill reminder tracking so the next turn reminds the bot again."""
        if scope is None:
            self._startup_skill_reminded_scopes.clear()
        else:
            self._startup_skill_reminded_scopes.discard(str(scope))

    def _command(self, operation, params):
        try:
            return self._command_inner(operation, params)
        finally:
            if operation not in ('ping', 'health', 'status', 'list', 'list-urls', 'auto-next'):
                self._notify_state_change()

    def _command_inner(self, operation, params):
        if operation == 'ping':
            return {'ok': True, **self.client_status()}
        if operation == 'health':
            return {'ok': True, **self.client_status()}
        if operation == 'reset-skill-reminders':
            scope = params.get('scope') if isinstance(params, dict) else None
            self.reset_startup_skill_reminders(scope=scope or None)
            return {'ok': True}
        if operation in ('auto-next', 'auto-prepare', 'auto-claim', 'auto-verify', 'auto-release', 'auto-resume', 'confirm', 'submit-reply', 'pause'):
            self._last_client_poll = time.monotonic()
        elif operation == 'status' and self._last_client_poll > 0.0:
            # Keep dispatcher heartbeat warm while Studio polls status on an in-flight turn.
            self._last_client_poll = time.monotonic()
        with self._db() as db:
            db.execute('BEGIN IMMEDIATE')
            from web_gemini_agent.cmd_session import handle_session_command
            _session_result = handle_session_command(self, db, operation, params)
            if _session_result is not None:
                return _session_result
            turn = self._get(db, params.get('turn_id', ''))
            if not turn or not self._visible(turn):
                return {'ok': False, 'error': 'turn_not_found'}
            if operation == 'status':
                public = self._public(turn)
                if (turn['handoff'] == 'queued' and not turn.get('private_result')
                        and turn.get('turn_kind', 'chat') != 'task' and self._eligible(turn)):
                    binding = db.execute('SELECT url,identity FROM webchat_bindings WHERE namespace=? AND scope=?',
                                         (self.namespace, str(turn['scope']))).fetchone()
                    if binding and binding[1] in (self._turn_binding_identity(turn), '__manual__') and _conversation_url(binding[0]):
                        public['conversation_url'] = binding[0]
                return {'ok': True, 'turn': public}
            if operation in ('cancel', 'reset'):
                if operation == 'reset':
                    self._startup_skill_reminded_scopes.discard(str(turn['scope']))
                    db.execute('INSERT INTO webchat_epochs VALUES (?,?,1) ON CONFLICT(namespace,scope) DO UPDATE SET epoch=epoch+1', (self.namespace, str(turn['scope'])))
                    db.execute('DELETE FROM webchat_bindings WHERE namespace=? AND scope=?', (self.namespace, str(turn['scope'])))
                    db.execute("DELETE FROM webchat_url_sessions WHERE namespace=? AND scope=? AND channel='chat'", (self.namespace, str(turn['scope'])))
                    rows = db.execute('SELECT data FROM webchat_turns WHERE namespace=? AND scope=?', (self.namespace, str(turn['scope']))).fetchall()
                    for row in rows:
                        other = json.loads(row[0])
                        self._cancel(other)
                        self._save(db, other)
                    self._cancel(turn)
                else:
                    self._cancel(turn)
                self._save(db, turn)
                return {'ok': True, 'turn': self._public(turn, operation in ('prepare', 'rebind'))}
            if operation == 'submit-reply' and turn.get('tool_reply_hash') and isinstance(params.get('text'), str) and hashlib.sha256(params['text'].encode()).hexdigest() == turn['tool_reply_hash']:
                return {'ok': True, 'turn': self._public(turn)}
            if operation == 'submit-reply' and turn.get('reply_hash'):
                raw = params.get('text', '')
                same = isinstance(raw, str) and hashlib.sha256(raw.encode()).hexdigest() == turn['reply_hash']
                return {'ok': same, 'error': '' if same else 'reply_conflict', 'turn': self._public(turn)}
            if not self._eligible(turn) or turn['handoff'] == 'cancelled':
                return {'ok': False, 'error': 'ineligible'}
            if operation == 'pause':
                if params.get('reason') not in _PAUSES:
                    return {'ok': False, 'error': 'invalid_pause'}
                turn['pause_reason'] = params['reason']
                turn['verified'] = False
            elif operation == 'auto-resume':
                if (turn.get('page_send') not in ('ready', 'attempted') or not turn.get('pause_reason')
                        or turn['handoff'] not in ('prepared', 'awaiting_reply') or turn['reply'] != 'pending'):
                    return {'ok': False, 'error': 'invalid_state'}
                turn['pause_reason'] = ''
            elif operation in ('prepare', 'auto-prepare'):
                from web_gemini_agent.cmd_prepare import handle_prepare_command
                _cmd_res = handle_prepare_command(self, db, operation, params, turn)
                if _cmd_res is not None:
                    return _cmd_res
            elif operation == 'auto-claim':
                attempt = params.get('attempt_id', '')
                if (not isinstance(attempt, str) or not re.fullmatch(r'[0-9a-f]{32}', attempt)
                        or turn.get('page_send') != 'ready' or turn['handoff'] != 'prepared'
                        or turn['reply'] != 'pending' or turn['pause_reason']):
                    return {'ok': False, 'error': 'invalid_state'}
                turn.update(page_send='attempted', page_attempt=attempt)
            elif operation == 'auto-release':
                if (turn.get('page_send') != 'attempted' or turn['handoff'] != 'prepared'
                        or turn.get('page_attempt') != params.get('attempt_id') or turn['pause_reason']):
                    return {'ok': False, 'error': 'invalid_state'}
                turn.update(page_send='ready', page_attempt='')
            elif operation == 'auto-verify':
                if (turn.get('page_send') != 'attempted' or turn['handoff'] not in ('prepared', 'awaiting_reply')
                        or turn['reply'] != 'pending' or turn['pause_reason']
                        or not isinstance(params.get('attempt_id'), str)
                        or not re.fullmatch(r'[0-9a-f]{32}', params['attempt_id'])
                        or turn.get('page_attempt') != params['attempt_id']):
                    return {'ok': False, 'error': 'invalid_state'}
            elif operation == 'rebind':
                if (turn.get('private_result') or turn.get('turn_kind', 'chat') == 'task'
                        or turn['reply'] != 'pending' or turn.get('page_send') == 'attempted'):
                    return {'ok': False, 'error': 'invalid_state'}
                rows = db.execute('SELECT data FROM webchat_turns WHERE namespace=? AND scope=? AND id<>?', (self.namespace, str(turn['scope']), turn['turn_id'])).fetchall()
                if any(json.loads(row[0])['handoff'] in ('prepared', 'awaiting_reply') for row in rows):
                    return {'ok': False, 'error': 'scope_busy'}
                db.execute('DELETE FROM webchat_bindings WHERE namespace=? AND scope=?', (self.namespace, str(turn['scope'])))
                db.execute("DELETE FROM webchat_url_sessions WHERE namespace=? AND scope=? AND channel='chat'", (self.namespace, str(turn['scope'])))
                turn.update(conversation_url='', verified=False, handoff='queued', prompt='', pause_reason='',
                            page_send='', page_attempt='')
            elif operation in ('confirm', 'resume'):
                from web_gemini_agent.cmd_reply import handle_confirm_command
                _cmd_res = handle_confirm_command(self, db, operation, params, turn)
                if _cmd_res is not None:
                    return _cmd_res
            elif operation == 'submit-reply':
                from web_gemini_agent.cmd_reply import handle_submit_reply_command
                _cmd_res = handle_submit_reply_command(self, db, operation, params, turn)
                if _cmd_res is not None:
                    return _cmd_res
            else:
                return {'ok': False, 'error': 'unknown_operation'}
            self._save(db, turn)
            return {'ok': True, 'turn': self._public(turn, operation in ('prepare', 'rebind', 'auto-prepare', 'auto-claim'))}

    def _visible(self, turn):
        if self.visible is None:
            return True
        try:
            return bool(self.visible(dict(turn)))
        except Exception:
            return False

    @staticmethod
    def _binding_scope(turn):
        if turn.get('private_result'):
            return turn['scope'] + '\0' + turn['turn_id']
        if turn.get('turn_kind') == 'task':
            return turn['scope'] + '\0task\0' + turn['turn_id']
        return str(turn['scope'])

    def _turn_binding_identity(self, turn):
        return self._binding_identity(turn, soft_preset_binding=self._options().get('soft_preset_binding', False))

    def _turn_same_persona(self, first, second):
        return self._same_persona_identity(first, second, soft_preset_binding=self._options().get('soft_preset_binding', False))

    @staticmethod
    def _binding_identity(turn, *, soft_preset_binding=False):
        target = turn.get('target')
        self_id = target.get('self_id', '') if isinstance(target, dict) else ''
        start_url = '' if turn.get('turn_kind') == 'task' else str(turn.get('start_url', ''))
        if start_url and is_gemini_app_start_url(start_url):
            start_url = ''
        version_key = turn.get('identity_version') if (soft_preset_binding and turn.get('identity_version')) else turn['preset_version']
        return json.dumps([turn['session_key'], turn['generation'], turn['account_alias'], turn['profile_alias'], version_key, self_id, start_url], ensure_ascii=False, sort_keys=True)

    @staticmethod
    def _same_persona_identity(first, second, *, soft_preset_binding=False):
        """Compare session/account/persona identity, tolerating task turns whose start_url is /app."""
        if first.get('turn_kind') != 'task' and second.get('turn_kind') != 'task':
            return WebChatRuntime._binding_identity(first, soft_preset_binding=soft_preset_binding) == WebChatRuntime._binding_identity(second, soft_preset_binding=soft_preset_binding)
        t1 = first.get('target')
        t2 = second.get('target')
        s1 = t1.get('self_id', '') if isinstance(t1, dict) else ''
        s2 = t2.get('self_id', '') if isinstance(t2, dict) else ''
        v1 = first.get('identity_version') if (soft_preset_binding and first.get('identity_version')) else first.get('preset_version')
        v2 = second.get('identity_version') if (soft_preset_binding and second.get('identity_version')) else second.get('preset_version')
        return [first.get('session_key'), first.get('generation'), first.get('account_alias'), first.get('profile_alias'), v1, s1] == [
            second.get('session_key'), second.get('generation'), second.get('account_alias'), second.get('profile_alias'), v2, s2
        ]

    def _public(self, turn, include_prompt=False):
        fields = ('turn_id', 'scope', 'session_key', 'generation', 'source_id', 'requester',
                  'account_alias', 'profile_alias', 'preset_version', 'expires', 'handoff',
                  'reply', 'delivery', 'action', 'receipt_delivery', 'verified',
                  'conversation_url', 'start_url', 'turn_kind', 'web_mode', 'web_tool',
                  'web_model', 'channel', 'web_skill_name', 'attachments', 'reply_bubbles',
                  'reply_media', 'preset_growth', 'ephemeral', 'parent_turn_id', 'task_turn_id', 'task_title', 'proactive',
                  'pause_reason', 'delivery_id', 'action_id', 'receipt_delivery_id',
                  'parse_errors', 'delivery_receipt', 'action_receipt', 'lookup_receipt',
                  'receipt_delivery_receipt', 'page_send', 'tool_rounds', 'force_reinject', 'google_account')
        result = {key: turn[key] for key in fields if key in turn}
        if turn.get('tool_rounds'):
            result['page_turn_id'] = turn['turn_id'] + ':tool:' + str(turn['tool_rounds'])
        result.setdefault('page_send', '')
        result.setdefault('turn_kind', 'chat')
        result.setdefault('web_mode', 'task' if result['turn_kind'] == 'task' else 'chat')
        opts = self._options()
        result['tag_rules'] = export_plugin_tag_rules(
            opts.get('protocol_mode', 'legacy'),
            opts.get('custom_tag_profile'),
            allow_zero_tag=opts.get('allow_zero_tag', True),
        )
        if include_prompt:
            result['prompt'] = turn['prompt']
            result['preset'] = turn['preset']
        return result

    async def _handle(self, reader, writer):
        try:
            raw = await asyncio.wait_for(reader.readline(), 5)
            if len(raw) > 131072 or not raw.endswith(b'\n'):
                raise ValueError('request too large')
            request = json.loads(raw)
            if not secrets.compare_digest(request.get('token', ''), self.token):
                result = {'ok': False, 'error': 'unauthorized'}
            else:
                result = await asyncio.to_thread(self._command, request.get('operation'), request.get('params', {}))
        except Exception:
            result = {'ok': False, 'error': 'invalid_request'}
        writer.write(json.dumps(result, ensure_ascii=False).encode() + b'\n')
        try:
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    def close(self):
        """Release ownership after the run task has stopped or was never started."""
        _unlock_and_close_lock(self.owner, self._lock_key)

    async def run(self):
        server = None
        try:
            server = await asyncio.start_server(self._handle, '127.0.0.1', 0, limit=131073)
            self.sidecar.write_text(json.dumps({'namespace': self.namespace, 'token': self.token, 'port': server.sockets[0].getsockname()[1]}), encoding='utf-8')
            try:
                os.chmod(self.sidecar, 0o600)
            except OSError as exc:
                _logger.debug("chmod 0600 on webchat sidecar skipped: %s", exc)
            self._housekeep_last = 0.0
            try:
                with self._db() as wdb:
                    wdb.execute('PRAGMA journal_mode=WAL')
            except Exception as exc:
                _logger.debug("WAL pragma on webchat runtime skipped: %s", exc)
            consecutive_errors = 0
            while True:
                busy = False
                try:
                    busy = bool(await self._poll())
                    consecutive_errors = 0
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    consecutive_errors = min(consecutive_errors + 1, 6)
                    _logger.warning("WebChatRuntime poll error (streak=%d): %s", consecutive_errors, exc)
                now_mono = time.monotonic()
                if now_mono - self._housekeep_last >= 1800.0:
                    self._housekeep_last = now_mono
                    try:
                        self._housekeep()
                    except Exception as hexc:
                        _logger.debug("WebChatRuntime housekeep skipped: %s", hexc)
                if consecutive_errors:
                    await asyncio.sleep(min(5.0, 0.5 * (2 ** (consecutive_errors - 1))))
                else:
                    await asyncio.sleep(0.15 if busy else 0.5)
        finally:
            if server is not None:
                server.close()
                await server.wait_closed()
            try:
                if json.loads(self.sidecar.read_text(encoding='utf-8')).get('token') == self.token:
                    self.sidecar.unlink()
            except (OSError, ValueError) as exc:
                _logger.debug("Sidecar unlink skipped during shutdown: %s", exc)
            _unlock_and_close_lock(self.owner, self._lock_key)

    async def _poll(self):
        # Fast read-only probe: avoid acquiring BEGIN IMMEDIATE write lock when idle.
        def _probe_and_claim():
            with self._db() as rdb:
                has_work = rdb.execute(
                    "SELECT 1 FROM webchat_turns WHERE namespace=? AND ("
                    "json_extract(data,'$.delivery')='queued' "
                    "OR (json_extract(data,'$.action')='pending' AND (json_extract(data,'$.delivery')='accepted' OR json_extract(data,'$.tool_followup')=1)) "
                    "OR (json_extract(data,'$.action')='unknown' AND json_extract(data,'$.tool_followup')=1 AND json_extract(data,'$.handoff')='tool_wait') "
                    "OR json_extract(data,'$.receipt_delivery')='queued'"
                    ") LIMIT 1",
                    (self.namespace,),
                ).fetchone()
            if not has_work:
                return None
            from web_gemini_agent.cmd_reply import select_poll_turn
            with self._db() as db:
                db.execute('BEGIN IMMEDIATE')
                return select_poll_turn(self, db)

        selected = await asyncio.to_thread(_probe_and_claim)
        if not selected:
            return False
        from web_gemini_agent.cmd_reply import finalize_poll_turn
        turn, kind = selected
        status = 'unknown'
        result = None
        try:
            if kind == 'action':
                pending_tool = turn.get('pending_tool') or {}
                tool_action = pending_tool.get('action') or 'bili.lookup'
                tool_args = pending_tool.get('args') or {}
                if tool_action == 'memory.query' and self.memory_query:
                    res = self.memory_query(dict(turn), str(tool_args.get('query', '')))
                    if asyncio.iscoroutine(res):
                        res = await res
                    if isinstance(res, list):
                        result = '\n'.join('- ' + str(x) for x in res if str(x).strip()) or '未找到匹配的历史记忆。'
                    else:
                        result = str(res or '未找到匹配的历史记忆。')
                    status = 'accepted'
                elif tool_action in ('agent.run', 'cli.run') and self.tool_handler:
                    res = self.tool_handler(dict(turn), tool_action, dict(tool_args))
                    if asyncio.iscoroutine(res):
                        res = await res
                    result = json.dumps(res, ensure_ascii=False) if isinstance(res, (dict, list)) else str(res)
                    status = 'accepted'
                else:
                    result = await self.lookup(turn, turn['lookup_bvid'])
                    status = 'accepted'
            else:
                text = turn['reply_text'] if kind == 'delivery' else turn['receipt_text']
                result = await self.deliver(turn, text, turn['delivery_id'] if kind == 'delivery' else turn['receipt_delivery_id'])
                status = result.get('status', 'unknown') if isinstance(result, dict) else 'unknown'
                if status == 'ok':
                    status = 'accepted'
                if status not in ('accepted', 'failed', 'queued', 'unknown'):
                    status = 'unknown'
        except SendUnavailable:
            status = 'queued'
        except SendUnknown:
            status = 'unknown'
        except SendError:
            status = 'failed'
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            status = 'failed' if kind == 'action' and (turn.get('pending_tool') or {}).get('action') in ('memory.query', 'agent.run', 'cli.run') else 'unknown'
            if kind == 'action' and status == 'failed':
                result = f'工具调用失败：{exc}'
        finally:
            def _finalize_turn():
                with self._db() as db:
                    db.execute('BEGIN IMMEDIATE')
                    current = self._get(db, turn['turn_id'])
                    if current and current[kind] == 'sending':
                        current[kind] = status
                        finalize_poll_turn(self, current, kind, status, result)
                        self._save(db, current)
            await asyncio.shield(asyncio.to_thread(_finalize_turn))
            self._notify_state_change()
        return True

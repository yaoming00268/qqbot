"""Session, URL binding, and account management command handlers for WebChatRuntime."""
from __future__ import annotations

import json
import sqlite3
import time

from web_gemini_agent.store import (
    db_list_urls,
    db_reinject_preset,
    db_switch_account,
    db_unbind_scope,
)
from web_gemini_agent.urls import (
    normalize_gemini_conversation_url as _conversation_url,
    normalize_gemini_url,
)


def handle_session_command(self, db, operation: str, params: dict):
    """Handle non-turn session/URL/account commands inside an active IMMEDIATE DB transaction."""
    if operation == 'list':
        turns = (json.loads(r[0]) for r in db.execute('SELECT data FROM webchat_turns WHERE namespace=? ORDER BY rowid DESC LIMIT 100', (self.namespace,)))
        return {'ok': True, 'turns': [self._public(turn) for turn in turns if self._visible(turn) and not turn.get('ephemeral')]}
    if operation == 'auto-next':
        if params:
            return {'ok': False, 'error': 'invalid_request'}
        opts = self._options()
        paused_scopes = set(opts.get('paused_scopes') or [])
        now_ts = time.time()
        rows = [json.loads(row[0]) for row in db.execute(
            "SELECT data FROM webchat_turns WHERE namespace=? AND json_extract(data,'$.reply')='pending' "
            "AND json_extract(data,'$.expires')>? ORDER BY rowid", (self.namespace, now_ts))]
        active = [row for row in rows if row.get('reply') == 'pending'
                  and row.get('handoff') in ('prepared', 'awaiting_reply', 'tool_wait')
                  and self._eligible(row)]
        for candidate in rows:
            if str(candidate.get('scope', '')) in paused_scopes:
                continue
            state = candidate.get('page_send', '')
            automated = state in ('ready', 'attempted')
            if not automated and candidate['handoff'] == 'queued' and float(candidate.get('not_before') or 0.0) > now_ts:
                continue
            blocked = any(row['scope'] == candidate['scope'] and row['turn_id'] != candidate['turn_id']
                          for row in active)
            if (candidate.get('reply') == 'pending' and not candidate.get('pause_reason')
                    and not blocked and self._visible(candidate) and self._eligible(candidate)
                    and (automated and candidate['handoff'] in ('prepared', 'awaiting_reply')
                         or not state and candidate['handoff'] == 'queued')):
                return {'ok': True, 'turn': self._public(candidate, state == 'attempted')}
        return {'ok': True, 'turn': None}
    if operation == 'list-urls':
        scope_filter = str(params.get('scope') or '').strip()
        return {'ok': True, 'urls': db_list_urls(db, self.namespace, scope_filter, include_namespace=False)}
    if operation == 'bind-channel-url':
        scope = str(params.get('scope') or '').strip()
        channel = str(params.get('channel') or 'chat').strip()[:64]
        title = str(params.get('title') or '').strip()[:200]
        profile_alias = str(params.get('profile_alias') or '').strip()[:64]
        google_account = str(params.get('google_account') or '').strip()[:160]
        url = normalize_gemini_url(params.get('conversation_url', '')) or str(params.get('conversation_url', '')).strip()
        if not scope or not channel or not _conversation_url(url):
            return {'ok': False, 'error': 'binding_invalid'}
        db.execute(
            'INSERT INTO webchat_url_sessions(namespace,scope,channel,url,title,updated_at,profile_alias,google_account) VALUES(?,?,?,?,?,?,?,?) '
            'ON CONFLICT(namespace,scope,channel) DO UPDATE SET url=excluded.url, title=excluded.title, updated_at=excluded.updated_at, '
            'profile_alias=CASE WHEN excluded.profile_alias<>"" THEN excluded.profile_alias WHEN url=excluded.url THEN profile_alias ELSE "" END, '
            'google_account=CASE WHEN excluded.google_account<>"" THEN excluded.google_account WHEN url=excluded.url THEN google_account ELSE "" END',
            (self.namespace, scope, channel, url, title, time.time(), profile_alias, google_account),
        )
        if channel == 'chat':
            try:
                db.execute(
                    'INSERT INTO webchat_bindings(namespace,scope,url,version,identity,google_account,profile_alias) VALUES(?,?,?,1,?,?,?) '
                    'ON CONFLICT(namespace,scope) DO UPDATE SET url=excluded.url, version=version+1, identity=excluded.identity, '
                    'google_account=CASE WHEN excluded.google_account<>"" THEN excluded.google_account WHEN url=excluded.url THEN google_account ELSE "" END, '
                    'profile_alias=CASE WHEN excluded.profile_alias<>"" THEN excluded.profile_alias WHEN url=excluded.url THEN profile_alias ELSE "" END',
                    (self.namespace, scope, url, '__manual__', google_account, profile_alias),
                )
            except sqlite3.IntegrityError:
                return {'ok': False, 'error': 'binding_conflict'}
        return {'ok': True, 'scope': scope, 'channel': channel, 'conversation_url': url}
    if operation == 'bind-url':
        scope = str(params.get('scope') or '').strip()
        profile_alias = str(params.get('profile_alias') or '').strip()[:64]
        google_account = str(params.get('google_account') or '').strip()[:160]
        url = normalize_gemini_url(params.get('conversation_url', '')) or str(params.get('conversation_url', '')).strip()
        if not scope or not _conversation_url(url):
            return {'ok': False, 'error': 'binding_invalid'}
        latest = db.execute(
            "SELECT data FROM webchat_turns WHERE namespace=? AND scope=? "
            "AND COALESCE(json_extract(data,'$.turn_kind'),'chat')<>'task' "
            "AND COALESCE(json_extract(data,'$.private_result'),0)=0 "
            "ORDER BY rowid DESC LIMIT 1",
            (self.namespace, scope),
        ).fetchone()
        latest_data = json.loads(latest[0]) if latest else None
        identity = self._turn_binding_identity(latest_data) if latest_data else '__manual__'
        if not profile_alias and latest_data:
            profile_alias = str(latest_data.get('profile_alias') or '')[:64]
        try:
            db.execute(
                "INSERT INTO webchat_bindings(namespace,scope,url,version,identity,google_account,profile_alias) VALUES(?,?,?,1,?,?,?) "
                "ON CONFLICT(namespace,scope) DO UPDATE SET url=excluded.url, version=version+1, identity=excluded.identity, "
                "google_account=CASE WHEN excluded.google_account<>'' THEN excluded.google_account WHEN url=excluded.url THEN google_account ELSE '' END, "
                "profile_alias=CASE WHEN excluded.profile_alias<>'' THEN excluded.profile_alias WHEN url=excluded.url THEN profile_alias ELSE '' END",
                (self.namespace, scope, url, identity, google_account, profile_alias),
            )
            db.execute(
                "INSERT INTO webchat_url_sessions(namespace,scope,channel,url,title,updated_at,profile_alias,google_account) VALUES(?,?,'chat',?,'',?,?,?) "
                "ON CONFLICT(namespace,scope,channel) DO UPDATE SET url=excluded.url, updated_at=excluded.updated_at, "
                "profile_alias=CASE WHEN excluded.profile_alias<>'' THEN excluded.profile_alias WHEN url=excluded.url THEN profile_alias ELSE '' END, "
                "google_account=CASE WHEN excluded.google_account<>'' THEN excluded.google_account WHEN url=excluded.url THEN google_account ELSE '' END",
                (self.namespace, scope, url, time.time(), profile_alias, google_account),
            )
        except sqlite3.IntegrityError:
            return {'ok': False, 'error': 'binding_conflict'}
        return {'ok': True, 'scope': scope, 'conversation_url': url}
    if operation == 'reinject-preset':
        scope_arg = str(params.get('scope') or '').strip()
        mode = str(params.get('mode') or 'inplace').strip().lower()
        if mode not in ('inplace', 'new_chat'):
            return {'ok': False, 'error': 'invalid_request'}
        if mode == 'new_chat':
            if scope_arg:
                self._startup_skill_reminded_scopes.discard(scope_arg)
            else:
                self._startup_skill_reminded_scopes.clear()
        scopes = db_reinject_preset(
            db,
            self.namespace,
            scope_arg=scope_arg,
            mode=mode,
            has_turns=True,
            save_turn=lambda t: self._save(db, t),
        )
        return {'ok': True, 'mode': mode, 'scopes': scopes}
    if operation == 'unbind-scope':
        scope_arg = str(params.get('scope') or '').strip()
        clear_all = bool(params.get('clear_all_channels', False))
        fallback_app = bool(params.get('fallback_app', False))
        if scope_arg:
            self._startup_skill_reminded_scopes.discard(scope_arg)
        else:
            self._startup_skill_reminded_scopes.clear()
        db_unbind_scope(
            db,
            self.namespace,
            scope_arg=scope_arg,
            clear_all=clear_all,
            fallback_app=fallback_app,
            has_turns=True,
            save_turn=lambda t: self._save(db, t),
            on_bad_gem=lambda prof, gem: self._inaccessible_gems.add((prof, gem)),
        )
        return {'ok': True, 'scope': scope_arg, 'clear_all_channels': clear_all, 'fallback_app': fallback_app}
    if operation == 'switch-account':
        self._inaccessible_gems.clear()
        new_profile = str(params.get('profile_alias') or '').strip()[:64]
        prev_profile = str(params.get('prev_profile') or '').strip()[:64]
        new_google = str(params.get('google_account') or '').strip()[:160]
        clear_urls = bool(params.get('clear_urls', True))
        if clear_urls or new_profile:
            self._startup_skill_reminded_scopes.clear()
        db_switch_account(
            db,
            self.namespace,
            new_profile=new_profile,
            prev_profile=prev_profile,
            clear_urls=clear_urls,
            has_turns=True,
            save_turn=lambda t: self._save(db, t),
            cancel_turn=self._cancel,
        )
        return {'ok': True, 'profile_alias': new_profile, 'google_account': new_google, 'clear_urls': clear_urls}

    return None

"""Offline QQ manual-chat routing and transport checks."""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from config import AppConfig
from group_memory import GroupMemoryManager
from model_backend import create_ai_client
from persona_manager import PersonaManager
from messaging import SendUnavailable, SendUnknown


@pytest.mark.parametrize('official', [True, False])
@pytest.mark.parametrize('is_group', [True, False])
def test_manual_real_client_entry_and_transport(tmp_path, monkeypatch, official, is_group):
    asyncio.run(run_manual_client_entry(tmp_path, monkeypatch, official, is_group))


async def run_manual_client_entry(tmp_path, monkeypatch, official, is_group):
    monkeypatch.chdir(tmp_path)
    cfg = AppConfig(model_backend={'backend': 'web_gemini_manual'})
    cfg.qq.appid = 'app'
    cfg.bot.memory_enabled = False
    cfg.bot.runtime_database_path = str(tmp_path / 'runtime.sqlite3')
    ai = create_ai_client(cfg, sessions_file=str(tmp_path / 'sessions.json'))
    personas = PersonaManager(str(tmp_path / 'personas.yaml'))
    memory = GroupMemoryManager(storage_dir=str(tmp_path / 'memory'))
    if official:
        from bot_client import GeminiQQBot
        bot = GeminiQQBot(config=cfg, antigravity_client=ai, persona_manager=personas, memory_manager=memory)
        bot._connection = MagicMock()
        bot._connection.state.robot = SimpleNamespace(id='999', member_openid='999', name='Fixture')
        bot.api = SimpleNamespace(post_group_message=AsyncMock(return_value={'id': 'platform-1'}),
                                  post_c2c_message=AsyncMock(return_value={'id': 'platform-1'}))
    else:
        from onebot_client import OneBotClient
        bot = OneBotClient(cfg, ai, personas, memory)
        bot.self_id = '999'
        bot._identity_confirmed = True
        bot._is_ws_connected = lambda: True
        bot.send_action = AsyncMock(return_value={'status': 'ok', 'retcode': 0, 'data': {'message_id': 'platform-1'}})
    namespace = 'official:app' if official else 'onebot:' + bot.account_key
    scope = namespace + (':group:' if is_group else ':private:') + '12345678'
    raw_key = (('group_' if is_group else 'c2c_') if official else
               ('onebot_group_' if is_group else 'onebot_private_')) + '12345678'
    key = bot._chat_session_key(raw_key)
    ctx = bot._make_media_context(session_key=key, user_id='456', conversation_id='12345678',
                                  message_id='123', text='hello', is_group=is_group, reply=AsyncMock())
    try:
        await bot._main_chat(key, 'hello', media_context=ctx)
        chat = bot._get_main_coordinator().webchat
        with chat.runtime._db() as db:
            turn = json.loads(db.execute('SELECT data FROM webchat_turns').fetchone()[0])
        assert turn['scope'] == scope
        assert chat.validate(turn)
        turn_id = turn['turn_id']
        command = chat.runtime._command
        assert command('prepare', {'turn_id': turn_id})['ok']
        assert command('confirm', {'turn_id': turn_id, 'account_alias': 'default',
                                  'conversation_url': 'https://gemini.google.com/app/fixture'})['ok']
        oversized = command('submit-reply', {'turn_id': turn_id, 'text': 'x' * (cfg.bot.max_reply_length + 1)})
        assert oversized['error'] == 'invalid_reply_length'
        assert command('submit-reply', {'turn_id': turn_id, 'text': 'reply'})['ok']
        if not official:
            assert turn['target']['self_id'] == '999'
            old_turn = json.loads(json.dumps(turn))
            del old_turn['target']['self_id']
            assert not chat.validate(old_turn)
            bot._identity_confirmed = False
            await chat.runtime._poll()
            assert command('status', {'turn_id': turn_id})['error'] == 'turn_not_found'
            assert command('list', {})['turns'] == []
            with chat.runtime._db() as db:
                queued = json.loads(db.execute('SELECT data FROM webchat_turns').fetchone()[0])
            assert queued['delivery'] == 'queued'
            bot.send_action.assert_not_awaited()
            bot._identity_confirmed = True
            bot.self_id = 'different'
            assert not chat.validate(turn)
            assert command('status', {'turn_id': turn_id})['error'] == 'turn_not_found'
            assert command('list', {})['turns'] == []
            bot.self_id = '999'
            assert command('status', {'turn_id': turn_id})['turn']['delivery'] == 'queued'
            bot.send_action.side_effect = SendUnavailable('offline')
            await chat.runtime._poll()
            assert command('status', {'turn_id': turn_id})['turn']['delivery'] == 'queued'
            bot.send_action.side_effect = SendUnknown('unknown')
            await chat.runtime._poll()
            assert command('status', {'turn_id': turn_id})['turn']['delivery'] == 'unknown'
            count = bot.send_action.await_count
            await chat.runtime._poll()
            assert bot.send_action.await_count == count
            assert bot.send_action.await_args.args[1]['message'] == [{'type': 'text', 'data': {'text': 'reply'}}]
            # A second accepted reply records the platform ID even if local memory fails.
            bot.send_action.side_effect = None
            bot._record_dialogue_reply = MagicMock(side_effect=RuntimeError('memory unavailable'))
            next_ctx = bot._make_media_context(session_key=key, user_id='456', conversation_id='12345678',
                                                message_id='124', text='next', is_group=is_group, reply=AsyncMock())
            await bot._main_chat(key, 'next', media_context=next_ctx)
            with chat.runtime._db() as db:
                rows = [json.loads(row[0]) for row in db.execute('SELECT data FROM webchat_turns')]
            next_turn = next(row for row in rows if row['source_id'] == '124')
            result = await chat.deliver(next_turn, 'second', next_turn['delivery_id'])
            assert result == {'status': 'accepted', 'message_id': 'platform-1'}
            assert bot.send_action.await_args.args[1]['message'] == [{'type': 'text', 'data': {'text': 'second'}}]
        else:
            bot._record_dialogue_reply = MagicMock(side_effect=RuntimeError('memory unavailable'))
            chat.contexts.clear()  # Reconstruct the original target after restart.
            await chat.runtime._poll()
            status = command('status', {'turn_id': turn_id})['turn']
            assert status['delivery'] == 'accepted'
            assert status['delivery_receipt']['message_id'] == 'platform-1'
            api_call = bot.api.post_group_message if is_group else bot.api.post_c2c_message
            api_call.assert_awaited_once()
            assert api_call.await_args.kwargs['msg_id'] == '123'
            assert api_call.await_args.kwargs['msg_seq'] == 1
        assert chat.validate(turn)
        cfg.model_backend.backend = 'antigravity'
        assert not chat.validate(turn)
    finally:
        await bot._close_runtime()


def test_profile_alias_casefold_uniqueness():
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        AppConfig(webchat={'accounts': {'official:a': {'account_alias': 'first', 'profile_alias': 'Profile'},
                                        'onebot:b': {'account_alias': 'second', 'profile_alias': 'profile'}}})





@pytest.mark.parametrize('is_group', [True, False])
def test_official_manual_reply_sequence_limits(tmp_path, monkeypatch, is_group):
    async def scenario():
        monkeypatch.chdir(tmp_path)
        cfg = AppConfig(model_backend={'backend': 'web_gemini_manual'})
        cfg.qq.appid = 'app'
        cfg.bot.memory_enabled = False
        cfg.bot.runtime_database_path = str(tmp_path / 'runtime.sqlite3')
        ai = create_ai_client(cfg, sessions_file=str(tmp_path / 'sessions.json'))
        from bot_client import GeminiQQBot
        from config import WebChatAccountConfig
        bot = GeminiQQBot(config=cfg, antigravity_client=ai,
                          persona_manager=PersonaManager(str(tmp_path / 'personas.yaml')),
                          memory_manager=GroupMemoryManager(storage_dir=str(tmp_path / 'memory')))
        bot._connection = MagicMock()
        bot._connection.state.robot = SimpleNamespace(id='999', member_openid='999', name='Fixture')
        bot.api = SimpleNamespace(post_group_message=AsyncMock(return_value={'id': 'group-id'}),
                                  post_c2c_message=AsyncMock(return_value={'id': 'private-id'}))
        scope = 'official:app:' + ('group:' if is_group else 'private:') + '12345678'
        cfg.webchat.enabled = True
        cfg.webchat.accounts['official:app'] = WebChatAccountConfig(scopes=[scope], account_alias='google', profile_alias='profile')
        key = bot._chat_session_key(('group_' if is_group else 'c2c_') + '12345678')
        ctx = bot._make_media_context(session_key=key, user_id='456', conversation_id='12345678',
                                      message_id='123', text='hello', is_group=is_group, reply=AsyncMock())
        ctx.sequence = 0 if is_group else 3
        try:
            await bot._main_chat(key, 'hello', media_context=ctx)
            chat = bot._get_main_coordinator().webchat
            with chat.runtime._db() as db:
                turn = json.loads(db.execute('SELECT data FROM webchat_turns').fetchone()[0])
            turn['action'] = 'pending'
            reply = await chat.deliver(turn, 'reply', turn['delivery_id'])
            assert reply['status'] == 'accepted'
            method = bot.api.post_group_message if is_group else bot.api.post_c2c_message
            assert method.await_args.kwargs['msg_seq'] == (1 if is_group else 4)
            assert chat._reserve_official_sequence(turn, turn['delivery_id'], ctx) == (1 if is_group else 4)
            if is_group:
                assert chat.contexts[(turn['scope'], turn['source_id'])] is ctx
                ctx.allocate_sequence()  # Another same-process reply uses the shared allocator.
                receipt = await chat.deliver(turn, 'lookup', turn['receipt_delivery_id'])
                assert receipt['status'] == 'accepted'
                assert method.await_args.kwargs['msg_seq'] == 3
                assert method.await_args.kwargs['msg_id'] == '123'
                chat.contexts.clear()
                assert chat._reserve_official_sequence(turn, turn['receipt_delivery_id'], None) == 3
                assert chat._reserve_official_sequence(turn, 'another-delivery', None) == 4
            else:
                receipt = await chat.deliver(turn, 'lookup', turn['receipt_delivery_id'])
                assert receipt['status'] == 'failed'
                assert method.await_count == 1
        finally:
            await bot._close_runtime()
    asyncio.run(scenario())


def test_scoped_long_term_memory_retrieval(tmp_path, monkeypatch):
    from bot_identity import IdentityStore
    from group_memory import GroupMemory, GroupMemoryManager
    from persona_isolation import identity
    from webchat_integration import QQWebChat
    import persona_isolation

    cfg = AppConfig()
    cfg.qq.appid = 'app'
    cfg.bot.memory_history_count = 3
    persona = SimpleNamespace(id='persona', name='Fixture')
    monkeypatch.setattr(persona_isolation, 'persona_for', lambda *args: persona)
    manager = GroupMemoryManager(str(tmp_path / 'group'))
    manager.save_group_memory(GroupMemory(group_openid='g', summary='群里讨论过咖啡豆',
        member_portraits={'u': '咖啡私人画像'}))
    store = IdentityStore(tmp_path / 'identity.db')
    client = SimpleNamespace(app_config=cfg, memory_mgr=SimpleNamespace(manager=lambda *args, **kwargs: manager))
    owner = identity(client, persona)
    private_scope = 'official:app:private:u'
    store.edit_contact(owner, private_scope, 'u', 0, 'fixture', '1', preferences=['喜欢咖啡', '喜欢茶'])
    store.edit_contact(owner, 'official:other:private:u', 'u', 0, 'fixture', '2', preferences=['咖啡跨账号秘密'])
    chat = QQWebChat.__new__(QQWebChat)
    chat.client = client
    chat.coordinator = SimpleNamespace(identity=store)
    chat.validate = lambda turn: True
    common = dict(allow_summary=True, text='咖啡怎么样', requester='u')
    private = dict(common, scope=private_scope, session_key='c2c_u', target={'is_group': False, 'conversation_id': 'u'})
    assert chat.memory(private) == ['喜欢咖啡']
    assert chat.memory({**private, 'requester': 'other'}) == []
    assert chat.memory({**private, 'scope': 'official:app:private:other'}) == []
    assert chat.memory({**private, 'allow_summary': False}) == []
    group = dict(common, scope='official:app:group:g', session_key='group_g', target={'is_group': True, 'conversation_id': 'g'})
    assert chat.memory(group) == ['群里讨论过咖啡豆']
    assert chat.memory({**group, 'target': {'is_group': True, 'conversation_id': 'other'}}) == []
    assert chat.memory({**group, 'text': '天气怎么样'}) == []


def test_webchat_context_stays_in_exact_source_and_policy(tmp_path):
    from group_memory import GroupContextBuffer
    from webchat_integration import QQWebChat
    cfg = AppConfig(model_backend={'backend': 'web_gemini_manual'})
    cfg.webchat.enabled = True
    from config import WebChatAccountConfig
    scope = 'onebot:fixture:group:g'
    cfg.webchat.accounts['onebot:fixture'] = WebChatAccountConfig(
        scopes=[scope], account_alias='a', profile_alias='p')
    buffer = GroupContextBuffer()
    buffer.add_message('g', 'u', 'name', 'earlier group text')
    buffer.add_message('other', 'u', 'name', 'other group secret')
    buffer.add_message('g', 'u', 'name', 'current text')
    client = SimpleNamespace(app_config=cfg, context_buffer=buffer,
        _image_scope=lambda conversation, is_group: 'onebot:fixture:group:' + conversation,
        _recent_messages_cache={'q': {'group_id': 'other', 'clean_text': 'wrong quote'}})
    chat = QQWebChat.__new__(QQWebChat)
    chat.client = client
    chat.coordinator = SimpleNamespace(namespace='onebot:fixture')
    ctx = SimpleNamespace(scope=scope, conversation_id='g', is_group=True, text='current text',
                          quoted_message_id='q', guard=lambda: True)
    result = chat.context(ctx)
    assert 'earlier group text' in result
    assert 'current text' not in result and 'other group secret' not in result and 'wrong quote' not in result
    client._recent_messages_cache['q'] = {'group_id': 'g', 'clean_text': 'same group quote'}
    assert 'same group quote' in chat.context(ctx)
    assert chat.policy(scope)
    cfg.model_backend.backend = 'antigravity'
    assert chat.policy(scope) is None


def test_webchat_images_and_legacy_agent_backend(tmp_path, monkeypatch):
    from webchat_integration import LocalSessionClient, QQWebChat
    antigravity = MagicMock()
    monkeypatch.setattr('antigravity_client.AntigravityClient', antigravity)
    cfg = AppConfig(model_backend={'backend': 'web_gemini_manual', 'agent_backend': 'antigravity'})
    client = create_ai_client(cfg, sessions_file=str(tmp_path / 'sessions.json'))
    assert isinstance(client, LocalSessionClient)
    antigravity.assert_not_called()
    chat = QQWebChat.__new__(QQWebChat)
    chat.client = SimpleNamespace(_image_scope=lambda conversation, is_group: 'private:' + conversation,
                                  _recent_messages_cache={})
    ctx = SimpleNamespace(scope='private:u', conversation_id='u', is_group=False, guard=lambda: True,
        quoted_message_id='', quoted_images=[{'vision_verified': True, 'visual_description': '已确认的文字描述',
        'local_path': 'sensitive path', 'url': 'https://example.invalid/secret'}, {'vision_verified': False}])
    context = chat.context(ctx)
    assert '已确认的文字描述' in context and '没有经过确认' in context
    assert 'sensitive path' not in context and 'example.invalid' not in context


def test_webchat_default_and_legacy_profile_selection(tmp_path, monkeypatch):
    from config import WebChatAccountConfig
    from webchat_integration import QQWebChat
    monkeypatch.chdir(tmp_path)
    cfg = AppConfig(model_backend={'backend': 'web_gemini_manual'})
    chat = QQWebChat.__new__(QQWebChat)
    chat.client = SimpleNamespace(app_config=cfg)
    chat.coordinator = SimpleNamespace(namespace='onebot:fixture')
    assert (chat.policy('any').account_alias, chat.policy('any').profile_alias) == ('default', 'default')
    cfg.webchat.accounts['onebot:fixture'] = WebChatAccountConfig(account_alias='google', profile_alias='old')
    assert (chat.policy('any').account_alias, chat.policy('any').profile_alias) == ('default', 'default')
    profile_file = tmp_path / 'data' / 'studio' / 'browser-profile.json'
    profile_file.parent.mkdir(parents=True)
    profile_file.write_text(json.dumps({'profile_alias': 'old'}), encoding='utf-8')
    assert (chat.policy('any').account_alias, chat.policy('any').profile_alias) == ('google', 'old')
    profile_file.write_text(json.dumps({'profile_alias': 'active'}), encoding='utf-8')
    assert (chat.policy('any').account_alias, chat.policy('any').profile_alias) == ('default', 'active')
    profile_file.write_text(json.dumps({'profile_alias': '../bad'}), encoding='utf-8')
    assert (chat.policy('any').account_alias, chat.policy('any').profile_alias) == ('default', 'default')


def test_webchat_create_forwards_trusted_skip_and_bounded_context(tmp_path, monkeypatch):
    from webchat_integration import QQWebChat
    monkeypatch.chdir(tmp_path)
    cfg = AppConfig(model_backend={'backend': 'web_gemini_manual'})
    cfg.bot.memory_enabled = True
    chat = QQWebChat.__new__(QQWebChat)
    chat.client = SimpleNamespace(app_config=cfg)
    chat.coordinator = SimpleNamespace(namespace='official:app')
    chat.runtime = SimpleNamespace(create_turn=MagicMock())
    chat.contexts = {}
    chat.preset = lambda key: 'persona'
    chat.context = lambda ctx: 'group and quote context'
    ctx = SimpleNamespace(scope='official:app:group:g', message_id='1', sender_id='u',
                          conversation_id='g', is_group=True, text='hello', received_at=1, sequence=0,
                          check_current=lambda: None)
    assert chat.create('group_g', 1, ctx, allow_skip=True, turn_context='speaker and style')
    turn = chat.runtime.create_turn.call_args.kwargs
    assert turn['allow_skip'] is True
    assert turn['allow_summary'] is True
    assert turn['context'] == 'speaker and style\ngroup and quote context'
    assert turn['scope'] == ctx.scope and turn['requester'] == 'u'
    chat.create('group_g', 1, ctx, allow_skip='yes', turn_context='你' * 10000)
    turn = chat.runtime.create_turn.call_args.kwargs
    assert turn['allow_skip'] is False
    assert len(turn['context'].encode('utf-8')) <= 8192


def test_webchat_delivery_filters_actions_before_send(monkeypatch):
    from webchat_integration import QQWebChat
    import persona_isolation
    async def scenario():
        cfg = AppConfig(model_backend={'backend': 'web_gemini_manual'})
        cfg.bot.enable_action_descriptions = False
        client = SimpleNamespace(app_config=cfg, _is_ws_connected=lambda: True, _identity_confirmed=True,
            send_action=AsyncMock(return_value={'status': 'ok', 'retcode': 0, 'data': {'message_id': '9'}}),
            _chat_turns=SimpleNamespace(mark_replied=MagicMock()),
            _record_dialogue_reply=MagicMock(), _record_console_text=MagicMock())
        monkeypatch.setattr(persona_isolation, 'persona_for', lambda *args: SimpleNamespace(name='fixture'))
        chat = QQWebChat.__new__(QQWebChat)
        chat.client = client
        chat.coordinator = SimpleNamespace(namespace='onebot:fixture')
        chat.contexts = {('scope', '1'): SimpleNamespace(message_id='1')}
        chat.validate = lambda turn: True
        turn = {'target': {'is_group': True, 'conversation_id': '123'}, 'scope': 'scope',
                'source_id': '1', 'requester': '456', 'session_key': 'group_123'}
        result = await chat.deliver(turn, '你好（微笑）', 'turn:reply')
        assert result['status'] == 'accepted'
        assert client.send_action.await_args.args[1]['message'] == [{'type': 'text', 'data': {'text': '你好'}}]
        assert client._record_dialogue_reply.call_args.args[2] == '你好'
    asyncio.run(scenario())


def test_webchat_explicit_search_returns_through_task_delivery(tmp_path, monkeypatch):
    async def scenario():
        from onebot_client import OneBotClient
        from request_routing import route_explicit_work
        monkeypatch.chdir(tmp_path)
        cfg = AppConfig(model_backend={'backend': 'web_gemini_manual'})
        cfg.bot.runtime_database_path = str(tmp_path / 'runtime.sqlite3')
        ai = create_ai_client(cfg, sessions_file=str(tmp_path / 'sessions.json'))
        bot = OneBotClient(cfg, ai, PersonaManager(str(tmp_path / 'personas.yaml')),
                           GroupMemoryManager(storage_dir=str(tmp_path / 'memory')))
        bot.self_id = '999'
        bot._identity_confirmed = True
        bot._is_ws_connected = lambda: True
        bot.send_action = AsyncMock(return_value={'status': 'ok', 'retcode': 0, 'data': {'message_id': 'qq-receipt'}})
        key = bot._chat_session_key('onebot_private_456')
        ctx = bot._make_media_context(session_key=key, user_id='456', conversation_id='456',
                                    message_id='10', text='/搜索 fixture terms')
        try:
            assert await route_explicit_work(bot, ctx, ctx.text)
            console = bot._get_main_coordinator()
            command = console.webchat.runtime._command
            for _ in range(100):
                current = command('auto-next', {})['turn']
                if current:
                    break
                await asyncio.sleep(.05)
            assert current is not None
            turn_id = current['turn_id']
            prepared = command('auto-prepare', {'turn_id': turn_id})['turn']
            assert 'fixture terms' in prepared['prompt'] and '（帮我整理下面内容）' in prepared['prompt']
            assert command('auto-claim', {'turn_id': turn_id, 'attempt_id': 'f' * 32})['ok']
            assert command('confirm', {'turn_id': turn_id, 'account_alias': 'default',
                'conversation_url': 'https://gemini.google.com/app/search-fixture'})['ok']
            assert command('submit-reply', {'turn_id': turn_id, 'text': 'fixture source result'})['ok']
            for _ in range(100):
                messages = [str(call.args[1]['message']) for call in bot.send_action.await_args_list
                            if call.args[0] == 'send_private_msg']
                if any('fixture source result' in body for body in messages):
                    break
                await asyncio.sleep(.05)
            assert sum('fixture source result' in body for body in messages) == 1
            assert command('status', {'turn_id': turn_id})['turn']['delivery'] == 'not_started'
            assert await route_explicit_work(bot, ctx, '/code sample task')
            for _ in range(100):
                messages = [str(call.args[1]['message']) for call in bot.send_action.await_args_list
                            if call.args[0] == 'send_private_msg']
                if any('此任务不可用' in body for body in messages):
                    break
                await asyncio.sleep(.05)
            assert sum('此任务不可用' in body for body in messages) == 1
        finally:
            await bot._close_runtime()
    asyncio.run(scenario())

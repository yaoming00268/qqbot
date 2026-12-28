import asyncio
import tempfile
from pathlib import Path

from web_gemini_agent.manual import WebChatRuntime, webchat_command
from web_gemini_agent.tag_parser import parse_web_reply


def test_parser_safety():
    valid = 'reply\n[[QQBOT:1 {"action":"bili.lookup","args":{"bvid":"BV1Ab411c7xY"}}]]'
    assert parse_web_reply(valid).action['args']['bvid'] == 'BV1Ab411c7xY'
    assert parse_web_reply('```\n' + valid + '\n```').action is None
    assert parse_web_reply('> ' + valid.replace('\n', '\n> ')).action is None
    assert parse_web_reply(valid + '\n' + valid).action is None
    assert parse_web_reply('reply\n[[QQBOT:1 {"action":"bili.lookup","action":"bili.lookup","args":{"bvid":"BV1Ab411c7xY"}}]]').action is None


def test_binding_delivery_restart_and_concurrency():
    async def scenario():
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / 'state.db')
            sent, looked = [], []
            async def deliver(turn, text, delivery_id):
                sent.append(delivery_id)
                return {'status': 'accepted', 'platform_id': 'receipt'}
            async def lookup(turn, bvid):
                looked.append(bvid)
                return 'lookup result'
            async def command(namespace, op, **params):
                return await asyncio.to_thread(webchat_command, path, op, namespace=namespace, **params)
            async def start(runtime):
                runner = asyncio.create_task(runtime.run())
                for _ in range(100):
                    if runtime.sidecar.exists():
                        return runner
                    await asyncio.sleep(.01)
                raise AssertionError('server did not start')
            async def stop(runner):
                runner.cancel()
                try:
                    await runner
                except asyncio.CancelledError:
                    pass
            def make(runtime, scope, source, text='query BV1Ab411c7xY', bvid='BV1Ab411c7xY'):
                return runtime.create_turn(scope=scope, session_key=scope, generation=1, source_id=source, requester='u', account_alias='a', profile_alias='p', preset_version='1', preset='preset', text=text, target='g', lookup_bvid=bvid)
            runtime = WebChatRuntime(path, 'bot', validate=lambda turn: True, deliver=deliver, lookup=lookup)
            other = WebChatRuntime(path, 'other', validate=lambda turn: True, deliver=deliver)
            runner = await start(runtime)
            other_runner = await start(other)
            first = make(runtime, 'g', '1')
            tid = first['turn_id']
            prepare = await command('bot', 'prepare', turn_id=tid)
            assert prepare['turn']['prompt'].startswith('preset')
            assert await command('bot', 'confirm', turn_id=tid, account_alias='a', conversation_url='https://gemini.google.com/app/one') == {'ok': True, 'turn': (await command('bot', 'status', turn_id=tid))['turn']}
            collision = make(other, 'other-g', '1')
            await command('other', 'prepare', turn_id=collision['turn_id'])
            assert not (await command('other', 'confirm', turn_id=collision['turn_id'], account_alias='a', conversation_url='https://gemini.google.com/app/one'))['ok']
            reply = 'reply\n[[QQBOT:1 {"action":"bili.lookup","args":{"bvid":"BV1Ab411c7xY"}}]]'
            results = await asyncio.gather(*(command('bot', 'submit-reply', turn_id=tid, text=reply) for _ in range(2)))
            assert all(x['ok'] for x in results)
            for _ in range(100):
                state = (await command('bot', 'status', turn_id=tid))['turn']
                if state['receipt_delivery'] == 'accepted':
                    break
                await asyncio.sleep(.02)
            assert sent == [tid + ':reply', tid + ':lookup']
            assert looked == ['BV1Ab411c7xY']
            assert state['delivery_receipt']['platform_id'] == 'receipt'
            second = make(runtime, 'g', '2', 'second', '')
            prepared = await command('bot', 'prepare', turn_id=second['turn_id'])
            assert prepared['turn']['conversation_url'] == 'https://gemini.google.com/app/one'
            assert prepared['turn']['prompt'] == 'second'
            assert not (await command('bot', 'confirm', turn_id=second['turn_id'], account_alias='a', conversation_url='https://gemini.google.com/app/two'))['ok']
            await stop(runner)
            runtime = WebChatRuntime(path, 'bot', validate=lambda turn: True, deliver=deliver, lookup=lookup)
            runner = await start(runtime)
            assert (await command('bot', 'submit-reply', turn_id=tid, text=reply))['ok']
            assert not (await command('bot', 'submit-reply', turn_id=tid, text='changed'))['ok']
            assert not (await command('bot', 'resume', turn_id=second['turn_id'], account_alias='a', conversation_url='https://gemini.google.com/app/two'))['ok']
            assert (await command('bot', 'resume', turn_id=second['turn_id'], account_alias='a', conversation_url='https://gemini.google.com/app/one'))['ok']
            await stop(runner)
            await stop(other_runner)
    asyncio.run(scenario())


def test_pause_cancel_unknown_and_recovery():
    async def scenario():
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / 'state.db')
            started = asyncio.Event()
            async def deliver(turn, text, delivery_id):
                started.set()
                await asyncio.Event().wait()
            runtime = WebChatRuntime(path, 'bot', validate=lambda turn: True, deliver=deliver)
            runner = asyncio.create_task(runtime.run())
            while not runtime.sidecar.exists():
                await asyncio.sleep(.01)
            async def command(op, **kw):
                return await asyncio.to_thread(webchat_command, path, op, namespace='bot', **kw)
            def make(source):
                return runtime.create_turn(scope='g', session_key='s', generation=1, source_id=source, requester='u', account_alias='a', profile_alias='p', preset_version='1', preset='p', text='hello', target='g')
            turn = make('1')
            tid = turn['turn_id']
            await command('prepare', turn_id=tid)
            await command('confirm', turn_id=tid, account_alias='a', conversation_url='https://gemini.google.com/app/one')
            assert (await command('pause', turn_id=tid, reason='login_required'))['ok']
            assert not (await command('submit-reply', turn_id=tid, text='reply'))['ok']
            assert not (await command('resume', turn_id=tid, account_alias='a', conversation_url='https://gemini.google.com/app/two'))['ok']
            assert (await command('resume', turn_id=tid, account_alias='a', conversation_url='https://gemini.google.com/app/one'))['ok']
            assert (await command('submit-reply', turn_id=tid, text='reply'))['ok']
            await started.wait()
            assert (await command('cancel', turn_id=tid))['turn']['delivery'] == 'unknown'
            runner.cancel()
            try:
                await runner
            except asyncio.CancelledError:
                pass
            async def should_not_send(*args):
                raise AssertionError('unknown replayed')
            runtime = WebChatRuntime(path, 'bot', validate=lambda turn: True, deliver=should_not_send)
            runner = asyncio.create_task(runtime.run())
            while not runtime.sidecar.exists():
                await asyncio.sleep(.01)
            assert (await command('status', turn_id=tid))['turn']['delivery'] == 'unknown'
            second = make('2')
            prepared = await command('prepare', turn_id=second['turn_id'])
            assert prepared['turn']['conversation_url'] == 'https://gemini.google.com/app/one'
            assert (await command('reset', turn_id=second['turn_id']))['ok']
            assert (await command('status', turn_id=tid))['turn']['delivery'] == 'unknown'
            runner.cancel()
            try:
                await runner
            except asyncio.CancelledError:
                pass
    asyncio.run(scenario())


def test_stale_and_unstarted_restart():
    async def scenario():
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / 'state.db')
            valid = {'generation': 1}
            sent = []
            async def unavailable(turn, text, delivery_id):
                from messaging import SendUnavailable
                raise SendUnavailable('offline')
            runtime = WebChatRuntime(path, 'bot', validate=lambda turn: turn['generation'] == valid['generation'], deliver=unavailable)
            runner = asyncio.create_task(runtime.run())
            while not runtime.sidecar.exists():
                await asyncio.sleep(.01)
            async def command(op, **kw):
                return await asyncio.to_thread(webchat_command, path, op, namespace='bot', **kw)
            data = dict(scope='g', session_key='s', generation=1, requester='u', account_alias='a', profile_alias='p', preset_version='1', preset='p', text='hello', target='g')
            turn = runtime.create_turn(source_id='1', **data)
            tid = turn['turn_id']
            await command('prepare', turn_id=tid)
            await command('confirm', turn_id=tid, account_alias='a', conversation_url='https://gemini.google.com/app/one')
            await command('submit-reply', turn_id=tid, text='reply')
            await asyncio.sleep(.15)
            assert (await command('status', turn_id=tid))['turn']['delivery'] == 'queued'
            runner.cancel()
            try:
                await runner
            except asyncio.CancelledError:
                pass
            async def deliver(turn, text, delivery_id):
                sent.append(delivery_id)
                return {'status': 'accepted'}
            runtime = WebChatRuntime(path, 'bot', validate=lambda turn: turn['generation'] == valid['generation'], deliver=deliver)
            runner = asyncio.create_task(runtime.run())
            while not runtime.sidecar.exists():
                await asyncio.sleep(.01)
            for _ in range(30):
                if sent:
                    break
                await asyncio.sleep(.02)
            assert sent == [tid + ':reply']
            next_turn = runtime.create_turn(source_id='2', **data)
            valid['generation'] = 2
            assert not (await command('prepare', turn_id=next_turn['turn_id']))['ok']
            runner.cancel()
            try:
                await runner
            except asyncio.CancelledError:
                pass
    asyncio.run(scenario())


def test_timeout_and_unauthorized_action():
    async def scenario():
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / 'state.db')
            deliveries, lookups = [], []
            async def deliver(turn, text, delivery_id):
                deliveries.append(delivery_id)
                raise TimeoutError('unknown external result')
            async def lookup(turn, bvid):
                lookups.append(bvid)
            runtime = WebChatRuntime(path, 'bot', validate=lambda turn: True, deliver=deliver, lookup=lookup)
            runner = asyncio.create_task(runtime.run())
            while not runtime.sidecar.exists():
                await asyncio.sleep(.01)
            async def command(op, **kw):
                return await asyncio.to_thread(webchat_command, path, op, namespace='bot', **kw)
            turn = runtime.create_turn(scope='g', session_key='s', generation=1, source_id='1', requester='u', account_alias='a', profile_alias='p', preset_version='1', preset='', text='hello', target='g')
            tid = turn['turn_id']
            await command('prepare', turn_id=tid)
            await command('confirm', turn_id=tid, account_alias='a', conversation_url='https://gemini.google.com/app/one')
            reply = 'reply\n[[QQBOT:1 {"action":"bili.lookup","args":{"bvid":"BV1Ab411c7xY"}}]]'
            await command('submit-reply', turn_id=tid, text=reply)
            for _ in range(30):
                state = (await command('status', turn_id=tid))['turn']
                if state['delivery'] == 'unknown':
                    break
                await asyncio.sleep(.02)
            assert state['delivery'] == 'unknown'
            assert state['action'] == 'none'
            assert deliveries == [tid + ':reply']
            assert lookups == []
            runner.cancel()
            try:
                await runner
            except asyncio.CancelledError:
                pass
    asyncio.run(scenario())


def test_parser_matrix():
    tag = '[[QQBOT:1 {"action":"bili.lookup","args":{"bvid":"BV1Ab411c7xY"}}]]'
    for invalid in [tag + '\n' + tag, '[[QQBOT:2 {}]]', '[[QQBOT:1 {"action":', '[[QQBOT:1 {"action":"bili.lookup","args":{"bvid":"BV1Ab411c7xY","extra":1}}]]']:
        parsed = parse_web_reply('body\n' + invalid)
        assert parsed.action is None
        assert '[[QQBOT:' not in parsed.clean_text
        assert parsed.clean_text == 'body'
    assert parse_web_reply('body\n> ' + tag).clean_text.endswith(tag)
    assert parse_web_reply('body\n```\n' + tag + '\n```').action is None


def test_rpc_isolation_and_snapshot():
    async def scenario():
        import json
        import subprocess
        import sys
        import os
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / 'state.db')
            async def deliver(*args):
                return {'status': 'accepted'}
            runtime = WebChatRuntime(path, 'bot', validate=lambda turn: True, deliver=deliver)
            turn = runtime.create_turn(scope='g', session_key='s', generation=1, source_id='1', requester='u', account_alias='a', profile_alias='p', preset_version='1', preset='private preset', text='private input', target='private target')
            runner = asyncio.create_task(runtime.run())
            while not runtime.sidecar.exists():
                await asyncio.sleep(.01)
            config = json.loads(runtime.sidecar.read_text(encoding='utf-8'))
            reader, writer = await asyncio.open_connection('127.0.0.1', config['port'])
            writer.write(b'{"token":"wrong","operation":"list","params":{}}\n')
            await writer.drain()
            assert json.loads(await reader.readline()) == {'ok': False, 'error': 'unauthorized'}
            writer.close()
            await writer.wait_closed()
            code = 'import json,sys; from web_gemini_agent.manual import webchat_command; print(json.dumps(webchat_command(sys.argv[1],"status",namespace="bot",turn_id=sys.argv[2])))'
            if not os.environ.get('QQBOT_TEST_SANDBOX'):
                result = await asyncio.to_thread(subprocess.run, [sys.executable, '-c', code, path, turn['turn_id']], capture_output=True, text=True, check=True)
                snapshot = json.loads(result.stdout)
                assert snapshot['ok']
                assert all(secret not in result.stdout for secret in ('private preset', 'private input', 'private target'))
            local = await asyncio.to_thread(webchat_command, path, 'status', namespace='bot', turn_id=turn['turn_id'])
            assert all(secret not in json.dumps(local) for secret in ('private preset', 'private input', 'private target'))
            runner.cancel()
            try:
                await runner
            except asyncio.CancelledError:
                pass
    asyncio.run(scenario())


def test_owner_lock_recovers_after_process_exit():
    import subprocess
    import sys
    with tempfile.TemporaryDirectory() as tmp:
        path = str(Path(tmp) / 'new' / 'state.db')
        code = 'import sys,time; from web_gemini_agent.manual import WebChatRuntime; r=WebChatRuntime(sys.argv[1],"bot",validate=lambda t: True,deliver=None); print("ready",flush=True); time.sleep(30)'
        child = subprocess.Popen([sys.executable, '-c', code, path], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            assert child.stdout.readline().strip() == 'ready'
            try:
                WebChatRuntime(path, 'bot', validate=lambda turn: True, deliver=None)
            except RuntimeError as exc:
                assert 'already active' in str(exc)
            else:
                raise AssertionError('duplicate runtime acquired owner lock')
            assert child.poll() is None
        finally:
            child.terminate()
            child.wait(timeout=5)
            child.stdout.close()
            child.stderr.close()
        runtime = WebChatRuntime(path, 'bot', validate=lambda turn: True, deliver=None)
        runtime.owner.close()


def test_reply_validation_and_summary_scope():
    async def scenario():
        with tempfile.TemporaryDirectory() as tmp:
            path = str(Path(tmp) / 'state.db')
            async def deliver(*args):
                return {'status': 'accepted'}
            runtime = WebChatRuntime(path, 'bot', validate=lambda turn: True, deliver=deliver, validate_reply=lambda turn, text: len(text) <= 8)
            runner = asyncio.create_task(runtime.run())
            while not runtime.sidecar.exists():
                await asyncio.sleep(.01)
            async def command(op, **kw):
                return await asyncio.to_thread(webchat_command, path, op, namespace='bot', **kw)
            def make(source, account='a'):
                return runtime.create_turn(scope='g', session_key='s', generation=1, source_id=source, requester='u', account_alias=account, profile_alias='p', preset_version='1', preset='preset', text='question', target={'is_group': False}, allow_summary=True)
            first = make('1')
            tid = first['turn_id']
            await command('prepare', turn_id=tid)
            await command('confirm', turn_id=tid, account_alias='a', conversation_url='https://gemini.google.com/app/one')
            assert not (await command('submit-reply', turn_id=tid, text='too long reply'))['ok']
            assert (await command('submit-reply', turn_id=tid, text='answer'))['ok']
            for _ in range(30):
                if (await command('status', turn_id=tid))['turn']['delivery'] == 'accepted':
                    break
                await asyncio.sleep(.02)
            second = make('2')
            await command('rebind', turn_id=second['turn_id'])
            prompt = (await command('prepare', turn_id=second['turn_id']))['turn']['prompt']
            assert 'question' in prompt and 'answer' in prompt
            await command('reset', turn_id=second['turn_id'])
            third = make('3', account='new-account')
            prompt = (await command('prepare', turn_id=third['turn_id']))['turn']['prompt']
            assert 'answer' not in prompt
            runner.cancel()
            try:
                await runner
            except asyncio.CancelledError:
                pass
    asyncio.run(scenario())


def test_close_before_run_releases_owner(tmp_path):
    path = str(tmp_path / 'runtime.db')
    runtime = WebChatRuntime(path, 'bot', validate=lambda turn: True, deliver=None)
    runtime.close()
    replacement = WebChatRuntime(path, 'bot', validate=lambda turn: True, deliver=None)
    replacement.close()


def test_history_respects_group_and_requester_boundaries(tmp_path):
    runtime = WebChatRuntime(str(tmp_path / 'state.db'), 'bot', validate=lambda turn: True, deliver=None)
    common = dict(scope='g', session_key='s', generation=1, account_alias='a', profile_alias='p',
                  preset_version='1', preset='preset', allow_summary=True)
    group_target = {'is_group': True}
    first = runtime.create_turn(source_id='1', requester='current', text='group old text',
                                target=group_target, **common)
    with runtime._db() as db:
        first.update(delivery='accepted', reply_text='group old reply')
        runtime._save(db, first)
    second = runtime.create_turn(source_id='2', requester='current', text='current question',
                                 target=group_target, **common)
    result = runtime._command('prepare', {'turn_id': second['turn_id']})
    assert result['ok']
    prompt = result['turn']['prompt']
    assert 'group old text' not in prompt and 'group old reply' not in prompt
    runtime._command('cancel', {'turn_id': second['turn_id']})
    private_common = {**common, 'scope': 'private', 'target': {'is_group': False}}
    own = runtime.create_turn(source_id='3', requester='current', text='own old text', **private_common)
    other = runtime.create_turn(source_id='4', requester='other', text='other old text', **private_common)
    with runtime._db() as db:
        for row in (own, other):
            row.update(delivery='accepted', reply_text='old reply')
            runtime._save(db, row)
    current = runtime.create_turn(source_id='5', requester='current', text='private question', **private_common)
    prompt = runtime._command('prepare', {'turn_id': current['turn_id']})['turn']['prompt']
    assert 'own old text' in prompt and 'other old text' not in prompt
    runtime.close()


def test_queued_status_inherits_only_current_binding_without_mutation(tmp_path):
    valid = {'value': True}
    runtime = WebChatRuntime(str(tmp_path / 'state.db'), 'bot', validate=lambda turn: valid['value'],
                             deliver=None)
    common = dict(scope='g', session_key='s', generation=1, requester='u', account_alias='a',
                  profile_alias='p', preset_version='v1', preset='preset', target={'self_id': '111'})
    first = runtime.create_turn(source_id='1', text='first', **common)
    first_id = first['turn_id']
    assert runtime._command('prepare', {'turn_id': first_id})['ok']
    url = 'https://gemini.google.com/app/continuation'
    assert runtime._command('confirm', {'turn_id': first_id, 'account_alias': 'a',
                                        'conversation_url': url})['ok']
    assert runtime._command('submit-reply', {'turn_id': first_id, 'text': 'reply'})['ok']
    second = runtime.create_turn(source_id='2', text='second', **common)
    second_id = second['turn_id']
    status = runtime._command('status', {'turn_id': second_id})['turn']
    assert status['conversation_url'] == url
    assert status['handoff'] == 'queued' and not status['verified'] and 'prompt' not in status
    with runtime._db() as db:
        saved = runtime._get(db, second_id)
    assert saved['conversation_url'] == '' and saved['prompt'] == '' and not saved['verified']
    valid['value'] = False
    assert runtime._command('status', {'turn_id': second_id})['turn']['conversation_url'] == ''
    valid['value'] = True
    stale = runtime.create_turn(source_id='3', text='third', **{**common, 'preset_version': 'v2'})
    stale_id = stale['turn_id']
    assert runtime._command('status', {'turn_id': stale_id})['turn']['conversation_url'] == ''
    assert runtime._command('prepare', {'turn_id': stale_id})['error'] == 'binding_stale'
    assert runtime._command('rebind', {'turn_id': stale_id})['ok']
    assert runtime._command('status', {'turn_id': stale_id})['turn']['conversation_url'] == ''
    assert runtime._command('prepare', {'turn_id': stale_id})['ok']
    runtime.close()


def test_retrieved_memory_on_continuation_requires_opt_in(tmp_path):
    calls = []
    runtime = WebChatRuntime(str(tmp_path / 'state.db'), 'bot', validate=lambda turn: True,
                             deliver=None, memory=lambda turn: calls.append(turn['text']) or ['相关记忆'])
    common = dict(scope='g', session_key='s', generation=1, requester='u', account_alias='a',
                  profile_alias='p', preset_version='v', preset='preset', target={'is_group': True})
    first = runtime.create_turn(source_id='1', text='first', allow_summary=False, **common)
    first_id = first['turn_id']
    assert '相关记忆' not in runtime._command('prepare', {'turn_id': first_id})['turn']['prompt']
    assert not calls
    assert runtime._command('confirm', {'turn_id': first_id, 'account_alias': 'a',
        'conversation_url': 'https://gemini.google.com/app/one'})['ok']
    assert runtime._command('submit-reply', {'turn_id': first_id, 'text': 'reply'})['ok']
    second = runtime.create_turn(source_id='2', text='second', allow_summary=True, **common)
    prompt = runtime._command('prepare', {'turn_id': second['turn_id']})['turn']['prompt']
    assert '想起来的旧事：' in prompt and '相关记忆' in prompt
    assert calls == ['second']
    runtime.close()


def test_binding_identity_includes_qq_self_id():
    turn = dict(session_key='s', generation=1, account_alias='a', profile_alias='p', preset_version='v', target={'self_id': '111'})
    first = WebChatRuntime._binding_identity(turn)
    turn['target']['self_id'] = '222'
    assert WebChatRuntime._binding_identity(turn) != first


def test_source_id_isolated_by_real_bot_account(tmp_path):
    runtime = WebChatRuntime(str(tmp_path / 'runtime.db'), 'bot', validate=lambda turn: True, deliver=None)
    common = dict(scope='g', session_key='s', generation=1, source_id='1', requester='u', account_alias='a', profile_alias='p', preset_version='1', preset='', text='x')
    first = runtime.create_turn(**common, target={'self_id': '111'})
    second = runtime.create_turn(**common, target={'self_id': '222'})
    assert first['turn_id'] != second['turn_id']
    runtime.close()


def test_visibility_hides_turn_without_mutating_queue(tmp_path):
    shown = {'value': True}
    runtime = WebChatRuntime(str(tmp_path / 'runtime.db'), 'bot', validate=lambda turn: True, deliver=None, visible=lambda turn: shown['value'])
    turn = runtime.create_turn(scope='g', session_key='s', generation=1, source_id='1', requester='u', account_alias='a', profile_alias='p', preset_version='1', preset='secret', text='message', target={'self_id': '111'})
    tid = turn['turn_id']
    shown['value'] = False
    assert runtime._command('list', {})['turns'] == []
    for operation in ('status', 'prepare', 'confirm', 'submit-reply', 'cancel'):
        assert runtime._command(operation, {'turn_id': tid}) == {'ok': False, 'error': 'turn_not_found'}
    shown['value'] = True
    assert runtime._command('status', {'turn_id': tid})['turn']['delivery'] == 'not_started'
    assert runtime._command('prepare', {'turn_id': tid})['ok']
    runtime.close()


def test_automatic_claim_release_and_recovery(tmp_path):
    path = str(tmp_path / 'auto.db')
    runtime = WebChatRuntime(path, 'bot', validate=lambda turn: True, deliver=None)
    turn = runtime.create_turn(scope='g', session_key='s', generation=1, source_id='1', requester='u',
        account_alias='a', profile_alias='p', preset_version='v', preset='preset', text='hello', target='g')
    tid = turn['turn_id']
    assert runtime._command('auto-next', {})['turn']['turn_id'] == tid
    prepared = runtime._command('auto-prepare', {'turn_id': tid})['turn']
    assert prepared['page_send'] == 'ready' and tid in prepared['prompt']
    assert 'reply.text' in prepared['prompt']
    attempt = 'a' * 32
    claim = runtime._command('auto-claim', {'turn_id': tid, 'attempt_id': attempt})
    assert claim['ok'] and claim['turn']['page_send'] == 'attempted' and claim['turn']['prompt'] == prepared['prompt']
    assert not runtime._command('auto-claim', {'turn_id': tid, 'attempt_id': 'b' * 32})['ok']
    assert not runtime._command('auto-release', {'turn_id': tid, 'attempt_id': 'b' * 32})['ok']
    recovered = runtime._command('auto-next', {})['turn']
    assert recovered['page_send'] == 'attempted' and recovered['prompt'] == prepared['prompt']
    runtime.close()
    runtime = WebChatRuntime(path, 'bot', validate=lambda turn: True, deliver=None)
    assert runtime._command('auto-next', {})['turn']['page_send'] == 'attempted'
    assert runtime._command('auto-release', {'turn_id': tid, 'attempt_id': attempt})['ok']
    assert runtime._command('auto-claim', {'turn_id': tid, 'attempt_id': 'b' * 32})['ok']
    assert runtime._command('pause', {'turn_id': tid, 'reason': 'web_unavailable'})['ok']
    assert runtime._command('auto-next', {})['turn'] is None
    assert not runtime._command('auto-release', {'turn_id': tid, 'attempt_id': 'b' * 32})['ok']
    assert not runtime._command('rebind', {'turn_id': tid})['ok']
    assert runtime._command('cancel', {'turn_id': tid})['ok']
    assert runtime._command('auto-next', {})['turn'] is None
    runtime.close()


def test_auto_next_excludes_manual_prepared_and_reply_tag():
    parsed = parse_web_reply('正文\n[[QQBOT:1 {"action":"reply.text","args":{}}]]')
    assert parsed.clean_text == '正文' and parsed.action is None and not parsed.errors
    assert parse_web_reply('[[QQBOT:1 {"action":"reply.text","args":{}}]]').clean_text == ''
    with tempfile.TemporaryDirectory() as tmp:
        runtime = WebChatRuntime(str(Path(tmp) / 'state.db'), 'bot', validate=lambda turn: True, deliver=None)
        turn = runtime.create_turn(scope='g', session_key='s', generation=1, source_id='1', requester='u',
            account_alias='a', profile_alias='p', preset_version='v', preset='p', text='hello', target='g')
        assert runtime._command('prepare', {'turn_id': turn['turn_id']})['ok']
        assert runtime._command('auto-next', {})['turn'] is None
        assert not runtime._command('auto-prepare', {'turn_id': turn['turn_id']})['ok']
        runtime.close()


def test_auto_next_skips_blocked_scope_and_resumes_without_replay(tmp_path):
    runtime = WebChatRuntime(str(tmp_path / 'state.db'), 'bot', validate=lambda turn: True, deliver=None)
    common = dict(session_key='s', generation=1, requester='u', account_alias='a', profile_alias='p',
                  preset_version='v', preset='p', text='hello', target='g')
    first = runtime.create_turn(scope='one', source_id='1', **common)
    assert runtime._command('prepare', {'turn_id': first['turn_id']})['ok']
    runtime.create_turn(scope='one', source_id='2', **common)
    other = runtime.create_turn(scope='two', source_id='3', **common)
    assert runtime._command('auto-next', {})['turn']['turn_id'] == other['turn_id']
    assert runtime._command('auto-prepare', {'turn_id': other['turn_id']})['ok']
    assert not runtime._command('prepare', {'turn_id': other['turn_id']})['ok']
    assert runtime._command('pause', {'turn_id': other['turn_id'], 'reason': 'login_required'})['ok']
    assert runtime._command('auto-resume', {'turn_id': other['turn_id']})['turn']['page_send'] == 'ready'
    assert runtime._command('auto-claim', {'turn_id': other['turn_id'], 'attempt_id': 'a' * 32})['ok']
    assert runtime._command('pause', {'turn_id': other['turn_id'], 'reason': 'web_unavailable'})['ok']
    assert runtime._command('auto-resume', {'turn_id': other['turn_id']})['turn']['page_send'] == 'attempted'
    assert not runtime._command('auto-claim', {'turn_id': other['turn_id'], 'attempt_id': 'b' * 32})['ok']
    runtime.close()


def test_auto_verify_and_reconfirm_after_restart(tmp_path):
    path = str(tmp_path / 'restart.db')
    runtime = WebChatRuntime(path, 'bot', validate=lambda turn: True, deliver=None)
    turn = runtime.create_turn(scope='g', session_key='s', generation=1, source_id='1', requester='u',
        account_alias='a', profile_alias='p', preset_version='v', preset='p', text='hello', target='g')
    tid, attempt = turn['turn_id'], 'a' * 32
    assert runtime._command('auto-prepare', {'turn_id': tid})['ok']
    assert runtime._command('auto-claim', {'turn_id': tid, 'attempt_id': attempt})['ok']
    assert runtime._command('auto-verify', {'turn_id': tid, 'attempt_id': attempt})['ok']
    assert not runtime._command('auto-verify', {'turn_id': tid, 'attempt_id': 'b' * 32})['ok']
    url = 'https://gemini.google.com/app/one'
    assert runtime._command('confirm', {'turn_id': tid, 'account_alias': 'a', 'conversation_url': url})['ok']
    runtime.close()
    runtime = WebChatRuntime(path, 'bot', validate=lambda turn: True, deliver=None)
    assert not runtime._command('status', {'turn_id': tid})['turn']['verified']
    assert runtime._command('auto-verify', {'turn_id': tid, 'attempt_id': attempt})['ok']
    assert runtime._command('resume', {'turn_id': tid, 'account_alias': 'a', 'conversation_url': url})['ok']
    assert runtime._command('submit-reply', {'turn_id': tid, 'text': 'reply'})['ok']
    assert not runtime._command('auto-verify', {'turn_id': tid, 'attempt_id': attempt})['ok']
    runtime.close()


def test_skip_requires_trusted_group_permission_and_is_idempotent(tmp_path):
    runtime = WebChatRuntime(str(tmp_path / 'skip.db'), 'bot', validate=lambda turn: True, deliver=None)
    common = dict(scope='g', session_key='s', generation=1, requester='u', account_alias='a',
                  profile_alias='p', preset_version='1', preset='preset', target={'is_group': True})
    tag = '[[QQBOT:1 {"action":"reply.skip","args":{}}]]'
    def prepare(source, allow_skip=False):
        turn = runtime.create_turn(source_id=source, text='hello', allow_skip=allow_skip, **common)
        tid = turn['turn_id']
        prepared = runtime._command('auto-prepare', {'turn_id': tid})
        assert prepared['ok']
        assert ('reply.skip' in prepared['turn']['prompt']) == allow_skip
        assert runtime._command('confirm', {'turn_id': tid, 'account_alias': 'a',
            'conversation_url': 'https://gemini.google.com/app/skip'})['ok']
        return tid
    first = prepare('1', True)
    skipped = runtime._command('submit-reply', {'turn_id': first, 'text': tag})
    assert skipped['ok'] and skipped['turn']['reply'] == 'skipped'
    assert skipped['turn']['delivery'] == 'not_started' and skipped['turn']['handoff'] == 'submitted'
    assert runtime._command('submit-reply', {'turn_id': first, 'text': tag})['ok']
    assert not runtime._command('submit-reply', {'turn_id': first, 'text': 'different'})['ok']
    second = prepare('2')
    assert runtime._command('submit-reply', {'turn_id': second, 'text': tag})['error'] == 'empty_reply'
    fallback = runtime._command('submit-reply', {'turn_id': second, 'text': 'answer\n' + tag})
    assert fallback['ok'] and fallback['turn']['reply'] == 'accepted'
    assert fallback['turn']['delivery'] == 'queued'
    runtime.close()


def test_auto_prepare_replaces_stale_binding(tmp_path):
    runtime = WebChatRuntime(str(tmp_path / 'binding.db'), 'bot', validate=lambda turn: True, deliver=None)
    common = dict(scope='g', session_key='s', generation=1, requester='u', account_alias='a',
                  profile_alias='p', preset_version='1', preset='preset', target={'is_group': True})
    first = runtime.create_turn(source_id='1', text='hello', **common)['turn_id']
    assert runtime._command('prepare', {'turn_id': first})['ok']
    assert runtime._command('confirm', {'turn_id': first, 'account_alias': 'a',
        'conversation_url': 'https://gemini.google.com/app/old'})['ok']
    assert runtime._command('submit-reply', {'turn_id': first, 'text': 'answer'})['ok']
    second = runtime.create_turn(source_id='2', text='hello', **{**common, 'generation': 2})['turn_id']
    result = runtime._command('auto-prepare', {'turn_id': second})
    assert result['ok'] and result['turn']['conversation_url'] == ''
    assert 'preset' in result['turn']['prompt']
    with runtime._db() as db:
        assert runtime._get(db, first)['reply'] == 'accepted'
    runtime.close()


def test_private_result_preserves_public_binding_without_delivery(tmp_path):
    async def scenario():
        sent = []
        async def deliver(turn, text, delivery_id):
            sent.append(text)
            return {'status': 'accepted'}
        runtime = WebChatRuntime(tmp_path / 'private.db', 'bot', validate=lambda turn: True,
                                 deliver=deliver, memory=lambda turn: ['private conversation history'])
        common = dict(scope='g', session_key='s', generation=1, requester='u', account_alias='a',
                      profile_alias='p', preset_version='v', preset='preset',
                      target={'is_group': False}, allow_summary=True)
        chat_url = 'https://gemini.google.com/app/chat'
        task_url = 'https://gemini.google.com/app/task'
        try:
            chat = runtime.create_turn(source_id='1', text='normal message', **common)
            assert runtime._command('prepare', {'turn_id': chat['turn_id']})['ok']
            assert runtime._command('confirm', {'turn_id': chat['turn_id'], 'account_alias': 'a',
                                                'conversation_url': chat_url})['ok']
            assert runtime._command('submit-reply', {'turn_id': chat['turn_id'], 'text': 'normal answer'})['ok']
            await runtime._poll()
            task = asyncio.create_task(runtime.request_private(
                source_id='1', text='task input', check=lambda: None, **common))
            await asyncio.sleep(0)
            selected = runtime._command('auto-next', {})['turn']
            turn_id = selected['turn_id']
            assert turn_id != chat['turn_id']
            prepared = runtime._command('auto-prepare', {'turn_id': turn_id})['turn']
            assert prepared['conversation_url'] == ''
            assert 'private conversation history' not in prepared['prompt']
            assert runtime._command('auto-claim', {'turn_id': turn_id, 'attempt_id': 'a' * 32})['ok']
            confirm = {'turn_id': turn_id, 'account_alias': 'a'}
            assert not runtime._command('confirm', {**confirm, 'conversation_url': chat_url})['ok']
            assert runtime._command('confirm', {**confirm, 'conversation_url': task_url})['ok']
            assert not runtime._command('submit-reply', {'turn_id': turn_id,
                'text': 'work\n[[QQBOT:1 {"action":"reply.skip","args":{}}]]'})['ok']
            assert runtime._command('submit-reply', {'turn_id': turn_id, 'text': 'task answer'})['ok']
            assert await asyncio.wait_for(task, timeout=2) == 'task answer'
            await runtime._poll()
            assert sent == ['normal answer']
            follow = runtime.create_turn(source_id='2', text='follow up', **common)
            prepared = runtime._command('auto-prepare', {'turn_id': follow['turn_id']})['turn']
            assert prepared['conversation_url'] == chat_url
        finally:
            runtime.close()
    asyncio.run(scenario())


def test_auto_lookup_returns_to_gemini_before_delivery(tmp_path):
    sent = []
    calls = []
    async def deliver(turn, text, delivery_id):
        sent.append(text)
        return {'status': 'accepted'}
    async def lookup(turn, bvid):
        calls.append(bvid)
        return '视频标题'
    runtime = WebChatRuntime(str(tmp_path / 'state.db'), 'bot', validate=lambda turn: True, deliver=deliver, lookup=lookup)
    turn = runtime.create_turn(scope='g', session_key='s', generation=1, source_id='1', requester='u', account_alias='a', profile_alias='p', preset_version='v', preset='p', text='BV1Ab411c7xY', target='g', lookup_bvid='BV1Ab411c7xY')
    tid = turn['turn_id']
    attempt = 'a' * 32
    url = 'https://gemini.google.com/app/one'
    assert runtime._command('auto-prepare', {'turn_id': tid})['ok']
    assert runtime._command('auto-claim', {'turn_id': tid, 'attempt_id': attempt})['ok']
    assert runtime._command('confirm', {'turn_id': tid, 'account_alias': 'a', 'conversation_url': url})['ok']
    tag = '[[QQBOT:1 {"action":"bili.lookup","args":{"bvid":"BV1Ab411c7xY"}}]]'
    assert runtime._command('submit-reply', {'turn_id': tid, 'text': tag})['ok']
    assert runtime._command('auto-next', {})['turn'] is None
    asyncio.run(runtime._poll())
    followup = runtime._command('auto-next', {})['turn']
    assert followup['page_turn_id'] != tid
    assert runtime._command('submit-reply', {'turn_id': tid, 'text': tag})['ok']
    assert runtime._command('auto-claim', {'turn_id': tid, 'attempt_id': 'b' * 32})['turn']['prompt'].find('视频标题') >= 0
    assert runtime._command('confirm', {'turn_id': tid, 'account_alias': 'a', 'conversation_url': url})['ok']
    assert runtime._command('submit-reply', {'turn_id': tid, 'text': '最终回复'})['ok']
    asyncio.run(runtime._poll())
    assert sent == ['最终回复'] and calls == ['BV1Ab411c7xY']
    runtime.close()

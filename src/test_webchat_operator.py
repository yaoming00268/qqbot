import json
from pathlib import Path
from unittest.mock import patch

import pytest

from testing_sandbox import bootstrap_test_module
bootstrap_test_module(__name__, __file__)

from config import AppConfig, WebChatAccountConfig
from webchat_operator import command, launch
from console_tools.cli import main


def test_operator_scopes_and_resolves_home(tmp_path):
    calls = []
    def fake(path, operation, **params):
        calls.append((path, operation, params))
        return {'ok': True, 'accounts': ['onebot:test']} if operation == 'accounts' else {'ok': True, 'turn': {}}
    with patch('web_gemini_agent.manual.webchat_command', fake):
        assert command(tmp_path, 'status', turn_id='t')['ok']
        assert calls[-1][0] == tmp_path / 'data/runtime.sqlite3'
        assert calls[-1][2]['namespace'] == 'onebot:test'
        with pytest.raises(ValueError):
            command(tmp_path, 'status', 'onebot:other', turn_id='t')


def test_cli_text_file_strips_bom(tmp_path, capsys, monkeypatch):
    text = tmp_path / 'reply.txt'
    text.write_text('\ufeff第一行\n第二行', encoding='utf-8')
    calls = []
    def fake(home, operation, namespace='', **params):
        calls.append((home, operation, namespace, params))
        return {'ok': True, 'turn': {}}
    monkeypatch.chdir(tmp_path)
    with patch('webchat_operator.command', fake):
        assert main(['webchat', 'submit-reply', '--turn-id', 't', '--text-file', str(text)]) == 0
        assert json.loads(capsys.readouterr().out)['ok']
        assert calls[-1][3]['text'] == '第一行\n第二行'


def test_browser_navigation_is_dedicated_and_restricted(tmp_path):
    with patch('webchat_operator._find_chromium_executable', return_value=Path('chrome.exe')), patch('webchat_operator.subprocess.Popen') as popen:
        launch(tmp_path, 'google-a', 'https://gemini.google.com/app/abc')
        args = popen.call_args.args[0]
        assert '--user-data-dir=' + str(tmp_path / 'data/webchat_profiles/google-a') in args
        assert args[-1] == 'https://gemini.google.com/app/abc'
        with pytest.raises(ValueError):
            launch(tmp_path, '../bad')
        with pytest.raises(ValueError):
            launch(tmp_path, 'google-a', 'https://gemini.google.com.evil/app/abc')

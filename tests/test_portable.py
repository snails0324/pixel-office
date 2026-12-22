"""可攜性相關：設定檔、對話框模型設定、隨專案附的腳本、健檢、安裝程式。"""
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'app'))


class PortableTests(unittest.TestCase):
    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.home = temp / 'home'
        self.home.mkdir()
        self.config = temp / 'office_config.json'
        self.enterContext(patch.dict(os.environ, OFFICE_HOME=str(self.home), OFFICE_CONFIG=str(self.config), OFFICE_NO_PROBE='1'))
        self.office = importlib.reload(importlib.import_module('office_server'))
        self.office.OFFICE_CONFIG = self.config
        self.chat = importlib.import_module('chat_bridge')

    def test_start_bat_is_safe_for_cmd(self):
        # LF 換行或 chcp 之前有中文 → cmd 會讀錯行，雙擊完全沒反應
        raw = (ROOT / 'start.bat').read_bytes()
        self.assertNotIn(b'\n', raw.replace(b'\r\n', b''), 'start.bat 必須是 CRLF')
        head = raw.split(b'chcp 65001', 1)[0]
        self.assertTrue(head.isascii(), 'chcp 之前只能有 ASCII')
        self.assertIn(b'pyw.exe -3', raw)
        attrs = (ROOT / '.gitattributes').read_text(encoding='utf-8')
        self.assertIn('*.bat text eol=crlf', attrs)

    def test_scripts_are_bundled(self):
        for name in ('roster.py', 'local.py', 'ledger.py'):
            self.assertTrue((ROOT / 'orchestration' / 'scripts' / name).is_file(), name)
        self.assertTrue(self.office.health()['scripts'])

    def test_saving_local_agents_keeps_other_settings(self):
        self.config.write_text(json.dumps({'local_agents': [], 'models': {'codex': 'x-model'}, 'workspace': '~/w'}),
                               encoding='utf-8')
        self.office.save_local_agents([{'id': 'local-1', 'name': 'a', 'model': 'm', 'color': '#ffffff'}])
        saved = json.loads(self.config.read_text(encoding='utf-8'))
        self.assertEqual(saved['models'], {'codex': 'x-model'})
        self.assertEqual(saved['workspace'], '~/w')
        self.assertEqual(saved['local_agents'][0]['id'], 'local-1')

    def test_chat_settings_from_config_and_codex_default(self):
        self.assertEqual(self.office.chat_settings(), {'codex_model': '', 'gemini_model': '', 'workspace': ''})
        (self.home / '.codex').mkdir()
        (self.home / '.codex' / 'config.toml').write_text('model = "codex-from-toml"\n', encoding='utf-8')
        self.assertEqual(self.office.chat_settings()['codex_model'], 'codex-from-toml')
        self.config.write_text(json.dumps({'models': {'codex': 'override', 'gemini': 'g-1'}}), encoding='utf-8')
        s = self.office.chat_settings()
        self.assertEqual((s['codex_model'], s['gemini_model']), ('override', 'g-1'))

    def test_prompt_omits_model_flags_when_unset(self):
        p = self.chat.system_prompt(str(self.home), 'coop', ['codex', 'gemini'], [], {})
        self.assertIn('codex exec -c model_reasoning_effort', p)
        self.assertNotIn('--model', p)
        p = self.chat.system_prompt(str(self.home), 'coop', ['codex', 'gemini'], [],
                                    {'codex_model': 'cx', 'gemini_model': 'gm'})
        self.assertIn('codex exec -m cx ', p)
        self.assertIn('--model gm --output-format', p)
        self.assertIn('.office_tools/roster.py', p)

    def test_tools_copied_into_workspace(self):
        ws = self.chat.workspace(str(self.home), {'workspace': str(self.home / 'ws')})
        self.chat.install_tools(ws)
        self.assertTrue((self.home / 'ws' / '.office_tools' / 'roster.py').is_file())
        default = self.chat.workspace(str(self.home))
        self.assertEqual(Path(default), self.home / 'PixelOffice' / 'workspace')

    def test_roster_runs_on_empty_home(self):
        env = dict(os.environ, OFFICE_HOME=str(self.home), OFFICE_CONFIG=str(self.config), PYTHONIOENCODING='utf-8')
        out = subprocess.run([sys.executable, str(ROOT / 'orchestration' / 'scripts' / 'roster.py'), '--json'],
                             capture_output=True, text=True, encoding='utf-8', env=env, timeout=60)
        self.assertEqual(out.returncode, 0, out.stderr)
        data = json.loads(out.stdout)
        self.assertIn('advice', data)

    def test_installer_check_writes_nothing(self):
        env = dict(os.environ, OFFICE_HOME=str(self.home), OFFICE_CONFIG=str(self.config), PYTHONIOENCODING='utf-8')
        out = subprocess.run([sys.executable, str(ROOT / 'install.py'), '--check'], capture_output=True, text=True,
                             encoding='utf-8', env=env, timeout=120)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertFalse(self.config.exists())
        self.assertFalse((self.home / '.claude').exists())

    def test_installer_yes_creates_config_and_skill(self):
        env = dict(os.environ, OFFICE_HOME=str(self.home), OFFICE_CONFIG=str(self.config), PYTHONIOENCODING='utf-8')
        out = subprocess.run([sys.executable, str(ROOT / 'install.py'), '--yes', '--no-shortcut'], capture_output=True,
                             text=True, encoding='utf-8', env=env, timeout=120)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertEqual(json.loads(self.config.read_text(encoding='utf-8'))['local_agents'], [])
        self.assertTrue((self.home / '.claude' / 'skills' / 'orchestration' / 'SKILL.md').is_file())
        self.assertTrue((self.home / '.claude' / 'skills' / 'orchestration' / 'scripts' / 'roster.py').is_file())

    # ---- 帳號 / 登入狀態 ----
    def test_accounts_classify_cli_answers(self):
        acc = importlib.import_module('accounts')
        cases = [
            ('claude', (0, '{"loggedIn": true}'), 'ok'),
            ('claude', (1, 'x {"loggedIn": false, "authMethod": "none"}'), 'logged_out'),
            ('claude', (2, 'error: unknown command auth'), 'unknown'),
            ('codex', (0, 'Logged in using ChatGPT'), 'ok'),
            ('codex', (1, 'Not logged in'), 'logged_out'),
            ('codex', (None, ''), 'unknown'),
            ('gemini', (0, '{"groups": []}'), 'ok'),
            ('gemini', (1, 'network error'), 'unknown'),
        ]
        for family, answer, expected in cases:
            with self.subTest(family=family, answer=answer),                     patch.object(acc.shutil, 'which', return_value='/bin/x'),                     patch.object(acc, '_run', return_value=answer):
                result = acc.check_one(family)
                self.assertEqual(result['state'], expected)
                self.assertEqual(result['usable'], expected in ('ok', 'unknown'))
        with patch.object(acc.shutil, 'which', return_value=None):
            self.assertEqual(acc.check_one('codex')['state'], 'missing')
            self.assertIn('npm install', acc.check_one('codex')['message'])

    def test_chat_rejects_models_without_account(self):
        def status(**states):
            return {f: {'state': st, 'usable': st in ('ok', 'unknown'), 'message': f'{f}:{st}', 'login': '', 'name': f}
                    for f, st in states.items()}
        office = self.office
        with patch.object(office.accounts, 'check_all',
                          return_value=status(claude='ok', codex='logged_out', gemini='missing')),                 patch.object(office.chat_bridge, 'start') as start:
            for models, msg in ((['codex'], 'codex:logged_out'), (['gemini'], 'gemini:missing')):
                with self.assertRaises(office.ApiError) as ctx:
                    office.start_chat({'message': 'hi', 'models': models})
                self.assertEqual((ctx.exception.status, str(ctx.exception)), (400, msg))
            start.assert_not_called()
        with patch.object(office.accounts, 'check_all',
                          return_value=status(claude='missing', codex='ok', gemini='ok')),                 patch.object(office.chat_bridge, 'start') as start:
            with self.assertRaises(office.ApiError):
                office.start_chat({'message': 'hi', 'models': ['codex']})
            start.assert_not_called()
        with patch.object(office.accounts, 'check_all',
                          return_value=status(claude='ok', codex='unknown', gemini='missing')),                 patch.object(office.chat_bridge, 'start') as start:
            start.return_value.id, start.return_value.session_id = 'abc', None
            self.assertEqual(office.start_chat({'message': 'hi', 'models': ['codex']})['chat_id'], 'abc')

    # ---- Claude 即時用量 ----
    def roster(self):
        sys.path.insert(0, str(ROOT / 'orchestration' / 'scripts'))
        return importlib.reload(importlib.import_module('roster'))

    def test_claude_usage_from_rate_limit_event(self):
        roster = self.roster()
        future = int(time.time()) + 3600
        self.assertTrue(roster.save_claude_usage({'unifiedWindows': {
            'five_hour': {'utilization': 0.62, 'resetsAt': future},
            'seven_day': {'utilization': 0.14, 'resetsAt': future}}}))
        q = roster.claude_quota(live=False)
        self.assertEqual((q['5h'], q['week']), (62.0, 14.0))
        self.assertIn('即時', q['source'])
        self.assertFalse(roster.save_claude_usage({}))

    def test_claude_usage_after_reset_is_unknown_not_zero(self):
        roster = self.roster()
        past = int(time.time()) - 60
        roster.save_claude_usage({'unifiedWindows': {'five_hour': {'utilization': 0.9, 'resetsAt': past}}})
        self.assertIsNone(roster.claude_quota(live=False)['5h'])
        Path(roster.USAGE_CACHE).unlink()
        (self.home / '.claude.json').write_text(json.dumps({'cachedUsageUtilization': {'utilization': {
            'five_hour': {'utilization': 21, 'resets_at': '2020-01-01T00:00:00+00:00'}}}}), encoding='utf-8')
        q = roster.claude_quota(live=False)
        self.assertIsNone(q['5h'])            # 舊版會誤報成 0%
        self.assertIn('舊快取', q['source'])

    # ---- Codex 即時用量 ----
    def write_codex_session(self, ts, used, resets):
        d = self.home / '.codex' / 'sessions' / '2026' / '12' / '17'
        d.mkdir(parents=True, exist_ok=True)
        line = {'timestamp': ts, 'payload': {'rate_limits': {
            'primary': {'used_percent': used, 'resets_at': resets},
            'secondary': {'used_percent': used, 'resets_at': resets}, 'plan_type': 'plus'}}}
        (d / 'rollout-x.jsonl').write_text(json.dumps(line) + '\n', encoding='utf-8')

    def test_codex_live_cache_beats_older_session_log(self):
        roster = self.roster()
        future = int(time.time()) + 3600
        self.write_codex_session('2026-01-01T00:00:00Z', 46.0, future)
        self.assertTrue(roster.save_codex_usage({'planType': 'plus',
            'primary': {'usedPercent': 5, 'resetsAt': future}, 'secondary': {'usedPercent': 90, 'resetsAt': future}}))
        q = roster.codex_quota(live=False)
        self.assertEqual((q['5h'], q['week']), (5.0, 90.0))
        self.assertIn('即時', q['source'])
        self.assertFalse(roster.save_codex_usage({}))

    def test_codex_newer_session_log_wins_and_reset_is_unknown(self):
        roster = self.roster()
        roster.save_codex_usage({'primary': {'usedPercent': 5, 'resetsAt': int(time.time()) + 3600}})
        Path(roster.CODEX_CACHE).write_text(json.dumps({'fetched': 1, 'primary': {'pct': 5, 'resets': None}}),
                                            encoding='utf-8')
        self.write_codex_session('2099-01-01T00:00:00Z', 70.0, int(time.time()) - 60)
        q = roster.codex_quota(live=False)
        self.assertIsNone(q['5h'])            # 已重置的視窗不能當成 0%

    def test_codex_probe_interval_capped_at_three_hours(self):
        roster = self.roster()
        self.config.write_text(json.dumps({'codex_usage_probe_minutes': 9999}), encoding='utf-8')
        with patch.dict(os.environ, {'OFFICE_NO_PROBE': ''}):
            self.assertEqual(min(roster._probe_minutes('codex_usage_probe_minutes'), roster.CODEX_MAX_MINUTES), 180)

    # ---- 停用 Codex ----
    def test_disabling_codex_stops_reading_and_routing(self):
        self.config.write_text(json.dumps({'workspace': '~/w'}), encoding='utf-8')
        self.assertEqual(self.office.set_disabled({'model': 'codex', 'disabled': True})['disabled_models'], ['codex'])
        saved = json.loads(self.config.read_text(encoding='utf-8'))
        self.assertEqual(saved['workspace'], '~/w')            # 其他設定不動
        roster = self.roster()
        with patch.object(roster, 'codex_quota', side_effect=AssertionError('不該讀 Codex')):
            r = roster.build(live=True)
        self.assertTrue(r['codex']['disabled'])
        self.assertIsNone(r['codex']['headroom'])
        self.assertTrue(any('停用' in t for t in r['advice']))
        with patch.object(self.office, 'codex_state', side_effect=AssertionError('不該讀 Codex')):
            codex = next(a for a in self.office.cloud_snapshot()['agents'] if a['id'] == 'codex')
        self.assertTrue(codex['disabled'])
        with self.assertRaises(self.office.ApiError):
            self.office.start_chat({'message': 'hi', 'models': ['codex']})
        self.assertEqual(self.office.chat_settings()['codex_model'], '')
        accounts = importlib.import_module('accounts')
        with patch.object(accounts, 'check_one', side_effect=lambda f: {'state': 'ok', 'usable': True}) as one:
            status = accounts.check_all(force=True, skip={'codex'})
        self.assertEqual(status['codex']['state'], 'disabled')
        self.assertNotIn('codex', [c.args[0] for c in one.call_args_list])
        self.office.set_disabled({'model': 'codex', 'disabled': False})
        self.assertEqual(self.office.disabled_models(), set())
        with self.assertRaises(self.office.ApiError):
            self.office.set_disabled({'model': 'claude', 'disabled': True})

    def test_chat_stream_updates_usage_for_free(self):
        seen = []
        self.chat.on_rate_limit = seen.append
        try:
            c = self.chat.Chat('abc', None)
            self.chat._handle(c, {'type': 'rate_limit_event', 'rate_limit_info': {'x': 1}})
            self.assertEqual(seen, [{'x': 1}])
            self.assertEqual(c.events, [])
        finally:
            self.chat.on_rate_limit = None


if __name__ == '__main__':
    unittest.main()

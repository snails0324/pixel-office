"""Isolated office tests with a fake home, Ollama server and chat CLI."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
import http.client
import importlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import time
import tomllib
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / 'app'))
import float_office  # noqa: E402


MODELS = ['qwen3.5-4b:q4', 'gemma4:latest']
ANSWER_SUFFIX = '可下載的結尾'


class FakeOllama(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def send_json(self, value):
        body = json.dumps(value).encode()
        self.send_response(200)
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == '/api/ps':
            return self.send_json({'models': [{'name': MODELS[0]}]})
        self.send_json({'models': [
            {'name': name, 'size': 123, 'details': {'family': family}}
            for name, family in [(MODELS[0], 'qwen'), (MODELS[1], 'gemma'),
                                 ('nomic-embed-text:latest', 'other'), ('encoder:latest', 'nomic-bert')]
        ]})

    def do_POST(self):
        self.server.payload = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        prompt = self.server.payload['messages'][0]['content']
        if prompt == 'wait for headers':
            self.server.waiting.set()
            self.server.answer.wait(5)
            return
        self.send_response(200)
        self.end_headers()
        try:
            if prompt == 'error':
                self.chunk({'error': 'fake Ollama error'})
                return
            if prompt in ('long', 'capped'):
                if prompt == 'capped':
                    # Leave one byte at the cap, then cross it with a multibyte character.
                    self.chunk({'message': {'content': '長' * 21845}})
                    self.chunk({'message': {'content': '界'}})
                    self.chunk({'message': {'content': 'x'}})
                    self.chunk({'done': True, 'eval_count': 21847})
                    return
                self.chunk({'message': {'content': '長' * 4100}})
                if self.server.finish.wait(5):
                    self.chunk({'message': {'content': '<think>private</think>' + ANSWER_SUFFIX},
                                'done': True, 'eval_count': 4100})
                return
            self.chunk({'message': {'thinking': 'private'}})
            self.chunk({'message': {'content': '<thi'}})
            self.chunk({'message': {'content': 'nk>private</thi'}})
            if not self.server.answer.wait(5):
                return
            self.chunk({'message': {'content': 'nk>你好'}})
            if not self.server.finish.wait(5):
                return
            self.chunk({'message': {'content': '，完成。'}, 'done': True, 'eval_count': 7})
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def chunk(self, value):
        self.wfile.write((json.dumps(value) + '\n').encode())
        self.wfile.flush()


class OfficeTests(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory(dir=Path(__file__).resolve().parent))
        self.home = Path(temp) / 'home'
        self.home.mkdir()
        self.config = Path(temp) / 'office_config.json'
        self.enterContext(patch.dict(os.environ, OFFICE_HOME=str(self.home), OFFICE_CONFIG=str(self.config), OFFICE_NO_PROBE='1'))
        self.office = importlib.reload(importlib.import_module('office_server'))
        self.office.OFFICE_CONFIG = self.config
        self.ollama = self.serve(FakeOllama)
        self.ollama.answer = threading.Event()
        self.ollama.finish = threading.Event()
        self.ollama.waiting = threading.Event()
        self.office.OLLAMA_PORT = self.ollama.server_port
        self.server = self.serve(self.office.H)
        self.origin = f'http://127.0.0.1:{self.server.server_port}'
        self.enterContext(patch.object(self.office.shutil, 'which', return_value=None))
        # 對話測試用假的 claude CLI；帳號檢查一律當成可用（帳號檢查另有 test_portable 測）
        ok = {f: {'state': 'ok', 'usable': True, 'message': '', 'login': '', 'name': f}
              for f in ('claude', 'codex', 'gemini')}
        self.enterContext(patch.object(self.office.accounts, 'check_all', return_value=ok))

    def serve(self, handler):
        server = ThreadingHTTPServer(('127.0.0.1', 0), handler)
        self.addCleanup(server.server_close)
        thread = threading.Thread(target=server.serve_forever, kwargs={'poll_interval': 0.02}, daemon=True)
        thread.start()
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        return server

    def request(self, path, data=None, *, status=200, headers=None, response_headers=None):
        connection = http.client.HTTPConnection('127.0.0.1', self.server.server_port, timeout=3)
        try:
            request_headers = dict(headers or {})
            if data is not None:
                request_headers.setdefault('Origin', self.origin)
            body = json.dumps(data) if data is not None else None
            connection.request('POST' if data is not None else 'GET', path, body, request_headers)
            with connection.getresponse() as response:
                content = response.read()
                self.assertEqual(response.status, status, content)
                if response_headers is not None:
                    for name, expected in response_headers.items():
                        self.assertEqual(response.getheader(name), expected)
                return json.loads(content) if 'application/json' in response.getheader('Content-Type') else content
        finally:
            connection.close()

    def write_home(self, path, content):
        path = self.home / path
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)
        return path

    def test_codex_turn_phases(self):
        timestamp = self.office.now_utc()

        def row(kind, payload, seconds_ago=0):
            return {'type': kind, 'payload': payload,
                    'timestamp': (timestamp - timedelta(seconds=seconds_ago)).isoformat()}

        def event(kind, seconds_ago=0, **payload):
            return row('event_msg', {'type': kind, **payload}, seconds_ago)

        start = event('task_started')
        done = event('task_complete', last_agent_message='已完成')
        aborted = event('turn_aborted')
        context = row('turn_context', {'cwd': 'office'})
        message = row('response_item', {'type': 'message', 'role': 'assistant', 'content': [{'text': '晚到'}]})
        call = row('response_item', {'type': 'function_call', 'name': 'shell', 'arguments': '{}'})
        filler = row('response_item', {'type': 'function_call_output', 'output': 'x' * (256 * 1024)})
        cases = [
            ('aborted', [start, call, aborted], ('idle', '已中止')),
            ('aborted with late message', [start, aborted, message], ('idle', '已中止')),
            ('expired abortion', [event('turn_aborted', 61), message], ('idle', '休息中')),
            ('long turn', [start, filler, call], ('working', None)),
            ('context only', [context], ('idle', '休息中')),
            ('task complete', [start, done], ('done', '完成：已完成')),
            ('turn complete', [call, event('turn_complete')], ('done', '完成任務')),
            ('late message', [start, done, message], ('done', '完成：已完成')),
            ('new turn', [done, message, start, call], ('working', None)),
        ]
        for label, rows, (state, detail) in cases:
            with self.subTest(case=label):
                self.write_home('.codex/sessions/2026/12/14/rollout-phase.jsonl',
                                b'\n'.join(json.dumps(entry).encode() for entry in rows) + b'\n')
                result = self.office.codex_state()
                self.assertEqual(result['state'], state)
                # CL-R5-1：只有明確的完成事件才標 explicit；中止不算
                self.assertEqual(result.get('completion'), 'explicit' if state == 'done' else None)
                if detail is not None:
                    self.assertEqual(result['detail'], detail)

    def test_lifecycle_full_poll_window_and_guards(self):
        idle = {'full_active': False, 'chat_running': False, 'local_running': False, 'handoff_until': None}
        self.assertEqual(float_office.api_lifecycle(self.server.server_port), idle)
        self.request('/api/lifecycle', status=403, headers={'Host': 'example.invalid'})
        self.request('/api/lifecycle', status=403, headers={'Origin': 'https://example.invalid'})
        with patch.object(self.office, 'time') as clock:
            clock.time.return_value = 100.0
            with patch.object(self.office, 'snapshot', return_value={'agents': []}):
                self.request('/api/state')
                self.request('/api/state?view=mini')
                self.request('/api/state?view=full', status=403, headers={'Host': 'example.invalid'})
                self.assertFalse(self.office.lifecycle_snapshot(now=100.0)['full_active'])
                self.request('/api/state?view=full')
                self.assertTrue(self.request('/api/lifecycle', headers={'Origin': self.origin})['full_active'])
                clock.time.return_value = 110.0
                self.request('/api/state?view=mini')
                self.request('/api/state')
        self.assertTrue(self.office.lifecycle_snapshot(now=114.999)['full_active'])
        self.assertFalse(self.office.lifecycle_snapshot(now=115.0)['full_active'])

    def test_open_full_sets_handoff_on_success(self):
        with patch('webbrowser.open', side_effect=[False, True]) as open_browser, \
                patch.object(self.office, 'time') as clock:
            clock.time.return_value = 100.0
            self.request('/api/open-full', {}, status=500)
            self.assertIsNone(self.request('/api/lifecycle')['handoff_until'])
            self.assertEqual(self.request('/api/open-full', {}), {'ok': True})
            self.assertEqual(open_browser.call_args.args, (self.origin + '/',))
        self.assertEqual(self.request('/api/lifecycle')['handoff_until'], 130.0)

    def test_shutdown_check_requires_consecutive_inactivity_or_failures(self):
        idle = {'full_active': False, 'chat_running': False, 'local_running': False, 'handoff_until': None}
        limit = float_office.INACTIVE_CHECK_LIMIT
        check = float_office.shutdown_check
        for key in float_office.ACTIVITY_KEYS:
            with self.subTest(active=key):
                self.assertEqual(check(dict(idle, **{key: True}), 100, limit - 1, 2), (0, 0, False))
        self.assertEqual(check(dict(idle, handoff_until=101), 100, limit - 1, 0), (0, 0, False))
        self.assertEqual(check(dict(idle, handoff_until=100), 100, limit - 1, 0), (limit, 0, True))
        self.assertEqual(check(idle, 100, 1, 0), (2, 0, False))
        self.assertEqual(check(idle, 100, limit - 2, 0), (limit - 1, 0, False))
        self.assertEqual(check(idle, 100, 0, 2), (1, 0, False))
        self.assertEqual(check(None, 100, limit - 1, 0), (0, 1, False))
        self.assertEqual(check(None, 100, 0, 1), (0, 2, False))
        self.assertEqual(check(None, 100, 0, 2), (0, 3, True))

    def test_float_launcher_only_monitors_and_stops_its_own_server(self):
        launcher = float_office
        port = self.server.server_port
        idle = {'full_active': False, 'chat_running': False, 'local_running': False, 'handoff_until': None}
        for owned in (True, False):
            with self.subTest(owned=owned):
                child = Mock()
                child.poll.return_value = None
                responses = [dict(idle, full_active=True), None, None, None]
                with patch.object(launcher, 'os', name='platform') as platform, \
                        patch.object(sys, 'argv', ['float_office.py', '--port', str(port)]), \
                        patch.object(launcher, 'dpi_awareness'), \
                        patch.object(launcher, 'api_status', return_value=None if owned else True), \
                        patch.object(launcher, 'spawn_server', return_value=child) as spawn, \
                        patch.object(launcher, 'wait_for_server'), \
                        patch.object(launcher, 'find_browser', return_value='fake-browser'), \
                        patch.object(launcher, 'launch_app'), \
                        patch.object(launcher, 'auto_shutdown_minutes', return_value=1), \
                        patch.object(launcher, 'api_lifecycle', side_effect=responses) as lifecycle, \
                        patch.object(launcher, 'time') as clock, \
                        patch.object(launcher, 'print', create=True) as printed:
                    platform.name = 'nt'
                    clock.time.return_value = 100.0
                    self.assertEqual(launcher.main(), 0)
                if owned:
                    spawn.assert_called_once_with(port)
                    self.assertEqual(lifecycle.call_count, len(responses))
                    self.assertEqual([call.args for call in clock.sleep.call_args_list], [(5,)] * len(responses))
                    printed.assert_any_call('迷你視窗已關閉，完整頁仍在使用，伺服器繼續執行', flush=True)
                    child.terminate.assert_called_once_with()
                else:
                    spawn.assert_not_called()
                    lifecycle.assert_not_called()
                    child.terminate.assert_not_called()

    def test_launcher_keeps_server_running_by_default(self):
        # Edge 會讓背景分頁睡眠、停止輪詢 → 預設不可以因為「看起來沒人用」就關掉伺服器
        child = Mock()
        with patch.object(float_office, 'auto_shutdown_minutes', return_value=0), \
                patch.object(float_office, 'wait_for_inactivity') as waiting, \
                patch.object(float_office, 'print', create=True):
            float_office.keep_serving(child, 8765)
        child.wait.assert_called_once_with()
        waiting.assert_not_called()
        config = self.home / 'cfg.json'
        for raw, expected in (('{"auto_shutdown_minutes": 30}', 30), ('{"auto_shutdown_minutes": -1}', 0),
                              ('{"auto_shutdown_minutes": "x"}', 0), ('{}', 0), ('not json', 0)):
            config.write_text(raw, encoding='utf-8')
            with patch.dict(os.environ, OFFICE_CONFIG=str(config)):
                self.assertEqual(float_office.auto_shutdown_minutes(), expected, raw)

    def test_humanize_task_and_project(self):
        for text, expected in [
            ('請讀目前資料夾的 brief_logic.md（UTF-8）並遵照指示', '讀 brief：logic'),
            ('請讀目前資料夾的 brief_logic.md...', '讀 brief：logic'),
            ('Read `docs/brief_design.md` and follow the instructions.', '讀 brief：design'),
            ('Read "brief_release notes.md" and follow the instructions.', '讀 brief：release notes'),
            ('<system-reminder level="internal">略過\n我</system-reminder>整理測試', '整理測試'),
            ('先確認測試。' + '後續' * 40, '先確認測試。'),
            ('Can you run the tests? ' + 'More detail. ' * 8, 'Can you run the tests?'),
            ('第一行\n' + '後續' * 40, '第一行'),
            ('長' * 71, '長' * 69 + '…'),
            ('短任務', '短任務'),
        ]:
            with self.subTest(text=text):
                self.assertEqual(self.office.humanize_task(text), expected)
        for path, expected in [
            (r'C:\dev\scratch-2026-12-14-77c5e2', '暫存工作區（12/14）'),
            (r'C:\dev\PixelOffice\workspace', '像素辦公室對話'),
            ('/dev/PixelOffice/workspace/', '像素辦公室對話'),
            (r'C:\dev\ordinary\workspace', 'workspace'),
            (None, ''),
        ]:
            with self.subTest(path=path):
                self.assertEqual(self.office.humanize_project(path), expected)

    def test_describe_codex_call(self):
        patch_body = ('*** Begin Patch\n*** Update File: src/office_server.py\n'
                      '*** Add File: C:\\notes\\new file.py\n*** Delete File: old/test.py\n*** End Patch')
        for name, arg, expected in [
            ('exec', 'text(await tools.apply_patch(' + json.dumps(patch_body) + '))',
             '修改檔案：office_server.py、new file.py 等 3 個'),
            ('apply_patch', '*** Begin Patch\n*** Delete File: C:\\notes\\test.py\n*** End Patch',
             '修改檔案：test.py'),
            ('exec', '*** Begin Patch\n*** Add File: docs/readme.md\n*** End Patch', '修改檔案：readme.md'),
            ('exec', {'cmd': 'python -m unittest test_office_server -v'}, '跑測試'),
            ('exec', 'bash -lc "pytest -q"', '跑測試'),
            ('exec', r'bash -lc "rg \"hello world\" ."', '搜尋：hello world'),
            ('exec', 'cmd /c "npm test"', '跑測試'),
            ('exec', ['node', '--test', 'example.js'], '跑測試'),
            ('exec', "rg -n -g '*.py' 'hello world' .", '搜尋：hello world'),
            ('exec', 'grep -E -- "foo|bar" file.txt', '搜尋：foo|bar'),
            ('exec', 'powershell -NoProfile -Command "Select-String -Pattern \'你好\' -Path src/a.py"', '搜尋：你好'),
            ('exec', 'findstr /i /c:"hello world" file.txt', '搜尋：hello world'),
            ('exec', ['pwsh', '-Command', r"Get-Content -LiteralPath 'C:\dev\with space.py'"], '閱讀：with space.py'),
            ('exec', 'cat notes/todo.txt', '閱讀：todo.txt'),
            ('exec', 'cmd /c type docs\\plan.txt', '閱讀：plan.txt'),
            ('exec', "sed -n '1,20p' src/app.py", '閱讀：app.py'),
            ('exec', 'head -n 10 src/app.py', '閱讀：app.py'),
            ('exec', 'tail -f logs/server.log', '閱讀：server.log'),
            ('exec', 'node --check src/app.js', '檢查語法'),
            ('exec', 'git -C repo status --short', 'git status'),
            ('exec', 'ls -a', '查看資料夾'),
            ('exec', 'cmd /c dir', '查看資料夾'),
            ('exec', 'Get-ChildItem -Force', '查看資料夾'),
            ('exec', '// tool comment\n"bin/mytool.exe" arguments; git status', '執行：mytool'),
            ('exec', ['rg', '長' * 100, '.'], '搜尋：' + '長' * 66 + '…'),
            ('wait', '', '等待程式結束'),
        ]:
            with self.subTest(name=name, arg=arg):
                self.assertEqual(self.office.describe_codex_call(name, arg), expected)

    def test_agent_status_uses_tool_descriptions(self):
        timestamp = self.office.now_utc().isoformat()
        codex_records = [
            {'type': 'event_msg', 'payload': {'type': 'task_started'}},
            {'type': 'response_item', 'payload': {'type': 'function_call', 'name': 'exec',
             'arguments': json.dumps({'command': ['bash', '-lc', 'pytest -q']})}},
        ]
        self.write_home('.codex/sessions/2026/12/14/rollout-fake.jsonl', '\n'.join(
            json.dumps(dict(record, timestamp=timestamp)) for record in codex_records).encode())
        for name, inp, expected in [
            ('Bash', {'command': 'rg function src'}, '搜尋：function'),
            ('PowerShell', {'command': 'Get-Content src/app.py'}, '閱讀：app.py'),
            ('Bash', {'command': 'pytest', 'description': '檢查登入流程'}, '執行指令：檢查登入流程'),
        ]:
            with self.subTest(name=name, inp=inp):
                self.write_home('.claude/projects/office/session.jsonl', json.dumps({
                    'type': 'assistant', 'timestamp': timestamp,
                    'message': {'content': [{'type': 'tool_use', 'name': name, 'input': inp}]},
                }).encode())
                agents = {agent['id']: agent for agent in self.request('/api/state')['agents']}
                self.assertEqual(agents['codex']['detail'], '跑測試')
                self.assertEqual(agents['claude']['detail'], expected)

    def test_agent_task_summaries_and_full_text(self):
        claude = '<system-reminder>internal</system-reminder>請讀目前資料夾的 brief_logic.md。' + '細節' * 300
        codex = '<environment_context>\n# Task: internal\n</environment_context>\nRead brief_review.md and follow the instructions.\n第二行'
        gemini = '核對來源！' + '詳細說明' * 30
        local = '  先檢查設定。' + '補充' * 40 + '  '
        timestamp = self.office.now_utc().isoformat()
        self.write_home('.claude/projects/office/session.jsonl', json.dumps({
            'type': 'user', 'timestamp': timestamp, 'cwd': r'C:\dev\PixelOffice\workspace',
            'message': {'content': claude},
        }).encode())
        self.write_home('.codex/sessions/2026/12/14/rollout-fake.jsonl', '\n'.join(json.dumps(entry) for entry in [
            {'type': 'turn_context', 'timestamp': timestamp, 'payload': {'cwd': r'C:\dev\scratch-2026-12-14-fake'}},
            {'type': 'response_item', 'timestamp': timestamp, 'payload': {
                'type': 'message', 'role': 'user', 'content': [{'text': codex}],
            }},
        ]).encode())
        self.write_home('.gemini/antigravity-cli/cli.log', b'SEND_USER\n')
        self.write_home('.gemini/antigravity-cli/cache/conversation_metadata.json', json.dumps({
            'conversations': {'fake': {'summary': {'Preview': gemini}}},
        }).encode())
        self.request('/api/local/add', {'name': '小Q', 'model': MODELS[0]})
        self.ollama.answer.set()
        self.ollama.finish.set()
        self.request('/api/local/local-1/task', {'prompt': local})
        self.wait_state('done', '完成：你好，完成。')
        agents = {agent['id']: agent for agent in self.request('/api/state')['agents']}
        for agent_id, summary, full in [
            ('claude', '讀 brief：logic', claude[:500]), ('codex', '讀 brief：review', codex),
            ('gemini', '核對來源！', gemini), ('local-1', '先檢查設定。', local),
        ]:
            with self.subTest(agent=agent_id):
                self.assertEqual((agents[agent_id]['task'], agents[agent_id]['task_full']), (summary, full))
        self.assertEqual(agents['claude']['project'], '像素辦公室對話')
        self.assertEqual(agents['codex']['project'], '暫存工作區（12/14）')
        self.assertEqual(self.ollama.payload['messages'][0]['content'], local.strip())

    def test_read_ledger_matches_old_algorithm(self):
        def record(value):
            return json.dumps({'text': value}, ensure_ascii=False).encode('utf-8')

        def old_read(path, n):
            with path.open(encoding='utf-8') as f:
                lines = f.readlines()[-n:]
            rows = []
            for line in lines:
                try:
                    rows.append(json.loads(line))
                except ValueError:
                    pass
            return rows

        # Put the first block boundary inside a UTF-8 character and then inside a CRLF.
        long_record = record('長' * 20000)
        crlf_record = record('x' * (16 * 1024 - 1 - len(record(''))))
        self.assertEqual(self.office.read_ledger(), [])
        for label, data in {
            'empty': b'',
            'utf8': record('中文\u2028') + b'\n' + record('測試') + b'\n',
            'invalid JSON': record('first') + b'\n\n{broken\n' + record('last') + b'\nbad\n',
            'no final newline': record('first') + b'\n' + record('最後'),
            'UTF-8 across blocks': record('before') + b'\n' + long_record,
            'CRLF across blocks': record('first') + b'\r\n' + crlf_record,
            'mixed newlines': record('一') + b'\r' + record('二') + b'\r\n' + record('三') + b'\n\r',
        }.items():
            path = self.write_home('.claude/orchestration/ledger.jsonl', data)
            for n in (1, 2, 3, 40, 0, -1):
                with self.subTest(case=label, n=n):
                    self.assertEqual(self.office.read_ledger(n), old_read(path, n))

    def test_read_ledger_reads_only_last_block(self):
        data = b'{"old":true}\n' * 20000 + b'{"recent":true}\n' * 40
        self.write_home('.claude/orchestration/ledger.jsonl', data)
        with patch.object(self.office, 'open', return_value=io.BytesIO(data), create=True) as opener:
            with patch.object(opener.return_value, 'read', wraps=opener.return_value.read) as read:
                self.assertEqual(self.office.read_ledger(), [{'recent': True}] * 40)
                read.assert_called_once_with(16 * 1024)

    def test_gemini_usage_check_alone_is_not_work(self):
        # 辦公室每分鐘跑 `agy usage` 也會重寫 cli.log；那不能讓 Gemini 一直被當成在工作
        log = self.write_home('.gemini/antigravity-cli/cli.log', b'loadCodeAssist\nCLI store manager shutting down\n')
        now = time.time()
        os.utime(log, (now, now))
        self.assertEqual(self.office.gemini_state([])['state'], 'idle')
        log.write_bytes(b'SEND_USER\nstreamGenerateContent\n')
        os.utime(log, (now + 1, now + 1))
        self.assertEqual(self.office.gemini_state([])['state'], 'working')

    def test_cloud_file_cache_reuses_facts_and_expires_states(self):
        timestamp = self.office.now_utc()
        now = timestamp.timestamp()
        claude = self.write_home('.claude/projects/office/session.jsonl', json.dumps({
            'type': 'system', 'subtype': 'turn_duration', 'timestamp': timestamp.isoformat(),
        }).encode())
        codex = self.write_home('.codex/sessions/2026/12/14/rollout-cache.jsonl', json.dumps({
            'type': 'event_msg', 'payload': {'type': 'task_started'}, 'timestamp': timestamp.isoformat(),
        }).encode())
        gemini = self.write_home('.gemini/antigravity-cli/cli.log', b'SEND_USER\n')
        meta = self.write_home('.gemini/antigravity-cli/cache/conversation_metadata.json',
                               b'{"conversations":{"test":{"summary":{"Title":"test","NumSteps":3}}}}')
        ledger = self.write_home('.claude/orchestration/ledger.jsonl', b'{"family":"gemini","model":"first"}\n')
        os.utime(gemini, (now, now))

        def agents(snapshot):
            return {agent['id']: agent for agent in snapshot['agents']}

        with patch.object(self.office, 'open', wraps=open, create=True) as reads, \
                patch.object(self.office, 'now_utc', return_value=timestamp) as utc, \
                patch.object(self.office, 'time', wraps=time) as clock:
            clock.time.return_value = now
            first = self.office.cloud_snapshot()
            self.assertEqual([agent['state'] for agent in first['agents']], ['done', 'working', 'working'])
            self.assertEqual(agents(first)['gemini']['steps'], 3)
            self.assertCountEqual([Path(call.args[0]) for call in reads.call_args_list],
                                  [claude, claude, codex, codex, gemini, meta, ledger])
            reads.reset_mock()

            # Pass the former 0.8 s snapshot TTL without touching the files.
            clock.time.return_value = now + 1
            self.assertEqual(self.office.cloud_snapshot()['agents'], first['agents'])
            elapsed = self.office.LONG_TOOL_WINDOW + 1
            utc.return_value = timestamp + timedelta(seconds=elapsed)
            clock.time.return_value = now + elapsed
            self.assertEqual([agent['state'] for agent in self.office.cloud_snapshot()['agents']], ['idle'] * 3)
            reads.assert_not_called()

            clock.time.return_value = now + 1
            with gemini.open('ab') as output:
                output.write(b'streamGenerateContent\n')
            with ledger.open('ab') as output:
                output.write(b'{"family":"gemini","model":"second"}\n')
            changed = agents(self.office.cloud_snapshot())['gemini']
            self.assertEqual((changed['detail'], changed['model']), ('生成回答中…', 'second'))
            self.assertCountEqual([Path(call.args[0]) for call in reads.call_args_list], [gemini, ledger])

    def test_large_codex_append_reuses_head_and_shrink_invalidates_it(self):
        def row(kind, payload):
            return (json.dumps({'type': kind, 'payload': payload,
                                'timestamp': self.office.now_utc().isoformat()}) + '\n').encode()

        def task(message):
            return row('response_item', {'type': 'message', 'role': 'user', 'content': [{'text': message}]})

        filler = row('response_item', {'type': 'function_call_output', 'output': 'x' * 8192})
        start = row('event_msg', {'type': 'task_started'})
        path = self.write_home('.codex/sessions/2026/12/14/rollout-large.jsonl',
                               filler + task('first task') + filler * 140 + start)
        with patch.object(self.office, 'read_head', wraps=self.office.read_head) as head, \
                patch.object(self.office, 'read_tail', wraps=self.office.read_tail) as tail:
            first = self.office.codex_state()
            self.assertEqual((first['state'], first['task_full']), ('working', 'first task'))
            head.assert_called_once()
            tail.assert_called_once()
            with path.open('ab') as output:
                output.write(row('event_msg', {'type': 'task_complete', 'last_agent_message': 'finished'}))
            completed = self.office.codex_state()
            self.assertEqual((completed['state'], completed['detail'], completed['task_full']),
                             ('done', '完成：finished', 'first task'))
            self.assertEqual(tail.call_count, 2)
            head.assert_called_once()

            # Keep the first 4 KiB intact and the file above 1 MiB while shrinking it.
            path.write_bytes(filler + task('new task') + filler * 130 + start)
            self.assertGreater(path.stat().st_size, 1 << 20)
            smaller = self.office.codex_state()
            self.assertEqual((smaller['state'], smaller['task_full']), ('working', 'new task'))
            self.assertEqual(head.call_count, 2)
            self.assertEqual(tail.call_count, 3)

    def test_chat_drains_stderr_and_stops(self):
        script = self.write_home('fake_cli.py', b'''import json
import sys
import time

sys.stdin.buffer.read()
sys.stderr.buffer.write(b'x' * (1024 * 1024))
sys.stderr.buffer.flush()
mode = sys.argv[1]
if mode == 'error':
    print('final diagnostic', file=sys.stderr, flush=True)
    sys.exit(7)
if mode == 'stop':
    print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'ready'}]}}), flush=True)
    time.sleep(30)
elif mode == 'noresult':
    print(json.dumps({'type': 'assistant', 'message': {'content': [{'type': 'text', 'text': 'partial answer'}]}}), flush=True)
    sys.exit(0)
else:
    print(json.dumps({'type': 'result', 'duration_ms': 1000, 'num_turns': 1}), flush=True)
''')
        bridge = self.office.chat_bridge
        for mode in ('success', 'error', 'stop', 'noresult'):
            with self.subTest(mode=mode):
                chat = bridge.Chat('0123456789ab', None)
                cmd = [sys.executable, str(script), mode]
                worker = threading.Thread(target=bridge._run, args=(chat, cmd, 'prompt', self.home), daemon=True)
                url = f'/api/chat/{chat.id}'
                with patch.dict(bridge._chats, {chat.id: chat}):
                    worker.start()
                    try:
                        if mode == 'stop':
                            deadline = time.monotonic() + 5
                            while time.monotonic() < deadline:
                                if any(e['text'] == 'ready' for e in self.request(url)['events']):
                                    break
                                time.sleep(0.02)
                            else:
                                self.fail('Fake CLI did not reach its stop checkpoint')
                            self.request(url + '/stop', {})
                        worker.join(timeout=5)
                        self.assertFalse(worker.is_alive(), 'Chat worker did not exit')
                        self.assertFalse(any(t.name == f'chat-stderr-{chat.id}' for t in threading.enumerate()))
                        result = self.request(url)
                        last = result['events'][-1]
                        if mode == 'success':
                            self.assertEqual((result['state'], last['type']), ('done', 'result'))
                        elif mode == 'noresult':  # CX-R5-1
                            self.assertEqual((result['state'], last['type']), ('error', 'error'))
                            self.assertIn('回答可能不完整', last['text'])
                            self.assertTrue(any(e['text'] == 'partial answer' for e in result['events']))
                        else:
                            self.assertEqual((result['state'], last['type']), ('error', 'error'))
                            self.assertTrue(last['text'].endswith('已停止' if mode == 'stop' else 'final diagnostic'))
                            self.assertLessEqual(len(last['text']), 400)
                    finally:
                        if chat.proc and chat.proc.poll() is None:
                            chat.proc.kill()
                        worker.join(timeout=2)

    def fake_chat_cli(self, launch_gate=None):
        bridge = self.office.chat_bridge
        executable = bridge.subprocess.Popen
        script = self.write_home('fake_start_cli.py', b'''import json
import sys

sys.stdin.buffer.read()
print(json.dumps({'type': 'result', 'duration_ms': 1, 'num_turns': 1}))
''')

        def launch(cmd, **kwargs):
            self.assertEqual(cmd[0], 'fake-claude')
            if launch_gate is not None and not launch_gate.wait(5):
                raise RuntimeError('Test launch gate timed out')
            return executable([sys.executable, str(script)], **kwargs)

        self.enterContext(patch.dict(bridge._chats, clear=True))
        self.enterContext(patch.object(bridge.shutil, 'which', return_value='fake-claude'))
        return self.enterContext(patch.object(bridge.subprocess, 'Popen', side_effect=launch))

    def wait_for_chat(self, chat_id):
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            result = self.request(f'/api/chat/{chat_id}')
            if result['state'] != 'running':
                self.assertEqual(result['state'], 'done', result)
                return
            time.sleep(0.02)
        self.fail(f'Fake CLI did not finish: {chat_id}')

    def test_concurrent_chat_starts_only_launch_one_cli(self):
        bridge = self.office.chat_bridge
        release_cli = threading.Event()
        launch = self.fake_chat_cli(release_cli)
        barrier = threading.Barrier(2, timeout=5)
        uuid4 = bridge.uuid.uuid4

        def allocate_id():
            # Both requests reach the point immediately before registration.
            barrier.wait()
            return uuid4()

        try:
            with patch.object(bridge, 'uuid') as ids, ThreadPoolExecutor(max_workers=2) as pool:
                ids.uuid4.side_effect = allocate_id
                requests = [pool.submit(bridge.start, self.home, message, 'coop', ['codex'], [])
                            for message in ('first', 'second')]
                accepted, rejected = [], []
                for future in requests:
                    try:
                        accepted.append(future.result(timeout=5))
                    except BlockingIOError as error:
                        rejected.append(str(error))
            self.assertEqual(len(accepted), 1)
            self.assertEqual(rejected, ['上一則對話還在跑'])
            self.request('/api/chat', {'message': 'third', 'models': ['codex']}, status=409)
            self.assertTrue(self.request('/api/lifecycle')['chat_running'])
        finally:
            release_cli.set()
        self.wait_for_chat(accepted[0].id)
        self.assertFalse(self.request('/api/lifecycle')['chat_running'])
        launch.assert_called_once()

    def test_chat_can_restart_after_thread_start_failure(self):
        bridge = self.office.chat_bridge
        launch = self.fake_chat_cli()
        with patch.object(bridge.threading.Thread, 'start', side_effect=RuntimeError('start failed')):
            with self.assertRaisesRegex(RuntimeError, 'start failed'):
                bridge.start(self.home, 'first', 'coop', ['codex'], [])
        self.assertFalse(bridge._chats)
        launch.assert_not_called()

        chat = self.request('/api/chat', {'message': 'retry', 'models': ['codex']})
        self.wait_for_chat(chat['chat_id'])
        launch.assert_called_once()

    def test_cloud_settings_and_guards(self):
        original = b'\xef\xbb\xbf# config\r\nmodel = "gpt-6.2-sol" # keep\r\n[profiles.x]\r\nmodel = "profile"\r\n'
        codex = self.write_home('.codex/config.toml', original)
        claude = self.write_home('.claude/settings.json', '{"nested":{"model":"巢狀","enabled":true}}'.encode())
        ledger = json.dumps({'family': 'gemini', 'model': 'gemini-4-neon-medium'})
        self.write_home('.claude/orchestration/ledger.jsonl', (ledger + '\n').encode())
        models = self.request('/api/models')
        self.assertEqual(models['codex']['current'], 'gpt-6.2-sol')
        self.assertEqual(models['codex']['choices'], self.office.CODEX_FALLBACK)
        self.assertEqual(models['claude']['current'], '')
        self.assertEqual(models['gemini']['current'], 'gemini-4-neon-medium')
        self.assertTrue(models['gemini']['readonly'])
        self.assertEqual([m['name'] for m in models['ollama']['models']], MODELS)
        request = {'agent': 'codex', 'model': 'gpt-6.2-astra'}
        self.request('/api/switch', request, status=403, headers={'Origin': 'https://example.invalid'})
        self.request('/api/switch', request, status=403, headers={'Origin': 'http://['})
        self.request('/api/state', status=403, headers={'Host': 'example.invalid'})
        self.request('/api/switch', {'agent': 'codex', 'model': 'wrong'}, status=400)
        self.request('/api/switch', {'agent': 'gemini', 'model': 'gemini-4-neon-high'}, status=400)
        self.request('/api/switch', {'agent': 'claude', 'model': 'x' * 65536}, status=413)
        self.assertEqual(codex.read_bytes(), original)
        result = self.request('/api/switch', request)
        self.assertEqual(codex.read_bytes(), original.replace(b'gpt-6.2-sol', b'gpt-6.2-astra'))
        self.assertEqual(Path(result['backup']).read_bytes(), original)
        self.assertEqual(result['current'], request['model'])
        result = self.request('/api/switch', {'agent': 'claude', 'model': 'opus'})
        self.assertEqual(json.loads(claude.read_bytes()), {'nested': {'model': '巢狀', 'enabled': True}, 'model': 'opus'})
        self.assertEqual(json.loads(Path(result['backup']).read_bytes()), {'nested': {'model': '巢狀', 'enabled': True}})
        self.request('/api/switch', {'agent': 'claude', 'model': ''})
        self.assertNotIn('model', json.loads(claude.read_bytes()))
        claude.write_bytes(b'{broken')
        self.request('/api/switch', {'agent': 'claude', 'model': 'opus'}, status=400)
        self.assertEqual(claude.read_bytes(), b'{broken')
        self.assertIn(b'id="settingsBtn"', self.request('/'))
        self.assertIn(b'id="miniSettingsBtn"', self.request('/?mini=1'))
        self.assertTrue(all(a['kind'] == 'cloud' for a in self.request('/api/state')['agents']))

    def test_missing_settings_backup_retention_and_model_discovery(self):
        result = self.request('/api/switch', {'agent': 'codex', 'model': 'gpt-6.2-sol'})
        self.assertIsNone(result['backup'])
        path = self.home / '.codex/config.toml'
        self.assertEqual(path.read_bytes(), b'model = "gpt-6.2-sol"\n')
        original = b'notes = """\r\nmodel = "decoy"\r\n"""\r\n[profiles.x]\r\nmodel = "profile"'
        path.write_bytes(original)
        self.request('/api/switch', {'agent': 'codex', 'model': 'gpt-6.2-sol'})
        self.assertEqual(path.read_bytes(), b'model = "gpt-6.2-sol"\r\n' + original)
        for _ in range(6):
            result = self.request('/api/switch', {'agent': 'codex', 'model': 'gpt-6.2-astra'})
        self.assertEqual(len(list(path.parent.glob('*.bak-office-*'))), 5)
        self.assertTrue(Path(result['backup']).is_file())
        result = self.request('/api/switch', {'agent': 'claude', 'model': 'haiku'})
        self.assertIsNone(result['backup'])
        self.assertEqual(json.loads((self.home / '.claude/settings.json').read_bytes()), {'model': 'haiku'})
        self.office.codex_cache = (0, [])
        output = json.dumps({'models': [{'slug': x} for x in ['fresh-model', 'codex-auto-review', 'gpt-reserve']]})
        with patch.object(self.office.shutil, 'which', return_value='fake-codex'), \
                patch.object(self.office.subprocess, 'run') as run:
            run.return_value.stdout = output
            self.assertEqual(self.request('/api/models')['codex']['choices'], ['fresh-model'])
            self.assertEqual(self.request('/api/models')['codex']['choices'], ['fresh-model'])
            run.assert_called_once()
            self.assertEqual(run.call_args.kwargs['env']['CODEX_HOME'], str(self.home / '.codex'))

    def test_codex_switch_accepts_quoted_model_keys(self):
        for key, value, current in [
            (b'"model"', b'"old"', 'old'),
            (b"'model'", b'"old"', 'old'),
            (br'"mo\u0064el"', b'"""old # model"""', 'old # model'),
        ]:
            with self.subTest(key=key, value=value):
                original = key + b' = ' + value + b' # keep\r\nratio = nan\r\n[profiles.x]\r\nmodel = "profile"\r\n'
                path = self.write_home('.codex/config.toml', original)
                self.assertEqual(self.request('/api/models')['codex']['current'], current)
                result = self.request('/api/switch', {'agent': 'codex', 'model': 'gpt-6.2-sol'})
                self.assertEqual(Path(result['backup']).read_bytes(), original)
                new = path.read_bytes()
                self.assertEqual(new, original.replace(value, b'"gpt-6.2-sol"'))
                self.assertEqual(tomllib.loads(new.decode())['model'], 'gpt-6.2-sol')

    def test_codex_switch_rejects_unsafe_config_before_backup(self):
        request = {'agent': 'codex', 'model': 'gpt-6.2-sol'}
        for raw, current, reason in [
            (b'\xef\xbb\xbf"model" = """old\r\nname"""\r\n', 'old\nname', '多行值'),
            (b'model = [\n"old",\n]\n', '', '多行值'),
            (b'model = "old"\nbroken = [\n', '', '不是有效的 TOML'),
        ]:
            with self.subTest(raw=raw):
                path = self.write_home('.codex/config.toml', raw)
                self.assertEqual(self.request('/api/models')['codex']['current'], current)
                self.assertIn(reason, self.request('/api/switch', request, status=400)['error'])
                self.assertEqual(path.read_bytes(), raw)
                self.assertEqual(list(path.parent.glob('*.bak-office-*')), [])

    def test_codex_switch_rejects_candidate_that_changes_another_key(self):
        raw = b'model = "gpt-6.2-sol"\nother = "keep"\n'
        path = self.write_home('.codex/config.toml', raw)
        # Simulate the locator selecting the wrong line while the model already matches.
        with patch.object(self.office, 'codex_model_line', return_value=(1, 'other = ', '\n')):
            result = self.request('/api/switch', {'agent': 'codex', 'model': 'gpt-6.2-sol'}, status=400)
        self.assertIn('改變其他 Codex 設定', result['error'])
        self.assertEqual(path.read_bytes(), raw)
        self.assertEqual(list(path.parent.glob('*.bak-office-*')), [])

    def test_local_lifecycle_and_stream(self):
        add = {'name': '小Q', 'model': MODELS[0], 'color': '#f2b33d'}
        self.request('/api/local/add', dict(add, model='nomic-embed-text:latest'), status=400)
        self.request('/api/local/add', dict(add, name='長' * 13), status=400)
        self.request('/api/local/add', add)
        saved = {'id': 'local-1', **add}
        self.assertEqual(json.loads(self.config.read_bytes()), {'local_agents': [saved]})
        self.assertEqual(self.state()['detail'], '模型已載入，待命中')
        self.request('/api/local/local-1/task', {'prompt': '說 hi'})
        self.assertTrue(self.request('/api/lifecycle')['local_running'])
        self.wait_state('thinking', '思考中…')
        self.request('/api/local/local-1/task', {'prompt': 'busy'}, status=409)
        self.request('/api/local/switch', {'id': 'local-1', 'model': MODELS[1]}, status=409)
        self.assertEqual(self.ollama.payload, {'model': MODELS[0], 'stream': True, 'keep_alive': '10m',
                                               'messages': [{'role': 'user', 'content': '說 hi'}]})
        self.ollama.answer.set()
        self.wait_state('working', '你好')
        self.ollama.finish.set()
        done = self.wait_state('done', '完成：你好，完成。')
        self.assertEqual((done['answer'], done['tokens']), ('你好，完成。', 7))
        self.assertFalse(self.request('/api/lifecycle')['local_running'])
        self.request('/api/local/switch', {'id': 'local-1', 'model': MODELS[1]})
        self.assertEqual(json.loads(self.config.read_bytes()), {'local_agents': [dict(saved, model=MODELS[1])]})
        self.assertEqual(self.state()['detail'], '休息中')
        self.request('/api/local/local-1/task', {'prompt': 'error'})
        self.wait_state('error', 'fake Ollama error')
        self.ollama.answer.clear()
        self.request('/api/local/local-1/task', {'prompt': 'wait for headers'})
        self.assertTrue(self.ollama.waiting.wait(2))
        self.request('/api/local/local-1/stop', {'task_id': self.state()['task_id']})
        self.wait_state('idle', '休息中')
        cutoff = time.monotonic() + 2
        while self.office.local_tasks['local-1']['socket'] is not None and time.monotonic() < cutoff:
            time.sleep(0.01)
        self.assertIsNone(self.office.local_tasks['local-1']['socket'])
        self.request('/api/local/local-1/task', {'prompt': 'active during removal'})
        self.wait_state('thinking', '思考中…')
        self.request('/api/local/add', add)
        self.request('/api/local/add', add)
        self.request('/api/local/add', add, status=400)
        for agent_id in ('local-1', 'local-2', 'local-3'):
            self.request('/api/local/remove', {'id': agent_id})
        self.ollama.answer.set()
        self.assertEqual(json.loads(self.config.read_bytes()), {'local_agents': []})
        self.assertEqual(self.request('/api/models')['local_agents'], [])

    def test_local_stop_checks_current_task_and_is_idempotent(self):
        self.request('/api/local/add', {'name': '小Q', 'model': MODELS[0]})
        url = '/api/local/local-1'
        self.ollama.answer.set()
        self.ollama.finish.set()
        self.request(url + '/task', {'prompt': 'task A'})
        first = self.wait_state('done', '完成：你好，完成。')['task_id']

        self.ollama.answer.clear()
        self.request(url + '/task', {'prompt': 'task B'})
        second = self.wait_state('thinking', '思考中…')['task_id']
        self.assertNotEqual(first, second)
        self.assertIn('error', self.request(url + '/stop', {}, status=400))
        self.assertEqual(self.request(url + '/stop', {'task_id': first}, status=409), {'error': '任務已更換'})
        self.ollama.answer.set()
        self.wait_state('done', '完成：你好，完成。')
        self.assertEqual(self.request(url + '/stop', {'task_id': second}), {'ok': True})
        self.assertEqual(self.state()['answer'], '你好，完成。')

        self.ollama.answer.clear()
        self.request(url + '/task', {'prompt': 'task C'})
        third = self.wait_state('thinking', '思考中…')['task_id']
        for _ in range(2):
            self.assertEqual(self.request(url + '/stop', {'task_id': third}), {'ok': True})
        self.ollama.answer.set()
        self.wait_state('idle', '模型已載入，待命中')

    def test_answer_limit_and_ollama_reachability(self):
        self.request('/api/local/add', {'name': '小Q', 'model': MODELS[0]})
        idle = self.state()
        self.assertEqual((idle['task_id'], idle['answer_more'], idle['answer_capped']), ('', False, False))
        self.request('/api/local/local-1/task', {'prompt': 'long'})
        self.assertEqual(len(self.wait_state('working', '長' * 60)['answer']), 4000)
        self.ollama.finish.set()
        done = self.wait_state('done', '完成：' + '長' * 50)
        self.assertEqual(done['tokens'], 4100)
        self.assertEqual(done['answer'], '長' * 4000)
        self.assertTrue(done['answer_more'])
        self.assertFalse(done['answer_capped'])
        self.assertIsInstance(done['task_id'], str)
        self.assertTrue(done['task_id'])
        answer_url = '/api/local/local-1/answer'
        download_url = answer_url + '?task=' + done['task_id']
        self.assertEqual(self.request(download_url, response_headers={
            'Content-Type': 'text/plain; charset=utf-8',
            'Content-Disposition': 'attachment; filename="local-1-answer.txt"',
        }).decode('utf-8'), '長' * 4100 + ANSWER_SUFFIX)
        self.assertIn('error', self.request(answer_url, status=404))
        self.request(download_url, status=403, headers={'Host': 'example.invalid'})
        with self.office.office_lock:
            self.office.local_tasks['local-1']['finished'] -= 61
        self.assertEqual(len(self.wait_state('idle', '模型已載入，待命中')['answer']), 4000)
        self.request('/api/local/local-1/task', {'prompt': 'capped'})
        self.assertIn('error', self.request(download_url, status=404))
        capped = self.wait_state('done', '完成：' + '長' * 50)
        self.assertNotEqual(capped['task_id'], done['task_id'])
        self.assertEqual(capped['answer'], '長' * 4000)
        self.assertTrue(capped['answer_more'])
        self.assertTrue(capped['answer_capped'])
        capped_url = answer_url + '?task=' + capped['task_id']
        captured = self.request(capped_url)
        self.assertEqual(len(captured), 64 * 1024 - 1)
        self.assertEqual(captured.decode('utf-8'), '長' * 21845)
        with self.office.office_lock:
            self.office.local_tasks['local-1']['finished'] -= 61
        with patch.object(self.office, 'ollama_get', return_value=None) as get:
            self.request('/api/models')
            get.assert_not_called()
            self.office.ollama_cache = (0, None, None)
            self.wait_state('offline', '找不到 Ollama')
            self.assertFalse(self.request('/api/models')['ollama']['ok'])
            get.assert_called_once_with('/api/tags')
        self.request('/api/local/remove', {'id': 'local-1'})
        self.assertIn('error', self.request(capped_url, status=404))

    def state(self):
        return next(a for a in self.request('/api/state')['agents'] if a['id'] == 'local-1')

    def wait_state(self, status, detail):
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            agent = self.state()
            if (agent['state'], agent['detail']) == (status, detail):
                return agent
            time.sleep(0.025)
        self.fail(f'Expected {(status, detail)}, got {agent}')


if __name__ == '__main__':
    unittest.main()

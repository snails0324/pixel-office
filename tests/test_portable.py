"""可攜性相關：設定檔、對話框模型設定、隨專案附的腳本、健檢、安裝程式。"""
import importlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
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
        self.enterContext(patch.dict(os.environ, OFFICE_HOME=str(self.home), OFFICE_CONFIG=str(self.config)))
        self.office = importlib.reload(importlib.import_module('office_server'))
        self.office.OFFICE_CONFIG = self.config
        self.chat = importlib.import_module('chat_bridge')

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


if __name__ == '__main__':
    unittest.main()

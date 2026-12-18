"""各家模型 CLI 是否安裝、是否登入。伺服器（對話框）與 install.py 共用。

狀態：
  ok          已安裝且已登入
  missing     找不到指令
  logged_out  確定沒登入（CLI 自己這樣回報）
  unknown     已安裝，但無法確認登入狀態（舊版 CLI、逾時…）→ 不擋，只提醒
只看結束碼與「是否登入」，不讀取也不回傳任何帳號資料。
"""
import json
import os
import shutil
import subprocess
import threading
import time

NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if os.name == 'nt' else 0
CACHE_SECONDS = 60

# 給人看的名稱、安裝方式、登入指令
INFO = {
    'claude': {'name': 'Claude Code', 'exe': 'claude', 'login': 'claude auth login',
               'install': 'npm install -g @anthropic-ai/claude-code（或 https://claude.com/claude-code）',
               'signup': 'https://claude.ai （需要 Pro / Max 訂閱）'},
    'codex': {'name': 'Codex', 'exe': 'codex', 'login': 'codex login',
              'install': 'npm install -g @openai/codex',
              'signup': 'https://chatgpt.com （ChatGPT Plus / Pro 訂閱）'},
    'gemini': {'name': 'Gemini', 'exe': 'agy', 'login': 'agy login',
               'install': '安裝 Google Antigravity，確認終端機能執行 agy',
               'signup': 'Google 帳號（Google AI 訂閱額度較高）'},
}

_cache = {'t': 0.0, 'v': None}
_lock = threading.Lock()


def _run(cmd, timeout):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace',
                           timeout=timeout, creationflags=NO_WINDOW, stdin=subprocess.DEVNULL)
        return r.returncode, (r.stdout or '') + (r.stderr or '')
    except (OSError, subprocess.SubprocessError):
        return None, ''


def _claude(exe):
    code, out = _run([exe, 'auth', 'status', '--json'], 20)
    try:
        start = out.index('{')
        data = json.loads(out[start:out.rindex('}') + 1])
        if isinstance(data, dict) and isinstance(data.get('loggedIn'), bool):
            return 'ok' if data['loggedIn'] else 'logged_out'
    except ValueError:
        pass
    return 'ok' if code == 0 else 'unknown'


def _codex(exe):
    code, out = _run([exe, 'login', 'status'], 15)
    if code == 0:
        return 'ok'
    if 'not logged in' in out.lower():
        return 'logged_out'
    return 'unknown'


def _gemini(exe):
    # agy 沒有單純的登入查詢；usage 只有登入後才成功。失敗也可能是網路問題 → unknown，不擋
    code, out = _run([exe, 'usage', '--json'], 20)
    if code == 0 and out.strip():
        return 'ok'
    if any(word in out.lower() for word in ('not logged in', 'not signed in', 'login required', 'unauthenticated')):
        return 'logged_out'
    return 'unknown'


CHECKS = {'claude': _claude, 'codex': _codex, 'gemini': _gemini}


def message(family, state):
    i = INFO[family]
    return {
        'ok': f"{i['name']} 可以使用",
        'missing': f"{i['name']} 未安裝：{i['install']}",
        'logged_out': f"{i['name']} 尚未登入：在終端機執行 `{i['login']}`（帳號：{i['signup']}）",
        'unknown': f"{i['name']} 已安裝，但無法確認是否登入；若呼叫失敗請執行 `{i['login']}`",
        'disabled': f"{i['name']} 已停用（⚙ 模型設定可重新啟用）",
    }[state]


def check_one(family):
    exe = shutil.which(INFO[family]['exe'])
    state = CHECKS[family](exe) if exe else 'missing'
    return {'state': state, 'usable': state in ('ok', 'unknown'), 'message': message(family, state),
            'login': INFO[family]['login'], 'name': INFO[family]['name']}


def check_all(force=False, skip=()):
    """三家同時檢查（最慢約數秒），結果快取 60 秒。skip = 使用者停用的模型：完全不執行它的 CLI。"""
    skip = frozenset(skip)
    with _lock:
        if (not force and _cache['v'] is not None and _cache.get('skip') == skip
                and time.time() - _cache['t'] < CACHE_SECONDS):
            return _cache['v']
    result = {f: {'state': 'disabled', 'usable': False, 'message': message(f, 'disabled'),
                  'login': INFO[f]['login'], 'name': INFO[f]['name']} for f in skip if f in CHECKS}
    threads = [threading.Thread(target=lambda f=f: result.__setitem__(f, check_one(f)), daemon=True)
               for f in CHECKS if f not in skip]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    for f in CHECKS:  # 逾時沒回來的當成 unknown
        result.setdefault(f, {'state': 'unknown', 'usable': True, 'message': message(f, 'unknown'),
                              'login': INFO[f]['login'], 'name': INFO[f]['name']})
    with _lock:
        _cache.update(v=result, t=time.time(), skip=skip)
    return result


def clear_cache():
    with _lock:
        _cache.update(v=None, t=0.0)

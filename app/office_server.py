"""像素辦公室 — 三方模型即時狀態、本地 Ollama 任務及預設模型設定

資料來源（全部唯讀）:
  Claude  : ~/.claude/projects/*/*.jsonl        （Claude Code 對話紀錄）
  Codex   : ~/.codex/sessions/Y/M/D/rollout-*.jsonl
  Gemini  : ~/.gemini/antigravity-cli/cli.log + cache/conversation_metadata.json
  完成紀錄: ~/.claude/orchestration/ledger.jsonl （orchestration/scripts/local.py 等寫入）
設定檔  : ~/.claude/orchestration/office_config.json（範本在 config/office_config.example.json）

用法:  python app/office_server.py [--port 8765]   然後開 http://127.0.0.1:8765
"""
import argparse, datetime as dt, glob, json, os, re, sys, time
import io, ntpath, shutil, subprocess, tempfile, threading, tomllib, uuid
from hashlib import sha256
from http.client import HTTPConnection, HTTPException, HTTPResponse
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from select import select
from socket import SHUT_RDWR
from urllib.parse import parse_qs, urlsplit

HOME = os.path.abspath(os.environ['OFFICE_HOME']) if 'OFFICE_HOME' in os.environ else os.path.expanduser('~')
HERE = os.path.dirname(os.path.abspath(__file__))
REPO = os.path.dirname(HERE)
# 隨專案附的 orchestration 腳本（roster.py / local.py / ledger.py）
SCRIPTS = os.path.join(REPO, 'orchestration', 'scripts')
# 本地模型與個人設定放在固定位置，orchestration skill（roster.py / local.py）也讀這個檔
OFFICE_CONFIG = Path(os.environ.get('OFFICE_CONFIG') or os.path.join(HOME, '.claude', 'orchestration', 'office_config.json'))
os.environ['OFFICE_CONFIG'] = str(OFFICE_CONFIG)       # 給 roster.py 與 claude 子程序用

sys.path.insert(0, HERE)
sys.path.insert(0, SCRIPTS)
import accounts  # noqa: E402
import chat_bridge  # noqa: E402
try:
    import roster  # noqa: E402
except ImportError:
    roster = None
if roster is not None:
    chat_bridge.on_rate_limit = roster.save_claude_usage
_roster_cache = {'t': 0.0, 'v': None}
_roster_cache_lock = threading.Lock()
_probe_lock = threading.Lock()


def _probe_usage_in_background():
    """Codex / Claude 即時用量讀取要幾秒：放背景跑，完成後讓額度快取失效。"""
    if not _probe_lock.acquire(blocking=False):
        return
    def fetched():
        return [(roster._load_json(p) or {}).get('fetched') for p in (roster.USAGE_CACHE, roster.CODEX_CACHE)]

    def work():
        try:
            before = fetched()
            if 'codex' not in disabled_models():
                roster.codex_quota(live=True)    # 免費查詢（不呼叫模型），到期才會真的查
            roster.claude_quota(live=True)   # 到期才會真的探測
            if fetched() != before:          # 有新資料才讓額度快取失效
                with _roster_cache_lock:
                    _roster_cache['t'] = 0.0
        except Exception:  # noqa: BLE001
            pass
        finally:
            _probe_lock.release()
    threading.Thread(target=work, name='usage-probe', daemon=True).start()


def roster_snapshot():
    if roster is None:
        raise ApiError(500, '找不到 orchestration/scripts/roster.py（專案檔案不完整？）')
    with _roster_cache_lock:
        if time.time() - _roster_cache['t'] > 10 or _roster_cache['v'] is None:
            _roster_cache.update(v=roster.build(live=False), t=time.time())
            _probe_usage_in_background()
        return _roster_cache['v']


def start_chat(data):
    message = text_input(data, 'message')
    if len(message) > 20000:
        raise ApiError(400, '訊息太長')
    mode = data.get('mode', 'coop')
    if mode not in ('coop', 'debate'):
        raise ApiError(400, 'mode 只能是 coop 或 debate')
    models = data.get('models')
    if not isinstance(models, list) or not all(isinstance(m, str) for m in models):
        raise ApiError(400, 'models 必須是字串陣列')
    enabled = {a.get('id'): a for a in local_agents()}
    cloud = [m for m in ('codex', 'gemini') if m in models]
    for m in cloud:
        if m in disabled_models():
            raise ApiError(400, f'{m} 已停用（⚙ 模型設定可重新啟用）')
    locals_ = []
    for m in models:
        if m.startswith('local-'):
            if m not in enabled:
                raise ApiError(400, f'本地模型 {m} 沒有啟用')
            locals_.append(enabled[m])
        elif m not in ('claude', 'codex', 'gemini'):
            raise ApiError(400, f'未知的模型 {m}')
    if not cloud and not locals_:
        raise ApiError(400, '至少選一個 Claude 以外的模型')
    # 沒安裝或確定沒登入的模型，送出前就擋下，不要等 Claude 呼叫失敗才發現
    status = accounts.check_all(skip=disabled_models())
    for family in ['claude', *cloud]:
        if not status[family]['usable']:
            raise ApiError(400, status[family]['message'])
    sid = data.get('session_id')
    if sid is not None and not (isinstance(sid, str) and re.fullmatch(r'[0-9a-fA-F-]{8,64}', sid)):
        raise ApiError(400, 'session_id 格式不對')
    try:
        chat = chat_bridge.start(HOME, message, mode, cloud, locals_, sid, settings=chat_settings())
    except BlockingIOError as e:
        raise ApiError(409, str(e)) from None
    except RuntimeError as e:
        raise ApiError(500, str(e)) from None
    return {'chat_id': chat.id, 'session_id': chat.session_id}
OLLAMA_PORT = 11434
DEFAULT_COLOR = '#f2b33d'
CODEX_FALLBACK = ['gpt-6.2-sol', 'gpt-6.2-astra', 'gpt-6.1-sol', 'gpt-6-sol', 'gpt-6-luna', 'gpt-5.6-luna']
CLAUDE_CHOICES = ['', 'fable', 'opus', 'sonnet', 'haiku',
                  'claude-fable-5-1', 'claude-opus-5-5', 'claude-sonnet-5-5', 'claude-haiku-5-5']
GEMINI_CHOICES = [f'gemini-4-{family}-{level}'
                  for family in ('neon', 'carbon', 'hydrogen')
                  for level in ('low', 'medium', 'high', 'xhigh')
                  if (family, level) != ('carbon', 'xhigh')]
WORK_WINDOW = 90       # 最後活動在這秒數內 → 視為工作中
LONG_TOOL_WINDOW = 600 # 工具呼叫尚未回傳（長指令）最多視為工作中這麼久


def now_utc():
    return dt.datetime.now(dt.timezone.utc)


def parse_ts(s):
    try:
        return dt.datetime.fromisoformat(str(s).replace('Z', '+00:00'))
    except Exception:
        return None


def age_of(ts):
    t = parse_ts(ts)
    return (now_utc() - t).total_seconds() if t else 1e9


def read_tail(path, nbytes=262144):
    with open(path, 'rb') as f:
        f.seek(0, 2); size = f.tell()
        f.seek(max(0, size - nbytes))
        data = f.read()
    lines = data.decode('utf-8', 'replace').splitlines()
    if size > nbytes:
        lines = lines[1:]
    out = []
    for l in lines:
        try: out.append(json.loads(l))
        except Exception: pass
    return out


def read_head(path, nbytes=131072):
    with open(path, 'rb') as f:
        data = f.read(nbytes)
    out = []
    for l in data.decode('utf-8', 'replace').splitlines():
        try: out.append(json.loads(l))
        except Exception: pass
    return out


_cache = {}
_cache_lock = threading.Lock()
_codex_head = None
CODEX_HEAD_BYTES = 1 << 20


def file_facts(source, path, parse, variant=None):
    """Keep one stat-keyed entry per source and let only one poll parse a miss."""
    global _codex_head
    with _cache_lock:
        previous = _cache.get(source)
        try:
            if path is not None:
                path = os.path.abspath(path)
                info = os.stat(path)
                key = (path, info.st_mtime_ns, info.st_size, info.st_ctime_ns, variant)
                if previous and previous[0] == key:
                    return previous[1]
                if source == 'codex' and previous:
                    old_path, _, old_size, _, _ = previous[0]
                    if path != old_path or info.st_size < old_size:
                        _codex_head = None
                facts = parse(path, info)
                _cache[source] = (key, facts)
                return facts
        except OSError:
            pass  # Removed between discovery and reading, or temporarily unreadable.
        _cache.pop(source, None)
        if source == 'codex':
            _codex_head = None
        return None


def recent_files(paths):
    files = []
    for path in paths:
        try:
            files.append((os.path.getmtime(path), path))
        except OSError:
            continue
    files.sort(key=lambda item: item[0], reverse=True)
    return files


def short(s, n=70):
    s = re.sub(r'[#*`>]+', '', str(s or ''))
    s = re.sub(r'\s+', ' ', s).strip()
    return s if len(s) <= n else s[:n - 1] + '…'


def base(p):
    return os.path.basename(str(p).rstrip('\\/')) if p else ''


def _strip_task_tags(text):
    return re.sub(r'<([\w:-]+)\b[^>]*>.*?</\1\s*>', ' ', str(text or ''), flags=re.S).strip()


def humanize_task(text):
    text = _strip_task_tags(text)
    filename = r'''(?:`[^`\r\n]+`|"[^"\r\n]+"|'[^'\r\n]+'|<[^>\r\n]+>|[^\s`"'<>（(，。！？、；：…]+)'''
    brief = (re.match(r'^請讀目前資料夾的\s*(' + filename + ')', text)
             or re.match(r'^Read\s+(' + filename + r')\s+and\s+follow\b', text, re.I))
    if brief:
        path = brief[1].strip('`"\'<>').rstrip('.')
        name = ntpath.splitext(ntpath.basename(path))[0].removeprefix('brief_')
        return short('讀 brief：' + name)
    if len(text) > 70:
        end = re.search(r'[。！？!?]+|\.(?=\s|$)|\r?\n|\r', text)
        if end:
            text = text[:end.end()]
    return short(text)


def humanize_project(path):
    path = str(path or '').replace('\\', '/').rstrip('/')
    parts = path.split('/')
    if [part.casefold() for part in parts[-2:]] == ['pixeloffice', 'workspace']:
        return '像素辦公室對話'
    name = parts[-1]
    scratch = re.fullmatch(r'scratch-\d{4}-(\d{2})-(\d{2})-.+', name)
    if scratch:
        return f'暫存工作區（{scratch[1]}/{scratch[2]}）'
    return name


_SHELL_TOKEN = re.compile(r"""(?:'[^']*'|"(?:[\\\x60].|[^"\\\x60])*"|[^\s'";|&<>])+|[;|&<>]|\r?\n""")
_SHELL_WRAPPERS = {
    'powershell': {'-command', '-c'}, 'pwsh': {'-command', '-c'},
    'bash': {'-lc', '-c'}, 'sh': {'-lc', '-c'}, 'cmd': {'/c', '/k'},
}


def _command_name(token):
    name, extension = ntpath.splitext(ntpath.basename(token.strip("'\"")))
    return name if extension.lower() == '.exe' else name + extension


def _shell_words(command):
    while True:
        if isinstance(command, str):
            command = re.sub(r'^(?:\s*(?://|#)[^\r\n]*)+', '', command).lstrip()
            words = _SHELL_TOKEN.findall(command)
        else:
            words = list(command)
        if words[:1] == ['&']:  # PowerShell call operator
            words = words[1:]
        end = next((i for i, word in enumerate(words) if word in (';', '|', '&', '<', '>', '\n', '\r\n')),
                   len(words))
        raw_words = words[:end]
        words = [re.sub(r"""^(['"])(.*)\1$""", r'\2', word, flags=re.S) for word in raw_words]
        if not words:
            return []
        switches = _SHELL_WRAPPERS.get(_command_name(words[0]).lower(), ())
        for index, word in enumerate(words[1:], 1):
            if word.lower() in switches and index + 1 < len(words):
                payload = words[index + 1:]
                command = payload[0] if len(payload) == 1 else payload
                if isinstance(command, str) and raw_words[index + 1].startswith('"'):
                    command = re.sub(r'[\\\x60]"', '"', command)
                break
        else:
            return words


def _command_argument(args, *, named=(), option_values=(), skip=0, ignore_case=False, slash_options=False):
    rest = iter(args)
    for word in rest:
        option, equals, value = word.partition('=')
        if ignore_case:
            option = option.lower()
        if option in named:
            return value if equals else next(rest, '')
        if slash_options and word.lower().startswith('/c:'):
            return word[3:]
        if word == '--':
            break
        if word.startswith('-') or (slash_options and re.fullmatch(r'/[a-zA-Z]+', word)):
            if option in option_values and not equals:
                next(rest, None)
            continue
        if not skip:
            return word
        skip -= 1
    for _ in range(skip):
        next(rest, None)
    return next(rest, '')


def _describe_shell(command):
    words = _shell_words(command)
    if not words:
        return ''
    command = _command_name(words[0])
    name = command.lower()
    args = words[1:]
    if (name == 'pytest' or (name in ('python', 'python3', 'py') and args[:2] == ['-m', 'unittest'])
            or (name == 'npm' and args[:1] == ['test']) or (name == 'node' and args[:1] == ['--test'])):
        return '跑測試'
    if name in ('rg', 'grep', 'select-string', 'findstr'):
        keyword = _command_argument(args, named=('-e', '--regexp', '-pattern'),
                                    option_values=('-g', '--glob', '-t', '--type', '-path', '-literalpath'),
                                    ignore_case=name == 'select-string', slash_options=name == 'findstr')
        return '搜尋：' + keyword.strip("'\"") if keyword else '搜尋'
    if name in ('get-content', 'cat', 'type', 'head', 'tail') or (name == 'sed' and args[:1] == ['-n']):
        path = _command_argument(args[1:] if name == 'sed' else args, named=('-path', '-literalpath'),
                                 option_values=('-n', '--lines', '-totalcount', '-tail', '-encoding'),
                                 skip=int(name == 'sed'), ignore_case=name == 'get-content')
        filename = ntpath.basename(path.strip("'\""))
        return '閱讀：' + filename if filename else '閱讀'
    if name == 'node' and args[:1] == ['--check']:
        return '檢查語法'
    if name == 'git':
        subcommand = _command_argument(args, option_values=('-c', '-C', '--git-dir', '--work-tree'))
        return 'git ' + subcommand if subcommand else 'git'
    if name in ('ls', 'dir', 'get-childitem'):
        return '查看資料夾'
    return '執行：' + command


def describe_codex_call(name, arg):
    tool = name.rsplit('__', 1)[-1]
    if tool == 'wait':
        return short('等待程式結束')
    if isinstance(arg, str):
        try:
            arg = json.loads(arg)
        except ValueError:
            pass
    if isinstance(arg, dict):
        arg = arg.get('cmd') or arg.get('command') or arg.get('patch') or arg.get('input') or ''
    if isinstance(arg, list) and not all(isinstance(word, str) for word in arg):
        arg = ''
    content = ' '.join(arg) if isinstance(arg, list) else str(arg or '')
    # Codex 的 JS 包裝：text(await tools.exec_command({cmd:'rg -n …'})) → 取出真正的 shell 指令
    wrapped = re.search(r'exec_command\(\s*\{\s*["\']?cmd["\']?\s*:\s*(["\'`])((?:\\.|(?!\1).)*)\1', content, re.S)
    if wrapped and 'apply_patch' not in content:
        arg = content = wrapped.group(2).replace('\\"', '"').replace("\\'", "'")
    if tool == 'apply_patch' or 'apply_patch' in content or '*** Begin Patch' in content:
        patch_text = content
        if re.search(r'(?<!\\)\\n\*\*\* (?:Update|Add|Delete) File:', content):
            patch_text = re.sub(r'(?<!\\)(?:\\r)?\\n', '\n', content)
        paths = re.findall(r'^\s*\*\*\* (?:Update|Add|Delete) File:[ \t]*(.+)$', patch_text, re.M)
        files = [ntpath.basename(path.strip().strip("'\"")) for path in paths]
        detail = '修改檔案'
        if files:
            detail += '：' + '、'.join(files[:2])
        if len(files) > 2:
            detail += f' 等 {len(files)} 個'
    else:
        detail = _describe_shell(arg if isinstance(arg, (str, list)) else '') or f'執行：{tool}'
    return short(detail)


# ───────────────────────── Claude ─────────────────────────
TOOL_ZH = {
    'Bash': '執行指令', 'PowerShell': '執行指令', 'Read': '閱讀檔案', 'Edit': '修改檔案', 'Write': '撰寫檔案',
    'Grep': '搜尋程式碼', 'Glob': '找檔案', 'Agent': '派出子代理', 'WebSearch': '上網搜尋', 'WebFetch': '讀取網頁',
    'Skill': '載入技能', 'ToolSearch': '找工具', 'Artifact': '發布頁面', 'NotebookEdit': '編輯筆記本',
}


def describe_claude_tool(name, inp):
    inp = inp or {}
    if name in ('Bash', 'PowerShell') and not inp.get('description') and inp.get('command'):
        detail = short(_describe_shell(inp['command']), 60)
        if detail:
            return detail, ''
    label = TOOL_ZH.get(name)
    if not label:
        if name.startswith('mcp__'):
            label = '使用 ' + name.split('__')[-1]
        else:
            label = name
    arg = (inp.get('description') or inp.get('file_path') or inp.get('pattern') or inp.get('query')
           or inp.get('url') or inp.get('skill') or inp.get('command') or inp.get('prompt') or '')
    if inp.get('file_path'):
        arg = base(inp['file_path'])
    if name == 'Skill' and inp.get('skill'):
        sk = inp['skill']
        if 'codex' in sk: label = '呼叫 Codex'
        elif 'gemini' in sk: label = '呼叫 Gemini'
    return label, short(arg, 60)


def claude_state():
    files = recent_files(glob.glob(os.path.join(HOME, '.claude', 'projects', '*', '*.jsonl')))
    now = time.time()
    active = sum(now - mtime < WORK_WINDOW for mtime, _ in files[:6])
    st = {'id': 'claude', 'name': 'Claude', 'model': '', 'state': 'offline', 'task': '', 'task_full': '', 'detail': '',
          'updated': None, 'sessions': active, 'tokens': None}
    result = file_facts('claude', files[0][1] if files else None, parse_claude)
    if result is None:
        return st
    facts, event, detail, tool = result
    st.update(facts)
    if active > 1:
        st['name'] = f"Claude · {st['project']}"
    age = age_of(st['updated'])
    if event == 'tool' and age < LONG_TOOL_WINDOW:
        st.update(state='working', detail=detail, tool=tool)
    elif event == 'thinking' and age < WORK_WINDOW:
        st.update(state='thinking', detail=detail)
    elif event == 'reply' and age < WORK_WINDOW:
        st.update(state='working', detail='回覆中：' + detail)
    elif event in ('reply', 'end_turn', 'turn_end') and age < 60:
        st.update(state='done', detail=detail if event == 'turn_end' else '回覆完成：' + detail)
    else:
        st.update(state='idle', detail='休息中')
    return st


def parse_claude(best, _info):
    tail = read_tail(best)
    entries = [e for e in tail if e.get('type') in ('assistant', 'user', 'system') and not e.get('isSidechain')]
    if not entries:
        return None
    last = entries[-1]
    st = {'updated': last.get('timestamp'), 'project': humanize_project(last.get('cwd') or ''), 'task': ''}
    # 模型與 token
    for e in reversed(entries):
        if e.get('type') == 'assistant':
            m = e.get('message') or {}
            st['model'] = m.get('model') or e.get('requestedModel') or ''
            u = m.get('usage') or {}
            if u:
                st['tokens'] = (u.get('input_tokens', 0) + u.get('cache_read_input_tokens', 0)
                                + u.get('cache_creation_input_tokens', 0) + u.get('output_tokens', 0))
            break
    # 任務：此對話最近一則使用者文字訊息
    for e in reversed(tail if any(x.get('type') == 'user' and isinstance((x.get('message') or {}).get('content'), str) for x in tail) else read_tail(best, 4 << 20)):
        if e.get('type') == 'user' and not e.get('isSidechain') and not e.get('isMeta'):
            c = (e.get('message') or {}).get('content')
            if isinstance(c, str):
                txt = c
            elif isinstance(c, list):
                txt = ' '.join(b.get('text', '') for b in c if isinstance(b, dict) and b.get('type') == 'text')
            else:
                txt = ''
            task = humanize_task(txt)
            if task and not task.startswith('<'):
                st.update(task=task, task_full=txt[:500])
                break
    if not st['task']:
        st['task'] = humanize_task('專案 ' + st['project'])
    if last.get('type') == 'system' and last.get('subtype') in ('stop_hook_summary', 'turn_duration'):
        return st, 'turn_end', '完成這一輪，等你下指令', None
    if last.get('type') == 'assistant':
        message = last.get('message') or {}
        blocks = [b for b in (message.get('content') or []) if isinstance(b, dict)]
        tools = [b for b in blocks if b.get('type') == 'tool_use']
        if tools:
            tool = tools[-1].get('name')
            label, arg = describe_claude_tool(tool or '', tools[-1].get('input'))
            return st, 'tool', f'{label}：{arg}' if arg else label, tool
        if any(b.get('type') == 'thinking' for b in blocks):
            return st, 'thinking', '思考中…', None
        txt = ' '.join(b.get('text', '') for b in blocks if b.get('type') == 'text')
        event = 'end_turn' if message.get('stop_reason') == 'end_turn' else 'reply'
        return st, event, short(txt, 50), None
    if last.get('type') == 'user':
        return st, 'thinking', '讀取結果、想下一步…', None
    return st, None, '', None


# ───────────────────────── Codex ─────────────────────────
def codex_state():
    st = {'id': 'codex', 'name': 'Codex', 'model': '', 'state': 'offline', 'task': '', 'task_full': '', 'detail': '',
          'updated': None, 'sessions': 0, 'tokens': None}
    root = os.path.join(HOME, '.codex', 'sessions')
    files = []
    for back in range(0, 3):
        d = dt.date.today() - dt.timedelta(days=back)
        files += glob.glob(os.path.join(root, f'{d:%Y}', f'{d:%m}', f'{d:%d}', 'rollout-*.jsonl'))
    if not files:
        files = glob.glob(os.path.join(root, '*', '*', '*', 'rollout-*.jsonl'))
    files = recent_files(files)
    now = time.time()
    st['sessions'] = sum(now - mtime < WORK_WINDOW for mtime, _ in files[:8])
    result = file_facts('codex', files[0][1] if files else None, parse_codex)
    if result is None:
        return st
    facts, phase, activity, detail, terminal_at = result
    st.update(facts)
    if phase == 'running' and age_of(st['updated']) < LONG_TOOL_WINDOW:
        st.update(state=activity, detail=detail or '開工中…')
    elif phase in ('done', 'aborted') and age_of(terminal_at) < 60:
        st.update(state='done' if phase == 'done' else 'idle', detail=detail)
        if phase == 'done':
            st['completion'] = 'explicit'   # CL-R5-1：只有 task_complete／turn_complete 才算明確完成
    else:
        st.update(state='idle', detail='休息中')
    return st


def codex_context(entries, facts):
    for x in entries:
        p = x.get('payload') or {}
        if x.get('type') == 'turn_context' and p.get('model'):
            facts['model'] = p['model']
        if x.get('type') == 'turn_context' and p.get('cwd'):
            facts['project'] = humanize_project(p['cwd'])
        if x.get('type') == 'event_msg' and p.get('type') == 'thread_settings_applied':
            facts['model'] = (p.get('thread_settings') or {}).get('model') or facts['model']


def codex_head_facts(path, info):
    # Called under _cache_lock. Only a full, stable prefix can be reused after an append.
    global _codex_head
    key = None
    if info.st_size >= CODEX_HEAD_BYTES:
        with open(path, 'rb') as stream:
            fingerprint = sha256(stream.read(4096)).digest()
        key = (path, info.st_ctime, fingerprint)
        if _codex_head is not None and _codex_head[0] == key:
            return _codex_head[1]
    head = read_head(path, CODEX_HEAD_BYTES)
    st = {'model': '', 'task': ''}
    codex_context(head, st)
    # 任務：第一則真正的使用者訊息
    for x in head:
        p = x.get('payload') or {}
        if x.get('type') == 'response_item' and p.get('type') == 'message' and p.get('role') == 'user':
            txt = '\n'.join(c.get('text', '') for c in p.get('content', []) if isinstance(c, dict))
            request = _strip_task_tags(txt)
            mr = re.search(r'My request[^:\n]*:\s*([\s\S]+)', request)
            if mr:
                request = mr.group(1)
            m = re.search(r'^#\s*(Görev|Task|任務)[:：]?\s*(.+)$', request, re.M)
            body = '\n'.join(l for l in request.splitlines() if l.strip() and not l.lstrip().startswith('#'))
            cand = m.group(2) if m else (body or request)
            task = humanize_task(cand)
            if task and not task.startswith('<'):
                if not re.search('[\ud800-\udfff�]', cand):  # 紀錄檔本身編碼壞掉
                    st.update(task=task, task_full=txt[:500])
                break
    _codex_head = (key, st) if key is not None else None
    return st


def parse_codex(path, info):
    tail = read_tail(path)
    if not tail:
        return None
    st = dict(codex_head_facts(path, info), updated=tail[-1].get('timestamp'), tokens=None)
    codex_context(tail, st)
    if not st['task']:
        st['task'] = humanize_task('工作階段 ' + (st.get('project') or base(path)))
    phase, detail, state = None, '', 'working'
    terminal_at = None
    for x in tail:
        p = x.get('payload') or {}
        t, pt = x.get('type'), p.get('type')
        if t == 'event_msg':
            if pt == 'task_started':
                phase, detail, state = 'running', '', 'working'
            elif pt in ('task_complete', 'turn_complete', 'turn_aborted'):
                terminal_at = x.get('timestamp') or st['updated']
                if pt == 'turn_aborted':
                    phase, detail = 'aborted', '已中止'
                else:
                    summary = short(p.get('last_agent_message'), 50)
                    if summary:
                        detail = '完成：' + summary
                    elif phase != 'done':
                        detail = '完成任務'
                    phase = 'done'
        if t == 'event_msg' and pt == 'token_count':
            tu = ((p.get('info') or {}).get('total_token_usage') or {})
            st['tokens'] = tu.get('total_tokens', st['tokens'])
        if t == 'response_item' and phase not in ('done', 'aborted'):
            if pt in ('function_call', 'custom_tool_call', 'local_shell_call'):
                phase = 'running'
                arg = p.get('arguments') or p.get('input') or p.get('action') or ''
                name = p.get('name') or 'shell'
                detail = describe_codex_call(name, arg)
                state = 'working'
            elif pt == 'reasoning':
                phase = 'running'
                s = ' '.join(i.get('text', '') for i in (p.get('summary') or []))
                detail = ('思考：' + short(s, 55)) if s else '思考中…'; state = 'thinking'
            elif pt == 'message' and p.get('role') == 'assistant':
                phase = 'running'
                txt = ' '.join(c.get('text', '') for c in p.get('content', []) if isinstance(c, dict))
                detail = '回報：' + short(txt, 55); state = 'working'
    return st, phase, state, detail, terminal_at


# ───────────────────────── Gemini ─────────────────────────
def gemini_state(ledger):
    st = {'id': 'gemini', 'name': 'Gemini', 'model': '', 'state': 'offline', 'task': '', 'task_full': '', 'detail': '',
          'updated': None, 'sessions': 0, 'tokens': None}
    root = os.path.join(HOME, '.gemini', 'antigravity-cli')
    log = os.path.join(root, 'cli.log')
    for r in reversed(ledger):
        if r.get('family') == 'gemini':
            st['model'] = r.get('model', ''); st['tokens'] = (r.get('tokens_in') or 0) + (r.get('tokens_out') or 0)
            break
    log_facts = file_facts('gemini_log', log, parse_gemini_log)
    if log_facts is None:
        return st
    mt, last_line, real_work = log_facts
    # 辦公室自己每分鐘跑 `agy usage` 讀額度也會寫 cli.log；只有日誌裡出現真的對話請求才算 Gemini 在工作
    if not real_work:
        mt = 0
    st['updated'] = dt.datetime.fromtimestamp(mt, dt.timezone.utc).isoformat() if mt else None
    meta = os.path.join(root, 'cache', 'conversation_metadata.json')
    st.update(file_facts('gemini_meta', meta, parse_gemini_meta) or {})
    # 對話資料庫 / 日誌的最新寫入時間 → 是否正在工作
    dbs = recent_files(glob.glob(os.path.join(root, 'conversations', '*.db*')))
    newest = max(mt, dbs[0][0]) if dbs else mt
    if dbs and not st['updated']:
        st['updated'] = dt.datetime.fromtimestamp(dbs[0][0], dt.timezone.utc).isoformat()
    age = time.time() - newest
    if age < 25:
        st['state'] = 'working'
        if 'streamGenerateContent' in last_line: st['detail'] = '生成回答中…'
        elif 'SEND_USER' in last_line: st['detail'] = '接到新任務，準備中'
        else: st['detail'] = '工作中…'
        st['sessions'] = 1
    elif age < 70:
        st['state'] = 'done'; st['detail'] = '交出結果'
    else:
        st['state'] = 'idle'; st['detail'] = '休息中'
    return st


# 只有真的對話才會出現（`agy usage` 也會有 loadCodeAssist，所以不能算）
GEMINI_WORK_MARKERS = ('streamGenerateContent', 'SEND_USER')


def parse_gemini_log(path, info):
    # 每次執行 agy 都會重寫 cli.log（約十幾 KB）
    with open(path, 'rb') as fh:
        fh.seek(0, 2)
        fh.seek(max(0, fh.tell() - 65536))
        text = fh.read().decode('utf-8', 'replace').strip()
    lines = text.splitlines()
    real_work = any(k in text for k in GEMINI_WORK_MARKERS)
    return info.st_mtime, lines[-1] if lines else '', real_work


def parse_gemini_meta(path, _info):
    try:
        with open(path, encoding='utf-8') as f:
            meta = json.load(f)
        convs = [c.get('summary') or {} for c in (meta.get('conversations') or {}).values()]
        if convs:
            latest = max(convs, key=lambda s: s.get('UpdatedAt') or '')
            task = str(latest.get('Title') or latest.get('Preview') or '')
            return {'task': humanize_task(task), 'task_full': task[:500], 'steps': latest.get('NumSteps')}
    except (AttributeError, ValueError, TypeError):
        pass
    return {}


def read_ledger(n=40):
    p = os.path.join(HOME, '.claude', 'orchestration', 'ledger.jsonl')
    rows = file_facts('ledger', p, lambda path, _: parse_ledger(path, n), variant=n)
    return list(rows) if rows is not None else []


def parse_ledger(path, n):
    blocks = []
    with open(path, 'rb') as f:
        position = f.seek(0, os.SEEK_END)
        breaks = 0
        while position and (n <= 0 or breaks <= n):
            size = min(16 * 1024, position)
            position -= size
            f.seek(position)
            block = f.read(size)
            if n > 0:
                breaks += block.count(b'\n') + block.count(b'\r') - block.count(b'\r\n')
                if blocks and block.endswith(b'\r') and blocks[-1].startswith(b'\n'):
                    breaks -= 1
            blocks.append(block)
    # Match text mode's universal newlines, including a CRLF split across two blocks.
    data = b''.join(reversed(blocks)).replace(b'\r\n', b'\n').replace(b'\r', b'\n')
    lines = data.split(b'\n')
    if lines[-1] == b'':
        lines.pop()
    out = []
    for line in lines[-n:]:
        try: out.append(json.loads(line.decode('utf-8')))
        except Exception: pass
    return out


def cloud_snapshot():
    ledger = read_ledger()
    agents = []
    off = disabled_models()
    for agent_id, name, fn in (('claude', 'Claude', claude_state), ('codex', 'Codex', codex_state),
                               ('gemini', 'Gemini', lambda: gemini_state(ledger))):
        if agent_id in off:   # 停用：完全不讀它的檔案
            agents.append({'id': agent_id, 'name': name, 'kind': 'cloud', 'disabled': True, 'state': 'offline',
                           'model': '', 'task': '', 'task_full': '', 'detail': '已停用（⚙ 可重新啟用）',
                           'updated': None, 'sessions': 0, 'tokens': None})
            continue
        try:
            agent = fn()
        except Exception as e:  # 單一來源壞掉不影響其他
            agent = {'id': agent_id, 'name': name, 'state': 'error', 'task_full': '', 'detail': f'讀取失敗：{e}'}
        agents.append(dict(agent, kind='cloud'))
    hist = [{'ts': r.get('ts'), 'family': r.get('family'), 'model': r.get('model'), 'mode': r.get('mode'),
             'lane': r.get('lane'), 'status': r.get('status'), 'seconds': r.get('seconds')} for r in ledger[-15:]]
    return {'now': now_utc().isoformat(), 'agents': agents, 'ledger': hist}


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


office_lock = threading.Lock()
local_tasks = {}
lifecycle_lock = threading.Lock()
last_full_poll = None
handoff_until = None
FULL_ACTIVE_WINDOW = 15
HANDOFF_WINDOW = 30
ANSWER_PREVIEW_CHARS = 4000
ANSWER_LIMIT_BYTES = 64 * 1024
ollama_lock = threading.Lock()
ollama_cache = (0, None, None)
codex_lock = threading.Lock()
codex_cache = (0, CODEX_FALLBACK)


def lifecycle_snapshot(now=None):
    with lifecycle_lock:
        if now is None:
            now = time.time()
        full_active = last_full_poll is not None and now - last_full_poll < FULL_ACTIVE_WINDOW
        handoff = handoff_until
    chat_running = chat_bridge.running()
    with office_lock:
        local_running = any(task['busy'] for task in local_tasks.values())
    return {'full_active': full_active, 'chat_running': chat_running,
            'local_running': local_running, 'handoff_until': handoff}


def ollama_get(path):
    connection = HTTPConnection('127.0.0.1', OLLAMA_PORT, timeout=1)
    try:
        connection.request('GET', path)
        with connection.getresponse() as response:
            if response.status != 200:
                return None
            data = json.loads(response.read())
            return data.get('models') if isinstance(data, dict) else None
    except (OSError, HTTPException, ValueError):
        return None
    finally:
        connection.close()


def ollama_status():
    global ollama_cache
    with ollama_lock:
        expires, tags, loaded = ollama_cache
        if time.monotonic() >= expires:
            tags = ollama_get('/api/tags')
            loaded = ollama_get('/api/ps') if isinstance(tags, list) else None
            ollama_cache = (time.monotonic() + 3, tags, loaded)
        models = []
        for item in tags if isinstance(tags, list) else []:
            name = item.get('name') or item.get('model') or ''
            family = (item.get('details') or {}).get('family') or ''
            if name and 'embed' not in name.lower() and not family.lower().startswith(('bert', 'nomic-bert')):
                models.append({'name': name, 'size': item.get('size', 0), 'family': family})
        running = {item.get('name') or item.get('model') for item in (loaded or [])}
        return {'ok': isinstance(tags, list), 'models': models}, running


def codex_choices():
    global codex_cache
    with codex_lock:
        expires, choices = codex_cache
        if time.monotonic() < expires:
            return choices
        choices = CODEX_FALLBACK
        command = shutil.which('codex')
        if command:
            env = os.environ.copy()
            if 'OFFICE_HOME' in env:
                drive, path = os.path.splitdrive(HOME)
                env.update(HOME=HOME, USERPROFILE=HOME, CODEX_HOME=str(Path(HOME) / '.codex'),
                           HOMEDRIVE=drive, HOMEPATH=path)
            try:
                result = subprocess.run([command, 'debug', 'models'], capture_output=True,
                                        encoding='utf-8', env=env,
                                        cwd=HOME if 'OFFICE_HOME' in env else HERE,
                                        timeout=5, check=True,
                                        creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
                slugs = [item['slug'] for item in json.loads(result.stdout)['models']]
                choices = list(dict.fromkeys(slug for slug in slugs if isinstance(slug, str) and slug
                                             and slug not in ('codex-auto-review', 'gpt-reserve'))) or CODEX_FALLBACK
            except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
                pass
        codex_cache = (time.monotonic() + 600, choices)
        return choices


def settings_path(agent):
    return Path(HOME) / ('.codex/config.toml' if agent == 'codex' else '.claude/settings.json')


MODEL_KEY = re.compile(r'''^[ \t]*(?P<key>model|"(?:\\.|[^"\\])*"|'[^']*')[ \t]*=[ \t]*''')


def codex_model_line(lines):
    # A line that resembles a key or section can be inside a multiline string.
    for index, line in enumerate(lines):
        body = line.rstrip('\r\n')
        match = MODEL_KEY.match(body)
        section = body.lstrip().startswith('[')
        if not match and not section:
            continue
        try:
            tomllib.loads(''.join(lines[:index]))
            if section:
                tomllib.loads(body)
        except tomllib.TOMLDecodeError:
            continue
        if section:
            break
        if match and 'model' in tomllib.loads(match['key'] + ' = 0'):
            # A '#' is a comment only after a complete TOML assignment.
            ends = [comment.start() for comment in re.finditer('#', body)] + [len(body)]
            for end in ends:
                assignment = body[:end]
                try:
                    if 'model' in tomllib.loads(assignment):
                        return index, match[0], line[len(assignment.rstrip(' \t')):]
                except tomllib.TOMLDecodeError:
                    continue
            break  # The assignment spans more than this line.
    return None


def claude_settings(raw):
    try:
        value = json.loads(raw.decode('utf-8-sig')) if raw is not None else {}
        if not isinstance(value, dict):
            raise ValueError
        return value
    except ValueError:
        raise ApiError(400, 'Claude settings.json 必須是有效的 JSON 物件') from None


def read_optional(path):
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def current_default(agent):
    raw = read_optional(settings_path(agent))
    if agent == 'claude':
        try:
            model = claude_settings(raw).get('model')
        except ApiError:
            return ''
        return model if isinstance(model, str) else ''
    try:
        model = tomllib.loads((raw or b'').decode('utf-8-sig')).get('model')
    except (UnicodeError, tomllib.TOMLDecodeError):
        return ''
    return model if isinstance(model, str) else ''


def parse_codex_settings(config, error_label):
    try:
        # A tagged literal keeps float values distinct from strings and lets NaN compare equal.
        return tomllib.loads(config, parse_float=lambda value: ('float', value))
    except tomllib.TOMLDecodeError as error:
        raise ApiError(400, f'{error_label}不是有效的 TOML：{error}') from None


def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(dir=path.parent, prefix=f'.{path.name}-office-')
    try:
        with os.fdopen(fd, 'wb') as output:
            output.write(data)
        os.replace(temp, path)
    finally:
        Path(temp).unlink(missing_ok=True)


def backup_settings(path, raw):
    stamp = dt.datetime.now()
    while True:
        backup = path.with_name(f'{path.name}.bak-office-{stamp:%Y%m%d-%H%M%S}')
        try:
            fd = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        except FileExistsError:
            stamp += dt.timedelta(seconds=1)
            continue
        with os.fdopen(fd, 'wb') as output:
            output.write(raw)
        return backup


def switch_default(data):
    agent, model = data.get('agent'), data.get('model')
    if agent not in ('codex', 'claude'):
        raise ApiError(400, '只能切換 Codex 或 Claude 的預設模型')
    if model not in (codex_choices() if agent == 'codex' else CLAUDE_CHOICES):
        raise ApiError(400, '不支援的模型')
    path = settings_path(agent)
    with office_lock:
        raw = read_optional(path)
        if agent == 'codex':
            try:
                config = (raw or b'').decode('utf-8-sig')
            except UnicodeError:
                raise ApiError(400, 'Codex config.toml 必須使用 UTF-8') from None
            original = parse_codex_settings(config, '原始 Codex config.toml')
            lines = list(io.StringIO(config, newline=''))
            value = json.dumps(model, ensure_ascii=False)
            if 'model' in original:
                location = codex_model_line(lines)
                if location is None:
                    raise ApiError(400, '無法安全定位頂層 model（多行值或非單行設定）')
                index, prefix, suffix = location
                lines[index] = prefix + value + suffix
            else:
                newline = re.search(r'\r\n|\n|\r', config)
                ending = newline[0] if newline else '\n'
                lines.insert(0, f'model = {value}{ending}')
            candidate = ''.join(lines)
            updated = parse_codex_settings(candidate, '候選 Codex config.toml')
            if updated.pop('model', None) != model:
                raise ApiError(400, '候選 Codex config.toml 的頂層 model 不符合所選模型')
            original.pop('model', None)
            if original != updated:
                raise ApiError(400, '切換模型會改變其他 Codex 設定')
            encoding = 'utf-8-sig' if (raw or b'').startswith(b'\xef\xbb\xbf') else 'utf-8'
            content = candidate.encode(encoding)
        else:
            config = claude_settings(raw)
            if model:
                config['model'] = model
            else:
                config.pop('model', None)
            content = (json.dumps(config, indent=2, ensure_ascii=False) + '\n').encode('utf-8')
        backup = backup_settings(path, raw) if raw is not None else None
        atomic_write(path, content)
        backups = [item for item in path.parent.glob(f'{path.name}.bak-office-*')
                   if re.fullmatch(r'\d{8}-\d{6}', item.name.rsplit('.bak-office-', 1)[-1])]
        for old in sorted(backups, key=lambda item: (item.stat().st_mtime_ns, item.name), reverse=True)[5:]:
            old.unlink()
    with _roster_cache_lock:   # 卡片上的「預設模型」要馬上更新
        _roster_cache['t'] = 0.0
    return {'ok': True, 'current': model, 'backup': str(backup) if backup else None}


def disabled_models():
    """使用者停用的雲端模型（office_config.json 的 disabled_models）：不讀它、不讓對話框派工作給它。"""
    v = office_config().get('disabled_models') or []
    return {m for m in v if m in ('codex', 'gemini')} if isinstance(v, list) else set()


def set_disabled(data):
    model, off = data.get('model'), data.get('disabled')
    if model not in ('codex', 'gemini') or not isinstance(off, bool):
        raise ApiError(400, 'model 只能是 codex / gemini，disabled 必須是 true / false')
    with office_lock:
        raw = read_optional(OFFICE_CONFIG)
        try:
            config = json.loads(raw.decode('utf-8-sig')) if raw else {}
        except ValueError as e:
            raise ApiError(500, f'office_config.json 格式錯誤：{e}') from e
        current = set(config.get('disabled_models') or [])
        current = current | {model} if off else current - {model}
        config['disabled_models'] = sorted(current)
        atomic_write(OFFICE_CONFIG, (json.dumps(config, indent=2, ensure_ascii=False) + '\n').encode('utf-8'))
    accounts.clear_cache()
    with _roster_cache_lock:
        _roster_cache['t'] = 0.0
    return {'ok': True, 'disabled_models': config['disabled_models']}


def office_config():
    """整份 office_config.json（沒有檔案 → 空設定）。格式見 config/office_config.example.json。"""
    raw = read_optional(OFFICE_CONFIG)
    if raw is None:
        return {}
    try:
        cfg = json.loads(raw.decode('utf-8-sig'))
        if not isinstance(cfg, dict):
            raise ValueError
        return cfg
    except (ValueError, UnicodeError):
        raise ApiError(500, '無法讀取 office_config.json（不是有效的 JSON 物件）') from None


def local_agents():
    agents = office_config().get('local_agents', [])
    if not isinstance(agents, list):
        raise ApiError(500, '無法讀取 office_config.json（local_agents 必須是陣列）')
    return agents


def chat_settings():
    """對話框要用的模型與工作資料夾。空字串 = 讓各 CLI 用自己的預設。"""
    try:
        cfg = office_config()
    except ApiError:
        cfg = {}
    models = cfg.get('models') if isinstance(cfg.get('models'), dict) else {}
    codex = '' if 'codex' in disabled_models() else (models.get('codex') or current_default('codex'))
    gemini = models.get('gemini') or ''
    workspace = cfg.get('workspace') or ''
    return {'codex_model': codex if isinstance(codex, str) else '',
            'gemini_model': gemini if isinstance(gemini, str) else '',
            'workspace': os.path.expanduser(workspace) if isinstance(workspace, str) else ''}


def save_local_agents(agents):
    cfg = {}
    try:
        cfg = office_config()
    except ApiError:
        pass
    cfg['local_agents'] = agents
    atomic_write(OFFICE_CONFIG, (json.dumps(cfg, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))


def text_input(data, key):
    value = data.get(key)
    if not isinstance(value, str) or not value.strip() or re.search(r'[\ud800-\udfff]', value):
        raise ApiError(400, f'{key} 必須是非空白文字')
    return value.strip()


def stop_task(agent_id):
    task = local_tasks.get(agent_id)
    if not task or not task['busy']:
        return
    task.update(busy=False, state='idle', updated=now_utc().isoformat())
    task['cancel'].set()
    # Shut down the socket to unblock a worker waiting for a chunk or response headers.
    # The worker owns the response and closes it as it unwinds.
    if task['socket'] is not None:
        try:
            task['socket'].shutdown(SHUT_RDWR)
        except OSError:
            pass


def change_local(action, data):
    if action != 'remove':
        model = text_input(data, 'model')
        ollama, _ = ollama_status()
        if not ollama['ok']:
            raise ApiError(503, '找不到 Ollama（127.0.0.1:11434），請先開啟 Ollama')
        if model not in {item['name'] for item in ollama['models']}:
            raise ApiError(400, '請選擇已安裝的 Ollama 聊天模型')
    with office_lock:
        agents = local_agents()
        if action == 'add':
            if len(agents) >= 3:
                raise ApiError(400, '最多可新增 3 位本地同事')
            name = text_input(data, 'name')
            color = data.get('color', DEFAULT_COLOR)
            if len(name) > 12 or not isinstance(color, str) or not re.fullmatch(r'#[0-9a-fA-F]{6}', color):
                raise ApiError(400, '名稱限 12 個字元，顏色須為 #RRGGBB')
            used = {item['id'] for item in agents}
            agent_id = next(f'local-{n}' for n in range(1, 4) if f'local-{n}' not in used)
            agents.append({'id': agent_id, 'name': name, 'model': model, 'color': color.lower()})
        else:
            agent_id = text_input(data, 'id')
            agent = next((item for item in agents if item['id'] == agent_id), None)
            if agent is None:
                raise ApiError(404, '找不到本地同事')
            if action == 'remove':
                stop_task(agent_id)
                agents.remove(agent)
            else:
                if local_tasks.get(agent_id, {}).get('busy'):
                    raise ApiError(409, '請先停止目前的任務')
                agent['model'] = model
        save_local_agents(agents)
        if action != 'add':
            local_tasks.pop(agent_id, None)
        return {'ok': True, 'local_agents': agents}


class ChatText:
    """Separate visible text from legacy <think> tags, including split tags."""
    def __init__(self):
        self.thinking = False
        self.pending = ''

    def feed(self, content, done):
        text = self.pending + content
        self.pending = ''
        visible = []
        thinking = self.thinking
        while text:
            tag = '</think>' if self.thinking else '<think>'
            head, marker, rest = text.partition(tag)
            if not marker and not done:
                start = head.rfind('<')
                if start >= 0 and tag.startswith(head[start:]):
                    self.pending = head[start:]
                    head = head[:start]
            if not self.thinking:
                visible.append(head)
            if marker:
                self.thinking = not self.thinking
                thinking = thinking or self.thinking
            text = rest
        return ''.join(visible), thinking


class ChatReader(io.RawIOBase):
    """Let HTTPResponse parse the HTTP stream while reads remain interruptible."""
    def __init__(self, socket, cancel):
        self.socket = socket
        self.cancel = cancel
        self.source = socket.makefile('rb', buffering=0)

    def readable(self):
        return True

    def readinto(self, buffer):
        deadline = time.monotonic() + self.socket.gettimeout()
        while not self.cancel.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError('等待 Ollama 回應逾時')
            readable, _, _ = select([self.socket], [], [], min(remaining, 0.2))
            if readable and not self.cancel.is_set():
                return self.source.readinto(buffer)
        return 0

    def close(self):
        self.source.close()
        super().close()


class ChatSocket:
    def __init__(self, socket, cancel):
        self.socket = socket
        self.cancel = cancel

    def makefile(self, mode):
        return io.BufferedReader(ChatReader(self.socket, self.cancel))


def run_local_task(agent_id, model, prompt, task):
    connection = HTTPConnection('127.0.0.1', OLLAMA_PORT, timeout=120)
    connection.response_class = lambda socket, **options: HTTPResponse(ChatSocket(socket, task['cancel']), **options)
    parser = ChatText()
    try:
        payload = {'model': model, 'stream': True, 'keep_alive': '10m',
                   'messages': [{'role': 'user', 'content': prompt}]}
        connection.connect()
        with office_lock:
            if not task['busy']:
                return
            task['socket'] = connection.sock
        connection.request('POST', '/api/chat', json.dumps(payload).encode('utf-8'),
                           {'Content-Type': 'application/json'})
        with connection.getresponse() as response:
            if response.status != 200:
                raw = response.read(8192)
                try:
                    error = json.loads(raw).get('error')
                except (ValueError, AttributeError):
                    error = None
                raise RuntimeError(error or f'Ollama HTTP {response.status}')
            for line in response:
                if not line.strip():
                    continue
                chunk = json.loads(line)
                if 'error' in chunk:
                    raise RuntimeError(str(chunk['error']))
                message = chunk.get('message') or {}
                done = chunk.get('done') is True
                visible, thinking = parser.feed(message.get('content') or '', done)
                with office_lock:
                    if not task['busy']:
                        return
                    if visible:
                        if not task['answer_capped']:
                            encoded = visible.encode('utf-8', errors='replace')
                            remaining = ANSWER_LIMIT_BYTES - len(task['answer_bytes'])
                            if len(encoded) > remaining:
                                task['answer_capped'] = True
                                # Keep a whole UTF-8 prefix even when a character crosses the limit.
                                encoded = encoded[:remaining].decode('utf-8', errors='ignore').encode('utf-8')
                            task['answer_bytes'].extend(encoded)
                            preview_left = ANSWER_PREVIEW_CHARS - len(task['answer'])
                            if preview_left:
                                task['answer'] += encoded.decode('utf-8')[:preview_left]
                        task['tail'] = (task['tail'] + visible)[-60:]
                        task.update(state='working', detail=task['tail'])
                    elif task['state'] == 'thinking' and (thinking or message.get('thinking')):
                        task['detail'] = '思考中…'
                    task['updated'] = now_utc().isoformat()
                    if done:
                        task.update(busy=False, state='done', tokens=chunk.get('eval_count'),
                                    detail='完成：' + task['answer'][:50], finished=time.monotonic())
                        return
            raise RuntimeError('Ollama 串流提前結束')
    except (OSError, HTTPException, RuntimeError, ValueError, TypeError, AttributeError) as error:
        with office_lock:
            if task['busy']:
                task.update(busy=False, state='error', detail=str(error)[:400], updated=now_utc().isoformat())
    finally:
        connection.close()
        with office_lock:
            task['socket'] = None


def local_task_action(agent_id, action, data):
    task_id = data.get('task_id')
    if action == 'stop' and (not isinstance(task_id, str) or not task_id.strip()):
        raise ApiError(400, 'task_id 必須是非空白文字')
    with office_lock:
        agent = next((item for item in local_agents() if item['id'] == agent_id), None)
        if agent is None:
            raise ApiError(404, '找不到本地同事')
        if action == 'stop':
            if task_id != local_tasks.get(agent_id, {}).get('task_id'):
                raise ApiError(409, '任務已更換')
            stop_task(agent_id)
        else:
            previous = local_tasks.get(agent_id)
            if previous and previous['busy']:
                raise ApiError(409, '這位同事正在工作')
            prompt = text_input(data, 'prompt')
            task = {'busy': True, 'state': 'thinking', 'detail': '讀題中…',
                    'task': humanize_task(prompt), 'task_full': data['prompt'][:500],
                    'updated': now_utc().isoformat(), 'answer': '', 'tail': '', 'tokens': None, 'socket': None,
                    'task_id': uuid.uuid4().hex, 'answer_bytes': bytearray(), 'answer_capped': False,
                    'cancel': threading.Event()}
            try:
                threading.Thread(target=run_local_task, args=(agent_id, agent['model'], prompt, task), daemon=True).start()
            except RuntimeError as error:
                raise ApiError(500, '無法啟動本地任務') from error
            local_tasks[agent_id] = task
    return {'ok': True}


def local_answer(agent_id, task_ids):
    with office_lock:
        task = local_tasks.get(agent_id)
        if task is None or task_ids != [task['task_id']]:
            raise ApiError(404, '找不到這個任務的回答')
        return bytes(task['answer_bytes'])


def snapshot():
    cloud = cloud_snapshot()
    with office_lock:
        if not local_agents():
            return cloud
    ollama, loaded = ollama_status()
    with office_lock:
        agents = []
        for agent in local_agents():
            task = local_tasks.get(agent['id'], {})
            active = (task.get('busy') or task.get('state') == 'error'
                      or time.monotonic() - task.get('finished', -60) < 60)
            state = task['state'] if active else 'idle' if ollama['ok'] else 'offline'
            if active:
                detail = task['detail']
            elif state == 'offline':
                detail = '找不到 Ollama'
            else:
                detail = '模型已載入，待命中' if agent['model'] in loaded else '休息中'
            answer = task.get('answer', '')
            agents.append(dict(agent, kind='local', state=state, detail=detail, task=task.get('task', ''),
                               completion='explicit' if state == 'done' else None,  # 只有 Ollama done:true 才會是 done
                               task_full=task.get('task_full', ''), updated=task.get('updated'),
                               tokens=task.get('tokens'), answer=answer, task_id=task.get('task_id', ''),
                               answer_more=len(task.get('answer_bytes', b'')) > len(answer.encode('utf-8')),
                               answer_capped=task.get('answer_capped', False)))
    return dict(cloud, now=now_utc().isoformat(), agents=cloud['agents'] + agents)


def models_snapshot():
    ollama, _ = ollama_status()
    off = disabled_models()
    codex = ({'current': '', 'choices': [], 'disabled': True} if 'codex' in off
             else {'current': current_default('codex'), 'choices': codex_choices()})
    gemini = next(agent for agent in cloud_snapshot()['agents'] if agent['id'] == 'gemini')
    with office_lock:
        return {'ollama': ollama, 'local_agents': local_agents(),
                'codex': codex,
                'claude': {'current': current_default('claude'), 'choices': CLAUDE_CHOICES},
                'gemini': {'current': gemini.get('model', ''), 'choices': GEMINI_CHOICES, 'readonly': True}}


class H(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype, *, filename=None):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Cache-Control', 'no-store')
        self.send_header('Content-Length', str(len(body)))
        if filename is not None:
            self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
        self.end_headers()
        self.wfile.write(body)

    def _json(self, code, data):
        return self._send(code, json.dumps(data, ensure_ascii=False).encode('utf-8', errors='backslashreplace'),
                          'application/json; charset=utf-8')

    def _guard(self, *, check_origin=False):
        hosts = self.headers.get_all('Host', [])
        port = self.server.server_port
        if len(hosts) != 1 or hosts[0].lower() not in (f'127.0.0.1:{port}', f'localhost:{port}'):
            raise ApiError(403, '不允許的 Host')
        origins = self.headers.get_all('Origin', [])
        if (self.command == 'POST' or check_origin) and origins:
            try:
                origin = urlsplit(origins[0])
            except ValueError:
                raise ApiError(403, '不允許的 Origin') from None
            if len(origins) != 1 or origin.scheme != 'http' or origin.netloc.lower() != hosts[0].lower() or (
                    origin.path or origin.query or origin.fragment):
                raise ApiError(403, '不允許的 Origin')

    def _body(self):
        lengths = self.headers.get_all('Content-Length', [])
        if self.headers.get('Transfer-Encoding') or len(lengths) != 1 or not re.fullmatch(r'[0-9]{1,20}', lengths[0]):
            raise ApiError(400, '需要有效的 Content-Length')
        length = int(lengths[0])
        if length > 64 * 1024:
            raise ApiError(413, '請求內容最多 64 KB')
        try:
            data = json.loads(self.rfile.read(length).decode('utf-8'))
            if isinstance(data, dict):
                return data
        except (ValueError, RecursionError):
            pass
        raise ApiError(400, '請提供 UTF-8 JSON 物件')

    def do_GET(self):
        global last_full_poll
        try:
            path, _, query = self.path.partition('?')
            self._guard(check_origin=path == '/api/lifecycle')
            if path == '/api/state':
                if parse_qs(query, keep_blank_values=True).get('view') == ['full']:
                    with lifecycle_lock:
                        last_full_poll = time.time()
                return self._json(200, snapshot())
            if path == '/api/lifecycle':
                return self._json(200, lifecycle_snapshot())
            download = re.fullmatch(r'/api/local/(local-[0-9]+)/answer', path)
            if download:
                agent_id = download.group(1)
                body = local_answer(agent_id, parse_qs(query, keep_blank_values=True).get('task'))
                return self._send(200, body, 'text/plain; charset=utf-8', filename=f'{agent_id}-answer.txt')
            if path == '/api/models':
                return self._json(200, models_snapshot())
            if path == '/api/roster':
                return self._json(200, roster_snapshot())
            if path == '/api/health':
                return self._json(200, health())
            if path == '/api/accounts':
                refresh = parse_qs(urlsplit(self.path).query).get('refresh') == ['1']
                return self._json(200, accounts.check_all(force=refresh, skip=disabled_models()))
            chat_poll = re.fullmatch(r'/api/chat/([0-9a-f]{12})', path)
            if chat_poll:
                q = parse_qs(urlsplit(self.path).query)
                try:
                    since = int((q.get('since') or ['0'])[0])
                except ValueError:
                    since = 0
                res = chat_bridge.poll(chat_poll.group(1), since)
                if res is None:
                    raise ApiError(404, '找不到這個對話')
                return self._json(200, res)
            if path in ('/', '/index.html'):
                return self._send(200, (Path(HERE) / 'pixel_office.html').read_bytes(), 'text/html; charset=utf-8')
            self._json(404, {'error': '找不到頁面'})
        except ApiError as error:
            self._json(error.status, {'error': str(error)})
        except OSError:
            self._json(500, {'error': '無法讀取本機資料'})

    def do_POST(self):
        global handoff_until
        try:
            self._guard()
            data = self._body()
            path = self.path.partition('?')[0]
            agent_action = re.fullmatch(r'/api/local/(local-\d+)/(task|stop)', path)
            chat_stop = re.fullmatch(r'/api/chat/([0-9a-f]{12})/stop', path)
            if path == '/api/open-full':
                import webbrowser
                if not webbrowser.open(f'http://127.0.0.1:{self.server.server_port}/'):
                    raise ApiError(500, '無法開啟完整頁')
                with lifecycle_lock:
                    handoff_until = time.time() + HANDOFF_WINDOW
                result = {'ok': True}
            elif path == '/api/chat':
                result = start_chat(data)
            elif path == '/api/chat/open-cli':
                sid = data.get('session_id')
                if sid is not None and not (isinstance(sid, str) and re.fullmatch(
                        r'[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}', sid)):
                    raise ApiError(400, 'session_id 格式不對')
                try:
                    result = {'ok': chat_bridge.open_in_cli(HOME, sid, settings=chat_settings())}
                except BlockingIOError as e:
                    raise ApiError(409, str(e)) from None
                except RuntimeError as e:
                    raise ApiError(500, str(e)) from None
            elif chat_stop:
                result = {'ok': chat_bridge.stop(chat_stop.group(1))}
            elif path == '/api/disable':
                result = set_disabled(data)
            elif path == '/api/switch':
                result = switch_default(data)
            elif path in ('/api/local/add', '/api/local/remove', '/api/local/switch'):
                result = change_local(path.rsplit('/', 1)[-1], data)
            elif agent_action:
                result = local_task_action(*agent_action.groups(), data)
            else:
                raise ApiError(404, '找不到操作')
            self._json(200, result)
        except ApiError as error:
            self._json(error.status, {'error': str(error)})
        except OSError:
            self._json(500, {'error': '無法寫入本機設定'})


def health():
    """哪些 CLI 找得到：前端與 install.py --check 用來提示「還沒裝」。"""
    tools = {name: bool(shutil.which(name)) for name in ('claude', 'codex', 'agy', 'ollama')}
    return {'tools': tools, 'config': str(OFFICE_CONFIG), 'config_exists': OFFICE_CONFIG.exists(),
            'scripts': os.path.isfile(os.path.join(SCRIPTS, 'roster.py')), 'python': sys.version.split()[0],
            'platform': sys.platform}


if __name__ == '__main__':
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except (AttributeError, ValueError):
        pass
    ap = argparse.ArgumentParser(); ap.add_argument('--port', type=int, default=int(os.environ.get('OFFICE_PORT', 8765)))
    ap.add_argument('--once', action='store_true', help='印出一次狀態後結束（除錯用）')
    a = ap.parse_args()
    if a.once:
        print(json.dumps(snapshot(), ensure_ascii=False, indent=1)); sys.exit()
    print(f'像素辦公室已開張 → http://127.0.0.1:{a.port}   (Ctrl+C 結束)')
    # 只綁本機：伺服器能改本機設定、啟動 CLI，不可以對外開放
    ThreadingHTTPServer(('127.0.0.1', a.port), H).serve_forever()

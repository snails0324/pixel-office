"""像素辦公室：安裝與健檢。只用 Python 標準函式庫，不需要 pip。

  python install.py            互動式：檢查環境 → 建立設定檔 → 詢問要不要安裝 skill / 桌面捷徑
  python install.py --check    只檢查，不寫任何檔案
  python install.py --yes      全部用預設、不詢問（建立設定檔 + 安裝 skill，Windows 另建桌面捷徑）
  沒登入的模型（Claude Code / Codex / Gemini）會詢問要不要現在登入；--no-login 跳過
  其他選項：--skill / --no-skill   --shortcut / --no-shortcut

會寫入的位置（寫之前一律先備份）：
  ~/.claude/orchestration/office_config.json   個人設定（本地模型、預設模型、工作資料夾）
  ~/.claude/skills/orchestration/              給 Claude Code 用的多模型分工 skill（選用）
"""
import argparse
import datetime as dt
import json
import os
import shutil
import socket
import subprocess
import sys
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent
HOME = Path(os.environ.get('OFFICE_HOME') or Path.home())
CONFIG = Path(os.environ.get('OFFICE_CONFIG') or HOME / '.claude' / 'orchestration' / 'office_config.json')
SKILL_DEST = HOME / '.claude' / 'skills' / 'orchestration'
EXAMPLE = REPO / 'config' / 'office_config.example.json'
IS_WINDOWS = os.name == 'nt'
NO_WINDOW = getattr(subprocess, 'CREATE_NO_WINDOW', 0) if IS_WINDOWS else 0

OK, WARN, BAD = '✔', '!', '✘'


def say(mark, text, hint=''):
    print(f'  {mark} {text}')
    if hint:
        for line in hint.splitlines():
            print(f'      {line}')


def run(cmd, timeout=15):
    try:
        r = subprocess.run(cmd, capture_output=True, text=True, encoding='utf-8', errors='replace',
                           timeout=timeout, creationflags=NO_WINDOW)
        return r.returncode, (r.stdout or r.stderr or '').strip()
    except (OSError, subprocess.SubprocessError) as e:
        return -1, str(e)


def first_line(text):
    return (text or '').strip().splitlines()[0][:80] if (text or '').strip() else ''


def check():
    """回傳 (必要條件都 OK?, 摘要 dict)。"""
    ok = True
    print('\n== 必要 ==')
    v = sys.version_info
    if v >= (3, 11):
        say(OK, f'Python {v.major}.{v.minor}.{v.micro}')
    else:
        ok = False
        say(BAD, f'Python {v.major}.{v.minor} 太舊', '需要 Python 3.11 以上：https://www.python.org/downloads/')
    for f in ('app/office_server.py', 'app/pixel_office.html', 'orchestration/scripts/roster.py'):
        if not (REPO / f).is_file():
            ok = False
            say(BAD, f'缺少 {f}', '專案檔案不完整，請重新 git clone')
    port_free = True
    with socket.socket() as s:
        s.settimeout(0.5)
        if s.connect_ex(('127.0.0.1', 8765)) == 0:
            port_free = False
    say(OK if port_free else WARN, '連接埠 8765 ' + ('可用' if port_free else '已被占用（可能辦公室已在執行）'),
        '' if port_free else '若不是辦公室，啟動時加 --port 8766')

    print('\n== 模型 CLI（裝幾個用幾個，至少要有 Claude Code 才能用對話框）==')
    sys.path.insert(0, str(REPO / 'app'))
    import accounts
    status = accounts.check_all(force=True)
    tools = {}
    for family, info in status.items():
        tools[family] = info['state']
        optional = '' if family == 'claude' else '（選用）'
        if info['state'] == 'ok':
            say(OK, f"{info['name']}：已安裝、已登入")
        elif info['state'] == 'missing':
            say(WARN, f"{info['name']} 未安裝{optional}" + (' → 對話框無法使用，像素畫面仍可看' if family == 'claude' else ''),
                '安裝：' + accounts.INFO[family]['install'])
        else:
            say(WARN, info['message'].replace('`', ''), '帳號：' + accounts.INFO[family]['signup'])
    say(OK, '沒有的帳號不用管：像素畫面照常顯示，對話框裡沒登入的模型會變灰、不能勾選')
    exe = shutil.which('ollama')
    tools['ollama'] = bool(exe)
    online = False
    try:
        with urllib.request.urlopen('http://127.0.0.1:11434/api/tags', timeout=2) as r:
            n = len(json.load(r).get('models') or [])
            online = True
    except Exception:
        n = 0
    if online:
        say(OK, f'Ollama 在線，已下載 {n} 個模型（到辦公室 ⚙ 選要參與的本地模型）')
    elif exe:
        say(WARN, 'Ollama 已安裝但沒有在執行（選用）', '開啟 Ollama 應用程式，或執行 `ollama serve`')
    else:
        say(WARN, 'Ollama 未安裝（選用，本地免費模型）', '安裝：https://ollama.com ，例如 `ollama pull qwen3:8b`')

    print('\n== 視窗 ==')
    try:
        import float_office
        browser = float_office.find_browser() if IS_WINDOWS else float_office.find_browser_posix()
    except Exception:
        browser = None
    say(OK if browser else WARN, f'瀏覽器：{browser}' if browser else '找不到 Edge / Chrome / Chromium',
        '' if browser else '會改用預設瀏覽器開啟（無法做成小視窗）')

    keys = [k for k in ('OPENAI_API_KEY', 'GEMINI_API_KEY', 'GOOGLE_API_KEY', 'ANTHROPIC_API_KEY') if os.environ.get(k)]
    if keys:
        print('\n== 注意 ==')
        say(WARN, '偵測到環境變數 ' + '、'.join(keys),
            '本專案設計成只用各家「訂閱登入」。有 API key 時部分 CLI 可能改走 API 計費，請自行確認。')

    print('\n== 設定 ==')
    say(OK if CONFIG.exists() else WARN, f'設定檔 {CONFIG}' + ('' if CONFIG.exists() else '（尚未建立）'))
    say(OK if (SKILL_DEST / 'SKILL.md').exists() else WARN,
        f'orchestration skill {SKILL_DEST}' + ('' if (SKILL_DEST / 'SKILL.md').exists() else '（尚未安裝，選用）'))
    return ok, tools


def stamp():
    return dt.datetime.now().strftime('%Y%m%d-%H%M%S')


def write_config():
    example = json.loads(EXAMPLE.read_text(encoding='utf-8'))
    if CONFIG.exists():
        try:
            cfg = json.loads(CONFIG.read_text(encoding='utf-8-sig'))
            if not isinstance(cfg, dict):
                raise ValueError
        except ValueError:
            backup = CONFIG.with_name(f'{CONFIG.name}.bak-{stamp()}')
            shutil.copy2(CONFIG, backup)
            say(WARN, f'原設定檔不是有效 JSON，已備份到 {backup.name} 並重建')
            cfg = {}
        missing = [k for k in example if k not in cfg]
        if not missing:
            say(OK, '設定檔已存在，不需要變更')
            return
        shutil.copy2(CONFIG, CONFIG.with_name(f'{CONFIG.name}.bak-{stamp()}'))
        for k in missing:
            cfg[k] = example[k]
        say(OK, f'設定檔補上欄位：{", ".join(missing)}（原檔已備份）')
    else:
        cfg = example
        say(OK, f'建立設定檔 {CONFIG}')
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps(cfg, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def install_skill():
    src = REPO / 'orchestration'
    if SKILL_DEST.exists():
        backup = SKILL_DEST.with_name(f'orchestration.bak-{stamp()}')
        shutil.copytree(SKILL_DEST, backup)
        say(OK, f'既有的 skill 已備份到 {backup}')
    (SKILL_DEST / 'scripts').mkdir(parents=True, exist_ok=True)
    shutil.copy2(src / 'SKILL.md', SKILL_DEST / 'SKILL.md')
    for f in (src / 'scripts').glob('*.py'):
        shutil.copy2(f, SKILL_DEST / 'scripts' / f.name)
    say(OK, f'已安裝 orchestration skill → {SKILL_DEST}（重開 Claude Code 後生效）')


def make_shortcut():
    if not IS_WINDOWS:
        say(WARN, '桌面捷徑只支援 Windows；macOS / Linux 請用 ./start.sh')
        return
    target = str(REPO / 'start.bat').replace("'", "''")
    repo = str(REPO).replace("'", "''")
    ps = ("$d=[Environment]::GetFolderPath('Desktop');"
          "$s=(New-Object -ComObject WScript.Shell).CreateShortcut((Join-Path $d '像素辦公室.lnk'));"
          f"$s.TargetPath='{target}';$s.WorkingDirectory='{repo}';"
          "$s.WindowStyle=7;$s.Description='三方像素辦公室';$s.Save()")
    code, out = run(['powershell', '-NoProfile', '-Command', ps], timeout=30)
    say(OK if code == 0 else WARN, '已在桌面建立「像素辦公室」捷徑' if code == 0 else f'建立捷徑失敗：{first_line(out)}')


def offer_logins(tools, a):
    """已安裝但沒登入的 CLI：問使用者要不要現在登入（會開瀏覽器，由本人完成登入）。"""
    pending = [f for f, state in tools.items() if state in ('logged_out', 'unknown')]
    if not pending or a.no_login:
        return
    import accounts
    print('\n== 登入 ==')
    for family in pending:
        info = accounts.INFO[family]
        if a.yes or not sys.stdin.isatty():
            say(WARN, f"{info['name']} 尚未確認登入，之後請自己執行：{info['login']}")
            continue
        if not ask(f"{info['name']} 尚未登入，現在登入嗎？（會開瀏覽器）", True):
            say(WARN, f"略過，之後可執行：{info['login']}")
            continue
        exe = shutil.which(info['exe'])
        try:
            subprocess.call([exe, *info['login'].split()[1:]])
        except (OSError, KeyboardInterrupt):
            pass
        done = accounts.check_one(family)['state'] == 'ok'
        say(OK if done else WARN, f"{info['name']}：" + ('登入完成' if done else f"還沒登入成功，之後可再執行 {info['login']}"))


def ask(question, default):
    hint = 'Y/n' if default else 'y/N'
    try:
        answer = input(f'  ? {question} [{hint}] ').strip().lower()
    except EOFError:
        return default
    return default if not answer else answer in ('y', 'yes', '是', '好')


def main():
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding='utf-8')
        except (AttributeError, ValueError):
            pass
    ap = argparse.ArgumentParser(description='像素辦公室：安裝與健檢')
    ap.add_argument('--check', action='store_true', help='只檢查，不寫任何檔案')
    ap.add_argument('--yes', '-y', action='store_true', help='不詢問，全部用預設')
    ap.add_argument('--skill', dest='skill', action='store_true', default=None, help='安裝 orchestration skill')
    ap.add_argument('--no-skill', dest='skill', action='store_false')
    ap.add_argument('--shortcut', dest='shortcut', action='store_true', default=None, help='建立桌面捷徑（Windows）')
    ap.add_argument('--no-shortcut', dest='shortcut', action='store_false')
    ap.add_argument('--no-login', action='store_true', help='不詢問登入')
    a = ap.parse_args()

    print('像素辦公室 — 環境檢查')
    ok, tools = check()
    if a.check:
        print('\n（--check：沒有寫入任何檔案）')
        return 0 if ok else 1
    if not ok:
        print('\n必要條件沒過，先修正上面標 ✘ 的項目再重跑。')
        return 1

    print('\n== 安裝 ==')
    write_config()
    skill = a.skill if a.skill is not None else (True if a.yes else
             ask('安裝 orchestration skill 到 ~/.claude/skills？（讓一般 Claude Code 對話也能多模型分工）', True))
    if skill:
        install_skill()
    if IS_WINDOWS:
        shortcut = a.shortcut if a.shortcut is not None else (True if a.yes else ask('在桌面建立捷徑？', True))
        if shortcut:
            make_shortcut()

    offer_logins(tools, a)

    print('\n== 完成，下一步 ==')
    if IS_WINDOWS:
        print('  • 雙擊 start.bat（或桌面捷徑）開浮動辦公室')
    else:
        print('  • 執行 ./start.sh 開浮動辦公室')
    print('  • 或 python app/office_server.py，再用瀏覽器開 http://127.0.0.1:8765')
    if tools.get('claude') != 'ok':
        print('  • 想用對話框：先安裝並登入 Claude Code（claude auth login）')
    print('  • 其他設定：README.md 的「設定」一節')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

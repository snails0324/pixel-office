"""多模型名冊：各家剩餘額度 + 已啟用的本地模型 + 強項 → 分工建議。
用法:  python roster.py            （人看的表）
       python roster.py --json     （給像素辦公室 / 程式用）
資料來源（全部唯讀）:
  Claude : ~/.claude.json  cachedUsageUtilization（Claude Code 自己快取的 5 小時 / 7 天用量）
  Codex  : ~/.codex/sessions/**/rollout-*.jsonl 最新的 rate_limits；~/.codex/config.toml 的 model
  Gemini : `agy usage --json`（5 小時 / 每週剩餘比例）；讀不到才退回 ledger 推估
  本地   : ~/.claude/orchestration/office_config.json 的 local_agents（像素辦公室裡「新增本地模型」選的）
           + Ollama http://127.0.0.1:11434 是否在線
環境變數 OFFICE_HOME 可改用假的家目錄（測試用）。
"""
import datetime as dt, glob, json, os, re, sys, urllib.request

HOME = os.environ.get('OFFICE_HOME') or os.path.expanduser('~')
ORCH = os.path.join(HOME, '.claude', 'orchestration')
CONFIG = os.environ.get('OFFICE_CONFIG') or os.path.join(ORCH, 'office_config.json')
OLLAMA = os.environ.get('OLLAMA_HOST', 'http://127.0.0.1:11434').rstrip('/')

# 強項表：路由的質性依據（額度是量化依據）
STRENGTHS = {
    'claude': {'good': ['規劃與拆解', '最終整合 / 裁決', '長脈絡程式推理', '小心的多檔修改', '寫 brief'],
               'weak': ['產圖', '即時網路事實（無搜尋時）'], 'cost': '最貴的判斷力：只花在決策與整合'},
    'codex':  {'good': ['動手寫程式 / 跑測試', 'code review', '產圖（唯一能產圖）', 'GPT 家族第二意見', '機械式大量處理(luna)'],
               'weak': ['大範圍探索很燒額度（turns × context）'], 'cost': '5 小時 + 每週視窗，astra ≈ 3× sol'},
    'gemini': {'good': ['深度研究附引用', '即時網路事實', '超大脈絡摘要（整個 repo / 長文件）', '第三意見'],
               'weak': ['精細改程式', '精細改程式以外的長任務吃每週額度'], 'cost': '5 小時刷新 + 每週上限'},
    'local':  {'good': ['免費、不限額', '資料不出本機（隱私）', '大量分類 / 摘要 / 改寫草稿', '腦力激盪、扮反方'],
               'weak': ['難題推理', '長脈絡', '不可當最終裁判', '速度受顯卡限制'], 'cost': '0（吃本機 GPU）'},
}


def _load_json(p):
    try:
        with open(p, encoding='utf-8') as f:
            return json.load(f)
    except Exception:
        return None


def _iso_future(s):
    try:
        t = dt.datetime.fromisoformat(str(s).replace('Z', '+00:00'))
        return t > dt.datetime.now(dt.timezone.utc), t
    except Exception:
        return False, None


def claude_quota():
    d = _load_json(os.path.join(HOME, '.claude.json')) or {}
    u = ((d.get('cachedUsageUtilization') or {}).get('utilization')) or {}
    out = {'source': '~/.claude.json 快取（Claude Code 更新它時才會變）'}
    for key, label in (('five_hour', '5h'), ('seven_day', 'week')):
        w = u.get(key) or {}
        pct = w.get('utilization_precise', w.get('utilization'))
        future, t = _iso_future(w.get('resets_at'))
        if pct is not None and not future:   # 重置時間已過 → 這個視窗其實已歸零
            pct, t = 0.0, None
        out[label] = pct
        out[label + '_resets'] = t.astimezone().strftime('%m-%d %H:%M') if t else None
    s = _load_json(os.path.join(HOME, '.claude', 'settings.json')) or {}
    out['default_model'] = s.get('model') or '（未指定）'
    return out


def codex_quota():
    out = {'source': '~/.codex/sessions 最新 rate_limits'}
    files = sorted(glob.glob(os.path.join(HOME, '.codex', 'sessions', '*', '*', '*', 'rollout-*.jsonl')), key=os.path.getmtime)
    best = None
    for f in reversed(files[-6:]):
        try:
            with open(f, 'rb') as fh:
                fh.seek(0, 2); fh.seek(max(0, fh.tell() - 400000))
                lines = fh.read().decode('utf-8', 'replace').splitlines()
        except OSError:
            continue
        for l in reversed(lines):
            if '"rate_limits"' not in l:
                continue
            try:
                j = json.loads(l)
            except Exception:
                continue
            rl = (j.get('payload') or {}).get('rate_limits')
            if rl:
                best = (j.get('timestamp', ''), rl); break
        if best:
            break
    now = dt.datetime.now().timestamp()
    if best:
        rl = best[1]
        for key, label in (('primary', '5h'), ('secondary', 'week')):
            w = dict(rl.get(key) or {})
            ra = w.get('resets_at')
            if ra and ra <= now:
                w['used_percent'] = 0.0; ra = None
            out[label] = w.get('used_percent')
            out[label + '_resets'] = dt.datetime.fromtimestamp(ra).strftime('%m-%d %H:%M') if ra else None
        out['plan'] = rl.get('plan_type')
        out['as_of'] = best[0]
    cfg = os.path.join(HOME, '.codex', 'config.toml')
    try:
        for line in open(cfg, encoding='utf-8'):
            if line.lstrip().startswith('['):
                break
            m = re.match(r'\s*model\s*=\s*"([^"]+)"', line)
            if m:
                out['default_model'] = m.group(1); break
    except OSError:
        pass
    return out


def _ledger_today(family):
    p = os.path.join(ORCH, 'ledger.jsonl')
    today = dt.date.today().isoformat()
    n, last = 0, None
    try:
        for line in open(p, encoding='utf-8-sig'):
            try:
                r = json.loads(line)
            except Exception:
                continue
            if r.get('family') != family:
                continue
            last = r
            if str(r.get('ts', '')).startswith(today):
                n += 1
    except OSError:
        pass
    return n, last


_AGY_CACHE = {'t': 0, 'v': None}


def _agy_usage():
    """`agy usage --json`（訂閱帳號的真實額度）。約 3 秒，快取 60 秒。失敗回 None。"""
    import shutil, subprocess, time
    if _AGY_CACHE['v'] is not None and time.time() - _AGY_CACHE['t'] < 60:
        return _AGY_CACHE['v']
    exe = shutil.which('agy')
    if not exe or os.environ.get('OFFICE_HOME'):      # 測試用假家目錄時不碰真帳號
        return None
    try:
        p = subprocess.run([exe, 'usage', '--json'], capture_output=True, timeout=25, cwd=HOME,
                           creationflags=getattr(subprocess, 'CREATE_NO_WINDOW', 0))
        j = json.loads(p.stdout.decode('utf-8', 'replace'))
        groups = ((j.get('command') or {}).get('data') or {}).get('groups') or []
    except Exception:
        return None
    _AGY_CACHE.update(t=time.time(), v=groups)
    return groups


def gemini_quota():
    n, last = _ledger_today('gemini')
    out = {'source': 'ledger 推估（agy usage 讀不到）', '5h': None, 'week': None, 'runs_today': n}
    if last:
        out['last_status'] = last.get('status')
        out['last_model'] = last.get('model')
        if last.get('status') == 'quota':
            out['blocked_since'] = last.get('ts')
    groups = _agy_usage()
    g = next((x for x in groups or [] if 'gemini' in str(x.get('name', '')).lower()), None)
    if g:
        out['source'] = 'agy usage（即時）'
        for b in g.get('buckets') or []:
            label = {'5h': '5h', 'weekly': 'week'}.get(b.get('window'))
            if not label or b.get('remaining_fraction') is None:
                continue
            out[label] = round((1 - float(b['remaining_fraction'])) * 100, 1)
            future, t = _iso_future(b.get('reset_time'))
            out[label + '_resets'] = t.astimezone().strftime('%m-%d %H:%M') if (t and future) else None
        out['default_model'] = out.get('last_model') or 'gemini-4-neon-medium'
    return out


def _ollama(path, timeout=2):
    try:
        with urllib.request.urlopen(OLLAMA + path, timeout=timeout) as r:
            return json.loads(r.read().decode('utf-8'))
    except Exception:
        return None


def local_roster():
    cfg = _load_json(CONFIG) or {}
    agents = [a for a in (cfg.get('local_agents') or []) if a.get('model')]
    tags = _ollama('/api/tags')
    ps = _ollama('/api/ps') or {}
    installed = {m.get('name') for m in (tags or {}).get('models', [])}
    loaded = {m.get('name') for m in ps.get('models', [])}
    for a in agents:
        a['installed'] = a['model'] in installed
        a['loaded'] = a['model'] in loaded
    n, _ = _ledger_today('local')
    return {'config': CONFIG, 'ollama_online': tags is not None, 'enabled': agents,
            'participates': bool(agents) and tags is not None, 'runs_today': n}


def headroom(q):
    """剩餘可用度 0–100：取 5 小時與每週裡較緊的那個。None = 未知。"""
    vals = [100 - v for v in (q.get('5h'), q.get('week')) if isinstance(v, (int, float))]
    return round(min(vals), 1) if vals else None


def advice(r):
    tips = []
    for fam in ('claude', 'codex', 'gemini'):
        h = headroom(r[fam])
        if h is None:
            continue
        if h < 15:
            tips.append(f'{fam} 剩 {h}% → 只留給非它不可的步驟，其餘改派別家')
        elif h < 40:
            tips.append(f'{fam} 剩 {h}% → 少派探索型工作，給明確、短的任務')
    if r['gemini'].get('last_status') == 'quota':
        tips.append('gemini 最近一次撞到 quota → 研究改派 Claude researcher 或 Codex scout')
    if r['local']['participates']:
        tips.append('本地模型已啟用 → 大量 / 隱私 / 草稿 / 反方角色優先給本地，雲端額度留給判斷')
    else:
        tips.append('本地模型未啟用（像素辦公室沒選）→ 本地不參與分工')
    return tips


def build():
    r = {'claude': claude_quota(), 'codex': codex_quota(), 'gemini': gemini_quota(), 'local': local_roster(),
         'strengths': STRENGTHS, 'generated': dt.datetime.now().astimezone().isoformat(timespec='seconds')}
    for fam in ('claude', 'codex', 'gemini'):
        r[fam]['headroom'] = headroom(r[fam])
    r['local']['headroom'] = 100 if r['local']['participates'] else None
    r['advice'] = advice(r)
    return r


def show(r):
    pct = lambda v: '—' if v is None else f'{v:.0f}%'
    print('== 額度（已用）==')
    for fam in ('claude', 'codex', 'gemini'):
        q = r[fam]
        extra = f"預設模型 {q.get('default_model')}" if q.get('default_model') else ''
        if fam == 'gemini':
            extra = f"今天 {q['runs_today']} 次，最近狀態 {q.get('last_status', '—')}，來源 {q.get('source')}"
        print(f"{fam:7} 5h {pct(q.get('5h')):>5} (重置 {q.get('5h_resets') or '—'})  週 {pct(q.get('week')):>5} (重置 {q.get('week_resets') or '—'})"
              f"  剩餘可用 {pct(q.get('headroom'))}  {extra}")
    L = r['local']
    if L['participates']:
        names = ', '.join(f"{a.get('name')}={a['model']}{'（已載入）' if a.get('loaded') else ''}" for a in L['enabled'])
        print(f"local   不限額，啟用：{names}")
    else:
        why = 'Ollama 離線' if L['enabled'] and not L['ollama_online'] else '未選擇本地模型'
        print(f'local   不參與（{why}）')
    print('\n== 強項 ==')
    for fam, s in r['strengths'].items():
        if fam == 'local' and not L['participates']:
            continue
        print(f"{fam:7} 強：{'、'.join(s['good'])}\n        弱：{'、'.join(s['weak'])}｜成本：{s['cost']}")
    print('\n== 分工建議 ==')
    for t in r['advice']:
        print('- ' + t)


if __name__ == '__main__':
    sys.stdout.reconfigure(encoding='utf-8')
    res = build()
    if '--json' in sys.argv:
        print(json.dumps(res, ensure_ascii=False, indent=1))
    else:
        show(res)

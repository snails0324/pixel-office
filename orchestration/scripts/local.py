"""本地模型分工通道（Ollama）。只允許使用像素辦公室「新增本地模型」啟用的模型。
用法:
  python local.py --prompt-file brief.md [--model qwen3.5:9b] [--lane name] [--out answer.md] [--system "..."]
  python local.py --list        列出已啟用的本地模型
沒有指定 --model 時用第一個啟用的本地模型。
輸出最後幾行（機器可讀）:
  LOCAL_MODEL=...  LOCAL_TOKENS=in:.. out:..  LOCAL_STATUS=ok|error|disabled   (exit 0 | 1 | 3)
每次執行寫一行到 ~/.claude/orchestration/ledger.jsonl（family=local）。
"""
import argparse, datetime as dt, json, os, sys, time, urllib.request

HOME = os.environ.get('OFFICE_HOME') or os.path.expanduser('~')
ORCH = os.path.join(HOME, '.claude', 'orchestration')
CONFIG = os.environ.get('OFFICE_CONFIG') or os.path.join(ORCH, 'office_config.json')
OLLAMA = os.environ.get('OLLAMA_HOST', 'http://127.0.0.1:11434').rstrip('/')


def enabled():
    try:
        with open(CONFIG, encoding='utf-8') as f:
            return [a for a in (json.load(f).get('local_agents') or []) if a.get('model')]
    except Exception:
        return []


def ledger(rec):
    os.makedirs(ORCH, exist_ok=True)
    with open(os.path.join(ORCH, 'ledger.jsonl'), 'a', encoding='utf-8') as f:
        f.write(json.dumps(rec, ensure_ascii=False) + '\n')


def main():
    sys.stdout.reconfigure(encoding='utf-8')
    ap = argparse.ArgumentParser()
    ap.add_argument('--prompt-file'); ap.add_argument('--prompt'); ap.add_argument('--model'); ap.add_argument('--lane', default='')
    ap.add_argument('--out'); ap.add_argument('--system'); ap.add_argument('--list', action='store_true')
    ap.add_argument('--timeout', type=int, default=600)
    a = ap.parse_args()
    agents = enabled()
    if a.list:
        for x in agents:
            print(f"{x.get('id')}\t{x.get('name')}\t{x['model']}")
        print(f'LOCAL_ENABLED={len(agents)}'); return 0
    if not agents:
        print('LOCAL_ERROR=沒有啟用的本地模型（在像素辦公室 ⚙ →「新增本地模型」選一個）。本地不參與分工。')
        print('LOCAL_STATUS=disabled'); return 3
    allowed = {x['model'] for x in agents}
    model = a.model or agents[0]['model']
    if model not in allowed:
        print(f'LOCAL_ERROR=模型 {model} 沒有在像素辦公室啟用；可用：{", ".join(sorted(allowed))}')
        print('LOCAL_STATUS=disabled'); return 3
    prompt = a.prompt or ''
    if a.prompt_file:
        with open(a.prompt_file, encoding='utf-8-sig') as f:
            prompt = f.read()
    if not prompt.strip():
        print('LOCAL_ERROR=沒有提示詞'); print('LOCAL_STATUS=error'); return 1
    msgs = ([{'role': 'system', 'content': a.system}] if a.system else []) + [{'role': 'user', 'content': prompt}]
    body = json.dumps({'model': model, 'messages': msgs, 'stream': True, 'keep_alive': '10m'}).encode('utf-8')
    req = urllib.request.Request(OLLAMA + '/api/chat', data=body, headers={'Content-Type': 'application/json'})
    t0, answer, fin, err = time.time(), [], {}, None
    try:
        with urllib.request.urlopen(req, timeout=a.timeout) as r:
            for line in r:
                if not line.strip():
                    continue
                j = json.loads(line)
                if j.get('error'):
                    err = j['error']; break
                piece = (j.get('message') or {}).get('content') or ''
                if piece:
                    answer.append(piece); sys.stdout.write(piece); sys.stdout.flush()
                if j.get('done'):
                    fin = j
    except Exception as e:
        err = str(e)
    text = ''.join(answer)
    if a.out and text:
        with open(a.out, 'w', encoding='utf-8') as f:
            f.write(text)
    status = 'ok' if text and not err else 'error'
    ledger({'ts': dt.datetime.now().astimezone().isoformat(), 'family': 'local', 'lane': a.lane, 'mode': 'task',
            'model': model, 'status': status, 'seconds': round(time.time() - t0),
            'tokens_in': fin.get('prompt_eval_count'), 'tokens_out': fin.get('eval_count'), 'out': a.out or ''})
    print()
    if err:
        print(f'LOCAL_ERROR={err}')
    print(f'LOCAL_MODEL={model}')
    print(f"LOCAL_TOKENS=in:{fin.get('prompt_eval_count', 0)} out:{fin.get('eval_count', 0)}")
    print(f'LOCAL_STATUS={status}')
    return 0 if status == 'ok' else 1


if __name__ == '__main__':
    raise SystemExit(main())

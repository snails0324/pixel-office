"""多模型分工帳本摘要：~/.claude/orchestration/ledger.jsonl（local.py 等外部通道寫入）。
用法:  python ledger.py [--days 7] [--last 10]
依 家族 / 模型 / 模式 統計：執行次數、狀態、平均秒數、平均 token、Codex 5 小時額度平均變化。
環境變數 OFFICE_HOME 可改用假的家目錄（測試用）。
"""
import argparse, collections, datetime, json, os, sys

HOME = os.environ.get('OFFICE_HOME') or os.path.expanduser('~')
PATH = os.path.join(HOME, '.claude', 'orchestration', 'ledger.jsonl')


def main():
    try:
        sys.stdout.reconfigure(encoding='utf-8')
    except (AttributeError, ValueError):
        pass
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument('--days', type=int, default=7)
    ap.add_argument('--last', type=int, default=10)
    a = ap.parse_args()
    if not os.path.exists(PATH):
        print('還沒有帳本：' + PATH)
        return 0
    since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=a.days)
    rows = []
    with open(PATH, encoding='utf-8-sig') as f:
        for line in f:
            try:
                r = json.loads(line)
                ts = datetime.datetime.fromisoformat(r['ts'])
            except (ValueError, KeyError, TypeError):
                continue
            if ts.tzinfo is None:
                ts = ts.astimezone()
            if ts >= since and r.get('lane') != 'test':
                rows.append(r)
    groups = collections.defaultdict(list)
    for r in rows:
        groups[(r.get('family'), r.get('model'), r.get('mode'), r.get('effort', ''))].append(r)

    def avg(values):
        return sum(values) / len(values) if values else 0

    print(f'最近 {a.days} 天，{len(rows)} 筆\n')
    print(f"{'家族':6} {'模型':24} {'模式':8} {'強度':7} {'次數':>4} {'ok':>3} {'擋下':>4} {'額度':>4} {'平均秒':>6} {'平均token':>10} {'5h額度Δ':>8}")
    for k, v in sorted(groups.items(), key=lambda kv: -len(kv[1])):
        st = collections.Counter(x.get('status') for x in v)
        secs = [x['seconds'] for x in v if isinstance(x.get('seconds'), (int, float))]
        toks = [(x.get('tokens_in') or 0) + (x.get('tokens_out') or 0) for x in v if x.get('tokens_in')]
        delta = [x['limit5h_after'] - x['limit5h_before'] for x in v
                 if isinstance(x.get('limit5h_after'), (int, float)) and isinstance(x.get('limit5h_before'), (int, float))]
        print(f"{k[0] or '?':6} {k[1] or '?':24} {k[2] or '?':8} {k[3] or '':7} {len(v):>4} {st['ok']:>3} {st['blocked']:>4} "
              f"{st['limit'] + st['quota']:>4} {avg(secs):>6.0f} {avg(toks):>10,.0f} {('%+.1f' % avg(delta)) if delta else '-':>8}")
    print(f'\n最近 {a.last} 次：')
    for r in rows[-a.last:]:
        print(f"  {r['ts'][:16]} {r.get('family')}/{r.get('model')}/{r.get('mode')} {r.get('effort', '')} "
              f"lane={r.get('lane') or '-'} 狀態={r.get('status')} {r.get('reason') or ''}")
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

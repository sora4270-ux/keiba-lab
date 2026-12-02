#!/usr/bin/env python3
"""Read-only historical place-settlement audit; no forecast or stake changes.
NAR data manual 2026-11-16, p.9: payback columns 8/9, 11/12, 14/15.
Use an already downloaded official race ZIP (no repeat network requests).
"""
import argparse
import csv
import datetime as dt
import io
import json
import zipfile
from collections import Counter, defaultdict
from pathlib import Path


def integer(s):
    try:
        return int(str(s).strip())
    except (ValueError, TypeError):
        return None


def race_key(row):
    if len(row) < 3 or not row[0].strip() or integer(row[2]) not in range(1, 21):
        return None
    try:
        day = dt.datetime.strptime(row[1].strip(), '%Y%m%d').date()
    except ValueError:
        return None
    return f'nar-{day:%Y%m%d}-{row[0].strip()}-{integer(row[2]):02d}'


def verified_markets(payback, horses, races):
    groups = [defaultdict(list) for _ in range(3)]
    for records, grouped in zip((payback, horses, races), groups):
        for row in records:
            key = race_key(row)
            if key:
                grouped[key].append(row)
    result = {}
    for key, payouts in groups[0].items():
        h, r = groups[1].get(key, []), groups[2].get(key, [])
        if len(payouts) != 1 or len(r) != 1 or len(r[0]) != 66 or len(payouts[0]) != 54:
            continue
        n = integer(r[0][26])
        if n not in range(8, 31) or len(h) != n or any(len(x) != 36 for x in h):
            continue
        nos = [integer(x[5]) for x in h]
        ranks = [integer(x[31]) for x in h]
        if any(x not in range(1, 31) for x in nos) or len(set(nos)) != n or set(ranks) != set(range(1, n + 1)):
            continue
        raw = payouts[0]
        pairs = [(integer(raw[i]), integer(raw[i+1])) for i in (7, 10, 13)]
        if any(no not in range(1, 31) or amount is None or not 100 <= amount <= 100000000 for no, amount in pairs):
            continue
        market = dict(pairs)
        if len(market) != 3 or set(market) != {no for no, rank in zip(nos, ranks) if rank <= 3}:
            continue
        if integer(raw[4]) != nos[ranks.index(1)]:
            continue
        result[key] = (set(nos), market)
    return result


def audit(predictions, markets):
    seen = Counter(str(p.get('id', '')) for p in predictions)
    skipped = Counter()
    rows = []
    for p in predictions:
        key = str(p.get('id', ''))
        if seen[key] != 1:
            skipped['duplicate_forecast'] += 1
            continue
        ranking = p.get('ranking') or []
        no = integer(ranking[0].get('no')) if ranking and isinstance(ranking[0], dict) else None
        if key not in markets:
            skipped['market_missing_or_not_verified'] += 1
            continue
        runners, market = markets[key]
        if no not in runners:
            skipped['selection_not_verified_runner'] += 1
            continue
        rows.append({'race_id': key, 'horse_no': no, 'payout_per_100': market.get(no, 0)})
    hits = sum(r['payout_per_100'] > 0 for r in rows)
    spent = len(rows) * 100
    returned = sum(r['payout_per_100'] for r in rows)
    return {'mode': 'historical_hypothetical_not_authenticated', 'predictions': len(predictions),
            'verified_races': len(rows), 'skipped': dict(skipped),
            'historical_summary': {'hits': hits, 'hypothetical_stake_yen': spent,
                'official_return_yen': returned, 'net_yen': returned - spent,
                'hit_rate_percent': round(hits / len(rows) * 100, 2) if rows else None,
                'roi_percent': round(returned / spent * 100, 2) if spent else None},
            'rows': rows}


def read_tables(path):
    tables = {}
    with zipfile.ZipFile(path) as z:
        for info in z.infolist():
            kind = next((k for k in ('payback', 'horselist', 'racelist') if info.filename.lower().endswith('_'+k+'.csv')), None)
            if not kind:
                continue
            if kind in tables or info.file_size > 100_000_000:
                raise ValueError('ambiguous or oversized CSV')
            raw = z.read(info)
            try:
                decoded = raw.decode('utf-8-sig')
            except UnicodeDecodeError:
                decoded = raw.decode('cp932')
            tables[kind] = list(csv.reader(io.StringIO(decoded)))
    if set(tables) != {'payback', 'horselist', 'racelist'}:
        raise ValueError('missing official CSV')
    return tables


def selftest():
    prefix = ['大井', '20261130', '1']
    p = prefix + [''] * 51
    p[4], p[5] = '1', '200'
    for i, no, amount in [(7, 1, 120), (10, 2, 130), (13, 3, 150)]:
        p[i], p[i+1] = str(no), str(amount)
    horses = []
    for i in range(1, 9):
        h = prefix + [''] * 33
        h[5], h[31] = str(i), str(i)
        horses.append(h)
    r = prefix + [''] * 63
    r[26] = '8'
    key = 'nar-20261130-大井-01'
    forecast = lambda no: {'id': key, 'ranking': [{'no': no}]}
    markets = verified_markets([p], horses, [r])
    assert audit([forecast(2)], markets)['rows'][0]['payout_per_100'] == 130
    assert audit([forecast(4)], markets)['rows'][0]['payout_per_100'] == 0
    assert not audit([forecast(9)], markets)['rows']
    assert not audit([forecast(2), forecast(2)], markets)['rows']
    assert not verified_markets([p, p], horses, [r])
    assert not verified_markets([p], horses[:-1], [r])
    assert not verified_markets([p[:11]], horses, [r])
    bad = p.copy(); bad[13] = '4'
    assert not verified_markets([bad], horses, [r])
    bad_h = [x.copy() for x in horses]; bad_h[-1][31] = '取消'
    assert not verified_markets([p], bad_h, [r])
    assert not audit([forecast(2)], {})['rows']
    assert audit([forecast(2)], markets)['historical_summary'] == {
        'hits': 1, 'hypothetical_stake_yen': 100, 'official_return_yen': 130,
        'net_yen': 30, 'hit_rate_percent': 100.0, 'roi_percent': 130.0}
    assert audit([forecast(4)], markets)['historical_summary']['roi_percent'] == 0
    assert audit([forecast(2)], {})['historical_summary']['roi_percent'] is None
    print('PASS: 13 synthetic checks')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--archive')
    parser.add_argument('--predictions', default='data/auto/nar_predictions.json')
    parser.add_argument('--output', default='nar-place-settlement-audit.json')
    parser.add_argument('--selftest', action='store_true')
    args = parser.parse_args()
    if args.selftest:
        selftest(); return
    if not args.archive:
        parser.error('--archive is required')
    tables = read_tables(args.archive)
    data = json.loads(Path(args.predictions).read_text(encoding='utf-8'))
    report = audit(data['races'], verified_markets(tables['payback'], tables['horselist'], tables['racelist']))
    Path(args.output).write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding='utf-8')
    print(json.dumps({k: v for k, v in report.items() if k != 'rows'}, ensure_ascii=False))


if __name__ == '__main__':
    main()

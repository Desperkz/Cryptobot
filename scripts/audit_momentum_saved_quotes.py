"""Matched momentum entry audit using saved source quotes and exits."""
import argparse
from collections import Counter
from contextlib import closing
from datetime import datetime, timezone
import json
import math
from pathlib import Path
import time

from trading_bot.research import diversified_v4_common as common
from trading_bot.research.diversified_v4_gates import integer, number
from trading_bot.research.diversified_source_snapshots import entry_only, saved_snapshot

STRATEGY = 'MOMENTUM_CONTINUATION_V3'
ARMS = ('control', 'saved_quote', 'saved_quote_plus_5bps')


def quote_inputs(plan, snapshot, raw):
    now = plan['opened_ms']
    common.validate_plan(plan, snapshot, now)
    book = raw['book']
    requested = integer(raw['requested_ms']['book'])
    quoted = integer(book['time'])
    if (book['symbol'] != plan['symbol'] or integer(raw['observed_ms']) != now
            or not 0 <= now-requested <= 10000 or not 0 <= now-quoted <= 10000):
        raise ValueError('INVALID_OR_STALE_QUOTE')
    bid, ask = number(book['bidPrice']), number(book['askPrice'])
    mid = (bid+ask)/2
    if not 0 < bid <= ask or not math.isclose(mid, plan['entry_mid'], rel_tol=1e-12):
        raise ValueError('QUOTE_MID_MISMATCH')
    spread_bps = (ask-bid)/mid*10000
    if spread_bps > 8 + 1e-10:
        raise ValueError('SOURCE_SPREAD_LIMIT_MISMATCH')
    long = plan['direction'] == 'LONG'
    price, size = (ask, number(book['askQty'])) if long else (bid, number(book['bidQty']))
    scenarios = [execution(plan, price, bps) for bps in (0, 5)]
    if size < max(plan['quantity'], *(model['quantity'] for model in scenarios)):
        raise ValueError('INSUFFICIENT_TOP_OF_BOOK_SIZE')
    return scenarios, spread_bps, now-quoted


def execution(plan, price, extra_bps):
    side = 1 if plan['direction'] == 'LONG' else -1
    entry = price*(1+side*extra_bps/10000)
    exit_stop = plan['stop']*(1-side*.0005)
    if min(side*(entry-plan['stop']), side*(plan['target']-entry)) <= 0:
        raise ValueError('QUOTE_CROSSED_STOP_OR_TARGET')
    funding_reserve = entry*.0001*(plan['expires_ms']-plan['opened_ms'])/28800000
    per_unit = side*(entry-exit_stop)+(entry+exit_stop)*.0004+funding_reserve
    return {'entry': entry, 'quantity': plan['risk_usdt']/per_unit, 'side': side}


def quote_outcome(model, plan, original):
    qty, entry, side = (model[key] for key in ('quantity', 'entry', 'side'))
    exit_price = original['exit_price']
    fees = (entry+exit_price)*qty*.0004
    funding = entry*qty*.0001*(original['closed_ms']-plan['opened_ms'])/28800000
    net = side*(exit_price-entry)*qty-fees-funding
    trigger = exit_price/(1-side*.0005)
    gross = side*(trigger-plan['entry_mid'])*qty
    return net, gross-net


def group(rows):
    result = {}
    for name in ARMS:
        net = [row[name][0] for row in rows]
        result[name] = {
            'closed': len(rows), 'wins': sum(pnl > 0 for pnl in net),
            'net_usdt': math.fsum(net), 'costs_usdt': math.fsum(row[name][1] for row in rows),
            'before_costs_usdt': math.fsum(sum(row[name]) for row in rows),
            'avg_r': math.fsum(row[name][0]/row['risk_usdt'] for row in rows)/len(rows) if rows else None,
        }
        result[name]['delta_vs_control_usdt'] = result[name]['net_usdt']-result['control']['net_usdt']
    return result


def audit(source, since):
    now = time.time_ns()//1_000_000
    fields = ','.join(common.PLAN_FIELDS)
    features = {}
    with closing(common.readonly(source)) as db:
        common.validate_source(db)
        db.set_authorizer(entry_only)
        watermark = db.execute('SELECT coalesce(max(id),0) FROM positions').fetchone()[0]
        plans = [dict(row) for row in db.execute(
            f'SELECT {fields} FROM positions WHERE strategy=? AND id<=? ORDER BY id', (STRATEGY, watermark))]
        for plan in plans:
            try:
                snapshot, raw = saved_snapshot(db, plan['snapshot_id'])
                features[plan['id']] = quote_inputs(plan, snapshot, raw)
            except (ValueError, KeyError, OSError, TypeError, OverflowError) as exc:
                features[plan['id']] = type(exc).__name__ + ': ' + str(exc)[:100]
    rows = []
    unmatched, recent_unmatched = Counter(), Counter()
    counts = Counter()
    with closing(common.readonly(source)) as db:
        common.validate_source(db)
        for plan in plans:
            row = db.execute(f'SELECT {fields},status,closed_ms,exit_price,net_usdt,reason,costs FROM positions WHERE id=?',
                             (plan['id'],)).fetchone()
            if row is None or any(row[key] != value for key, value in plan.items()):
                raise ValueError('SOURCE_PLAN_CHANGED')
            original = common.validate_control(plan, row, now)
            if original is None:
                counts['open'] += 1
                continue
            counts['closed'] += 1
            recent = plan['opened_ms'] >= since
            counts['recent_closed'] += int(recent)
            input_data = features[plan['id']]
            if isinstance(input_data, str):
                unmatched[input_data] += 1
                if recent:
                    recent_unmatched[input_data] += 1
                continue
            scenarios, spread, age = input_data
            expenses = sum(original['costs'][key] for key in ('fees','funding','entry_slippage','exit_slippage'))
            rows.append({
                'opened_ms': plan['opened_ms'], 'risk_usdt': plan['risk_usdt'],
                'spread_bps': spread, 'quote_age_ms': age, 'control': (original['net_usdt'], expenses),
                'saved_quote': quote_outcome(scenarios[0], plan, original),
                'saved_quote_plus_5bps': quote_outcome(scenarios[1], plan, original),
            })
    recent_rows = [row for row in rows if row['opened_ms'] >= since]
    return {'study': 'momentum-v3-saved-quote-audit-v1', 'checked_at_ms': now, 'source_watermark': watermark,
            'recent_since_ms': since, 'counts': counts, 'unmatched': unmatched, 'recent_unmatched': recent_unmatched,
            'all': group(rows), 'recent': group(recent_rows),
            'max_quote_age_ms': max((r['quote_age_ms'] for r in rows), default=None),
            'mean_spread_bps': math.fsum(r['spread_bps'] for r in rows)/len(rows) if rows else None,
            'scope': 'Same recorded stop, target, expiry, exit price and time; equal 2 USDT planned stop risk with costs.'}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-db', type=Path, default=common.SOURCE)
    parser.add_argument('--recent-since', default='2026-11-28T00:00:00+05:00')
    args = parser.parse_args()
    since = datetime.fromisoformat(args.recent_since)
    if since.utcoffset() is None:
        parser.error('--recent-since must include an offset')
    print(json.dumps(audit(args.source_db, int(since.astimezone(timezone.utc).timestamp()*1000)),
                     indent=2, allow_nan=False))


if __name__ == '__main__':
    main()

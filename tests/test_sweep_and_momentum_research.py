from contextlib import closing
import json
from pathlib import Path
import runpy
import sqlite3
import zlib

import pytest

from paper_pilots_api import api_sweep_h1_shadow, api_sweep_structure_shadow
from trading_bot.research import diversified_v4_common as common
from trading_bot.research import sweep_structure_shadow as pilot

fixtures = runpy.run_path(str(Path(__file__).with_name('test_diversified_v4_gates.py')))
quotes = runpy.run_path(str(Path(__file__).parents[1]/'scripts/audit_momentum_saved_quotes.py'))


def test_saved_quote_uses_correct_side_and_preserves_risk():
    plan, snap, raw = fixtures['fixture']()
    now = plan['opened_ms']
    raw['requested_ms']['book'] = now-200
    raw['book'] = {'symbol': plan['symbol'], 'time': now-200, 'bidPrice': '103.99', 'askPrice': '104.01',
                   'bidQty': '10', 'askQty': '10'}
    for direction, sign, quote in (('LONG', 1, 104.01), ('SHORT', -1, 103.99)):
        plan.update(direction=direction, entry=104*(1+sign*.0005), stop=104-sign*2, target=104+sign*4)
        plan['quantity'] = common.quantity(plan)
        cases, _, _ = quotes['quote_inputs'](plan, snap, raw)
        assert cases[0]['entry'] == quote
        assert cases[1]['entry'] == pytest.approx(quote*(1+sign*.0005))
        at = plan['expires_ms']
        original = {'closed_ms': at, **common.expected_settlement(plan, plan['stop'], at)}
        assert quotes['quote_outcome'](cases[0], plan, original)[0] == pytest.approx(-2)
        assert quotes['quote_outcome'](cases[1], plan, original)[0] == pytest.approx(-2)
    raw['book']['bidQty'] = '.001'
    with pytest.raises(ValueError, match='INSUFFICIENT_TOP_OF_BOOK_SIZE'):
        quotes['quote_inputs'](plan, snap, raw)
    raw['book']['time'] = now-10001
    with pytest.raises(ValueError, match='INVALID_OR_STALE_QUOTE'):
        quotes['quote_inputs'](plan, snap, raw)


@pytest.mark.parametrize(('direction', 'trend', 'expected'), [
    ('LONG', 1, True), ('LONG', 0, False), ('LONG', -1, False),
    ('SHORT', -1, True), ('SHORT', 0, False), ('SHORT', 1, False),
])
def test_sweep_hourly_alignment_requires_confirmed_trend(direction, trend, expected):
    assert pilot.h1_aligned({'direction': direction, 'hourly_trend': trend}) is expected


@pytest.mark.parametrize('variant', ['structure', 'h1'])
def test_shadow_pairs_only_new_entries_and_freezes_rule(tmp_path, monkeypatch, variant):
    monkeypatch.setattr(common, 'validate_source', lambda src: None)
    folder = tmp_path/'pilot'
    folder.mkdir()
    source = tmp_path/'shadow.sqlite3'
    p, snapshot, raw = fixtures['fixture']()
    start = p['opened_ms']-500
    with closing(sqlite3.connect(source)) as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.executescript('''
            CREATE TABLE positions (id INTEGER PRIMARY KEY, strategy TEXT, symbol TEXT, direction TEXT,
               opened_ms INTEGER, entry_mid REAL, entry REAL, stop REAL, target REAL, quantity REAL, risk_usdt REAL,
               expires_ms INTEGER, snapshot_id INTEGER, status TEXT, closed_ms INTEGER,
               exit_price REAL, net_usdt REAL, reason TEXT, costs TEXT);
            CREATE TABLE snapshots (id INTEGER PRIMARY KEY, symbol TEXT, bar_ms INTEGER, observed_ms INTEGER, raw BLOB);
        ''')
        p.update(strategy=pilot.STRATEGY, expires_ms=p['opened_ms']+6*3600000)
        p['quantity'] = common.quantity(p)
        close_at = (p['opened_ms']//60000+3)*60000-1

        def add(trade_id, kept, trigger, reason):
            current = dict(p, id=trade_id, snapshot_id=trade_id)
            raw['15m'][-1][4] = '103.985' if kept else '103.1'
            metrics = common.expected_settlement(current, trigger, close_at)
            db.execute('INSERT INTO positions VALUES (' + ','.join('?' for _ in range(19)) + ')',
                       (*[current[k] for k in common.PLAN_FIELDS], 'CLOSED', close_at,
                        metrics['exit_price'], metrics['net_usdt'], reason, json.dumps(metrics['costs'])))
            db.execute('INSERT INTO snapshots VALUES (?,?,?,?,?)',
                       (trade_id, snapshot['symbol'], snapshot['bar_ms'], snapshot['observed_ms'],
                        zlib.compress(json.dumps(raw).encode())))
            db.commit()
            return metrics['net_usdt']

        add(1, True, p['target'], 'TARGET')
        (tmp_path/'status.json').write_text(json.dumps(dict(cohort=common.SOURCE_COHORT, health='OK',
                                                            generated_at_ms=start)), encoding='utf-8')
        assert pilot.run_once(source, folder, now=start, variant=variant)['source_watermark'] == 1
        expected = add(2, True, p['target'], 'TARGET')
        rejected = add(3, False, p['stop'], 'STOP')
        out = pilot.run_once(source, folder, now=close_at+1, variant=variant)
        assert out['health'] == 'OK'
        assert out['counts']['closed_pairs'] == 2
        assert out['pnl']['control_net_usdt'] == pytest.approx(expected+rejected)
        if variant == 'structure':
            assert out['counts']['accepted_closed'] == 1
            assert out['pnl']['aligned_net_usdt'] == pytest.approx(expected)
            read_status = api_sweep_structure_shadow
        else:
            assert out['counts']['accepted_closed'] == 2
            assert out['pnl']['aligned_net_usdt'] == pytest.approx(expected+rejected)
            assert out['structure']['accepted_closed'] == 1
            assert out['structure']['net_usdt'] == pytest.approx(expected)
            assert out['structure']['h1_delta_usdt'] == pytest.approx(rejected)
            read_status = api_sweep_h1_shadow
            assert api_sweep_structure_shadow(folder/'status.json', now_ms=close_at+2)['health'] == 'UNAVAILABLE'
        assert out['stress10']['aligned_net_usdt'] < expected
        assert read_status(folder/'status.json', now_ms=close_at+2)['health'] == 'OK'
        assert pilot.run_once(source, folder, now=close_at+2, variant=variant)['pnl'] == out['pnl']

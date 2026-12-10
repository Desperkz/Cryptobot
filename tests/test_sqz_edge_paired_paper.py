from contextlib import closing
import json
import sqlite3

import pytest

from paper_pilots_api import api_sqz_direction_paired, api_sqz_edge_paired
from trading_bot.research import sqz_edge_paired_paper as pilot


ENTRY = '2026-12-10 11:00:00'
CLOSE = '2026-12-10 11:01:00'


def add(db, trade_id, direction, regime, net=None, **overrides):
    meta = {
        'signal_metadata': {
            **pilot.SOURCE_PROFILE, 'regime': regime,
            'signal_bar_close_time': pilot.timestamp(ENTRY) - 1, **overrides,
        },
        'paper_execution_summary': None if net is None else {
            'gross_pnl': str(net + .75), 'fees': '.5',
            'slippage_cost': '.375', 'funding_cost': '-.125', 'net_pnl': str(net),
        },
    }
    db.execute('INSERT INTO trades VALUES (?,?,?,?,?,?,?,?,?,?)', (
        trade_id, ENTRY, 'ETHUSDT', direction, 'PAPER_TRADING', json.dumps(meta),
        'OPEN' if net is None else 'CLOSED', None if net is None else CLOSE, net, 12.5,
    ))
    db.commit()


@pytest.fixture
def setup(tmp_path):
    data = tmp_path / 'data'
    data.mkdir()
    source = tmp_path / 'core.sqlite3'
    with closing(sqlite3.connect(source)) as db:
        db.execute('PRAGMA journal_mode=WAL')
        db.execute('''CREATE TABLE trades (id INTEGER PRIMARY KEY, created_at TEXT, symbol TEXT, direction TEXT,
                   mode TEXT, metadata TEXT, status TEXT, closed_at TEXT, realized_pnl REAL, risk_amount REAL)''')
        yield db, source, data


@pytest.mark.parametrize(('direction', 'regime', 'kept'), [
    ('LONG', 'TREND_DOWN', 0), ('SHORT', 'TREND_UP', 0), ('LONG', 'TREND_UP', 1),
    ('SHORT', 'TREND_DOWN', 1), ('LONG', 'RANGE', 1), ('SHORT', 'UNKNOWN', 1),
])
def test_direction_on_new_source_entry(setup, direction, regime, kept):
    db, source, data = setup
    now = pilot.timestamp(ENTRY)
    assert pilot.run_once(source, data, now)['counts']['decided'] == 0
    add(db, 1, direction, regime)
    result = pilot.run_once(source, data, now + 30000)
    assert result['health'] == 'OK'
    assert result['counts']['open_controls'] == 1
    assert result['counts']['kept'] == kept


def test_paired_history_costs_and_api(setup, monkeypatch):
    db, source, data = setup
    now = pilot.timestamp(ENTRY)
    add(db, 1, 'LONG', 'TREND_DOWN', 999)
    assert pilot.run_once(source, data, now)['source_watermark'] == 1
    add(db, 2, 'LONG', 'TREND_DOWN', -12)
    add(db, 3, 'SHORT', 'TREND_UP', 4)
    add(db, 4, 'SHORT', 'TREND_DOWN', 7)
    add(db, 5, 'LONG', 'RANGE', -5)
    add(db, 6, 'LONG', 'TREND_DOWN')
    real_closed_pnl = pilot.closed_pnl

    def ensure_decision_saved(row, as_of):
        with closing(sqlite3.connect(data / 'pairs.sqlite3')) as local:
            assert local.execute('SELECT kept FROM pairs WHERE id=?', (row['id'],)).fetchone() is not None
        return real_closed_pnl(row, as_of)

    monkeypatch.setattr(pilot, 'closed_pnl', ensure_decision_saved)
    result = pilot.run_once(source, data, now + 65000)
    assert result['counts'] == dict(
        decided=5, kept=2, rejected=3, closed_pairs=4, open_controls=1, accepted_closed=2, unknown=0,
    )
    assert result['pnl'] == dict(
        control_net_usdt=-6, aligned_net_usdt=2, delta_usdt=8, avoided_losses_usdt=12, missed_profits_usdt=4,
    )
    assert pilot.run_once(source, data, now + 95000)['pnl'] == result['pnl']
    assert api_sqz_edge_paired(data / 'status.json', now_ms=now + 96000)['health'] == 'OK'
    assert api_sqz_direction_paired(data / 'status.json', now_ms=now + 96000)['health'] == 'UNAVAILABLE'


def test_profile_drift_bad_pnl_and_entry_mutation(setup):
    db, source, data = setup
    now = pilot.timestamp(ENTRY)
    pilot.run_once(source, data, now)
    add(db, 1, 'LONG', 'RANGE', 1, strategy_logic_version='new-sqz')
    add(db, 2, 'LONG', 'RANGE', 3)
    add(db, 3, 'LONG', 'RANGE')
    add(db, 4, 'LONG', 'RANGE', 10, signal_bar_close_time=now + 3600000)
    db.execute('UPDATE trades SET realized_pnl=-4 WHERE id=2')
    db.commit()
    snap = pilot.run_once(source, data, now + 65000)
    assert snap['counts']['open_controls'] == 1
    db.execute("UPDATE trades SET direction='SHORT' WHERE id=3")
    db.commit()
    snap = pilot.run_once(source, data, now + 95000)
    assert snap['health'] == 'DEGRADED'
    assert snap['excluded_by_reason'] == dict(
        PROFILE_CHANGED=1, INVALID_SOURCE_OUTCOME=1, INVALID_SIGNAL_CANDLE=1, SOURCE_ENTRY_CHANGED=1,
    )
    assert snap['counts']['closed_pairs'] == 0


def test_source_entry_authorizer(setup):
    _, source, _ = setup
    with closing(pilot.base.readonly(source)) as db:
        db.set_authorizer(pilot.allow_entry_reads)
        with pytest.raises(sqlite3.DatabaseError, match='prohibited'):
            db.execute('SELECT realized_pnl FROM trades')

"""Compare new main-bot paper SQZ entries with the same entries filtered by 4H."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import hashlib
import json
import math
from pathlib import Path
import sqlite3
import time

from . import sqz_entry_quality_shadow as base
from .sqz_forward_paired import direction_decision

STUDY = 'sqz-edge-paired-paper-v1'
COHORT = '2026-12-10-sqz-edge-paired-paper-v1'
SOURCE_PROFILE = {
    'strategy': 'SQUEEZE_BREAKOUT',
    'strategy_logic_version': 'sqz_edge_v1',
    'sqz_admission_profile': 'edge_v1',
    'market_data_epoch': '2026-10-14T08:07:56+00:00',
    'exit_profile_signature': 'TP1:1.0R@0.25/BE|TP2:1.6R@0.35/TR|RUNNER:2.2R@0.4/TR',
}
SOURCE_FIELDS = (*SOURCE_PROFILE, 'regime', 'signal_bar_close_time')
INPUT_COLUMNS = 'id,created_at,symbol,direction,mode,' + ','.join(
    f"CASE WHEN json_valid(metadata) THEN json_extract(metadata,'$.signal_metadata.{key}') END AS {key}"
    for key in SOURCE_FIELDS
)
OUTCOME_COLUMNS = """status,closed_at,realized_pnl,
    CASE WHEN json_valid(metadata) THEN json_extract(metadata,'$.paper_execution_summary') END AS execution"""
OPEN_STATES = {'ACCEPTED', 'OPEN', 'ACTIVE'}


def timestamp(value):
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return int(stamp.timestamp() * 1000)


def fingerprint(row):
    return hashlib.sha256(json.dumps(tuple(row)[:5 + len(SOURCE_FIELDS)]).encode()).hexdigest()


def manifest(source):
    paths = [Path(__file__), Path(base.__file__),
             Path(__file__).with_name('sqz_forward_paired.py')]
    stat = source.stat()
    return {
        'cohort': COHORT,
        'profile': SOURCE_PROFILE,
        'source': str(source),
        'source_file': [stat.st_dev, stat.st_ino],
        'code_sha256': {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in paths},
    }


def allow_entry_reads(action, table, column, *_):
    if action == sqlite3.SQLITE_READ and table == 'trades' and column not in (
            'id', 'created_at', 'symbol', 'direction', 'mode', 'metadata', ''):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK


def read_inputs(db, source, identity, now):
    with closing(base.readonly(source)) as src:
        src.set_authorizer(allow_entry_reads)
        src.execute('BEGIN')
        watermark = src.execute('SELECT coalesce(max(id),0) FROM trades').fetchone()[0]
        row = db.execute('SELECT value FROM meta WHERE key=?', ('registration',)).fetchone()
        if row is None:
            registration = {'registered_ms': now, 'source_watermark': watermark, 'identity': identity}
            with db:
                db.executemany('INSERT INTO meta VALUES (?,?)', (
                    ('registration', json.dumps(registration)), ('cursor', watermark),
                ))
            return registration
        registration = json.loads(row[0])
        if identity != registration['identity']:
            raise ValueError('SOURCE_OR_STUDY_CHANGED')
        cursor = int(db.execute("SELECT value FROM meta WHERE key='cursor'").fetchone()[0])
        if watermark < cursor:
            raise ValueError('SOURCE_REWOUND')
        rows = src.execute(f'SELECT {INPUT_COLUMNS} FROM trades WHERE id>? ORDER BY id LIMIT 128',
                           (cursor,)).fetchall()
    with db:
        for row in rows:
            if row['mode'] == 'PAPER_TRADING' and row['strategy'] in (None, SOURCE_PROFILE['strategy']):
                kept, error = entry_decision(row, registration['registered_ms'], now)
                db.execute('INSERT INTO pairs (id,input_hash,kept,error) VALUES (?,?,?,?)',
                           (row['id'], fingerprint(row), kept, error))
            cursor = row['id']
        db.execute("UPDATE meta SET value=? WHERE key='cursor'", (cursor,))
    return registration


def entry_decision(row, start, now):
    try:
        opened = timestamp(row['created_at'])
    except (ValueError, TypeError, OverflowError, OSError):
        return None, 'INVALID_ENTRY_TIME'
    if opened < start // 1000 * 1000:
        return None, 'PRE_REGISTRATION'
    if any(row[key] is None for key in SOURCE_PROFILE):
        return None, 'MISSING_PROFILE'
    if any(row[key] != value for key, value in SOURCE_PROFILE.items()):
        return None, 'PROFILE_CHANGED'
    candle = row['signal_bar_close_time']
    if type(candle) is not int or not 0 < candle <= min(opened + 999, now):
        return None, 'INVALID_SIGNAL_CANDLE'
    try:
        return int(direction_decision(row)['kept']), None
    except ValueError:
        return None, 'INVALID_DIRECTION_OR_REGIME'


def closed_pnl(row, now):
    if not timestamp(row['created_at']) <= timestamp(row['closed_at']) <= now + 1000:
        raise ValueError('INVALID_CLOSE_TIME')
    execution = json.loads(row['execution'])
    net = base.finite(row['realized_pnl'])
    gross, fees, slip, funding, recorded_net = (
        base.finite(execution[key]) for key in ('gross_pnl', 'fees', 'slippage_cost', 'funding_cost', 'net_pnl')
    )
    if (min(fees, slip) < 0 or not math.isclose(gross-fees-slip-funding, recorded_net, abs_tol=1e-5)
            or not math.isclose(net, recorded_net, abs_tol=1e-5)):
        raise ValueError('SOURCE_PNL_MISMATCH')
    return net


def read_outcomes(db, source, now):
    pending = db.execute('SELECT id,input_hash FROM pairs WHERE error IS NULL AND net IS NULL ORDER BY id').fetchall()
    updates = []
    with closing(base.readonly(source)) as src:
        src.execute('BEGIN')
        for trade_id, expected in pending:
            row = src.execute(f'SELECT {INPUT_COLUMNS},{OUTCOME_COLUMNS} FROM trades WHERE id=?',
                              (trade_id,)).fetchone()
            if row is None or fingerprint(row) != expected:
                updates.append((None, 'SOURCE_ENTRY_CHANGED', trade_id))
            elif row['status'] == 'CLOSED':
                try:
                    updates.append((closed_pnl(row, now), None, trade_id))
                except (ValueError, TypeError, KeyError, OverflowError, OSError):
                    updates.append((None, 'INVALID_SOURCE_OUTCOME', trade_id))
            elif row['status'] not in OPEN_STATES:
                updates.append((None, 'UNSUPPORTED_SOURCE_STATUS', trade_id))
    with db:
        db.executemany('UPDATE pairs SET net=?,error=? WHERE id=?', updates)


def status(db, registration, now, errors):
    counts = dict(decided=0, kept=0, rejected=0, closed_pairs=0, open_controls=0, accepted_closed=0, unknown=0)
    pnl = dict(control_net_usdt=0., aligned_net_usdt=0., avoided_losses_usdt=0., missed_profits_usdt=0.)
    exclusions = {}
    for kept, net, error in db.execute('SELECT kept,net,error FROM pairs ORDER BY id'):
        if error:
            exclusions[error] = exclusions.get(error, 0) + 1
            if error != 'PRE_REGISTRATION':
                counts['unknown'] += 1
            continue
        counts['decided'] += 1
        counts['kept' if kept else 'rejected'] += 1
        if net is None:
            counts['open_controls'] += 1
            continue
        counts['closed_pairs'] += 1
        pnl['control_net_usdt'] += net
        if kept:
            counts['accepted_closed'] += 1
            pnl['aligned_net_usdt'] += net
        else:
            pnl['avoided_losses_usdt'] += max(-net, 0.)
            pnl['missed_profits_usdt'] += max(net, 0.)
    pnl['delta_usdt'] = pnl['aligned_net_usdt'] - pnl['control_net_usdt']
    return {
        'study': STUDY, 'cohort': COHORT, 'mode': 'LOCAL_PAPER_ONLY',
        'order_capability': False, 'automatic_promotion': False, 'combined_with_main_balance': False,
        'registered_ms': registration['registered_ms'], 'source_watermark': registration['source_watermark'],
        'profile': SOURCE_PROFILE, 'generated_at_ms': now, 'counts': counts, 'pnl': pnl,
        'health': 'DEGRADED' if errors or counts['unknown'] else 'OK',
        'errors': errors, 'excluded_by_reason': exclusions,
    }


def run_once(source, directory, now=None):
    source = Path(source).resolve(strict=True)
    directory = Path(directory).resolve()
    if directory == source.parent:
        raise ValueError('REQUIRE_SEPARATE_DATABASE')
    now = time.time_ns() // 1_000_000 if now is None else now
    with closing(sqlite3.connect(directory / 'pairs.sqlite3')) as db:
        db.executescript('''
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS pairs (
                id INTEGER PRIMARY KEY, input_hash TEXT NOT NULL, kept INTEGER, net REAL, error TEXT
            );
        ''')
        errors = []
        try:
            registration = read_inputs(db, source, manifest(source), now)
            read_outcomes(db, source, now)
        except (OSError, sqlite3.Error, ValueError) as exc:
            row = db.execute("SELECT value FROM meta WHERE key='registration'").fetchone()
            if row is None:
                raise
            registration = json.loads(row[0])
            errors.append(str(exc)[:160])
        snapshot = status(db, registration, now, errors)
        base.write_status(directory, snapshot)
        return snapshot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source-db', type=Path, required=True)
    parser.add_argument('--data-dir', type=Path, required=True)
    args = parser.parse_args()
    snapshot = run_once(args.source_db, args.data_dir)
    print(json.dumps({key: snapshot[key] for key in ('health', 'counts', 'errors')}))
    return 1 if snapshot['errors'] else 0


if __name__ == '__main__':
    raise SystemExit(main())

"""Prospective matched Shadow tests of the sweep entry rules."""
import argparse
from contextlib import closing
import hashlib
import json
from pathlib import Path
import sqlite3
import time

from . import diversified_v4_common as common
from . import diversified_v4_gates as gates
from . import diversified_source_snapshots as snapshots

STUDY = 'sweep-structure-shadow-v1'
COHORT = '2026-12-10-' + STUDY
H1_STUDY = 'sweep-h1-shadow-v1'
H1_COHORT = '2026-12-14-' + H1_STUDY
STUDIES = {'structure': (STUDY, COHORT), 'h1': (H1_STUDY, H1_COHORT)}
STRATEGY = 'SWEEP_RECLAIM_V3'
OUTCOME_FIELDS = 'status,closed_ms,exit_price,net_usdt,reason,costs'


def identity(source, cohort=COHORT):
    files = (Path(__file__), Path(common.__file__), Path(gates.__file__), Path(snapshots.__file__))
    stat = source.stat()
    return {'cohort': cohort, 'source': str(source), 'source_file': [stat.st_dev, stat.st_ino],
            'code': {path.name: hashlib.sha256(path.read_bytes()).hexdigest() for path in files}}


def source_status(source, now):
    value = json.loads(source.with_name('status.json').read_bytes())
    if (value['cohort'] != common.SOURCE_COHORT or value['health'] != 'OK'
            or not -1000 <= now - value['generated_at_ms'] <= 900000):
        raise ValueError('SOURCE_NOT_FRESH_AND_HEALTHY')


def h1_aligned(features):
    trend, direction = features['hourly_trend'], features['direction']
    if type(trend) is not int or trend not in (-1, 0, 1) or direction not in ('LONG', 'SHORT'):
        raise ValueError('INVALID_HOURLY_DIRECTION')
    return trend == (1 if direction == 'LONG' else -1)


def collect(db, source, fixed, now, *, compare_h1=False):
    with closing(common.readonly(source)) as src:
        src.set_authorizer(snapshots.entry_only)
        common.validate_source(src)
        watermark = src.execute('SELECT coalesce(max(id),0) FROM positions').fetchone()[0]
        row = db.execute("SELECT value FROM meta WHERE key='registration'").fetchone()
        if row is None:
            registration = {'registered_ms': now, 'source_watermark': watermark, 'identity': fixed}
            with db:
                db.executemany('INSERT INTO meta VALUES (?,?)',
                               (('registration', json.dumps(registration)), ('cursor', watermark)))
            return registration
        registration = json.loads(row[0])
        if registration['identity'] != fixed:
            raise ValueError('SOURCE_OR_STUDY_CHANGED')
        cursor = int(db.execute("SELECT value FROM meta WHERE key='cursor'").fetchone()[0])
        if watermark < cursor:
            raise ValueError('SOURCE_WATERMARK_REWOUND')
        fields = ','.join(common.PLAN_FIELDS)
        rows = src.execute(f'SELECT {fields} FROM positions WHERE id>? AND strategy=? ORDER BY id LIMIT 32',
                           (cursor, STRATEGY)).fetchall()
        observations = []
        structure = []
        for row in rows:
            plan = dict(row)
            if plan['opened_ms'] > now:
                break
            cursor = plan['id']
            if plan['opened_ms'] < registration['registered_ms']:
                continue
            try:
                snapshot, raw = snapshots.saved_snapshot(src, plan['snapshot_id'])
                common.validate_plan(plan, snapshot, now)
                features = gates.extract(plan, snapshot, raw)
                structural_pass = gates.evaluate(features)['accepted']
                kept = h1_aligned(features) if compare_h1 else structural_pass
                observations.append((cursor, common.digest(plan), int(kept), None))
                if compare_h1:
                    structure.append((cursor, int(structural_pass)))
            except (ValueError, KeyError, TypeError, OverflowError) as exc:
                observations.append((cursor, common.digest(plan), None, str(exc)[:160]))
        if len(rows) < 32 and not any(row['opened_ms'] > now for row in rows):
            cursor = watermark
    with db:
        db.executemany('INSERT INTO pairs (id,plan_hash,kept,error) VALUES (?,?,?,?)', observations)
        db.executemany('INSERT INTO structure_decisions VALUES (?,?)', structure)
        db.execute("UPDATE meta SET value=? WHERE key='cursor'", (cursor,))
    return registration


def settle(db, source, now):
    pending = db.execute('SELECT id,plan_hash FROM pairs WHERE error IS NULL AND net IS NULL').fetchall()
    if not pending:
        return
    updates = []
    fields = ','.join(common.PLAN_FIELDS)
    with closing(common.readonly(source)) as src:
        common.validate_source(src)
        for trade_id, fingerprint in pending:
            row = src.execute(f'SELECT {fields},{OUTCOME_FIELDS} FROM positions WHERE id=?',
                              (trade_id,)).fetchone()
            try:
                if row is None:
                    raise ValueError('SOURCE_PLAN_MISSING')
                plan = {key: row[key] for key in common.PLAN_FIELDS}
                if common.digest(plan) != fingerprint:
                    raise ValueError('SOURCE_PLAN_CHANGED')
                result = common.validate_control(plan, row, now)
                if result is not None:
                    side = 1 if plan['direction'] == 'LONG' else -1
                    trigger = result['exit_price'] / (1 - side * .0005)
                    stressed = common.expected_settlement(plan, trigger, result['closed_ms'], 10)
                    updates.append((result['net_usdt'], stressed['net_usdt'], None, trade_id))
            except (ValueError, KeyError, TypeError, OverflowError) as exc:
                updates.append((None, None, str(exc)[:160], trade_id))
    with db:
        db.executemany('UPDATE pairs SET net=?,stress_net=?,error=? WHERE id=?', updates)


def summarize(db, registration, now, errors, *, variant):
    counts = dict(decided=0, kept=0, rejected=0, closed_pairs=0, open_controls=0, accepted_closed=0, unknown=0)
    pnl = dict(control_net_usdt=0., aligned_net_usdt=0., avoided_losses_usdt=0., missed_profits_usdt=0.)
    stress = dict(control_net_usdt=0., aligned_net_usdt=0.)
    exclusions = {}
    for kept, net, stressed, error in db.execute('SELECT kept,net,stress_net,error FROM pairs ORDER BY id'):
        if error is not None:
            counts['unknown'] += 1
            exclusions[error] = exclusions.get(error, 0) + 1
            continue
        counts['decided'] += 1
        counts['kept' if kept else 'rejected'] += 1
        if net is None:
            counts['open_controls'] += 1
            continue
        counts['closed_pairs'] += 1
        pnl['control_net_usdt'] += net
        stress['control_net_usdt'] += stressed
        if kept:
            counts['accepted_closed'] += 1
            pnl['aligned_net_usdt'] += net
            stress['aligned_net_usdt'] += stressed
        else:
            pnl['avoided_losses_usdt'] += max(0., -net)
            pnl['missed_profits_usdt'] += max(0., net)
    for metrics in (pnl, stress):
        metrics['delta_usdt'] = metrics['aligned_net_usdt'] - metrics['control_net_usdt']
    study, cohort = STUDIES[variant]
    result = {'study': study, 'cohort': cohort, 'mode': 'SHADOW', 'order_capability': False,
            'automatic_promotion': False, 'combined_with_main_balance': False,
            'registered_ms': registration['registered_ms'], 'source_watermark': registration['source_watermark'],
            'generated_at_ms': now, 'counts': counts, 'pnl': pnl, 'stress10': stress,
            'health': 'DEGRADED' if errors or counts['unknown'] else 'OK',
            'errors': errors, 'excluded_by_reason': exclusions}
    if variant == 'h1':
        kept, closed, net, stress_net = db.execute('''
            SELECT count(*),count(p.net),coalesce(sum(p.net),0),coalesce(sum(p.stress_net),0)
            FROM pairs AS p JOIN structure_decisions AS s ON s.id=p.id
            WHERE p.error IS NULL AND s.kept=1
        ''').fetchone()
        result['structure'] = {
            'kept': kept, 'accepted_closed': closed, 'net_usdt': net, 'stress10_net_usdt': stress_net,
            'h1_delta_usdt': pnl['aligned_net_usdt'] - net,
        }
    return result


def run_once(source, directory, *, now=None, variant='structure'):
    _, cohort = STUDIES[variant]
    source = Path(source).resolve(strict=True)
    directory = Path(directory).resolve(strict=True)
    if directory == source.parent:
        raise ValueError('REQUIRE_SEPARATE_DATABASE')
    now = time.time_ns() // 1_000_000 if now is None else now
    with closing(sqlite3.connect(directory / 'pairs.sqlite3')) as db:
        db.executescript('''
            CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS pairs (
                id INTEGER PRIMARY KEY, plan_hash TEXT NOT NULL, kept INTEGER,
                net REAL, stress_net REAL, error TEXT
            );
            CREATE TABLE IF NOT EXISTS structure_decisions (id INTEGER PRIMARY KEY, kept INTEGER NOT NULL);
        ''')
        errors = []
        try:
            source_status(source, now)
            registration = collect(db, source, identity(source, cohort), now, compare_h1=variant == 'h1')
            settle(db, source, now)
        except (OSError, sqlite3.Error, ValueError, TypeError, KeyError) as exc:
            row = db.execute("SELECT value FROM meta WHERE key='registration'").fetchone()
            if row is None:
                raise
            registration = json.loads(row[0])
            errors.append(str(exc)[:160])
        if registration['identity']['cohort'] != cohort:
            raise ValueError('WRONG_STUDY_DIRECTORY')
        snapshot = summarize(db, registration, now, errors, variant=variant)
        target = directory / 'status.json'
        tmp = target.with_suffix('.tmp')
        tmp.write_text(json.dumps(snapshot, allow_nan=False), encoding='utf-8')
        tmp.replace(target)
        return snapshot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--data-dir', required=True, type=Path)
    parser.add_argument('--variant', choices=STUDIES, default='structure')
    args = parser.parse_args()
    status = run_once(common.SOURCE, args.data_dir, variant=args.variant)
    print(json.dumps({key: status[key] for key in ('health', 'counts', 'errors')}))
    return 1 if status['errors'] else 0


if __name__ == '__main__':
    raise SystemExit(main())

"""Prospective, read-only SQZ comparisons using verified source candle times."""
import argparse
from contextlib import closing
from functools import partial
import hashlib
import json
from pathlib import Path
import time

from . import sqz_entry_quality_shadow as base

HOUR = 3600000
REGIMES = frozenset({'TREND_UP', 'TREND_DOWN', 'RANGE', 'MOMENTUM', 'UNKNOWN',
                     'HIGH_VOLATILITY', 'LOW_VOLATILITY'})
QUALITY = '2026-12-10-sqz-entry-quality-v2'
DIRECTION = '2026-12-10-sqz-direction-paired-paper-v1'
MODES = {'quality': ('sqz-entry-quality-shadow-v2', QUALITY, 'SHADOW'),
         'direction': ('sqz-direction-paired-paper-v1', DIRECTION, 'LOCAL_PAPER_ONLY')}


def source_frame_hash(frames):
    compact = json.dumps(frames, sort_keys=True, separators=(',', ':'), default=str)
    return hashlib.sha256(compact.encode()).hexdigest()


def resolve_source_hour(payload):
    """Return the actual last H1 close recorded by the frozen producer."""
    evidence = payload['evidence']
    frames = evidence['closed_frames']
    if source_frame_hash(frames) != evidence.get('closed_frames_sha256'):
        raise ValueError('SOURCE_CLOSED_FRAME_HASH_MISMATCH')
    bars = frames['1h']
    if not isinstance(bars, list) or not 2 <= len(bars) <= 500:
        raise ValueError('INSUFFICIENT_SOURCE_H1_FRAME')
    previous, last = bars[-2:]
    opened = base.integer(last['open_time'])
    closed = base.integer(last['close_time'])
    before = base.integer(previous['close_time'])
    if (opened < 0 or opened % HOUR or closed != opened + HOUR - 1 or before != opened - 1
            or base.integer(previous['open_time']) != opened - HOUR):
        raise ValueError('INVALID_SOURCE_H1_GRID')
    metadata = payload['signal']['metadata']
    signal = base.integer(metadata['signal_bar_close_time'])
    observed = base.integer(payload['observed_ms'])
    if not 0 <= signal - closed < HOUR or closed > observed or signal > observed:
        raise ValueError('SOURCE_H1_FUTURE_OR_STALE')
    explicit = metadata.get('source_hour_close_time')
    if explicit is not None and base.integer(explicit) != closed:
        raise ValueError('SOURCE_H1_METADATA_CONFLICT')
    return closed


def direction_decision(plan):
    regime = plan['regime']
    if regime not in REGIMES or plan['direction'] not in ('LONG', 'SHORT'):
        raise ValueError('INVALID_DIRECTION_OR_REGIME')
    rejected = (plan['direction'], regime) in {('LONG', 'TREND_DOWN'), ('SHORT', 'TREND_UP')}
    return {'kept': not rejected, 'regime': regime, 'direction': plan['direction'],
            'reason': 'COUNTERTREND_4H' if rejected else 'DIRECTION_ALLOWED'}


def direction_status(db, registration, now, errors=()):
    counts = dict(decided=0, kept=0, rejected=0, closed_pairs=0, open_controls=0, accepted_closed=0,
                  unknown=db.execute("SELECT count(*) FROM excluded WHERE reason<>'PRE_REGISTRATION'").fetchone()[0])
    pnl = dict(control_net_usdt=0., aligned_net_usdt=0., avoided_losses_usdt=0., missed_profits_usdt=0.)
    gains = losses = 0.
    for row in db.execute('SELECT decision,control_result,error FROM sources ORDER BY id'):
        if row['error']:
            counts['unknown'] += 1
            continue
        kept = json.loads(row['decision'])['kept']
        counts['decided'] += 1
        counts['kept' if kept else 'rejected'] += 1
        if row['control_result'] is None:
            counts['open_controls'] += 1
            continue
        counts['closed_pairs'] += 1
        net = base.finite(json.loads(row['control_result'])['model_pnl_usdt'])
        pnl['control_net_usdt'] += net
        if kept:
            counts['accepted_closed'] += 1
            pnl['aligned_net_usdt'] += net
            gains += max(net, 0)
            losses += max(-net, 0)
        else:
            pnl['avoided_losses_usdt'] += max(-net, 0)
            pnl['missed_profits_usdt'] += max(net, 0)
    pnl['delta_usdt'] = pnl['aligned_net_usdt'] - pnl['control_net_usdt']
    pnl['aligned_profit_factor'] = gains/losses if losses else None
    elapsed = (now-registration['registered_ms'])/base.DAY
    return {'registered_ms': registration['registered_ms'], 'generated_at_ms': now,
            'health': 'DEGRADED' if errors or counts['unknown'] else 'OK', 'errors': list(errors),
            'counts': counts, 'pnl': pnl,
            'review': {'elapsed_days': elapsed, 'required_days': 14, 'required_closed_pairs': 50,
                       'ready': elapsed >= 14 and counts['closed_pairs'] >= 50}}


def identity(kind, source):
    study, cohort, mode = MODES[kind]
    method = 'volume>=2.5 and normalized breakout>=0.3' if kind == 'quality' else 'Reject shorts in TREND_UP and longs in TREND_DOWN'
    paths = (Path(__file__), Path(base.__file__), Path(__file__).with_name('paper_execution.py'))
    return {'rule': {'study': study, 'cohort': cohort, 'mode': mode, 'method': method,
                     'control': 'Future FIRST_OBSERVATION/BASELINE_2R, same recorded entry, stop, occupancy and costs',
                     'timestamp': 'Verify recorded H1 grid and closed-frame SHA256; do not evaluate old source IDs',
                     'automatic_promotion': False, 'order_capability': False},
            'code_sha256': {file.name: hashlib.sha256(file.read_bytes()).hexdigest() for file in paths},
            'source_path': str(source.resolve())}


def run_once(kind, source, directory, init_only=False):
    source, directory = Path(source), Path(directory)
    if directory.resolve() == source.parent.resolve():
        raise ValueError('REQUIRE_SEPARATE_DATABASE')
    fixed = identity(kind, source)
    choose = base.quality_decision if kind == 'quality' else direction_decision
    decode = partial(base.decode_observation, resolve_hour=resolve_source_hour)
    collect = partial(base.ingest, decoder=decode, decide=choose)
    summarize = base.status if kind == 'quality' else direction_status
    db, registration = base.open_store(directory, source, None, None, fixed_identity=fixed)
    with closing(db):
        now = time.time_ns()//1000000
        try:
            if init_only:
                with closing(base.readonly(source)) as src:
                    telemetry, errors = base.producer_health(src, now)
                snapshot = summarize(db, registration, now, errors)
                snapshot['source_health'] = telemetry
            else:
                snapshot = base.cycle(db, source, registration, now, ingest_rows=collect, build_status=summarize)
        except (ValueError, OSError, KeyError) as exc:
            snapshot = summarize(db, registration, now, [{'error': str(exc)[:240]}])
        study, cohort, mode = MODES[kind]
        snapshot.update(study=study, cohort=cohort, mode=mode, order_capability=False,
                        automatic_promotion=False, combined_with_main_balance=False,
                        source_watermark=registration['source_watermark'])
        base.write_status(directory, snapshot)
        return snapshot


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('study', choices=MODES)
    parser.add_argument('--source-db', type=Path, required=True)
    parser.add_argument('--data-dir', type=Path, required=True)
    parser.add_argument('--init-only', action='store_true')
    args = parser.parse_args()
    result = run_once(args.study, args.source_db, args.data_dir, args.init_only)
    print(base.canonical(result))
    # Explicit health is tracked in status, independently of historical unknowns.
    raise SystemExit(1 if result['errors'] else 0)

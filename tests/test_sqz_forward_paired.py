from contextlib import closing
from functools import partial
import hashlib
import json
import sqlite3
import zlib

import pytest
from paper_pilots_api import api_sqz_direction_paired

from trading_bot.research import sqz_entry_quality_shadow as base
from trading_bot.research import sqz_forward_paired as observer

from test_sqz_entry_quality_shadow import NOW, OBSERVED, REGISTERED, add, source  # noqa: F401


def set_frames(path, sid, regime=None, change=None):
    """Fixture resembling the frozen deployed producer with no explicit H1."""
    with sqlite3.connect(path) as db:
        payload = json.loads(zlib.decompress(db.execute(
            'SELECT payload_zlib FROM observations WHERE id=?', (sid,)
        ).fetchone()[0]))
        metadata = payload['signal']['metadata']
        metadata.pop('source_hour_close_time')
        if regime is not None:
            metadata['regime'] = regime
        bars = [{'open_time': -observer.HOUR, 'close_time': -1},
                {'open_time': 0, 'close_time': REGISTERED-1}]
        frames = {'1h': bars}
        metadata_hash = observer.source_frame_hash(frames)
        payload['evidence'].update(closed_frames=frames, closed_frames_sha256=metadata_hash)
        if change:
            change(payload)
        raw = base.canonical(payload).encode()
        db.execute('UPDATE observations SET payload_zlib=?,payload_sha256=? WHERE id=?',
                   (zlib.compress(raw), hashlib.sha256(raw).hexdigest(), sid))


def test_verified_hour_and_paired_direction_use_future_observations(tmp_path, source):  # noqa: F811
    directory = tmp_path / 'isolated-paper'
    add(source, pid=1, pnl=999)
    db, registration = base.open_store(directory, source, None, None, REGISTERED,
                                       fixed_identity=observer.identity('direction', source))
    add(source, pid=2, pnl=-2)
    add(source, pid=3, direction='SHORT', pnl=3)
    add(source, pid=4, pnl=999, state='OPEN')
    set_frames(source, 2, 'TREND_DOWN')
    set_frames(source, 3, 'TREND_DOWN')
    set_frames(source, 4, 'MOMENTUM')
    collect = partial(base.ingest, decoder=partial(base.decode_observation, resolve_hour=observer.resolve_source_hour),
                      decide=observer.direction_decision)
    value = base.cycle(db, source, registration, NOW, ingest_rows=collect, build_status=observer.direction_status)
    assert value['health'] == 'OK'
    assert value['counts']['closed_pairs'] == 2 and value['counts']['open_controls'] == 1
    assert value['counts']['accepted_closed'] == 1
    assert value['pnl']['control_net_usdt'] == 1 and value['pnl']['aligned_net_usdt'] == 3
    assert value['pnl']['avoided_losses_usdt'] == 2
    assert [r[0] for r in db.execute('SELECT id FROM sources ORDER BY id')] == [2, 3, 4]
    observation = json.loads(db.execute('SELECT provenance FROM sources WHERE id=2').fetchone()[0])['observation']
    assert observation['source_hour_close_time'] == REGISTERED-1
    db.close()
    value.update(study='sqz-direction-paired-paper-v1', cohort=observer.DIRECTION,
                 mode='LOCAL_PAPER_ONLY', order_capability=False, automatic_promotion=False,
                 combined_with_main_balance=False)
    path = directory / 'status.json'
    path.write_text(json.dumps(value), encoding='utf-8')
    assert api_sqz_direction_paired(path, now_ms=NOW)['pnl']['delta_usdt'] == 2
    value['pnl']['missed_profits_usdt'] = 999
    path.write_text(json.dumps(value), encoding='utf-8')
    assert api_sqz_direction_paired(path, now_ms=NOW)['health'] == 'UNAVAILABLE'


@pytest.mark.parametrize('change,error', [
    (lambda p: p['evidence']['closed_frames']['1h'][-1].update(close_time=4), 'HASH_MISMATCH'),
    (lambda p: p['signal']['metadata'].update(signal_bar_close_time=REGISTERED-2), 'FUTURE_OR_STALE'),
    (lambda p: p['signal']['metadata'].update(signal_bar_close_time=REGISTERED*2), 'FUTURE_OR_STALE'),
    (lambda p: p['signal']['metadata'].update(source_hour_close_time=REGISTERED-5), 'METADATA_CONFLICT'),
])
def test_unknown_or_conflicting_frames_cannot_be_admitted(source, change, error):  # noqa: F811
    add(source)
    set_frames(source, 1, change=change)
    with closing(base.readonly(source)) as sql:
        row = sql.execute('SELECT * FROM observations').fetchone()
        with pytest.raises(ValueError, match=error):
            base.decode_observation(row, resolve_hour=observer.resolve_source_hour)

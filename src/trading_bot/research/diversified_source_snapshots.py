"""Verified saved market snapshots and input-only access to V3 plans."""
from contextlib import closing
import hashlib
from pathlib import Path
import sqlite3

from .diversified_v4_common import PLAN_FIELDS, readonly, unpack


def entry_only(action, table, column, *_):
    if action == sqlite3.SQLITE_READ and table == 'positions' and column not in (*PLAN_FIELDS, ''):
        return sqlite3.SQLITE_DENY
    return sqlite3.SQLITE_OK

ARCHIVE = Path('/root/bot_research_storage/archives/bot_diversified_v3.sqlite3')


def saved_snapshot(source, snapshot_id, archive=ARCHIVE):
    row = source.execute('SELECT id,symbol,bar_ms,observed_ms,raw FROM snapshots WHERE id=?',
                         (snapshot_id,)).fetchone()
    if row is None:
        raise ValueError('SOURCE_SNAPSHOT_MISSING')
    fields = ('id', 'symbol', 'bar_ms', 'observed_ms')
    snapshot = {key: row[key] for key in fields}
    blob = row['raw']
    if blob is None:
        with closing(readonly(archive)) as cold:
            archived = cold.execute('SELECT * FROM archived_snapshots WHERE id=?', (snapshot_id,)).fetchone()
        if archived is None or any(archived[key] != row[key] for key in fields):
            raise ValueError('ARCHIVE_SNAPSHOT_MISMATCH')
        blob = archived['raw']
        if len(blob) != archived['raw_bytes'] or hashlib.sha256(blob).hexdigest() != archived['raw_sha256']:
            raise ValueError('ARCHIVE_BLOB_HASH_MISMATCH')
    return snapshot, unpack(blob)

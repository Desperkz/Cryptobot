"""Archive the full paper SQLite file and compact its diagnostic coverage."""
import argparse
from contextlib import closing
from datetime import datetime, timezone
import fcntl
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import time

ROOT = Path('/root/bot_mainnet_paper')
DATABASE = ROOT / 'data/mainnet_paper_lab.sqlite3'
UNIT = 'mainnet-paper-lab.service'
MIB = 1024**2
TRIGGER = 768 * MIB
KEEP_MS = 2 * 86400000
TABLES = ('meta', 'sources', 'observations', 'coverage', 'positions', 'execution_candles')
RECOVERY = ROOT / 'data/coverage-maintenance-resume'


def command(*args):
    return subprocess.run(args, check=True, capture_output=True, text=True, timeout=70).stdout.strip()


def sync_path(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def stream_hash(stream):
    checksum = hashlib.sha256()
    for block in iter(lambda: stream.read(MIB), b''):
        checksum.update(block)
    return checksum.hexdigest()


def read(path):
    conn = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=3)
    conn.execute('PRAGMA query_only=ON')
    conn.execute('PRAGMA cache_size=-1024')
    return conn


def rows_receipt(conn, table, cutoff):
    filter_sql = ' WHERE at_ms >= ?' if table == 'coverage' and cutoff is not None else ''
    args = (cutoff,) if filter_sql else ()
    checksum = hashlib.sha256()
    count = 0
    for row in conn.execute('SELECT * FROM ' + table + filter_sql + ' ORDER BY rowid', args):
        values = [hashlib.sha256(v).hexdigest() if isinstance(v, bytes) else v for v in row]
        checksum.update((json.dumps(values, separators=(',', ':'), allow_nan=False) + '\n').encode())
        count += 1
    return {'rows': count, 'sha256': checksum.hexdigest()}


def create_archive(path):
    partial = path.with_suffix('.partial')
    checksum = hashlib.sha256()
    try:
        with DATABASE.open('rb') as original, partial.open('xb') as complete:
            os.chmod(partial, 0o600)
            with gzip.GzipFile(filename=DATABASE.name, mode='wb', fileobj=complete, compresslevel=1, mtime=0) as packed:
                for block in iter(lambda: original.read(MIB), b''):
                    checksum.update(block)
                    packed.write(block)
            complete.flush()
            os.fsync(complete.fileno())
        with gzip.open(partial, 'rb') as restored:
            if stream_hash(restored) != checksum.hexdigest():
                raise ValueError('FULL_ARCHIVE_ROUND_TRIP_FAILED')
        partial.rename(path)
        sync_path(path.parent)
    finally:
        if partial.exists():
            partial.unlink()
    return checksum.hexdigest()


def compact(source, candidate, cutoff):
    with closing(read(source)) as old, closing(sqlite3.connect(candidate)) as new:
        new.execute('PRAGMA cache_size=-2048')
        schema = list(old.execute("SELECT type,name,sql FROM sqlite_schema WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' ORDER BY type DESC,name"))
        if ({name for kind, name, _ in schema if kind == 'table'} != set(TABLES)
                or any(kind not in ('table', 'index') for kind, _, _ in schema)):
            raise ValueError('SOURCE_SCHEMA_CHANGED')
        new.execute('ATTACH DATABASE ? AS original', (source.as_uri() + '?mode=ro',))
        with new:
            for kind, table, sql in schema:
                if kind != 'table':
                    continue
                new.execute(sql)
                # Keep rowid order so the logical receipts are comparable.
                suffix = ' WHERE at_ms >= ?' if table == 'coverage' else ''
                new.execute('INSERT INTO ' + table + ' SELECT * FROM original.' + table + suffix + ' ORDER BY rowid',
                            (cutoff,) if suffix else ())
            for kind, _, sql in schema:
                if kind == 'index':
                    new.execute(sql)
        before = {table: rows_receipt(old, table, cutoff) for table in TABLES}
        after = {table: rows_receipt(new, table, None) for table in TABLES}
        if before != after or new.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
            raise ValueError('COMPACT_DB_VERIFICATION_FAILED')
        return after, old.execute('SELECT count(*) FROM coverage').fetchone()[0]


def rotate(force=False):
    before_bytes = DATABASE.stat().st_size
    if before_bytes < TRIGGER and not force:
        return {'action': 'check_only', 'database_bytes': before_bytes}
    if shutil.disk_usage(DATABASE.parent).free < before_bytes + 768 * MIB:
        raise ValueError('INSUFFICIENT_FREE_SPACE_FOR_ARCHIVE_AND_COMPACT_COPY')
    if command('systemctl', 'is-active', UNIT) != 'active':
        raise ValueError('SOURCE_SERVICE_IS_NOT_ACTIVE')
    with closing(read(DATABASE)) as probe:
        active = probe.execute("SELECT count(*) FROM positions WHERE status IN ('PENDING','OPEN')").fetchone()[0]
    # Continue the normal monitor and retry at the next timer tick with no open exposure.
    if active:
        return {'action': 'deferred_open_paper_positions', 'positions': active}

    archives = ROOT / 'archives'
    archives.mkdir(mode=0o700, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%S%fZ')
    archive = archives / (stamp + '-complete.sqlite3.gz')
    candidate = DATABASE.with_name('.compact-' + stamp + '.sqlite3')
    previous = DATABASE.with_name('.previous-' + stamp + '.sqlite3')
    swapped = False
    activation_attempted = False
    RECOVERY.touch(exist_ok=False)
    sync_path(RECOVERY.parent)
    try:
        command('systemctl', 'stop', UNIT)
        with closing(sqlite3.connect(DATABASE, timeout=6)) as db:
            if db.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0]:
                raise ValueError('SOURCE_WAL_BUSY')
            if db.execute('PRAGMA journal_mode=DELETE').fetchone()[0] != 'delete':
                raise ValueError('SOURCE_JOURNAL_NOT_QUIESCED')
            if db.execute("SELECT count(*) FROM positions WHERE status IN ('PENDING','OPEN')").fetchone()[0]:
                return {'action': 'deferred_open_paper_positions'}
        archive_hash = create_archive(archive)
        cutoff = int(time.time() * 1000) - KEEP_MS
        receipt, old_coverage = compact(DATABASE, candidate, cutoff)
        if candidate.stat().st_size >= TRIGGER or receipt['coverage']['rows'] == old_coverage:
            raise ValueError('COVERAGE_ROTATION_CANNOT_CREATE_HEADROOM')
        os.chmod(candidate, DATABASE.stat().st_mode & 0o777)
        sync_path(candidate)
        if any(Path(str(DATABASE) + suffix).exists() for suffix in ('-wal', '-shm', '-journal')):
            raise ValueError('SOURCE_SIDECAR_REAPPEARED')
        os.link(DATABASE, previous)
        os.replace(candidate, DATABASE)
        swapped = True
        sync_path(DATABASE.parent)
        audit = {'action': 'rotated', 'archive': str(archive), 'archive_unpacked_sha256': archive_hash,
                 'before_bytes': before_bytes, 'after_bytes': DATABASE.stat().st_size, 'retained': receipt,
                 'coverage_rows_in_archive': old_coverage, 'coverage_cutoff_ms': cutoff}
        log = archive.with_suffix('.json')
        log.write_text(json.dumps(audit, indent=2) + '\n', encoding='utf-8')
        sync_path(log)
        sync_path(log.parent)
        activation_attempted = True
        recover()
        command('systemctl', 'is-active', UNIT)
        previous.unlink()
        return audit
    except BaseException:
        if swapped and not activation_attempted and previous.exists():
            os.replace(previous, DATABASE)
        raise
    finally:
        if candidate.exists():
            candidate.unlink()
        recover()


def recover():
    if RECOVERY.exists():
        command('systemctl', 'start', UNIT)
        RECOVERY.unlink()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--force', action='store_true')
    parser.add_argument('--recover', action='store_true')
    args = parser.parse_args()
    if args.recover:
        recover()
    else:
        with (ROOT / 'data/.coverage-maintenance.lock').open('a+b') as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            recover()
            print(json.dumps(rotate(args.force)), flush=True)

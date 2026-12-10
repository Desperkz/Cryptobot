"""Recover the candidate collector by archiving its old scan diagnostics."""
from contextlib import closing
from datetime import datetime, timezone
import gzip
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess

ROOT = Path('/root/bot_candidate_observer')
SOURCE = ROOT/'data/candidate_observer.sqlite3'
WRITER = 'sqz-candidate-observer.service'
CONSUMER = 'sqz-candidate-outcomes'
MIB = 1024**2
TABLES = ('meta', 'scans', 'coverage', 'sources', 'observations')


def cmd(*args):
    return subprocess.run(['systemctl', *args], check=True, capture_output=True,
                          text=True, timeout=50).stdout.strip()


def sync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def receipt(rows):
    h = hashlib.sha256()
    n = 0
    for row in rows:
        fields = [hashlib.sha256(v).hexdigest() if isinstance(v, bytes) else v for v in row]
        h.update((json.dumps(fields, ensure_ascii=False, separators=(',', ':')) + '\n').encode())
        n += 1
    return {'rows': n, 'sha256': h.hexdigest()}


def archive_coverage(source, cutoff, output):
    partial = output.with_suffix('.partial')
    query = 'SELECT id,scan_id,symbol,payload FROM coverage WHERE scan_id < ? ORDER BY id'
    baseline = receipt(source.execute(query, (cutoff,)))
    with partial.open('xb') as write:
        os.chmod(partial, 0o600)
        with gzip.GzipFile(fileobj=write, mode='wb', compresslevel=1, mtime=0) as packed:
            for row in source.execute(query, (cutoff,)):
                packed.write((json.dumps(list(row), ensure_ascii=False, separators=(',', ':')) + '\n').encode())
        write.flush()
        os.fsync(write.fileno())
    with gzip.open(partial, 'rt', encoding='utf-8') as restored:
        if receipt(json.loads(line) for line in restored) != baseline:
            raise ValueError('COVERAGE_ARCHIVE_ROUND_TRIP_FAILED')
    partial.rename(output)
    sync(output.parent)
    return baseline


def run():
    with closing(sqlite3.connect(SOURCE.as_uri()+'?mode=ro', uri=True, timeout=3)) as check:
        status = json.loads(check.execute("SELECT value FROM meta WHERE key='scan'").fetchone()[0])
    if status['status'] != 'PAUSED_STORAGE_LIMIT' or SOURCE.stat().st_size < 950*MIB:
        raise ValueError('COLLECTOR_NOT_PAUSED_BY_STORAGE')
    if shutil.disk_usage(SOURCE.parent).free < 2*1024*MIB:
        raise ValueError('INSUFFICIENT_HEADROOM')
    archives = ROOT/'archives'
    archives.mkdir(mode=0o700, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime('%Y%m%dT%H%M%SZ')
    output = archives/(stamp+'-coverage.jsonl.gz')
    candidate = SOURCE.with_name('.candidate-coverage-'+stamp+'.sqlite3')
    old_path = SOURCE.with_name('.previous-coverage-'+stamp+'.sqlite3')
    resumes = cmd('show', CONSUMER+'.timer', '-p', 'ActiveState', '--value') == 'active'
    try:
        cmd('stop', CONSUMER+'.timer', CONSUMER+'.service', WRITER)
        with closing(sqlite3.connect(SOURCE, timeout=8)) as src:
            if src.execute('PRAGMA wal_checkpoint(TRUNCATE)').fetchone()[0]:
                raise ValueError('SOURCE_WAL_BUSY')
            if src.execute('PRAGMA journal_mode=DELETE').fetchone()[0] != 'delete':
                raise ValueError('SOURCE_JOURNAL_NOT_QUIESCED')
            src.execute('PRAGMA query_only=ON')
            src.execute('PRAGMA cache_size=-1024')
            cutoff = max(1, src.execute('SELECT max(id) FROM scans').fetchone()[0]-576+1)
            archived = archive_coverage(src, cutoff, output)
            schema = list(src.execute("SELECT type,name,sql FROM sqlite_schema WHERE sql IS NOT NULL AND name NOT LIKE 'sqlite_%' ORDER BY type DESC,name"))
            if {name for kind,name,_ in schema if kind == 'table'} != set(TABLES) or any(
                kind not in ('table','index') for kind,_,_ in schema):
                raise ValueError('UNEXPECTED_SOURCE_SCHEMA')
            with closing(sqlite3.connect(candidate)) as new:
                new.execute('PRAGMA cache_size=-2048')
                new.execute('ATTACH DATABASE ? AS original', (SOURCE.as_uri()+'?mode=ro',))
                with new:
                    for kind, table, sql in schema:
                        if kind == 'table':
                            new.execute(sql)
                            suffix = ' WHERE scan_id >= ?' if table == 'coverage' else ''
                            new.execute('INSERT INTO '+table+' SELECT * FROM original.'+table+suffix+' ORDER BY rowid',
                                        (cutoff,) if suffix else ())
                    for kind, _, sql in schema:
                        if kind == 'index':
                            new.execute(sql)
                saved = {}
                for table in TABLES:
                    suffix = ' WHERE scan_id >= ?' if table == 'coverage' else ''
                    before = receipt(src.execute('SELECT * FROM '+table+suffix+' ORDER BY rowid',
                                                 (cutoff,) if suffix else ()))
                    if before != receipt(new.execute('SELECT * FROM '+table+' ORDER BY rowid')):
                        raise ValueError('LOGICAL_ROW_MISMATCH: '+table)
                    saved[table] = before
                if new.execute('PRAGMA quick_check').fetchone()[0] != 'ok':
                    raise ValueError('COMPACT_SQLITE_CHECK_FAILED')
                if archived['rows']+saved['coverage']['rows'] != src.execute('SELECT count(*) FROM coverage').fetchone()[0]:
                    raise ValueError('COVERAGE_COUNT_MISMATCH')
        sizes = {'before_mib': SOURCE.stat().st_size//MIB, 'after_mib': candidate.stat().st_size//MIB}
        if candidate.stat().st_size > 985*MIB:
            raise ValueError('COMPACT_COPY_HAS_NO_HEADROOM')
        os.chmod(candidate, SOURCE.stat().st_mode & 0o777)
        sync(candidate)
        if any(Path(str(SOURCE)+suffix).exists() for suffix in ('-wal','-shm','-journal')):
            raise ValueError('SOURCE_SIDECAR_REAPPEARED')
        result = {'archive': str(output), 'coverage_archived': archived, 'retained': saved, **sizes}
        report = output.with_suffix('.json')
        report.write_text(json.dumps(result, indent=2)+'\n', encoding='utf-8')
        sync(report)
        os.link(SOURCE, old_path)
        os.replace(candidate, SOURCE)
        sync(SOURCE.parent)
        cmd('start', WRITER)
        cmd('is-active', WRITER)
        old_path.unlink()
        return result
    finally:
        if candidate.exists():
            candidate.unlink()
        cmd('start', WRITER)
        if resumes:
            cmd('start', CONSUMER+'.timer')


if __name__ == '__main__':
    print(json.dumps(run()), flush=True)

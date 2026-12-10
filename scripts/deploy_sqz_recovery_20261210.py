"""Install separate research workers and read-only dashboard views."""
from contextlib import closing
import hashlib
import json
import os
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.request
import zipfile

BASE = Path('/root/sqz_recovery_deploy_20261210')
APP = Path('/root/bot_v2_1')
PAIRED = Path('/root/bot_sqz_forward_paired')
SOURCE = Path('/root/bot_mainnet_paper/data/mainnet_paper_lab.sqlite3')
OLD_QUALITY = Path('/root/bot_sqz_entry_quality_shadow/data/sqz_entry_quality_shadow.sqlite3')
OLD_TIMER = 'sqz-entry-quality-shadow.timer'
SERVICES = ('trading-bot-v2-1', 'paper-monitor-v2-1', 'mainnet-paper-lab', 'sqz-direction-paper')
UI = ('bot_control_v2.py', 'dashboard_v2.html', 'paper_pilots_api.py')
UNITS = ('sqz-forward-paired@.service', 'sqz-forward-paired@.timer',
         'mainnet-paper-coverage-maintenance.service', 'mainnet-paper-coverage-maintenance.timer')


def systemctl(*args, timeout=40):
    return subprocess.check_output(['systemctl', *args], text=True, timeout=timeout).strip()


def sha(raw):
    return hashlib.sha256(raw).hexdigest()


def core():
    return {name: systemctl('show', name, '-p', 'MainPID,NRestarts,ActiveState') for name in SERVICES}


def read(path):
    conn = sqlite3.connect(path.as_uri() + '?mode=ro', uri=True, timeout=3)
    conn.row_factory = sqlite3.Row
    conn.execute('PRAGMA query_only=ON')
    return conn


def old_quality_receipt():
    with closing(read(OLD_QUALITY)) as db:
        meta = tuple(db.execute("SELECT value FROM meta WHERE key='registration'").fetchone())
        excluded = [tuple(r) for r in db.execute("SELECT id,reason FROM excluded ORDER BY id")]
        states = [tuple(r) for r in db.execute("SELECT id,plan,decision FROM sources ORDER BY id")]
        return {'registration_sha256': sha(json.dumps(meta).encode()), 'excluded': len(excluded),
                'excluded_sha256': sha(json.dumps(excluded).encode()), 'saved_decisions_sha256': sha(json.dumps(states).encode())}


def prepare():
    archive = BASE / 'stage.zip'
    stage = BASE / 'stage'
    stage.mkdir(mode=0o700)
    with zipfile.ZipFile(archive) as bundle:
        hashes = json.loads(bundle.read('hashes.json'))
        assert set(bundle.namelist()) == set(hashes) | {'hashes.json'}
        for name, digest in hashes.items():
            path = stage / name
            assert not Path(name).is_absolute() and '..' not in Path(name).parts
            raw = bundle.read(name)
            assert sha(raw) == digest
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(raw)
    return stage, hashes


def recent_status(kind):
    info = json.loads((PAIRED/kind/'status.json').read_bytes())
    assert info['health'] == 'OK' and info['order_capability'] is False and not info['errors']
    assert 0 <= time.time_ns()//1000000 - info['generated_at_ms'] < 180000
    return info


def public(route):
    with urllib.request.urlopen('http://78.140.246.186:8888'+route, timeout=10) as response:
        return json.load(response)


def install():
    assert shutil.disk_usage('/root').free >= 2*1024**3
    stage, hashes = prepare()
    before = core()
    baseline = json.loads((stage/'baseline.json').read_bytes())
    for name in UI:
        assert sha((APP/name).read_bytes()) == baseline[name], 'DASHBOARD_FILE_DRIFT: '+name
    assert not PAIRED.exists()
    for name in UNITS:
        assert not (Path('/etc/systemd/system')/name).exists()
    shutil.copytree(stage/'worker', PAIRED/'code')
    for kind in ('quality','direction'):
        (PAIRED/kind).mkdir(mode=0o700)
    (Path('/root/bot_mainnet_paper')/'archives').mkdir(mode=0o700, exist_ok=True)
    temp_program = Path('/root/bot_mainnet_paper_maintenance/code/.rotate-new')
    shutil.copyfile(stage/'rotate_mainnet_paper_coverage.py', temp_program)
    os.replace(temp_program, temp_program.with_name('rotate_mainnet_paper_coverage.py'))
    verify = [str(stage/name) for name in UNITS]
    subprocess.run(['systemd-analyze', 'verify', *verify], check=True, timeout=25)
    for name in UNITS:
        shutil.copyfile(stage/name, Path('/etc/systemd/system')/name)
    systemctl('daemon-reload')
    sys.path.insert(0, str(PAIRED/'code/src'))
    from trading_bot.research import sqz_entry_quality_shadow as old
    from trading_bot.research import sqz_forward_paired as worker
    with closing(read(SOURCE)) as db:
        health, errors = old.producer_health(db, time.time_ns()//1000000)
        assert not errors, (health, errors)
        # Read only archived input fixtures and verify the actual wire format.
        fixtures = 0
        for row in db.execute('SELECT id, payload_zlib, payload_sha256 FROM observations ORDER BY id DESC LIMIT 5'):
            old.decode_observation(row, resolve_hour=worker.resolve_source_hour)
            fixtures += 1
        assert fixtures >= 3
    before_old = old_quality_receipt()
    old_enabled = subprocess.run(['systemctl', 'is-enabled', OLD_TIMER],
                                 capture_output=True, timeout=15).returncode == 0
    systemctl('stop', OLD_TIMER, 'sqz-entry-quality-shadow.service')
    final_old = old_quality_receipt()
    if final_old != before_old:
        # The old timer may finish a cycle before the stop. Its resulting records stay archived.
        assert before_old['registration_sha256'] == final_old['registration_sha256']
        assert before_old['excluded'] <= final_old['excluded']
    timers = []
    ui_switched = []
    (BASE/'backup').mkdir(mode=0o700)
    for name in UI:
        shutil.copy2(APP/name, BASE/'backup'/name)
    try:
        live = {}
        for kind in ('quality','direction'):
            unit = 'sqz-forward-paired@'+kind
            systemctl('start', unit+'.service', timeout=85)
            live[kind] = recent_status(kind)
            systemctl('enable','--now',unit+'.timer')
            timers.append(unit+'.timer')
        assert old_quality_receipt() == final_old
        assert core() == before
        for name in UI:
            temp = APP/('.sqz-paired-'+name)
            shutil.copy2(stage/name,temp)
            os.replace(temp, APP/name)
            ui_switched.append(name)
        systemctl('restart','bot-control-v2-1')
        for kind, route in (('quality','/sqz-entry-quality-v2'),('direction','/sqz-direction-paired-paper')):
            for _ in range(12):
                try:
                    status = public(route)
                    if status.get('health') == 'OK' and status.get('cohort') == live[kind]['cohort']:
                        break
                except (OSError, ValueError):
                    pass
                time.sleep(1)
            else:
                raise ValueError('PAIRED_STATUS_ENDPOINT_UNAVAILABLE: '+kind)
        systemctl('enable','--now','mainnet-paper-coverage-maintenance.timer')
        assert core() == before
        if old_enabled:
            systemctl('disable', OLD_TIMER)
        report = {'passed': True, 'timers': timers, 'source_health': health, 'source_fixture_h1_checks': fixtures,
                  'old_quality': final_old, 'protected_services': before, 'hashes': hashes,
                  'staged': {kind: {k: v for k, v in d.items() if k in
                             ('cohort','counts','source_watermark','registered_ms','health','mode','order_capability')}
                             for kind,d in live.items()}}
        (BASE/'verification.json').write_text(json.dumps(report, indent=2), encoding='utf-8')
        print(json.dumps(report), flush=True)
    except BaseException:
        for name in ui_switched:
            shutil.copy2(BASE/'backup'/name,APP/name)
        if ui_switched:
            systemctl('restart','bot-control-v2-1')
        for timer in timers:
            systemctl('disable','--now',timer)
        if old_enabled:
            systemctl('enable','--now',OLD_TIMER)
        else:
            systemctl('start',OLD_TIMER)
        raise


if __name__ == '__main__':
    install()

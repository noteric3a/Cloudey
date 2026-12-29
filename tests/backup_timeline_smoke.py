#!/usr/bin/env python3
"""Verify backup timeline persistence, private projection and admin rendering with synthetic status files."""

import argparse
from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
import secrets
import stat
import subprocess
from types import SimpleNamespace
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
PUBLISHER = ROOT / 'deploy/publish_status.py'
APP = ROOT / 'apps/ee_nas_status'
WINDOW = ROOT / 'deploy/backup_window.sh'
MARKER = 'private-fixture-field-that-must-stay-out-of-the-dashboard'


def write_record(directory, name, report):
    path = directory / name
    path.write_text(json.dumps(report))
    path.chmod(0o600)


def finish(directory, status, reference):
    return subprocess.run(['bash', '-euo', 'pipefail', '-c',
                           'state=$1; source "$2"; finish_attempt "$3" "$4"',
                           'bash', str(directory), str(WINDOW), status, reference],
                          check=True, capture_output=True, text=True, timeout=10)


def verify_collector(workspace):
    spec = importlib.util.spec_from_file_location('status_publisher', PUBLISHER)
    publisher = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(publisher)
    now = datetime.now(timezone.utc).replace(microsecond=0)

    def event(age, status):
        checked_at = now - timedelta(days=age)
        return {'checked_at': checked_at.isoformat(), 'status': status,
                'reference': checked_at.strftime('ee-%Y%m%dT%H%M%SZ'), 'path': MARKER}

    directory = workspace / 'state'
    directory.mkdir(mode=0o700)
    verified, latest = event(2, 'verified'), event(1, 'deferred')
    write_record(directory, 'backup-status.json', latest)
    write_record(directory, 'last-verified-backup.json', verified)
    assert publisher.recent_backup_outcomes(directory) == [
        {key: row[key] for key in ('status', 'checked_at', 'reference')} for row in (latest, verified)]

    for age in range(12, 0, -1):
        write_record(directory, 'backup-status.json', event(age, 'failed' if age % 2 else 'verified'))
        publisher.record_backup_history(directory)
    write_record(directory, 'backup-status.json', latest)
    publisher.record_backup_history(directory)
    stored = directory / publisher.BACKUP_HISTORY_FILE
    history = json.loads(stored.read_text())
    assert stat.S_IMODE(stored.stat().st_mode) == 0o600
    assert len(history) == 8 and history[0]['status'] == 'deferred'
    assert sum(row['reference'] == latest['reference'] for row in history) == 1
    assert all(left['checked_at'] >= right['checked_at'] for left, right in zip(history, history[1:]))
    assert MARKER not in stored.read_text()

    future = event(-1, 'verified')
    write_record(directory, 'backup-status.json', future)
    assert future['reference'] not in {row['reference'] for row in publisher.recent_backup_outcomes(directory)}
    write_record(directory, 'backup-status.json', latest)
    generated = {'schema': 1, 'generated_at': now.isoformat()}
    with patch.object(publisher, 'STATE', directory), patch.object(publisher, 'OUTPUT', directory / 'dashboard'), \
            patch.object(publisher.subprocess, 'run', return_value=SimpleNamespace(stdout=json.dumps(generated), returncode=0)), \
            patch.object(publisher, 'uploads', return_value={'status': 'unavailable'}), patch.object(publisher, 'publish_alerts'):
        assert publisher.publish() == 0
    raw = (directory / 'dashboard/host-snapshot.json').read_text()
    snapshot = json.loads(raw)
    assert snapshot['schema'] == 1 and snapshot['backup'] == {
        'status': 'deferred', 'checked_at': latest['checked_at'], 'last_verified_at': verified['checked_at']}
    assert len(snapshot['backup_history']) == 8
    assert all(set(row) == {'status', 'checked_at'} for row in snapshot['backup_history'])
    assert MARKER not in raw and 'reference' not in raw

    unsafe = workspace / 'unsafe-state'
    unsafe.mkdir(mode=0o700)
    (unsafe / publisher.BACKUP_HISTORY_FILE).symlink_to(stored)
    assert publisher.recent_backup_outcomes(unsafe) == []
    try:
        publisher.record_backup_history(unsafe)
    except OSError:
        assert (unsafe / publisher.BACKUP_HISTORY_FILE).is_symlink()
    else:
        raise AssertionError('The recorder accepted a symlink as the backup history')

    hook = workspace / 'hook-state'
    hook.mkdir(mode=0o700)
    run = event(0, 'failed')['reference']
    finish(hook, 'failed', run)
    finish(hook, 'verified', run)
    assert [row['status'] for row in publisher.recent_backup_outcomes(hook)] == ['verified']
    unavailable = workspace / 'unavailable-history'
    unavailable.mkdir(mode=0o700)
    (unavailable / publisher.BACKUP_HISTORY_FILE).mkdir(mode=0o700)
    output = finish(unavailable, 'deferred', run)
    assert 'timeline could not be updated' in output.stderr
    assert json.loads((unavailable / 'backup-status.json').read_text())['status'] == 'deferred'
    assert json.loads((unavailable / 'backup-window.json').read_text())['status'] == 'idle'
    return snapshot


def verify_template(snapshot, php_command):
    checks = r'''
$fixture = json_decode(stream_get_contents(STDIN), true, 16, JSON_THROW_ON_ERROR);
eval('?>' . $fixture['decoder']);
function p($value) { echo htmlspecialchars((string)$value, ENT_QUOTES | ENT_SUBSTITUTE, 'UTF-8'); }
function render(array $snapshot, string $template): string {
    $_ = ['snapshot' => $snapshot];
    ob_start();
    eval('?>' . $template);
    return ob_get_clean();
}
function check(bool $ok) { if (!$ok) { exit(1); } }
$decode = static fn(array $snapshot) => OCA\EeNasStatus\Snapshot::decode(json_encode($snapshot), time());
$baseline = $fixture['snapshot'];
$parsed = $decode($baseline);
$markup = render($parsed, $fixture['template']);
check(count($parsed['backup_history']) === 8 && $parsed['backup']['state'] === 'Deferred');
check(str_contains($markup, 'Recent backup attempts') && str_contains($markup, 'Check failed'));
check(!str_contains($markup, $fixture['marker']) && str_contains($markup, '<time datetime='));
$restricted = render(['state' => 'restricted', 'backup_history' => $parsed['backup_history']], $fixture['template']);
check(!str_contains($restricted, 'Recent backup attempts'));
unset($baseline['backup_history']);
check($decode($baseline)['backup_history'] === []);
check(!str_contains(render($decode($baseline), $fixture['template']), 'Recent backup attempts'));
$baseline['backup_history'] = [
    ['status' => 'running', 'checked_at' => $baseline['generated_at']],
    ['status' => 'verified', 'checked_at' => gmdate(DATE_ATOM, time() + 150)],
    ['status' => 'failed', 'checked_at' => '2026-02-31T00:00:00+00:00'],
];
check($decode($baseline)['backup_history'] === []);
'''
    data = {'decoder': (APP / 'lib/Snapshot.php').read_text(), 'template': (APP / 'templates/admin.php').read_text(),
            'snapshot': snapshot, 'marker': MARKER}
    subprocess.run([*php_command, '-n', '-r', checks], input=json.dumps(data), text=True, check=True, timeout=12)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('artifacts', type=Path, help='Private local directory for retained synthetic fixtures')
    parser.add_argument('--php-in-stage', action='store_true', help='Use the running staging PHP CLI without loading Nextcloud')
    args = parser.parse_args()
    workspace = args.artifacts / f'backup-timeline-{secrets.token_hex(5)}'
    workspace.mkdir(mode=0o700, parents=True)
    php = ['docker', 'exec', '-i', '-u', '33:33', 'ee-clouddrive-stage-app-1', 'php'] if args.php_in_stage else ['php']
    verify_template(verify_collector(workspace), php)
    print('Backup timeline validation passed. Retained synthetic evidence in', workspace)

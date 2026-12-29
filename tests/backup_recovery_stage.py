#!/usr/bin/env python3
"""Rehearse backup deferral and interrupted-window recovery on an isolated NAS stack."""
import base64
import http.client
import importlib.util
import json
import os
from pathlib import Path
import re
import secrets
import signal
import subprocess
import time


ROOT = Path(__file__).resolve().parent.parent
STATE = Path.home() / '.local/share/ee-clouddrive/transfer-review'
WORKTREE = Path.home() / 'downloads/CloudDrive-transfer-review'
PROJECT = 'ee-clouddrive-transfer-review'
JOURNAL = ROOT / 'deploy/backup_window.sh'
APP = PROJECT + '-app-1'
CRON = PROJECT + '-cron-1'
APP_PORT, EDGE_PORT = 18883, 18884
REFERENCE, PREVIOUS = 'ee-20260102T000000Z', 'ee-20260101T000000Z'


def run(args, **options):
    return subprocess.run(args, check=True, text=True, capture_output=True, timeout=100, **options).stdout


def inspect(service, pattern):
    return run(['docker', 'inspect', '--format', pattern, PROJECT + '-' + service + '-1']).strip()


def check_response(port, request, path, status, headers=None, body=None):
    connection = http.client.HTTPConnection('127.0.0.1', port, timeout=5)
    try:
        connection.request(request, path, body, headers or {})
        response = connection.getresponse()
        assert response.status == status, (request, response.status)
        return response.read()
    finally:
        connection.close()


def read_count():
    spec = importlib.util.spec_from_file_location('qa_status', ROOT / 'deploy/publish_status.py')
    collector = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(collector)
    return collector.uploads(APP)


def wait_until(probe, message):
    deadline = time.monotonic() + 45
    while time.monotonic() < deadline:
        try:
            if probe():
                return
        except (ConnectionError, http.client.HTTPException, TimeoutError):
            pass
        time.sleep(0.5)
    raise AssertionError(message)


def connected():
    payload = json.loads(check_response(EDGE_PORT, 'GET', '/status.php', 200))
    return payload['installed'] and not payload['maintenance'] and not payload['needsDbUpgrade']


def scheduler_stopped():
    processes = run(['docker', 'top', CRON, '-eo', 'pid,stat,comm']).splitlines()[1:]
    return any(line.split()[1].startswith('T') for line in processes if line.split()[-1] == 'busybox')


def recovery_command(fixture, cloud, body):
    preamble = '''
state=$1 app=$2 cron=$3 journal=$4
shift 4
cloud=("$@")
source "$journal"
exec 9>"$state/backup.lock"
flock -n 9
'''
    return ['bash', '-euo', 'pipefail', '-c', preamble + body, '_', str(fixture), APP, CRON, str(JOURNAL), *cloud]


def verify(fixture, cloud):
    live = json.loads((STATE / 'qa-review-a.json').read_text())
    assert live['username'] == 'qa-review-a'
    encoded = base64.b64encode(('qa-review-a:' + live['password']).encode()).decode()
    auth = {'Authorization': 'Basic ' + encoded}
    marker = secrets.token_hex(8)
    (fixture / 'upload-marker').write_text(marker + '\n')
    upload = '/remote.php/dav/uploads/qa-review-a/qa-backup-' + marker
    target = '/remote.php/dav/files/qa-review-a/backup-qa-' + marker + '.txt'
    data = b'An admitted transfer must survive a deferred backup.\n' * 32
    upload_headers = {**auth, 'Destination': f'http://127.0.0.1:{APP_PORT}{target}', 'OC-Total-Length': str(len(data))}

    recover = 'entry=$(read_window); read -r phase ref <<< "$entry"; recover_window "$phase" "$ref"'
    run(recovery_command(fixture, cloud, f'write_record last-verified-backup.json verified {PREVIOUS}'))
    assert read_count() == {'status': 'observed', 'pending_collections': 0}
    check_response(APP_PORT, 'MKCOL', upload, 201, upload_headers)
    check_response(APP_PORT, 'PUT', upload + '/00001', 201, upload_headers, data)
    run(recovery_command(fixture, cloud, f'write_record backup-window.json active {REFERENCE}; "${{cloud[@]}}" stop edge'))
    assert inspect('edge', '{{.State.Running}}') == 'false'
    assert read_count() == {'status': 'observed', 'pending_collections': 1}
    run(['docker', 'kill', '--signal', 'STOP', CRON])
    wait_until(scheduler_stopped, 'The isolated scheduler did not pause')
    run(recovery_command(fixture, cloud, f'resume_web; finish_attempt deferred {REFERENCE}'))
    wait_until(lambda: not scheduler_stopped(), 'The scheduler stayed paused after recovery')
    wait_until(connected, 'CloudDrive did not reopen after deferral')
    check_response(APP_PORT, 'MOVE', upload + '/.file', 201, {**upload_headers, 'Overwrite': 'F'})
    assert check_response(APP_PORT, 'GET', target, 200, auth) == data
    assert read_count() == {'status': 'observed', 'pending_collections': 0}
    print('The drained edge exposed an admitted upload; deferral preserved the bytes and the client finished it.', flush=True)

    def stopped():
        return all(inspect(service, '{{.State.Running}}') == 'false' for service in ('edge', 'app', 'cron'))

    crash = recovery_command(fixture, cloud, f'''
write_record backup-window.json active {REFERENCE}
"${{cloud[@]}}" stop edge
stop_idle_scheduler
"${{cloud[@]}}" stop app
exec sleep 300
''')
    worker = subprocess.Popen(['docker', 'exec', CRON, 'sleep', '3'],
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    wait_until(lambda: 'sleep' in run(['docker', 'top', CRON, '-eo', 'pid,comm']), 'Test cron worker failed to start')
    writer = subprocess.Popen(crash, start_new_session=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        wait_until(lambda: writer.poll() is None and stopped(), 'The live test job never paused all three services')
        # Recovery must leave a still-running backup alone while it owns the lock.
        locked = recovery_command(fixture, cloud, recover)
        assert subprocess.run(locked, capture_output=True).returncode == 1 and stopped()
    finally:
        if writer.poll() is None:
            os.killpg(writer.pid, signal.SIGKILL)
        assert writer.wait(timeout=10) == -signal.SIGKILL
    assert worker.wait(timeout=10) == 0, 'The existing cron worker was interrupted'

    run(recovery_command(fixture, cloud, recover))
    wait_until(connected, 'CloudDrive did not reopen after the interrupted maintenance window')
    assert json.loads((fixture / 'backup-status.json').read_text())['status'] == 'failed'
    assert json.loads((fixture / 'last-verified-backup.json').read_text())['reference'] == PREVIOUS
    print('Killed the isolated job with all three services stopped; recovery reopened the site and retained the last verified set.', flush=True)

    started = inspect('app', '{{.State.StartedAt}}')
    run(recovery_command(fixture, cloud, f'write_record backup-window.json running {REFERENCE}; ' + recover))
    assert json.loads((fixture / 'backup-status.json').read_text())['status'] == 'failed'
    assert inspect('app', '{{.State.StartedAt}}') == started
    run(recovery_command(fixture, cloud, f'write_record last-verified-backup.json verified {REFERENCE}; '
                         f'write_record backup-window.json running {REFERENCE}; ' + recover))
    assert json.loads((fixture / 'backup-status.json').read_text())['status'] == 'verified'
    assert json.loads((fixture / 'backup-window.json').read_text())['status'] == 'idle'
    assert connected() and inspect('app', '{{.State.StartedAt}}') == started
    print('An interruption with the site open needed no restart. An already verified record stayed verified.', flush=True)


def main():
    os.umask(0o077)
    fixtures = STATE / ('backup-recovery-' + secrets.token_hex(6))
    fixtures.mkdir(mode=0o700)
    for service in ('app', 'db', 'cache'):
        assert inspect(service, '{{index .Config.Labels "com.docker.compose.project"}}') == PROJECT
        assert inspect(service, '{{.State.Running}}') == 'false', 'The isolated review stack must be idle.'
    for service in ('cron', 'edge'):
        found = run(['docker', 'ps', '-a', '--filter', 'name=^/' + PROJECT + '-' + service + '-1$', '--format', '{{.Names}}'])
        if found:
            assert inspect(service, '{{index .Config.Labels "com.docker.compose.project"}}') == PROJECT
            assert inspect(service, '{{.State.Running}}') == 'false'

    occupied = run(['ss', '-H', '-ltn', f'( sport = :{EDGE_PORT} )'])
    assert not occupied, 'Port 18884 is reserved for this isolated test.'
    config = fixtures / 'nginx.conf'
    config.write_text('events {}\nhttp { server { listen 9445; location / { proxy_pass http://app:80; '
                      'proxy_set_header Host 127.0.0.1:18883; } } }\n')
    overlay = fixtures / 'review-edge.yaml'
    overlay.write_text(f'''services:
  edge:
    image: ${{PROXY_IMAGE:?}}
    volumes:
      - {config}:/etc/nginx/nginx.conf:ro
    networks: [frontend]
    ports:
      - "127.0.0.1:{EDGE_PORT}:9445"
    depends_on: [app]
''')
    cloud = [str(ROOT / '.tools/compose'), '-p', PROJECT, '--env-file', str(WORKTREE / 'deploy/images.env'),
             '--env-file', str(STATE / 'runtime.env'), '-f', str(WORKTREE / 'compose.yaml'),
             '-f', str(WORKTREE / 'compose.stage.yaml'), '-f', str(WORKTREE / 'compose.transfers.yaml'),
             '-f', str(STATE / 'loopback.yaml'), '-f', str(overlay)]
    resolved = json.loads(run([*cloud, 'config', '--format', 'json']))
    assert resolved['name'] == PROJECT
    for name, volume in resolved['volumes'].items():
        assert re.fullmatch(PROJECT + r'_test-(db|files|html)', volume['name']), name
    assert resolved['services']['edge']['ports'][0]['host_ip'] == '127.0.0.1'
    print(f'Isolated recovery evidence will remain in {fixtures}.', flush=True)
    try:
        run([*cloud, 'up', '-d', '--no-recreate', '--wait', 'edge', 'cron'])
        wait_until(connected, 'The isolated reverse proxy did not become ready')
        verify(fixtures, cloud)
    finally:
        run([*cloud, 'stop', 'edge', 'cron', 'app', 'db', 'cache'])


if __name__ == '__main__':
    main()

#!/usr/bin/env python3
"""Rehearse portable recovery with two offline runners and tiny synthetic data."""

import argparse
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tarfile
import tempfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'deploy'))
from dav_overlay_bundle import MANIFEST as OVERLAY_MANIFEST, restore
from recovery_guard import GUARD_DIGEST, GUARD_MEMBER, MAX_GUARD_BYTES, extract
from recovery_manifest import EXPECTED_PATHS, recovery_manifest

IMAGE = 'restic/restic:0.20.0@sha256:93999df80d4ac6cb148e82d2ef1fe6a81996f17ff535e772723538211b31555a'
REFERENCE = 'ee-20000101T000000Z'
APP_IMAGE = 'sha256:' + '1' * 64
CONTENTS = {
    '/database.sql': b'-- synthetic database\n',
    '/app-image.tar': b'synthetic runtime\n',
    '/source/files/test.raw': bytes(range(256)),
    '/source/html/config/config.php': b'<?php /* synthetic */\n',
    '/source/html/custom_apps/app.txt': b'synthetic custom app\n',
    '/source/html/themes/theme.txt': b'synthetic theme\n',
    '/recovery/key.txt': b'synthetic secret\n',
}


def docker(*args, data=None):
    return subprocess.run(['docker', *args], input=data, capture_output=True, check=True).stdout


def start(name, mounts, *, recovery_runner=False):
    options = []
    for src, dst, readonly in mounts:
        options.extend(['--mount', f'type=bind,src={src},dst={dst}' + (',readonly' if readonly else '')])
    access = ['--cap-add', 'DAC_OVERRIDE'] if recovery_runner else ['--user', f'{os.getuid()}:{os.getgid()}']
    docker('create', '--name', name, '--pull', 'never', '--network', 'none', '--read-only',
           '--cap-drop', 'ALL', *access,
           '--security-opt', 'no-new-privileges', '--tmpfs', '/tmp:size=64m,mode=1777',
           *options, '--entrypoint', '/bin/sleep', IMAGE, '2147483647')
    active_runners.append(name)
    docker('start', name)


def restic(runner, repo, *args, data=None, password=None):
    if password is None:
        password = '/secrets/source' if repo == '/primary' else '/secrets/destination'
    return docker('exec', '-i', runner, '/usr/bin/restic', '--no-cache', '-r', repo,
                  '-p', password, *args, data=data)


def portable(runner, operation, *options):
    return subprocess.run([sys.executable, '-IB', str(ROOT / 'deploy/portable_recovery.py'),
                           operation, '--container', runner, '--reference', REFERENCE,
                           '--repository', '/portable', *options], capture_output=True, check=False)


def report(result):
    if result.returncode:
        raise RuntimeError(result.stderr.decode())
    return json.loads(result.stdout)


def deployment_tar(guard):
    deployment = BytesIO()
    with tarfile.open(fileobj=deployment, mode='w', format=tarfile.GNU_FORMAT) as archive:
        payloads = {'deployment-info': b'synthetic deployment\n'}
        if guard is not None:
            payloads[GUARD_MEMBER] = guard
        for path, data in payloads.items():
            member = tarfile.TarInfo(path)
            member.size = len(data)
            archive.addfile(member, BytesIO(data))
    return deployment.getvalue()


def main():
    assert sys.flags.dont_write_bytecode, 'Run with python3 -B.'
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--guard-archive', type=Path, help='Include a reviewed DAV guard archive in the drill.')
    args = parser.parse_args()
    guard = None
    guard_digest = None
    app_image = APP_IMAGE
    if args.guard_archive:
        with args.guard_archive.open('rb') as stream:
            guard = stream.read(MAX_GUARD_BYTES + 1)
        assert 0 < len(guard) <= MAX_GUARD_BYTES
        with tarfile.open(fileobj=BytesIO(guard), mode='r:') as archive:
            app_image = json.load(archive.extractfile(OVERLAY_MANIFEST))['image_id']
        guard_digest = sha256(guard).hexdigest()
    contents = {**CONTENTS, '/deployment.tar': deployment_tar(guard)}
    root = Path(tempfile.mkdtemp(prefix='clouddrive-portable-qa-', dir='/dev/shm'))
    parent = root / 'content'
    for location, data in contents.items():
        fixture = parent / location[1:]
        fixture.parent.mkdir(parents=True, exist_ok=True)
        fixture.write_bytes(data)
    for subdir in ('primary', 'portable', 'partial', 'secrets'):
        (root / subdir).mkdir(mode=0o700)
    for side in ('source', 'destination'):
        password = root / 'secrets' / side
        password.touch(mode=0o600, exist_ok=False)
        password.write_text(secrets.token_urlsafe() + '\n')

    prefix = 'ee-clouddrive-qa-portable-' + secrets.token_hex(5)
    builder, copier, rescue = (prefix + suffix for suffix in ('-build', '-copy', '-rescue'))
    shared = [(root / 'portable', '/portable', False), (root / 'secrets', '/secrets', True)]
    start(builder, [(root / 'primary', '/primary', False), *shared,
                    (parent / 'source', '/source', True), (parent / 'recovery', '/recovery', True)])
    restic(builder, '/primary', 'init')
    for kind, path in (('database', '/database.sql'), ('deployment', '/deployment.tar'),
                       ('runtime', '/app-image.tar'), ('unrelated', '/other.txt')):
        tags = ['--tag', f'{REFERENCE},{kind}']
        if kind == 'runtime':
            tags = ['--tag', 'app-image-' + app_image.split(':')[1]]
        restic(builder, '/primary', 'backup', '--stdin', '--stdin-filename', path, *tags,
               data=contents.get(path, b'unrelated synthetic data'))
    restic(builder, '/primary', 'backup', '--tag', f'{REFERENCE},files', *sorted(EXPECTED_PATHS['files']))
    catalog = json.loads(restic(builder, '/primary', 'snapshots', '--json'))
    relevant = [row for row in catalog if set(row['tags']).intersection(EXPECTED_PATHS)]
    receipt = json.dumps(recovery_manifest(relevant, REFERENCE, app_image, 'structure', guard_digest)).encode()
    restic(builder, '/primary', 'backup', '--stdin', '--stdin-filename', '/verified-recovery-set.json',
           '--tag', f'{REFERENCE},verified', data=receipt)
    source_id = json.loads(restic(builder, '/primary', 'cat', 'config'))['id']
    docker('stop', builder)

    start(copier, [(root / 'primary', '/primary', True), (root / 'partial', '/partial', False), *shared],
          recovery_runner=True)
    credentials = ['--password-file', '/secrets/destination']
    source = ['--source', '/primary', '--source-password-file', '/secrets/source']
    first = report(portable(copier, 'copy', *credentials, *source, '--initialize'))
    assert first['repository_id'] != source_id and first['verification'] == 'all-data'
    assert first.get(GUARD_DIGEST) == guard_digest
    assert len(first['snapshots']) == 5
    assert all(row['id'] != row['original'] for row in first['snapshots'].values())
    assert report(portable(copier, 'copy', *credentials, *source)) == first
    assert len(json.loads(restic(copier, '/portable', 'snapshots', '--json'))) == 5
    assert portable(copier, 'copy', *credentials, *source, '--initialize').returncode
    restic(copier, '/partial', 'init')
    restic(copier, '/partial', 'copy', '--from-repo', '/primary', '--from-password-file', '/secrets/source',
           '--no-lock', first['snapshots']['database']['original'])
    assert portable(copier, 'verify', *credentials, '--repository', '/partial').returncode
    recovered = report(portable(copier, 'copy', *credentials, *source, '--repository', '/partial'))
    assert {role: row['original'] for role, row in recovered['snapshots'].items()} == {
        role: row['original'] for role, row in first['snapshots'].items()
    }
    assert len(json.loads(restic(copier, '/partial', 'snapshots', '--json'))) == 5
    docker('stop', copier)

    start(rescue, [(root / 'portable', '/portable', False),
                   (root / 'secrets' / 'destination', '/secrets/destination', True),
                   (root / 'secrets' / 'source', '/secrets/wrong-password', True)], recovery_runner=True)
    assert portable(rescue, 'verify', '--password-file', '/secrets/wrong-password').returncode
    assert report(portable(rescue, 'verify', *credentials)) == first
    roles = {'/database.sql': 'database', '/deployment.tar': 'deployment', '/app-image.tar': 'runtime_image',
             '/verified-recovery-set.json': 'receipt'}
    for path, original in {**contents, '/verified-recovery-set.json': receipt}.items():
        snapshot = first['snapshots'][roles.get(path, 'files')]['id']
        assert restic(rescue, '/portable', 'dump', snapshot, path) == original
    restored_deployment = restic(rescue, '/portable', 'dump', first['snapshots']['deployment']['id'], '/deployment.tar')
    extracted_guard = root / GUARD_MEMBER
    assert extract(BytesIO(restored_deployment), expected=guard_digest or '-', output=extracted_guard) == (guard is not None)
    if guard is not None:
        assert extracted_guard.read_bytes() == guard
        restore(extracted_guard, app_image, root / 'guard-mounts', root / 'guard.compose.json')
        print('Restored the original reviewed guard bundle and rendered its read-only mounts without the primary repository.')
    else:
        assert not extracted_guard.exists()
    print('Verified five portable snapshots, interrupted-copy recovery, idempotent retry, wrong-password rejection and source-free byte recovery.')
    print(f'Synthetic fixture retained at {root}.')


if __name__ == '__main__':
    active_runners = []
    try:
        main()
    except subprocess.CalledProcessError as error:
        sys.stderr.buffer.write(error.stderr)
        raise SystemExit(f'Synthetic drill command failed (exit {error.returncode}).')
    finally:
        for runner in reversed(active_runners):
            subprocess.run(['docker', 'stop', runner], capture_output=True, check=False)

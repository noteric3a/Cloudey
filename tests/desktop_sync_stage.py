#!/usr/bin/env python3
"""Verify the official desktop sync engine against loopback staging only."""

import argparse
import base64
import hashlib
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time

from transfer_safety_stage import CREATE_FILE, STAGE, StageDAV, occ, stage_ready
from webdav_smoke import Credentials, SmokeError, require


DESKTOP_QA_FOLDER = 'Desktop QA'


def digest(contents):
    return hashlib.sha256(contents).hexdigest()


def sync(binary, exclude, profile, local, skip_file, account, password, label):
    environment = os.environ.copy()
    for variable in ('http_proxy', 'HTTP_PROXY', 'https_proxy', 'HTTPS_PROXY',
                     'all_proxy', 'ALL_PROXY'):
        environment.pop(variable, None)
    environment.update(NC_USER=account.username, NC_PASSWORD=password,
                       QT_QPA_PLATFORM='offscreen')
    output = subprocess.run(
        [str(binary), '--non-interactive', '--confdir', str(profile),
         '--exclude', str(exclude), '--unsyncedfolders', str(skip_file),
         '--path', '/' + DESKTOP_QA_FOLDER, str(local), STAGE + '/'],
        env=environment, stdin=subprocess.DEVNULL, capture_output=True,
        text=True, timeout=60,
    )
    require(output.returncode == 0, f'{label} failed with client status {output.returncode}.')


def check_local(path, content, label):
    require(path.is_file() and path.stat().st_size == len(content)
            and digest(path.read_bytes()) == digest(content), label)


def main():
    cli = argparse.ArgumentParser(description=__doc__)
    cli.add_argument('--nextcloudcmd', required=True, type=Path)
    cli.add_argument('--exclude-list', required=True, type=Path)
    cli.add_argument('--workspace', required=True, type=Path,
                     help='New private directory outside the repository. Fixtures are retained.')
    args = cli.parse_args()
    binary = args.nextcloudcmd.resolve(strict=True)
    exclude = args.exclude_list.resolve(strict=True)
    workspace = args.workspace.resolve()
    require(os.access(binary, os.X_OK) and exclude.is_file(),
            'Provide the official nextcloudcmd binary and its file exclusion list.')
    require(not workspace.is_relative_to(Path(__file__).resolve().parent.parent),
            'Keep local fixtures and sync client state outside this repository.')
    version = subprocess.run([str(binary), '--version'], capture_output=True, text=True, timeout=12)
    matches = re.search(r'^Nextcloud version ([0-9][0-9.a-z~+-]*)$', version.stdout, re.MULTILINE)
    require(version.returncode == 0 and matches is not None,
            'The executable did not report a Nextcloud client version.')

    os.umask(0o077)
    workspace.mkdir(mode=0o700)
    local = workspace / 'local'
    profile = workspace / 'profile'
    local.mkdir()
    profile.mkdir()
    skip_file = workspace / 'excluded-folders.txt'
    skip_file.write_text('Server only/\n', encoding='utf-8')
    dav = StageDAV()
    stage_ready(dav)
    username = 'qa-desktop-' + secrets.token_hex(6)
    password = secrets.token_urlsafe(36)
    occ(['user:add', '--password-from-env', '--display-name=Synthetic desktop sync QA',
         '--no-interaction', username], password=password + '\n')
    authorization = base64.b64encode(f'{username}:{password}'.encode()).decode()
    account = Credentials(username, 'Basic ' + authorization)
    folder = dav.path('files', account, DESKTOP_QA_FOLDER)
    dav.send('MKCOL', folder, account, (201,), label='Create synthetic desktop folder')
    print(f'Using Nextcloud {matches.group(1)}. Staging fixtures retained under {username}.', flush=True)

    uploaded = b'Desktop baseline file\n' * 231
    downloaded = b'Server-originated file\n' * 312
    skipped = b'Selectively excluded folder fixture\n'
    local_file = local / 'from-desktop.txt'
    local_file.write_bytes(uploaded)
    dav.send('PUT', folder + '/from-server.txt', account, (201,), headers=CREATE_FILE,
             body=downloaded, label='Create server-originated file')
    skipped_folder = folder + '/Server%20only'
    dav.send('MKCOL', skipped_folder, account, (201,), label='Create excluded folder')
    dav.send('PUT', skipped_folder + '/keep.txt', account, (201,), headers=CREATE_FILE,
             body=skipped, label='Create excluded file')
    sync(binary, exclude, profile, local, skip_file, account, password, 'Initial two-way sync')
    server_file = folder + '/from-desktop.txt'
    dav.checksum(server_file, account, len(uploaded), digest(uploaded))
    check_local(local / 'from-server.txt', downloaded, 'Downloaded file did not match the server copy.')
    require(not (local / 'Server only').exists(), 'The selective sync exclusion was ignored.')
    dav.checksum(skipped_folder + '/keep.txt', account, len(skipped), digest(skipped))
    print('Two-way sync passed with exact SHA-256 matches. The excluded folder remained on the server.',
          flush=True)

    # Separate the two revisions from the synchronized baseline at one-second mtime resolution.
    time.sleep(1.2)
    local_edit = b'Conflicting edit from the disconnected desktop\n' * 137
    server_edit = b'Concurrent edit made directly on the server\n' * 197
    local_file.write_bytes(local_edit)
    with dav.request('HEAD', server_file, account, (200,), label='Find baseline version') as response:
        etag = response.getheader('ETag')
    require(etag is not None, 'Missing baseline entity tag.')
    dav.send('PUT', server_file, account, (204,), body=server_edit,
             headers={'If-Match': etag, 'Content-Type': 'text/plain'},
             label='Make independent server edit')
    sync(binary, exclude, profile, local, skip_file, account, password, 'Conflict sync')
    dav.checksum(server_file, account, len(server_edit), digest(server_edit))
    check_local(local_file, server_edit, 'The local main file did not match the server edit.')
    copies = list(local.glob('from-desktop (conflicted copy*'))
    require(len(copies) == 1, 'Expected one named local conflict copy.')
    check_local(copies[0], local_edit, 'The conflict copy did not match the desktop edit.')
    print('Conflict recovery passed. The server edit and the named desktop conflict copy retained'
          ' their exact original bytes.', flush=True)


if __name__ == '__main__':
    try:
        main()
    except SmokeError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1) from None
    except Exception as error:
        print(f'Staging desktop check failed with {type(error).__name__}.', file=sys.stderr)
        raise SystemExit(1) from None

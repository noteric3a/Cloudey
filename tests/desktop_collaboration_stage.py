#!/usr/bin/env python3
"""Verify a conflict between two official desktop clients on loopback staging."""

import argparse
import base64
import json
import os
from pathlib import Path
import secrets
import sys
import time
from urllib.parse import urlencode

from desktop_sync_stage import DESKTOP_QA_FOLDER, check_local, digest, sync
from transfer_safety_stage import CREATE_FILE, StageDAV, occ, stage_ready
from webdav_smoke import Credentials, SmokeError, require


SHARES = '/ocs/v2.php/apps/files_sharing/api/v1/shares?format=json'
OCS = {'OCS-APIRequest': 'true'}
ORIGINAL = 'shared-document.txt'
RECOVERED = 'shared-document-recovered.txt'


def make_account(role):
    username = f'qa-shared-{role}-' + secrets.token_hex(6)
    password = secrets.token_urlsafe(36)
    occ(['user:add', '--password-from-env', '--display-name=Synthetic desktop collaboration QA',
         '--no-interaction', username], password=password + '\n')
    token = base64.b64encode(f'{username}:{password}'.encode()).decode()
    return Credentials(username, 'Basic ' + token), password


def share_folder(dav, owner, peer):
    form = urlencode({'path': '/' + DESKTOP_QA_FOLDER, 'shareType': 0, 'shareWith': peer.username,
                      'permissions': 7}).encode()
    headers = {**OCS, 'Content-Type': 'application/x-www-form-urlencoded'}
    with dav.request('POST', SHARES, owner, (200,), headers=headers, body=form,
                     label='Create direct collaboration share') as response:
        payload = json.loads(response.read(65536))['ocs']
    require(payload['meta']['status'] == 'ok', 'Could not create the synthetic collaboration share.')
    share = payload['data']
    require(int(share['share_type']) == 0 and int(share['permissions']) == 7,
            'The collaborator did not receive the expected read, edit and create permissions.')
    with dav.request('GET', SHARES + '&shared_with_me=true', peer, (200,), headers=OCS,
                     label='Verify the collaborator received the folder') as response:
        payload = json.loads(response.read(65536))['ocs']
    require(payload['meta']['status'] == 'ok'
            and any(str(entry['id']) == str(share['id']) and entry['file_target'] == '/' + DESKTOP_QA_FOLDER
                    for entry in payload['data']), 'The collaborator did not receive the same folder.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--nextcloudcmd', required=True, type=Path)
    parser.add_argument('--exclude-list', required=True, type=Path)
    parser.add_argument('--workspace', required=True, type=Path,
                        help='New private directory outside the repository. Fixtures are retained.')
    args = parser.parse_args()
    binary = args.nextcloudcmd.resolve(strict=True)
    exclude = args.exclude_list.resolve(strict=True)
    workspace = args.workspace.resolve()
    require(os.access(binary, os.X_OK) and exclude.is_file(),
            'Provide the official nextcloudcmd binary and its exclusion list.')
    require(not workspace.is_relative_to(Path(__file__).resolve().parent.parent),
            'Keep the test files and sync client state outside this repository.')

    os.umask(0o077)
    workspace.mkdir(mode=0o700)
    skip = workspace / 'excluded-folders.txt'
    skip.write_text('', encoding='utf-8')
    owner_local = workspace / 'owner-files'
    peer_local = workspace / 'collaborator-files'
    owner_profile = workspace / 'owner-profile'
    peer_profile = workspace / 'collaborator-profile'
    for path in (owner_local, peer_local, owner_profile, peer_profile):
        path.mkdir()

    dav = StageDAV()
    stage_ready(dav)
    owner = make_account('owner')
    peer = make_account('peer')
    remote_owner = dav.path('files', owner[0], DESKTOP_QA_FOLDER)
    remote_peer = dav.path('files', peer[0], DESKTOP_QA_FOLDER)
    dav.send('MKCOL', remote_owner, owner[0], (201,), label='Create the shared desktop folder')
    share_folder(dav, owner[0], peer[0])

    baseline = b'The starting revision for both desktop clients.\n'
    first_edit = b'Edit written by the owner during the disconnect.\n' * 29
    second_edit = b'Different edit by the collaborator during the disconnect.\n' * 17
    owner_file = owner_local / ORIGINAL
    peer_file = peer_local / ORIGINAL
    owner_document = remote_owner + '/' + ORIGINAL
    shared_document = remote_peer + '/' + ORIGINAL

    (workspace / 'retained-baseline.txt').write_bytes(baseline)
    owner_file.write_bytes(baseline)
    sync(binary, exclude, owner_profile, owner_local, skip, *owner, 'Owner baseline upload')
    sync(binary, exclude, peer_profile, peer_local, skip, *peer, 'Collaborator baseline download')
    check_local(peer_file, baseline, 'The collaborator did not receive the exact starting revision.')

    time.sleep(1.2)  # The sync journal can compare local modification times at second resolution.
    owner_file.write_bytes(first_edit)
    peer_file.write_bytes(second_edit)
    sync(binary, exclude, owner_profile, owner_local, skip, *owner, 'Owner reconnects first')
    dav.checksum(owner_document, owner[0], len(first_edit), digest(first_edit))
    sync(binary, exclude, peer_profile, peer_local, skip, *peer, 'Collaborator reconnects second')
    check_local(peer_file, first_edit, 'The collaborator did not receive the new shared version.')
    conflicts = list(peer_local.glob('shared-document (conflicted copy*'))
    require(len(conflicts) == 1, 'Expected one local conflicted copy for the collaborator.')
    check_local(conflicts[0], second_edit, 'The conflicted copy did not preserve the collaborator edit.')
    dav.checksum(shared_document, peer[0], len(first_edit), digest(first_edit))
    print('Both native desktop edits survived the reconnect conflict.', flush=True)

    resolved = b'Combined edits\n\n' + peer_file.read_bytes() + b'\n' + conflicts[0].read_bytes()
    (peer_local / RECOVERED).write_bytes(resolved)
    sync(binary, exclude, peer_profile, peer_local, skip, *peer, 'Collaborator publishes resolved copy')
    sync(binary, exclude, owner_profile, owner_local, skip, *owner, 'Owner downloads resolved copy')
    check_local(owner_local / RECOVERED, resolved, 'The owner did not receive the exact resolved copy.')
    check_local(conflicts[0], second_edit, 'Publishing the resolved copy changed the conflicted copy.')
    dav.checksum(owner_document, owner[0], len(first_edit), digest(first_edit))
    dav.checksum(remote_owner + '/' + RECOVERED, owner[0], len(resolved), digest(resolved))
    print('The collaborator published a separate resolved file without changing either revision.', flush=True)
    print('SHA-256 original baseline, owner edit, collaborator edit, and resolved copy:')
    print(*(digest(body) for body in (baseline, first_edit, second_edit, resolved)), sep='\n')


if __name__ == '__main__':
    try:
        main()
    except SmokeError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1) from None
    except Exception as error:
        print(f'Desktop collaboration staging check failed ({type(error).__name__}).', file=sys.stderr)
        raise SystemExit(1) from None

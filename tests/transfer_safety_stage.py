#!/usr/bin/env python3
"""Exercise conflict and quota handling on the loopback staging service only."""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import hashlib
import http.client
import json
from pathlib import Path
import secrets
import subprocess
import sys
from threading import Barrier
from urllib.parse import urlsplit

from webdav_smoke import Credentials, MIB, SmokeError, WebDav, member, require


REPO = Path(__file__).resolve().parent.parent
STAGE = 'http://127.0.0.1:18880'
OCC = [str(REPO / 'deploy/cloud'), 'stage', 'exec', '-T', '-u', 'www-data', 'app']
CREATE_FILE = {'If-None-Match': '*', 'Content-Type': 'application/octet-stream'}


class StageDAV(WebDav):
    def __init__(self):
        self.endpoint = urlsplit(STAGE)
        self.timeout = 18
        self.root_path = '/remote.php/dav'

    def url(self, path):
        return STAGE + path

    def connection(self):
        return http.client.HTTPConnection('127.0.0.1', 18880, timeout=self.timeout)


def occ(args, *, password=None):
    if password is None:
        command = OCC + ['php', 'occ', *args]
    else:
        command = OCC + ['sh', '-ec',
                         'IFS= read -r OC_PASS; export OC_PASS; exec php occ "$@"',
                         'stage-transfer-qa', *args]
    result = subprocess.run(command, cwd=REPO, input=password, text=True,
                            capture_output=True, timeout=32)
    require(result.returncode == 0, 'Staging account or quota setup failed.')
    return result.stdout.strip()


def stage_ready(dav):
    with closing(dav.connection()) as connection:
        connection.request('GET', '/status.php', headers={'Accept-Encoding': 'identity'})
        with connection.getresponse() as response:
            require(response.status == 200, 'Staging status request failed.')
            status = json.loads(response.read(4096))
    require(status.get('installed') is True and status.get('maintenance') is False
            and status.get('needsDbUpgrade') is False, 'Staging is not ready.')


def test_concurrent_create(dav, account, folder):
    target = folder + '/same-name.bin'
    contents = [b'CloudDrive synthetic creator A\x00' * 64, b'CloudDrive synthetic creator B\x01' * 64]
    start = Barrier(2, timeout=8)

    def put(data):
        with closing(dav.connection()) as connection:
            connection.connect()
            start.wait()
            connection.request('PUT', target, body=data,
                               headers={**CREATE_FILE, 'Authorization': account.authorization})
            with connection.getresponse() as response:
                return response.status

    with ThreadPoolExecutor(max_workers=2) as pool:
        statuses = list(pool.map(put, contents))
    print(f'Concurrent create results {sorted(statuses)}', flush=True)
    require(statuses.count(201) == 1, 'Expected exactly one successful creation.')
    payload = contents[statuses.index(201)]
    digest = hashlib.sha256(payload).hexdigest()
    dav.checksum(target, account, len(payload), digest)
    if sorted(statuses) == [201, 423]:
        # Both threads finished, so a single guarded retry now sees the completed file.
        dav.send('PUT', target, account, (412,), headers=CREATE_FILE,
                 body=contents[statuses.index(423)], label='Guarded retry after lock')
        print('The competing write hit the active lock and returned 412 on guarded retry.', flush=True)
    else:
        require(sorted(statuses) == [201, 412], 'Saved file is intact. The competing request did not return 412.')
    dav.checksum(target, account, len(payload), digest)
    print('Concurrent creation passed. The winning file retained the expected length and SHA-256.', flush=True)
    return target, len(payload), digest


def test_quota(dav, account, folder, winner):
    quota = '128 KB'
    occ(['user:setting', account.username, 'files', 'quota', quota])
    require(occ(['user:setting', account.username, 'files', 'quota']) == quota,
            'The synthetic account quota could not be verified.')
    target = folder + '/over-quota.bin'
    payload = b'q' * (5 * MIB)
    session = dav.path('uploads', account, 'quota-' + secrets.token_hex(6))
    headers = {'Destination': dav.url(target), 'OC-Total-Length': str(len(payload))}
    with dav.request('MKCOL', session, account, (201, 507), headers=headers,
                     label='Create quota test collection') as response:
        status = response.status
    if status == 201:
        with dav.request('PUT', session + '/00001', account, (201, 204, 507),
                         headers={**headers, 'Content-Type': 'application/octet-stream'},
                         body=payload, label='Write quota test chunk') as response:
            status = response.status
        rejected_at = 'chunk PUT'
    else:
        rejected_at = 'collection MKCOL'
    dav.send('HEAD', target, account, (404,), label='Check absent quota target')
    require(member(dav.lookup(folder, account), target) is None, 'The refused file appeared in the folder.')
    if winner is not None:
        winner_path, winner_length, winner_digest = winner
        dav.checksum(winner_path, account, winner_length, winner_digest)
    require(status == 507, 'The over-quota chunk was not refused. No final move was attempted.')
    print(f'Quota refusal passed at {rejected_at} with HTTP 507 and no visible final file.', flush=True)


def main():
    if len(sys.argv) != 1:
        raise SmokeError('This check only accepts its fixed localhost staging configuration.')
    dav = StageDAV()
    stage_ready(dav)
    namespace = 'qa-transfer-safety-' + secrets.token_hex(6)
    password = secrets.token_urlsafe(36)
    occ(['user:add', '--password-from-env', '--display-name=Synthetic transfer QA',
         '--no-interaction', namespace], password=password + '\n')
    auth = base64.b64encode(f'{namespace}:{password}'.encode()).decode()
    account = Credentials(namespace, 'Basic ' + auth)
    folder = dav.path('files', account, 'Transfer safety')
    dav.send('MKCOL', folder, account, (201,), label='Create synthetic test folder')
    print(f'Synthetic fixtures will be retained under {namespace}.', flush=True)
    failure = None
    winner = None
    try:
        winner = test_concurrent_create(dav, account, folder)
    except SmokeError as error:
        failure = error
    test_quota(dav, account, folder, winner)
    if failure is not None:
        raise failure


if __name__ == '__main__':
    try:
        main()
    except SmokeError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1) from None
    except Exception as error:
        print(f'Staging transfer check failed with {type(error).__name__}.', file=sys.stderr)
        raise SystemExit(1) from None

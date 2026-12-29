"""Seed and verify the synthetic account history and share recovery drill."""

from datetime import datetime, timedelta, timezone
import http.client
import ipaddress
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time
from urllib.parse import urlsplit

from history_smoke import metadata, put
from sharing_smoke import Shares, link_credentials, verify_expiration
from webdav_smoke import Credentials, SmokeError, WebDav, digest, member, require

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'deploy'))
from portable_recovery import IMAGE_PATH, RECEIPT_PATH, RecoveryError, member as recovery_member
from recovery_guard import receipt_guard_digest
from recovery_manifest import EXPECTED_PATHS


DENIED = (401, 403, 404)


class IsolatedDav(WebDav):
    """Use the same DAV client over a verified, unpublished Docker bridge."""

    def __init__(self, address, subnet):
        ip = ipaddress.IPv4Address(address)
        network = ipaddress.IPv4Network(subnet)
        require(network.is_private and ip in network and ip.is_private and not ip.is_loopback,
                'The synthetic app address must belong to its isolated network.')
        self.endpoint = urlsplit(f'http://{ip}')
        self.timeout = 8
        self.root_path = '/remote.php/dav'

    def url(self, path):
        return f'http://{self.endpoint.netloc}{path}'

    def connection(self):
        return http.client.HTTPConnection(self.endpoint.hostname, timeout=self.timeout)


def create_account(container, path, expected):
    account = json.loads(path.read_text())
    require(account['username'] == f'qa-recovery-{expected}', 'Unexpected generated QA account')
    result = subprocess.run([
        'docker', 'exec', '-i', '--user', 'www-data', container, 'sh', '-ec',
        'IFS= read -r NC_PASS; export NC_PASS; exec php occ user:add --password-from-env --no-interaction "$1"',
        'qa-drill-user-add', account['username'],
    ], input=account['password'] + '\n', text=True, capture_output=True, timeout=35)
    require(result.returncode == 0, f'Could not create the synthetic {expected} account.')


def owner_file(dav, owner, fixture):
    return dav.path('files', owner, fixture['folder'], fixture['name'])


def assert_share(shares, users, fixture, size, sha):
    dav = shares.dav
    owner, reader, outsider = users
    source = owner_file(dav, owner, fixture)
    share_id = fixture['share_id']
    owner_share = shares.call('GET', owner, '/' + share_id, label='Read the owner’s generated account share')
    require(isinstance(owner_share, list) and len(owner_share) == 1, 'Generated account share is missing.')
    require(str(owner_share[0].get('permissions')) == '1' and owner_share[0].get('share_with') == reader.username,
            'The recovered share lost its named recipient or read-only permission.')
    incoming = shares.call('GET', reader, query={'shared_with_me': 'true'}, label='List the reader’s shares')
    records = [entry for entry in incoming or [] if str(entry.get('id')) == share_id]
    require(len(records) == 1 and records[0].get('uid_owner') == owner.username,
            'The intended reader lost the original incoming share ID.')
    target = records[0].get('file_target')
    require(target == '/' + fixture['folder'], 'The generated share mount is missing or has moved.')
    reader_file = dav.path('files', reader, fixture['folder'], fixture['name'])
    dav.checksum(reader_file, reader, size, sha)
    dav.send('GET', source, reader, DENIED, label='Reader cannot access the owner’s direct path')
    dav.send('GET', source, outsider, DENIED, label='Outsider cannot access the private file')
    dav.send('GET', reader_file, outsider, DENIED, label='Outsider cannot access the reader’s share mount')
    unrelated_mount = dav.path('files', outsider, fixture['folder'], fixture['name'])
    dav.send('GET', unrelated_mount, outsider, DENIED, label='Outsider does not receive the share')
    write_target = dav.path('files', reader, fixture['folder'], 'reader-write-probe.txt')
    dav.send('PUT', write_target, reader, (403,), headers={'If-None-Match': '*'}, body=b'denied',
             label='Read-only share prohibits creating a file')

    link_id = fixture['link_id']
    link = shares.call('GET', owner, '/' + link_id, label='Read the owner’s generated link')
    require(isinstance(link, list) and len(link) == 1, 'Generated password share is missing.')
    require(str(link[0].get('permissions')) == '1' and str(link[0].get('share_type')) == '3',
            'Generated link lost its read-only permission or type.')
    verify_expiration(link[0], fixture['expiration'])
    public_path = shares.public_path(link[0])
    require(public_path == fixture['link_path'], 'The backed-up sharing token was replaced.')
    shares.anonymous_denial(public_path, label='Link without a password is denied')
    shares.anonymous_denial(public_path, label='Incorrect share password is denied',
                            headers={'Authorization': link_credentials('wrong-' + secrets.token_hex(8)).authorization})
    dav.checksum(public_path, link_credentials(fixture['link_password']), size, sha)


def assert_revisions(dav, users, fixture):
    owner, _, outsider = users
    source = owner_file(dav, owner, fixture)
    file_id, _, _ = metadata(dav, owner, source, fixture['current']['mtime'])
    require(file_id == fixture['file_id'], 'Recovery changed the generated file’s ID.')
    history = dav.path('versions', owner, 'versions', file_id)
    listed = dav.lookup(history, owner)
    for revision in (fixture['older'], fixture['current']):
        version_path = f'{history}/{revision["mtime"]}'
        require(member(listed, version_path) is not None, 'The QA revision is absent from version history.')
        dav.send('GET', version_path, outsider, DENIED, label='Outsider cannot download a private revision')
    older = fixture['older']
    dav.checksum(f'{history}/{older["mtime"]}', owner, older['size'], older['sha256'])
    # Nextcloud lists the current revision under Versions, while the bytes are
    # stored at the live Files path until that revision is displaced.
    dav.checksum(source, owner, fixture['current']['size'], fixture['current']['sha256'])


def prepare(state, dav, container):
    roles = ('owner', 'reader', 'outsider')
    for role in roles:
        create_account(container, state / (role + '.json'), role)
    users = tuple(Credentials.read(state / (role + '.json')) for role in roles)
    owner, reader, _ = users
    nonce = secrets.token_hex(8)
    shares = Shares(dav)
    fixture = {'folder': 'recovery-' + nonce, 'name': 'revision-' + nonce + '.txt'}
    dav.send('MKCOL', dav.path('files', owner, fixture['folder']), owner, (201,),
             label='Create generated recovery folder')
    file = owner_file(dav, owner, fixture)
    now = int(time.time())
    original = f'Synthetic first revision {nonce}\n'.encode() * 30
    replacement = f'Synthetic second revision {nonce}\n'.encode() * 50
    put(dav, owner, file, original, now - 120)
    file_id, tag, _ = metadata(dav, owner, file, now - 120)
    put(dav, owner, file, replacement, now - 60, match=tag)
    fixture.update({
        'file_id': file_id,
        'older': {'mtime': now - 120, 'size': len(original), 'sha256': digest(original)},
        'current': {'mtime': now - 60, 'size': len(replacement), 'sha256': digest(replacement)},
    })

    tracked = set()
    share_id, _ = shares.create(owner, '/' + fixture['folder'], 0, tracked,
                                shareWith=reader.username, permissions=1)
    pending = shares.call('GET', reader, '/pending', label='List the reader’s pending invitations')
    if any(str(item.get('id')) == share_id for item in pending or []):
        shares.call('POST', reader, '/pending/' + share_id, label='Accept the generated account share')
    password = 'Qa.7!' + secrets.token_urlsafe(24)
    expiration = (datetime.now(timezone.utc).date() + timedelta(days=7)).isoformat()
    logical_file = '/' + fixture['folder'] + '/' + fixture['name']
    link_id, link = shares.create(owner, logical_file, 3, tracked, permissions=1, password=password,
                                  expireDate=expiration)
    fixture.update({'share_id': share_id, 'link_id': link_id, 'expiration': expiration,
                    'link_path': shares.public_path(link), 'link_password': password})
    assert_revisions(dav, users, fixture)
    assert_share(shares, users, fixture, len(replacement), digest(replacement))
    with (state / 'fixture.json').open('x') as output:
        json.dump(fixture, output, indent=2)
    print('Source revisions, read-only recipient and protected link verified before capture.', flush=True)


def snapshot_evidence(state):
    snapshots = json.loads((state / 'snapshot.json').read_text())
    receipt_path = state / 'recovered/receipt.json'
    if not receipt_path.exists():
        require(len(snapshots) == 1 and re.fullmatch('[a-f0-9]{64}', snapshots[0].get('id', '')) is not None,
                'Expected one authenticated snapshot in the isolated repository.')
        return {'snapshot_id': snapshots[0]['id']}

    receipt = json.loads(receipt_path.read_text())
    reference = receipt['reference']
    image = receipt['application_image']
    require(len(snapshots) == 5 and receipt['schema'] == 1 and receipt['verification'] == 'all-data'
            and receipt_guard_digest(receipt) is not None and re.fullmatch('sha256:[a-f0-9]{64}', image),
            'Expected a guarded receipt and its five authenticated snapshots.')
    selected = {role: recovery_member(snapshots, {reference, role}, paths, role)['id']
                for role, paths in EXPECTED_PATHS.items()}
    require(selected == receipt['snapshots'], 'Guarded receipt differs from the recovery catalog.')
    recovery_member(snapshots, {'app-image-' + image.removeprefix('sha256:')}, {IMAGE_PATH}, 'runtime image')
    receipt_id = recovery_member(snapshots, {reference, 'verified'}, {RECEIPT_PATH}, 'receipt')['id']
    return {'snapshot_id': receipt_id, 'guarded_recovery_set': selected}


def verify(state, dav):
    evidence = snapshot_evidence(state)
    status = json.loads((state / 'restored-status.json').read_text())
    require(status['installed'] and not status['maintenance'] and not status['needsDbUpgrade'],
            'The recovered Nextcloud is not ready.')
    users = tuple(Credentials.read(state / (role + '.json')) for role in ('owner', 'reader', 'outsider'))
    fixture = json.loads((state / 'fixture.json').read_text())
    owner = users[0]
    shares = Shares(dav)
    assert_revisions(dav, users, fixture)
    current = fixture['current']
    older = fixture['older']
    assert_share(shares, users, fixture, current['size'], current['sha256'])

    old_path = dav.path('versions', owner, 'versions', fixture['file_id'], str(older['mtime']))
    restore_path = dav.path('versions', owner, 'restore', str(older['mtime']))
    dav.send('MOVE', old_path, owner, (201, 204), headers={'Destination': dav.url(restore_path)},
             label='Restore the exact generated older revision in the recovered app')
    dav.checksum(owner_file(dav, owner, fixture), owner, older['size'], older['sha256'])
    current_path = dav.path('versions', owner, 'versions', fixture['file_id'], str(current['mtime']))
    dav.checksum(current_path, owner, current['size'], current['sha256'])
    assert_share(shares, users, fixture, older['size'], older['sha256'])

    with (state / 'result.json').open('x') as output:
        json.dump({'nextcloud': status['versionstring'], **evidence,
                   'revision_sizes': [older['size'], current['size']],
                   'revision_sha256': [older['sha256'], current['sha256']],
                   'older_revision_restored': True, 'displaced_revision_retained': True,
                   'original_share_id_preserved': True, 'read_only_writes_denied': True,
                   'outsider_denied': True, 'protected_link_and_expiration_preserved': True}, output, indent=2)
    print('Recovered both revisions and original share permissions. The older revision restored with exact bytes.', flush=True)


if __name__ == '__main__':
    if len(sys.argv) < 5:
        raise SystemExit('Use tests/history_share_recovery_drill to provision both isolated projects.')
    phase, root, address, subnet, *args = sys.argv[1:]
    try:
        state = Path(root)
        require(state.is_dir() and not state.is_symlink() and state.stat().st_mode & 0o077 == 0,
                'Expected a private generated drill directory.')
        dav = IsolatedDav(address, subnet)
        if phase == 'prepare' and len(args) == 1:
            prepare(state, dav, args[0])
        elif phase == 'verify' and not args:
            verify(state, dav)
        else:
            raise SmokeError('Unknown recovery drill phase.')
    except (SmokeError, RecoveryError) as error:
        raise SystemExit(str(error)) from None

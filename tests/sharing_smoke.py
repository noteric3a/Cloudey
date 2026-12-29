#!/usr/bin/env python3
"""Test Nextcloud shares on a private endpoint using two dedicated QA accounts.

Use owner-readable JSON files with `username` and `password` fields. Passwords
should be app passwords. Use --cleanup to authorize revocation and removal of
this invocation's generated shares and file paths. The default keeps fixtures.
"""

import argparse
import base64
from datetime import datetime, timedelta, timezone
import http.client
import json
from pathlib import Path
import re
import secrets
import sys
from urllib.parse import quote, urlencode

from webdav_smoke import Credentials, MIB, SmokeError, WebDav, cleanup, digest, payload, require


DENIED = (401, 403, 404)
OCS_HEADERS = {'OCS-APIRequest': 'true', 'Accept': 'application/json'}
DAV_HEADERS = {'X-Requested-With': 'XMLHttpRequest', 'Accept-Encoding': 'identity'}
NEW_FILE_HEADERS = {'Content-Type': 'application/octet-stream', 'If-None-Match': '*'}


class Shares:
    def __init__(self, dav):
        self.dav = dav
        prefix = dav.endpoint.path.rstrip('/')
        self.ocs_root = prefix + '/ocs/v2.php/apps/files_sharing/api/v1/shares'
        self.public_root = prefix + '/public.php/dav/files/'

    def call(self, method, account, relative='', *, query=None, form=None, label, missing=False):
        path = self.ocs_root + relative + '?' + urlencode({'format': 'json', **(query or {})})
        headers = OCS_HEADERS.copy()
        body = None
        if form is not None:
            headers['Content-Type'] = 'application/x-www-form-urlencoded'
            body = urlencode(form).encode('utf-8')
        expected = (200, 201, 404) if missing else (200, 201)
        with self.dav.request(method, path, account, expected, headers=headers, body=body,
                              label=label) as response:
            if response.status == 404 and missing:
                return None
            content = response.read(MIB + 1)
        require(len(content) <= MIB, f'{label} returned an oversized OCS response.')
        try:
            result = json.loads(content)['ocs']
            status = result['meta']['status']
            code = int(result['meta']['statuscode'])
            data = result.get('data')
        except (ValueError, TypeError, AttributeError, KeyError):
            raise SmokeError(f'{label} returned an invalid OCS response.') from None
        if missing and status == 'failure' and code == 404:
            return None
        require(status == 'ok' and code in (100, 200, 201), f'{label} failed with OCS code {code}.')
        return data

    def create(self, account, logical_path, kind, tracked, **options):
        record = self.call('POST', account, label='Create generated share', form={
            'path': logical_path, 'shareType': kind, 'sendMail': 'false', **options,
        })
        require(isinstance(record, dict), 'OCS did not return a share record.')
        share_id = str(record.get('id', ''))
        require(re.fullmatch(r'[1-9][0-9]{0,18}', share_id) is not None and share_id not in tracked,
                'The OCS share creation returned an invalid or duplicate ID.')
        tracked.add(share_id)
        require(str(record.get('share_type')) == str(kind) and record.get('path') == logical_path,
                'The OCS share type or file path does not match the requested fixture.')
        return share_id, record

    def public_path(self, record):
        token = record.get('token')
        require(isinstance(token, str) and re.fullmatch(r'[A-Za-z0-9-]{5,128}', token) is not None,
                'OCS did not return a valid share token.')
        return self.public_root + quote(token, safe='')

    def anonymous_denial(self, path, *, label, headers=None):
        conn = self.dav.connection()
        try:
            conn.request('GET', path, headers=headers or {})
            with conn.getresponse() as response:
                require(response.status in DENIED, f'{label} returned HTTP {response.status}.')
        finally:
            conn.close()

    def revoke(self, account, share_id, tracked):
        require(share_id in tracked, 'Refusing to revoke an untracked share.')
        relative = '/' + share_id
        self.call('DELETE', account, relative, label='Revoke generated share')
        tracked.remove(share_id)
        require(self.call('GET', account, relative, label='Verify removal of generated share',
                          missing=True) is None, 'A revoked share still exists in the OCS API.')


def link_credentials(password):
    wire = base64.b64encode(f'anonymous:{password}'.encode('utf-8')).decode('ascii')
    return Credentials('anonymous', 'Basic ' + wire)


def verify_expiration(record, date):
    value = record.get('expiration')
    require(isinstance(value, str) and value[:10] == date,
            'OCS did not report the requested future expiration date.')


def verify_user_share(shares, owner, recipient, logical, filename, source, content, tracked):
    dav = shares.dav
    dav.send('GET', source, recipient, DENIED, label='Recipient direct owner path denial')
    share_id, record = shares.create(owner, logical, 0, tracked, shareWith=recipient.username, permissions=1)
    require(record.get('share_with') == recipient.username and str(record.get('permissions')) == '1',
            'The generated read-only share does not identify the expected recipient.')
    pending = shares.call('GET', recipient, '/pending', label='List recipient invitations')
    if any(str(entry.get('id')) == share_id for entry in pending or []):
        shares.call('POST', recipient, '/pending/' + share_id, label='Accept generated recipient share')
    incoming = shares.call('GET', recipient, query={'shared_with_me': 'true'}, label='List incoming shares')
    matching = [entry for entry in incoming or [] if str(entry.get('id')) == share_id]
    require(len(matching) == 1 and matching[0].get('uid_owner') == owner.username,
            'The named recipient cannot list the generated owner share.')
    target = matching[0].get('file_target')
    require(isinstance(target, str) and target.startswith('/'), 'The recipient has no WebDAV mount path.')
    parts = target[1:].split('/')
    require(parts[-1] == filename and all(p not in ('', '.', '..') for p in parts),
            'The recipient WebDAV mount path does not identify the generated file.')
    destination = dav.path('files', recipient, *parts)
    dav.checksum(destination, recipient, len(content), digest(content))
    dav.send('GET', source, recipient, DENIED, label='Direct owner path remains denied after sharing')
    print('Read-only account share and recipient download passed.', flush=True)
    return share_id, destination


def verify_link(shares, owner, logical, content, expiration, tracked):
    password = 'Qa.7!' + secrets.token_urlsafe(24)
    share_id, record = shares.create(owner, logical, 3, tracked, password=password,
                                     expireDate=expiration, permissions=1)
    verify_expiration(record, expiration)
    public = shares.public_path(record)
    auth = link_credentials(password)
    shares.anonymous_denial(public, label='Password-protected DAV denial without password')
    shares.dav.checksum(public, auth, len(content), digest(content))
    print('Password-required private link verified. OCS confirmed the future expiration.', flush=True)
    return share_id, public, auth


def verify_file_request(shares, owner, namespace, request_folder, expiration, tracked, folders, files):
    dav = shares.dav
    dav.send('MKCOL', request_folder, owner, (201,), label='Create generated request folder')
    folders.append((request_folder, owner))
    password = 'Qa.7!' + secrets.token_urlsafe(24)
    share_id, record = shares.create(
        owner, '/' + namespace + '/request', 3, tracked, password=password, expireDate=expiration,
        permissions=4, attributes=json.dumps([{'scope': 'fileRequest', 'key': 'enabled', 'value': True}]),
    )
    require(str(record.get('permissions')) == '4', 'The file request was not granted create-only permission.')
    verify_expiration(record, expiration)
    public = shares.public_path(record)
    auth = link_credentials(password)
    upload = public + '/request-probe.bin'
    content = payload(namespace, 2, 16421)
    dav.send('PROPFIND', public, auth, (403, 405), headers={**DAV_HEADERS, 'Depth': '1'},
             label='File-request contributor listing denial')
    dav.send('PUT', upload, auth, (400,), headers={**DAV_HEADERS, **NEW_FILE_HEADERS}, body=content,
             label='File request rejects upload without contributor name')
    dav.send('PUT', upload, auth, (201,),
             headers={**DAV_HEADERS, **NEW_FILE_HEADERS, 'X-NC-Nickname': 'qa-contributor'},
             body=content, label='Submit synthetic file to upload request')
    contributor_folder = request_folder + '/qa-contributor'
    destination = contributor_folder + '/request-probe.bin'
    folders.append((contributor_folder, owner))
    files.append((destination, owner))
    dav.checksum(destination, owner, len(content), digest(content))
    dav.send('GET', public + '/qa-contributor/request-probe.bin', auth, (403, 405),
             label='File-request contributor download denial')
    print('Upload request, contributor name, owner checksum and upload-only permissions passed.', flush=True)
    return share_id, public, auth


def exercise(args):
    owner = Credentials.read(args.credentials)
    recipient = Credentials.read(args.other_credentials)
    require(owner.username.casefold() != recipient.username.casefold(), 'Use distinct QA accounts.')
    require(1 <= args.timeout <= 7200, 'Set an HTTPS timeout from 1 to 7200 seconds.')
    shares = Shares(WebDav(args.url, args.ca_file, args.timeout))
    dav = shares.dav
    namespace = 'sharing-smoke-' + secrets.token_hex(12)
    filename = namespace + '.bin'
    folder = dav.path('files', owner, namespace)
    file = folder + '/' + filename
    expiration = (datetime.now(timezone.utc).date() + timedelta(days=2)).isoformat()
    content = payload(namespace, 1, 24391)
    tracked = set()
    folders = []
    files = []
    print(f'Generated sharing namespace: {namespace}', flush=True)
    try:
        dav.send('MKCOL', folder, owner, (201,), label='Create generated sharing namespace')
        folders.append((folder, owner))
        dav.send('PUT', file, owner, (201,), headers=NEW_FILE_HEADERS, body=content,
                 label='Upload generated file')
        files.append((file, owner))
        shares.anonymous_denial(shares.ocs_root + '?format=json', label='Anonymous OCS share listing denial',
                                headers=OCS_HEADERS)
        shares.anonymous_denial(file, label='Anonymous direct DAV denial')
        logical = '/' + namespace + '/' + filename
        user_id, mounted = verify_user_share(shares, owner, recipient, logical, filename, file, content, tracked)
        link_id, public, link_auth = verify_link(shares, owner, logical, content, expiration, tracked)
        request_id, upload, upload_auth = verify_file_request(shares, owner, namespace,
                                                               folder + '/request', expiration,
                                                               tracked, folders, files)
        if args.cleanup:
            shares.revoke(owner, user_id, tracked)
            dav.send('GET', mounted, recipient, DENIED, label='Recipient mount after revocation')
            shares.revoke(owner, link_id, tracked)
            dav.send('GET', public, link_auth, DENIED, label='Protected link after revocation')
            shares.revoke(owner, request_id, tracked)
            dav.send('PUT', upload + '/revoked-probe.bin', upload_auth, DENIED,
                     headers={**DAV_HEADERS, **NEW_FILE_HEADERS, 'X-NC-Nickname': 'qa-contributor'},
                     body=content, label='Upload request after revocation')
            print('Verified revocation for account share, protected link and upload request.', flush=True)
    finally:
        if args.cleanup:
            active_error = sys.exc_info()[0] is not None
            issues = []
            for share_id in sorted(tracked):
                try:
                    shares.revoke(owner, share_id, tracked)
                except (SmokeError, OSError, http.client.HTTPException) as exc:
                    issues.append(str(exc))
            try:
                cleanup(dav, list(reversed(folders)), files, owner, [])
            except (SmokeError, OSError, http.client.HTTPException) as exc:
                issues.append(str(exc))
            if issues:
                message = ' '.join(issues)
                if active_error:
                    print(f'Generated fixture cleanup incomplete. {message}', file=sys.stderr)
                else:
                    raise SmokeError('Generated fixture cleanup incomplete. ' + message)
        else:
            print('Retained generated shares and files. Revocation was skipped.', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', required=True, help='Private Nextcloud HTTPS base URL')
    parser.add_argument('--ca-file', help='Trusted CA or self-signed endpoint certificate PEM file')
    parser.add_argument('--credentials', type=Path, required=True, help='First QA credential JSON file')
    parser.add_argument('--other-credentials', type=Path, required=True, help='Second QA credential JSON file')
    parser.add_argument('--timeout', type=int, default=180, help='Seconds for each HTTPS socket operation')
    parser.add_argument('--cleanup', action='store_true',
                        help='Authorize revocation and removal of this invocation’s generated paths')
    try:
        exercise(parser.parse_args())
    except (SmokeError, OSError, ValueError, http.client.HTTPException) as exc:
        print(f'Sharing smoke failed: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())

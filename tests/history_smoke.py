#!/usr/bin/env python3
"""Test version history, byte restoration and favorites on a private Nextcloud.

Use a dedicated QA account and an owner-readable credential JSON file with
`username` and `password` fields. Use --cleanup to authorize removal of the
generated test file and folder. The default retains both for inspection.
"""

import argparse
from email.utils import parsedate_to_datetime
import http.client
from pathlib import Path
import re
import secrets
import sys
import time
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree

from webdav_smoke import Credentials, DAV, MIB, SmokeError, WebDav, cleanup, digest, member, payload, require


OC = '{http://owncloud.org/ns}'
DENIED = (401, 403, 404)
PROPS = b'''<?xml version="1.0" encoding="UTF-8"?>
<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
  <d:prop><oc:fileid/><d:getlastmodified/><d:getetag/><oc:favorite/></d:prop>
</d:propfind>'''
FAVORITE = b'''<?xml version="1.0" encoding="UTF-8"?>
<d:propertyupdate xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
  <d:set><d:prop><oc:favorite>1</oc:favorite></d:prop></d:set>
</d:propertyupdate>'''
DISCOVER = b'''<?xml version="1.0" encoding="UTF-8"?>
<oc:filter-files xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
  <d:prop><oc:fileid/><oc:favorite/></d:prop>
  <oc:filter-rules><oc:favorite>1</oc:favorite></oc:filter-rules>
</oc:filter-files>'''


def multistatus(dav, account, method, path, body, label, *, depth=None):
    headers = {'Content-Type': 'application/xml; charset=utf-8'}
    if depth is not None:
        headers['Depth'] = depth
    with dav.request(method, path, account, (207,), headers=headers, body=body, label=label) as response:
        data = response.read(4 * MIB + 1)
    require(len(data) <= 4 * MIB, f'{label} returned an oversized DAV response.')
    try:
        root = ElementTree.fromstring(data)
    except ElementTree.ParseError:
        raise SmokeError(f'{label} returned invalid DAV XML.') from None
    require(root.tag == DAV + 'multistatus', f'{label} did not return a DAV multistatus document.')
    props_by_path = {}
    for entry in root.findall(DAV + 'response'):
        href = entry.findtext(DAV + 'href')
        if not href:
            continue
        result = {}
        for propstat in entry.findall(DAV + 'propstat'):
            status = propstat.findtext(DAV + 'status', '').split()
            props = propstat.find(DAV + 'prop')
            if len(status) >= 2 and status[1] == '200' and props is not None:
                result.update({prop.tag: prop.text for prop in props})
        props_by_path[urlsplit(href).path] = result
    return props_by_path


def metadata(dav, account, file, revision):
    entries = multistatus(dav, account, 'PROPFIND', file, PROPS, 'Read QA file metadata', depth='0')
    attrs = member(entries, file)
    require(attrs is not None, 'Metadata did not include the generated file.')
    file_id = attrs.get(OC + 'fileid', '')
    etag = attrs.get(DAV + 'getetag', '')
    require(isinstance(file_id, str) and re.fullmatch(r'[1-9][0-9]{0,18}', file_id) is not None,
            'DAV did not return a numeric file ID.')
    require(isinstance(etag, str) and re.fullmatch(r'"[\x21\x23-\x7e]{1,200}"', etag) is not None,
            'DAV did not return a strong ETag for the generated file.')
    mtime = attrs.get(DAV + 'getlastmodified')
    require(isinstance(mtime, str), 'DAV did not return the generated file’s modification time.')
    try:
        actual_revision = int(parsedate_to_datetime(mtime).timestamp())
    except ValueError:
        raise SmokeError('DAV returned an invalid modification time.') from None
    require(actual_revision == revision, 'DAV did not retain the requested modification timestamp.')
    return file_id, etag, attrs


def put(dav, account, file, content, revision, *, match=None):
    headers = {'X-OC-MTime': str(revision), 'Content-Type': 'application/octet-stream'}
    if match is None:
        headers['If-None-Match'] = '*'
        expected = (201,)
        label = 'Create generated file'
    else:
        headers['If-Match'] = match
        expected = (204,)
        label = 'Replace the verified generated file'
    with dav.request('PUT', file, account, expected, headers=headers, body=content, label=label) as response:
        require(response.getheader('X-OC-MTime') == 'accepted',
                'Nextcloud did not accept the explicit modification time.')


def verify_history(dav, account, other, file, original, replacement, first_time, second_time):
    file_id, first_etag, _ = metadata(dav, account, file, first_time)
    dav.checksum(file, account, len(original), digest(original))
    put(dav, account, file, replacement, second_time, match=first_etag)
    next_id, second_etag, _ = metadata(dav, account, file, second_time)
    require(next_id == file_id and second_etag != first_etag,
            'Overwriting the generated file did not retain its ID and change its ETag.')
    dav.checksum(file, account, len(replacement), digest(replacement))
    history = dav.path('versions', account, 'versions', file_id)
    original_version = history + '/' + str(first_time)
    displaced_version = history + '/' + str(second_time)
    listed = dav.lookup(history, account)
    require(member(listed, original_version) is not None and member(listed, displaced_version) is not None,
            'Version history did not list both generated revisions.')
    dav.checksum(original_version, account, len(original), digest(original))
    if other is not None:
        dav.lookup(dav.path('files', other), other, depth='0')
        dav.send('GET', original_version, other, DENIED, label='Cross-account historical bytes denied')
        guessed = dav.path('versions', other, 'versions', file_id, str(first_time))
        dav.send('GET', guessed, other, DENIED, label='Historical file ID denied in another account')
    restore = dav.path('versions', account, 'restore', str(first_time))
    # The Nextcloud virtual restore destination has no file to overwrite in DAV.
    # Overwrite:F would trigger SabreDAV's null destination precondition.
    dav.send('MOVE', original_version, account, (201, 204),
             headers={'Destination': dav.url(restore)}, label='Restore generated first revision')
    restored_id, _, _ = metadata(dav, account, file, first_time)
    require(restored_id == file_id, 'Restoring the generated revision changed the file identity.')
    dav.checksum(file, account, len(original), digest(original))
    dav.checksum(displaced_version, account, len(replacement), digest(replacement))
    print('Both revisions listed, original version downloaded and restored, displaced bytes retained.', flush=True)
    return file_id


def verify_favorite(dav, account, folder, file, file_id, revision):
    before = multistatus(dav, account, 'REPORT', folder, DISCOVER, 'Discover favorites before marking')
    require(member(before, file) is None, 'The new fixture was already in this account’s favorites.')
    patched = multistatus(dav, account, 'PROPPATCH', file, FAVORITE, 'Mark the generated file as favorite')
    values = member(patched, file)
    require(values is not None and OC + 'favorite' in values, 'The favorite property update did not succeed.')
    _, _, attrs = metadata(dav, account, file, revision)
    require(attrs.get(OC + 'favorite') in ('1', 'true'), 'DAV did not retain the favorite property.')
    after = multistatus(dav, account, 'REPORT', folder, DISCOVER, 'Discover the generated favorite')
    match = member(after, file)
    require(match is not None and match.get(OC + 'fileid') == file_id,
            'Scoped favorites discovery did not return the generated file ID.')
    print('Favorite property and scoped favorites discovery passed.', flush=True)


def run(args):
    account = Credentials.read(args.credentials)
    other = Credentials.read(args.other_credentials) if args.other_credentials else None
    if other is not None:
        require(account.username.casefold() != other.username.casefold(), 'Use distinct QA accounts.')
    require(1 <= args.timeout <= 7200, 'Set an HTTPS timeout from 1 to 7200 seconds.')
    dav = WebDav(args.url, args.ca_file, args.timeout)
    namespace = 'history-smoke-' + secrets.token_hex(12)
    folder = dav.path('files', account, namespace)
    file = folder + '/revision-probe.bin'
    # Version IDs are modification timestamps with second resolution. Two
    # nearby explicit timestamps prevent accidental same-second coalescing.
    second_time = int(time.time()) - 60
    first_time = second_time - 180
    original = payload(namespace, 1, 24603)
    replacement = payload(namespace, 2, 49317)
    folders = []
    files = []
    print(f'Generated history namespace: {namespace}', flush=True)
    try:
        dav.send('MKCOL', folder, account, (201,), label='Create generated history folder')
        folders.append((folder, account))
        put(dav, account, file, original, first_time)
        files.append((file, account))
        file_id = verify_history(dav, account, other, file, original, replacement, first_time, second_time)
        verify_favorite(dav, account, folder, file, file_id, first_time)
    finally:
        if args.cleanup:
            active_error = sys.exc_info()[0] is not None
            try:
                cleanup(dav, folders, files, account, [])
            except (SmokeError, OSError, http.client.HTTPException) as exc:
                if not active_error:
                    raise
                print(f'Generated fixture cleanup incomplete. {exc}', file=sys.stderr)
        else:
            print('Retained the generated folder, file and favorite.', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', required=True, help='Private HTTPS Nextcloud base URL')
    parser.add_argument('--ca-file', help='Trusted CA or self-signed endpoint certificate PEM file')
    parser.add_argument('--credentials', type=Path, required=True, help='Private QA credential JSON file')
    parser.add_argument('--other-credentials', type=Path, help='Second QA credential JSON file for isolation checks')
    parser.add_argument('--timeout', type=int, default=180, help='Seconds for each HTTPS socket operation')
    parser.add_argument('--cleanup', action='store_true',
                        help='Authorize removal of this invocation’s generated folder and file')
    try:
        run(parser.parse_args())
    except (SmokeError, OSError, ValueError, http.client.HTTPException) as exc:
        print(f'History smoke failed: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())

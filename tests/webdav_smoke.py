#!/usr/bin/env python3
"""Opt-in Nextcloud HTTPS smoke test using two dedicated accounts.

Each credential file is private JSON with the canonical Nextcloud username
and an app password under `username` and `password`. The test intentionally
retains its generated files unless you authorize `--cleanup`.
"""

import argparse
import base64
from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import http.client
import json
import os
from pathlib import Path
import re
import secrets
import ssl
import stat
import sys
import time
from urllib.parse import quote, unquote, urlsplit
from xml.etree import ElementTree


MIB = 1024 * 1024
DAV = '{DAV:}'
NC = '{http://nextcloud.org/ns}'
MISSING_OR_DENIED = (401, 403, 404)
PROPERTIES = b'''<?xml version="1.0" encoding="UTF-8"?>
<d:propfind xmlns:d="DAV:" xmlns:nc="http://nextcloud.org/ns">
  <d:prop><d:getcontentlength/><d:resourcetype/>
  <nc:trashbin-filename/><nc:trashbin-original-location/></d:prop>
</d:propfind>'''


class SmokeError(RuntimeError):
    """A workflow or its prerequisites failed."""


def require(condition, message):
    if not condition:
        raise SmokeError(message)


@dataclass(frozen=True, repr=False)
class Credentials:
    username: str
    authorization: str

    @classmethod
    def read(cls, path):
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
        with os.fdopen(fd, 'rb') as file:
            metadata = os.fstat(file.fileno())
            require(stat.S_ISREG(metadata.st_mode) and not metadata.st_mode & 0o077,
                    'Each credential path must be a private regular file, such as mode 600.')
            data = file.read(8193)
        require(len(data) <= 8192, 'Credential JSON exceeds 8 KiB.')
        try:
            values = json.loads(data)
            name = values['username']
            password = values['password']
        except (ValueError, TypeError, KeyError):
            raise SmokeError('Credential JSON must provide username and password.') from None
        require(isinstance(name, str) and name not in ('', '.', '..') and
                re.fullmatch(r'[A-Za-z0-9_.@+-]{1,128}', name) is not None,
                'Provide a canonical Nextcloud username without slashes, spaces or colons.')
        require(isinstance(password, str) and bool(password) and
                not any(ord(char) < 32 or ord(char) == 127 for char in password),
                'Provide a nonempty app password without control characters.')
        wire = base64.b64encode(f'{name}:{password}'.encode('utf-8')).decode('ascii')
        return cls(name, 'Basic ' + wire)


class WebDav:
    def __init__(self, url, ca_file, timeout):
        endpoint = urlsplit(url)
        require(endpoint.scheme == 'https' and endpoint.hostname and
                endpoint.username is None and endpoint.password is None and
                not endpoint.query and not endpoint.fragment,
                'Use the private HTTPS base URL with no credentials, query or fragment.')
        self.context = ssl.create_default_context(cafile=ca_file)
        self.endpoint = endpoint
        self.timeout = timeout
        self.root_path = endpoint.path.rstrip('/') + '/remote.php/dav'

    def path(self, area, account, *parts):
        encoded = '/'.join(quote(segment, safe='') for segment in (area, account.username, *parts))
        return self.root_path + '/' + encoded

    def url(self, path):
        return 'https://' + self.endpoint.netloc + path

    def connection(self):
        return http.client.HTTPSConnection(self.endpoint.hostname, self.endpoint.port,
                                           timeout=self.timeout, context=self.context)

    @contextmanager
    def request(self, method, path, account, expected, *, headers=None, body=None, label=None):
        connection = self.connection()
        request_headers = {'Authorization': account.authorization, 'Accept-Encoding': 'identity'}
        request_headers.update(headers or {})
        try:
            connection.request(method, path, body=body, headers=request_headers)
            response = connection.getresponse()
            try:
                require(response.status in expected,
                        f'{label or method} returned HTTP {response.status}, expected {expected}.')
                yield response
            finally:
                response.close()
        finally:
            connection.close()

    def send(self, method, path, account, expected, **kwargs):
        with self.request(method, path, account, expected, **kwargs):
            pass

    def lookup(self, path, account, depth='1', *, allow_missing=False):
        statuses = (207, 404, 405, 501) if allow_missing else (207,)
        with self.request('PROPFIND', path, account, statuses,
                          headers={'Depth': depth, 'Content-Type': 'application/xml'},
                          body=PROPERTIES, label='WebDAV listing') as response:
            if response.status != 207:
                return None
            xml = response.read(4 * MIB + 1)
        require(len(xml) <= 4 * MIB, 'The WebDAV listing exceeded the smoke-test limit of 4 MiB.')
        try:
            document = ElementTree.fromstring(xml)
        except ElementTree.ParseError as exc:
            raise SmokeError('The WebDAV listing returned invalid XML.') from exc
        records = {}
        for entry in document.findall(DAV + 'response'):
            href = entry.findtext(DAV + 'href')
            if href is None:
                continue
            entry_path = urlsplit(href).path
            props = {}
            for propstat in entry.findall(DAV + 'propstat'):
                status = propstat.findtext(DAV + 'status', '').split()
                successful_props = propstat.find(DAV + 'prop')
                if len(status) >= 2 and status[1] == '200' and successful_props is not None:
                    props.update({item.tag: item.text for item in successful_props})
            records[entry_path] = props
        return records

    def checksum(self, path, account, expected_size, expected_sha):
        digest = hashlib.sha256()
        received = 0
        with self.request('GET', path, account, (200,), label='Download for checksum') as response:
            while block := response.read(MIB):
                received += len(block)
                require(received <= expected_size, 'Download was larger than the uploaded file.')
                digest.update(block)
        require(received == expected_size and digest.hexdigest() == expected_sha,
                'Downloaded file length or SHA-256 did not match.')

    def interrupt_chunk(self, path, account, headers, content):
        """Close a real TLS connection after sending part of a declared PUT body."""
        connection = self.connection()
        try:
            connection.putrequest('PUT', path, skip_accept_encoding=True)
            connection.putheader('Authorization', account.authorization)
            connection.putheader('Content-Length', str(len(content)))
            for key, value in headers.items():
                connection.putheader(key, value)
            connection.endheaders()
            connection.send(memoryview(content)[:len(content) // 3])
        finally:
            connection.close()


def member(records, path):
    wanted = unquote(path).rstrip('/')
    return next((props for item, props in records.items() if unquote(item).rstrip('/') == wanted), None)


def payload(seed, index, length):
    repeat = hashlib.sha256(f'{seed}/{index}'.encode('ascii')).digest()
    count, extra = divmod(length, len(repeat))
    return repeat * count + repeat[:extra]


def digest(content):
    return hashlib.sha256(content).hexdigest()


def verify_range(dav, path, account, content):
    start, end = 11, 29
    with dav.request('GET', path, account, (206,), headers={'Range': f'bytes={start}-{end}'},
                     label='Range download') as response:
        require(response.getheader('Content-Range') == f'bytes {start}-{end}/{len(content)}',
                'Range download returned unexpected boundaries.')
        require(response.read(end - start + 2) == content[start:end + 1],
                'Range download returned unexpected bytes.')


def verify_accounts(dav, first, second, first_folder, second_folder, first_file, second_file):
    for valid_owner, other, folder, file in (
            (first, second, first_folder, first_file),
            (second, first, second_folder, second_file)):
        require(member(dav.lookup(folder, valid_owner), file) is not None,
                'A valid owner cannot list their generated file.')
        dav.send('PROPFIND', folder, other, MISSING_OR_DENIED,
                 headers={'Depth': '1'}, label='Cross-account folder denial')
        dav.send('GET', file, other, MISSING_OR_DENIED, label='Cross-account file denial')


def send_chunked(dav, account, namespace, destination, chunk_mib, count, active_uploads, *, resume=False):
    session = dav.path('uploads', account, namespace + '-chunks')
    chunk_bytes = chunk_mib * MIB
    last_bytes = 97_531
    total = (count - 1) * chunk_bytes + last_bytes
    headers = {'Destination': dav.url(destination), 'OC-Total-Length': str(total),
               'Content-Type': 'application/octet-stream'}
    confirmed = dav.lookup(session, account) if resume else {}
    if resume:
        print(f'Found {len(confirmed) - 1} prior chunk entries. Checking lengths before sending missing bytes.',
              flush=True)
    else:
        dav.send('MKCOL', session, account, (201,), headers=headers, label='Create v2 upload session')
    active_uploads.append(session)
    hasher = hashlib.sha256()
    started = time.monotonic()
    reused = 0
    first = session + '/00001'
    for index in range(1, count + 1):
        chunk = session + f'/{index:05d}'
        size = last_bytes if index == count else chunk_bytes
        content = payload(namespace, index, size)
        hasher.update(content)
        prior = member(confirmed, chunk)
        if prior is not None and prior.get(DAV + 'getcontentlength') == str(size):
            reused += size
            continue
        if index == 2 and not resume:
            dav.interrupt_chunk(chunk, account, headers, content)
            inventory = dav.lookup(session, account)
            previous = member(inventory, first)
            require(previous is not None and previous.get(DAV + 'getcontentlength') == str(chunk_bytes),
                    'The completed first chunk was not visible after the interrupted PUT.')
            incomplete = member(inventory, chunk)
            require(incomplete is None or incomplete.get(DAV + 'getcontentlength') != str(size),
                    'The interrupted PUT unexpectedly appeared as a complete chunk.')
        # The interrupted request can briefly hold the chunk's write lock.
        # Retry only that known in-flight conflict and use the same chunk name.
        for attempt in range(6 if index == 2 else 1):
            expected_status = (201, 204, 423) if index == 2 else (201, 204)
            with dav.request('PUT', chunk, account, expected_status, headers=headers, body=content,
                             label=f'Write chunk {index}/{count}') as response:
                if response.status != 423:
                    break
            time.sleep(0.25 * (attempt + 1))
        else:
            raise SmokeError('The interrupted chunk was still locked after retrying.')
        if index % 64 == 0:
            sent = index * chunk_bytes
            elapsed = time.monotonic() - started
            print(f'Confirmed {sent:,} of {total:,} bytes in {elapsed:.1f} seconds.', flush=True)
    print(f'Assembling {total:,} bytes. Reused {reused:,} bytes from the prior client process.', flush=True)
    dav.send('MOVE', session + '/.file', account, (201,),
             headers={**headers, 'Overwrite': 'F'}, label='Assemble v2 upload')
    active_uploads.remove(session)
    return total, hasher.hexdigest()


def verify_trash(dav, account, path, namespace, content):
    trash = dav.path('trashbin', account, 'trash')
    records = dav.lookup(trash, account, allow_missing=True)
    if records is None:
        print('Trash WebDAV endpoint unavailable. Restore check skipped.', flush=True)
        return
    dav.send('DELETE', path, account, (204,), label='Move synthetic probe to Trash')
    expected = namespace + '/' + unquote(path.rsplit('/', 1)[1])
    matching = []
    for _ in range(5):
        records = dav.lookup(trash, account)
        matching = [entry for entry, props in records.items() if
                    (props.get(NC + 'trashbin-original-location') or '').strip('/') == expected]
        if matching:
            break
        time.sleep(0.25)
    require(len(matching) == 1, 'Could not uniquely identify the synthetic item in Trash.')
    trashed_path = matching[0]
    require(unquote(trashed_path.rsplit('/', 1)[0]) == unquote(trash),
            'Trash returned a path outside the account Trash folder.')
    restore = dav.path('trashbin', account, 'restore', unquote(trashed_path.rsplit('/', 1)[1]))
    dav.send('GET', path, account, (404,), label='Verify the synthetic restore destination is clear')
    # Nextcloud's virtual restore target returns null for a child, which SabreDAV
    # rejects with Overwrite:F before delegating to Nextcloud's Trash backend.
    # The backend restores to the original location and chooses a unique name
    # if a file already appeared there, preserving any concurrent creation.
    dav.send('MOVE', trashed_path, account, (201, 204),
             headers={'Destination': dav.url(restore)}, label='Restore synthetic Trash probe')
    dav.checksum(path, account, len(content), digest(content))
    print('Trash restore preserved the original bytes.', flush=True)


def cleanup(dav, owned_folders, owned_files, account, active_uploads):
    issues = []

    def remove(path, owner):
        try:
            dav.send('DELETE', path, owner, (204, 404), label='Remove generated fixture')
        except (SmokeError, OSError, http.client.HTTPException) as exc:
            issues.append(str(exc))

    for session in active_uploads:
        remove(session, account)
    for path, owner in owned_files:
        remove(path, owner)
    for folder, owner in owned_folders:
        try:
            entries = dav.lookup(folder, owner)
            if any(unquote(path).rstrip('/') != unquote(folder) for path in entries):
                issues.append('A test folder still has items. Preserved its contents.')
            else:
                remove(folder, owner)
        except (SmokeError, OSError, http.client.HTTPException) as exc:
            issues.append(str(exc))
    if issues:
        raise SmokeError('Cleanup incomplete. ' + ' '.join(issues))
    print('Removed generated live paths. Nextcloud Trash retention still applies.', flush=True)


def resume_upload(dav, args, first, second):
    namespace = args.resume_namespace
    require(re.fullmatch(r'cloud-smoke-[a-f0-9]{24}', namespace) is not None,
            'Use the generated namespace saved by the previous run.')
    folders = [(dav.path('files', first, namespace), first),
               (dav.path('files', second, namespace), second)]
    renamed, other = folders[0][0] + '/renamed.bin', folders[1][0] + '/secondary.bin'
    first_content = payload(namespace, 0, 32768)
    second_content = payload(namespace, 0, 98304)
    dav.checksum(renamed, first, len(first_content), digest(first_content))
    dav.checksum(other, second, len(second_content), digest(second_content))
    assembled = folders[0][0] + '/resumed.bin'
    active_uploads = []
    print('Verified both synthetic fixture files before resuming the saved collection.', flush=True)
    total, expected = send_chunked(dav, first, namespace, assembled, args.chunk_mib, args.chunks,
                                   active_uploads, resume=True)
    dav.checksum(assembled, first, total, expected)
    dav.send('GET', assembled, second, MISSING_OR_DENIED, label='Cross-account assembled-file denial')
    print(f'Resumed process downloaded {total:,} bytes with matching SHA-256 {expected}.', flush=True)
    if args.cleanup:
        verify_trash(dav, first, renamed, namespace, first_content)
        cleanup(dav, folders, [(renamed, first), (assembled, first), (other, second)], first, active_uploads)


def run(args):
    first = Credentials.read(args.credentials)
    second = Credentials.read(args.other_credentials)
    require(first.username.casefold() != second.username.casefold(), 'Use two distinct test accounts.')
    require(5 <= args.chunk_mib <= 64 and 3 <= args.chunks <= 10000,
            'Use a chunk size of 5 to 64 MiB and 3 to 10000 chunks.')
    require(1 <= args.timeout <= 7200, 'Set an HTTPS timeout from 1 to 7200 seconds.')
    dav = WebDav(args.url, args.ca_file, args.timeout)
    if args.resume_namespace:
        return resume_upload(dav, args, first, second)
    namespace = 'cloud-smoke-' + secrets.token_hex(12)
    first_folder = dav.path('files', first, namespace)
    second_folder = dav.path('files', second, namespace)
    first_file = first_folder + '/original.bin'
    renamed = first_folder + '/renamed.bin'
    second_file = second_folder + '/secondary.bin'
    assembled = first_folder + '/resumed.bin'
    owned_folders = []
    owned_files = []
    active_uploads = []
    print(f'Synthetic namespace in each account: {namespace}', flush=True)
    try:
        for folder, owner in ((first_folder, first), (second_folder, second)):
            dav.lookup(dav.path('files', owner), owner, depth='0')
            dav.send('MKCOL', folder, owner, (201,), label='Create generated folder')
            owned_folders.append((folder, owner))
        content = payload(namespace, 0, 32768)
        other_content = payload(namespace, 0, 98304)
        headers = {'If-None-Match': '*', 'Content-Type': 'application/octet-stream'}
        for file, owner, data in ((first_file, first, content), (second_file, second, other_content)):
            dav.send('PUT', file, owner, (201,), headers=headers, body=data, label='Upload synthetic file')
            owned_files.append((file, owner))
            dav.checksum(file, owner, len(data), digest(data))
        verify_accounts(dav, first, second, first_folder, second_folder, first_file, second_file)
        verify_range(dav, first_file, first, content)
        dav.send('MOVE', first_file, first, (201,),
                 headers={'Destination': dav.url(renamed), 'Overwrite': 'F'}, label='Rename synthetic file')
        owned_files.remove((first_file, first))
        owned_files.append((renamed, first))
        require(member(dav.lookup(first_folder, first), renamed) is not None,
                'Renamed item was missing from authenticated listing.')
        dav.send('GET', first_file, first, (404,), label='Verify old path is gone after rename')
        dav.checksum(renamed, first, len(content), digest(content))
        print('Upload, listing, range, rename, checksums and two-way account isolation passed.', flush=True)
        total, expected = send_chunked(dav, first, namespace, assembled,
                                       args.chunk_mib, args.chunks, active_uploads)
        owned_files.append((assembled, first))
        dav.checksum(assembled, first, total, expected)
        dav.send('GET', assembled, second, MISSING_OR_DENIED, label='Cross-account assembled-file denial')
        print(f'Interrupted v2 upload resumed. Downloaded {total:,} bytes with matching SHA-256.', flush=True)
        if args.cleanup:
            verify_trash(dav, first, renamed, namespace, content)
    except Exception:
        if args.cleanup:
            try:
                cleanup(dav, owned_folders, owned_files, first, active_uploads)
            except (SmokeError, OSError, http.client.HTTPException) as exc:
                print(f'Cleanup warning: {exc}', file=sys.stderr)
        raise
    else:
        if args.cleanup:
            cleanup(dav, owned_folders, owned_files, first, active_uploads)
        else:
            print('Retained the generated fixtures. Trash and removal were skipped.', flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', required=True, help='Private Nextcloud HTTPS base URL')
    parser.add_argument('--credentials', type=Path, required=True, help='First private credential JSON file')
    parser.add_argument('--other-credentials', type=Path, required=True, help='Second private credential JSON file')
    parser.add_argument('--ca-file', help='Optional trusted CA or pinned self-signed certificate PEM file')
    parser.add_argument('--timeout', type=int, default=180, help='Seconds for each HTTPS socket operation')
    parser.add_argument('--chunk-mib', type=int, default=5, help='MiB per chunk before the final short chunk')
    parser.add_argument('--chunks', type=int, default=3, help='Number of chunks in the assembled file')
    parser.add_argument('--resume-namespace',
                        help='Resume a generated collection using the exact original size and chunk count')
    parser.add_argument('--cleanup', action='store_true',
                        help='Authorize Trash testing and removal of this invocation’s generated paths')
    try:
        run(parser.parse_args())
    except (SmokeError, OSError, ValueError, http.client.HTTPException) as exc:
        print(f'WebDAV smoke failed: {exc}', file=sys.stderr)
        return 1
    return 0


if __name__ == '__main__':
    sys.exit(main())

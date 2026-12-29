#!/usr/bin/env python3
"""Select and verify the optional DAV guard from a streamed deployment tar."""

import argparse
import hashlib
import os
from pathlib import Path
import posixpath
import re
import sys
import tarfile


GUARD_MEMBER = 'guard-runtime.tar'
GUARD_DIGEST = 'dav_guard_sha256'
MAX_GUARD_BYTES = 512 * 1024
MAX_DEPLOYMENT_BYTES = 64 * 1024 * 1024
ZERO_BLOCK = bytes(tarfile.BLOCKSIZE)


def valid_guard_digest(value):
    return isinstance(value, str) and re.fullmatch(r'[a-f0-9]{64}', value) is not None


def receipt_guard_digest(receipt):
    if GUARD_DIGEST not in receipt:
        return None
    digest = receipt[GUARD_DIGEST]
    if not valid_guard_digest(digest):
        raise ValueError('Invalid DAV guard digest in recovery receipt.')
    return digest


class BoundedDeployment:
    def __init__(self, source):
        self.source = source
        self.remaining = MAX_DEPLOYMENT_BYTES

    def read(self, size):
        data = self.source.read(min(size, self.remaining + 1))
        self.remaining -= len(data)
        if self.remaining < 0:
            raise ValueError('The deployment archive exceeds the verification size limit.')
        return data


class DeploymentMember(tarfile.TarInfo):
    @classmethod
    def fromtarfile(cls, archive):
        try:
            return super().fromtarfile(archive)
        except tarfile.EOFHeaderError:
            raise
        except tarfile.HeaderError as error:
            # TarFile.next() otherwise accepts some malformed headers as EOF.
            raise tarfile.ReadError('Invalid deployment archive header.') from error


def read_guard(source, expected):
    if expected is not None and not valid_guard_digest(expected):
        raise ValueError('Expected a lowercase SHA-256 digest for the DAV guard.')
    guard = None
    with tarfile.open(fileobj=BoundedDeployment(source), mode='r|', tarinfo=DeploymentMember) as deployment:
        for member in deployment:
            if posixpath.normpath(member.name).lstrip('/') != GUARD_MEMBER:
                continue
            if member.name != GUARD_MEMBER or guard is not None:
                raise ValueError('The deployment archive has a duplicate or noncanonical DAV guard member.')
            if expected is None:
                raise ValueError('The deployment archive contains an undeclared DAV guard.')
            if (member.type != tarfile.REGTYPE or member.issparse()
                    or not 0 < member.size <= MAX_GUARD_BYTES):
                raise ValueError('The DAV guard must be a small regular archive member.')
            with deployment.extractfile(member) as stream:
                guard = stream.read()
            if len(guard) != member.size or hashlib.sha256(guard).hexdigest() != expected:
                raise ValueError('The archived DAV guard does not match its recovery receipt.')
        # A real tar has two end markers. Inspect even prefetched padding so a
        # concatenated archive cannot hide another DAV guard after the first.
        if deployment.fileobj.read(tarfile.BLOCKSIZE) != ZERO_BLOCK:
            raise ValueError('The deployment archive is missing its final end marker.')
        while padding := deployment.fileobj.read(64 * 1024):
            if padding.strip(b'\0'):
                raise ValueError('The deployment archive has data after its end markers.')
    if expected is not None and guard is None:
        raise ValueError('The deployment archive is missing its declared DAV guard.')
    return guard


def extract(stream, *, expected, output):
    guard = read_guard(stream, None if expected == '-' else expected)
    if guard is None:
        return False
    fd = os.open(output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, 'wb') as destination:
        destination.write(guard)
    return True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    command = commands.add_parser('extract', help='Verify stdin and write the declared guard, if present')
    command.add_argument('--expected', required=True, help='Lowercase SHA-256 digest or - for a stock recovery set')
    command.add_argument('--output', type=Path, required=True, help='New private output file for a declared guard')
    args = parser.parse_args()
    extract(sys.stdin.buffer, expected=args.expected, output=args.output)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, tarfile.TarError) as error:
        raise SystemExit(str(error)) from None

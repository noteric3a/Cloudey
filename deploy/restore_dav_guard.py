#!/usr/bin/env python3
"""Prepare and verify the archived DAV guard in an isolated recovery state."""

import argparse
import hashlib
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tarfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dav_overlay_bundle import capture, restore
from recovery_guard import extract


def private_state(path):
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
        raise ValueError('Use an existing owner-private recovery directory.')
    return path


def prepare(stream, expected, image, state):
    archive = state / 'guard-runtime.tar'
    if extract(stream, expected=expected, output=archive):
        restore(archive, image, state / 'guard-overlay', state / 'guard.compose.json')


def verify(expected, app, cron, state):
    if not re.fullmatch(r'[0-9a-f]{64}', expected):
        raise ValueError('A recorded DAV guard digest is required to verify the recovered roles.')
    captured = state / 'guard-runtime-captured.tar'
    capture(app, cron, captured)
    with captured.open('rb') as archive:
        if hashlib.file_digest(archive, 'sha256').hexdigest() != expected:
            raise ValueError('The recovered roles did not reproduce the archived DAV guard.')
    print('The restored app and paused worker matched the archived DAV guard byte-for-byte.')


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    materialize = commands.add_parser('prepare', help='Read the deployment tar on stdin and check the receipt')
    materialize.add_argument('--image', required=True)
    assess = commands.add_parser('verify', help='Compare the running isolated recovery roles with the receipt')
    assess.add_argument('--app', required=True)
    assess.add_argument('--cron', required=True)
    for command in (materialize, assess):
        command.add_argument('--expected', required=True)
        command.add_argument('--state', type=Path, required=True)
    args = parser.parse_args()
    state = private_state(args.state)
    if args.command == 'prepare':
        prepare(sys.stdin.buffer, args.expected, args.image, state)
    else:
        verify(args.expected, args.app, args.cron, state)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, tarfile.TarError, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error)) from None

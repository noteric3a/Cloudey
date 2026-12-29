#!/usr/bin/env python3
"""Prepare the version-bound DAV overlay in a fresh local directory."""

import argparse
import hashlib
from pathlib import Path
import subprocess


SOURCES = {
    'apps/dav/lib/Connector/Sabre/File.php': (
        '5f4dc8fee6d42be63c3351641c5d4d6a788fda378e4a6867d5712e33654ebfe9',
        '12514fb37b9565ccea3330de962e84f24bf04abf0b7b54dc9086eb6688f37eb2',
    ),
    'lib/private/Files/Storage/Local.php': (
        '886014276612c86e7c2f6cb8dca13518197027fee8ae73c413783b9ae4eb2aa9',
        'd2556464684d7b96234881db1f8cfaa5d973e9cc254b81d2e8134b5fa8123f64',
    ),
}


def build(container, directory):
    originals = {}
    for name, (original_hash, _) in SOURCES.items():
        data = subprocess.check_output(['docker', 'exec', container, 'cat', '/var/www/html/' + name])
        if hashlib.sha256(data).hexdigest() != original_hash:
            raise ValueError(f'{name} differs from the reviewed Nextcloud 35.0.4 source.')
        originals[name] = data

    directory.mkdir(mode=0o700)
    for name, data in originals.items():
        source = directory / name
        source.parent.mkdir(parents=True, exist_ok=True)
        source.write_bytes(data)
    patch = Path(__file__).resolve().with_name('dav-home-overwrite-35.0.4.patch')
    subprocess.run(['patch', '-p1', '--batch', '--forward', '--fuzz=0', '--directory', directory,
                    '--input', patch, '--silent'], check=True)
    for name, (_, overlay_hash) in SOURCES.items():
        source = directory / name
        if hashlib.sha256(source.read_bytes()).hexdigest() != overlay_hash:
            raise ValueError(f'{name} differs from the reviewed overlay.')
        source.chmod(0o644)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('container', help='Running Nextcloud 35.0.4 container used as a read-only source')
    parser.add_argument('output', type=Path, help='New directory for the checked overlay files')
    args = parser.parse_args()
    try:
        build(args.container, args.output.resolve())
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error)) from None

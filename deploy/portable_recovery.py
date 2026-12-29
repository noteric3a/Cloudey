#!/usr/bin/env python3
"""Copy and verify one encrypted Cloudey recovery set on local media."""

import argparse
from dataclasses import dataclass
import json
import os
from pathlib import Path
import posixpath
import re
import subprocess
import sys
import tarfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from recovery_guard import GUARD_DIGEST, read_guard, receipt_guard_digest
from recovery_manifest import EXPECTED_PATHS


ID = r'[a-f0-9]{64}'
REFERENCE = r'ee-\d{8}T\d{6}Z'
RECEIPT_PATH = '/verified-recovery-set.json'
IMAGE_PATH = '/app-image.tar'


class RecoveryError(Exception):
    pass


def require(condition, message):
    if not condition:
        raise RecoveryError(message)


@dataclass
class Repository:
    command: list
    path: str
    password: str

    def invocation(self, *args):
        argv = [*self.command, '--no-cache', '--repo', self.path, '--password-file', self.password, *args]
        env = {key: value for key, value in os.environ.items() if not key.startswith('RESTIC_')}
        return argv, env

    def run(self, *args):
        argv, env = self.invocation(*args)
        result = subprocess.run(argv, env=env, stdin=subprocess.DEVNULL, capture_output=True, check=False)
        if result.returncode:
            raise RecoveryError(f'Restic {args[0]} failed (exit {result.returncode}).')
        return result.stdout

    def identity(self):
        config = json.loads(self.run('cat', 'config', '--no-lock'))
        require(re.fullmatch(ID, config['id']), 'Unexpected repository ID.')
        return config['id']

    def catalog(self):
        return json.loads(self.run('snapshots', '--json', '--no-lock'))

    def verify_deployment(self, snapshot, expected_guard):
        argv, env = self.invocation('dump', '--no-lock', snapshot, '/deployment.tar')
        with subprocess.Popen(argv, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                              stderr=subprocess.DEVNULL) as loader:
            try:
                read_guard(loader.stdout, expected_guard)
            except (OSError, ValueError, tarfile.TarError) as error:
                raise RecoveryError('Deployment archive verification failed. ' + str(error)) from None
            require(loader.wait() == 0, 'Restic could not read the deployment archive.')


def member(rows, tags, paths, role):
    matches = [row for row in rows if set(row.get('tags', [])) == tags]
    require(len(matches) == 1, f'Expected one {role} snapshot for this recovery set.')
    row = matches[0]
    require(set(row['paths']) == paths and re.fullmatch(ID, row['id']) and re.fullmatch(ID, row['tree']),
            f'Unexpected {role} snapshot metadata.')
    return row


def recovery_set(repo, reference, *, copied):
    rows = repo.catalog()
    receipt = member(rows, {reference, 'verified'}, {RECEIPT_PATH}, 'receipt')
    raw_receipt = repo.run('dump', '--no-lock', receipt['id'], RECEIPT_PATH)
    manifest = json.loads(raw_receipt)
    require(manifest['schema'] == 1 and manifest['reference'] == reference
            and manifest['verification'] in {'structure', 'all-data'}
            and re.fullmatch('sha256:' + ID, manifest['application_image'])
            and set(manifest['snapshots']) == set(EXPECTED_PATHS), 'Invalid recovery receipt.')

    members = {role: member(rows, {reference, role}, paths, role) for role, paths in EXPECTED_PATHS.items()}
    members['runtime_image'] = member(rows, {'app-image-' + manifest['application_image'].split(':')[1]},
                                      {IMAGE_PATH}, 'runtime image')
    members['receipt'] = receipt
    if copied:
        origins = [row.get('original', '') for row in members.values()]
        require(all(re.fullmatch(ID, origin) for origin in origins) and len(set(origins)) == len(members),
                'The copied snapshots lack unique source IDs.')
        id_field = 'original'
    else:
        require(all(not row.get('original') for row in members.values()), 'Expected the primary recovery source.')
        id_field = 'id'
    require(all(members[role][id_field] == snapshot_id for role, snapshot_id in manifest['snapshots'].items()),
            'Recovery receipt IDs do not match the repository catalog.')
    repo.verify_deployment(members['deployment']['id'], receipt_guard_digest(manifest))
    return manifest, raw_receipt, members


def local_path(value):
    if not value.startswith('/') or value.startswith('//') or posixpath.normpath(value) != value or value == '/':
        raise argparse.ArgumentTypeError('A normalized absolute local path is required.')
    return value


def empty_directory(path, container):
    if container:
        result = subprocess.run(
            ['docker', 'exec', container, '/bin/sh', '-ec',
             'test -d "$1" && test ! -L "$1" && entries=$(ls -A "$1") && test -z "$entries"', 'check', path],
            capture_output=True, check=False,
        )
        return result.returncode == 0
    directory = Path(path)
    return not directory.is_symlink() and directory.is_dir() and next(directory.iterdir(), None) is None


def parse_args():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('operation', choices=('copy', 'verify'))
    parser.add_argument('--reference', required=True)
    parser.add_argument('--repository', required=True, type=local_path)
    parser.add_argument('--password-file', required=True, type=local_path)
    parser.add_argument('--source', type=local_path)
    parser.add_argument('--source-password-file', type=local_path)
    parser.add_argument('--initialize', action='store_true', help='Initialize a new destination repository.')
    parser.add_argument('--container', help='Run Restic in the given offline Docker runner.')
    args = parser.parse_args()
    if not re.fullmatch(REFERENCE, args.reference):
        parser.error('Supply the exact verified recovery-set tag.')
    if args.operation == 'copy':
        if not args.source or not args.source_password_file:
            parser.error('Copy requires a local source repository and its password file.')
        if args.source == args.repository or args.source_password_file == args.password_file:
            parser.error('The source and destination must use separate repositories and password files.')
    elif args.source or args.source_password_file or args.initialize:
        parser.error('Verification requires only the destination repository and its password file.')
    if args.container and not re.fullmatch(r'[a-zA-Z0-9][a-zA-Z0-9_.-]*', args.container):
        parser.error('Invalid Docker container name.')
    return args


def main():
    args = parse_args()
    if args.container:
        network = subprocess.check_output(
            ['docker', 'inspect', '--format', '{{.HostConfig.NetworkMode}}', args.container],
            stderr=subprocess.DEVNULL, text=True,
        ).strip()
        require(network == 'none', 'The Restic runner must have networking disabled.')
    command = ['docker', 'exec', args.container, '/usr/bin/restic'] if args.container else ['restic']
    dest = Repository(command, args.repository, args.password_file)
    source_members = None
    if args.operation == 'copy':
        source = Repository(command, args.source, args.source_password_file)
        source_id = source.identity()
        _, original_receipt, source_members = recovery_set(source, args.reference, copied=False)
        source_opts = ['--from-repo', source.path, '--from-password-file', source.password]
        if args.initialize:
            require(empty_directory(dest.path, args.container), 'Initialization requires an empty local directory.')
            dest.run('init', *source_opts, '--copy-chunker-params', '--no-lock')
        require(dest.identity() != source_id, 'Destination must be an independently encrypted repository.')
        dest.run('copy', *source_opts, '--no-lock', '--', *(row['id'] for row in source_members.values()))

    manifest, raw_receipt, members = recovery_set(dest, args.reference, copied=True)
    if source_members is not None:
        require(raw_receipt == original_receipt, 'The original receipt was not preserved.')
        for role, before in source_members.items():
            after = members[role]
            require(after['original'] == before['id'] and after['tree'] == before['tree']
                    and after['time'] == before['time'], f'The copied {role} snapshot differs from the source.')
    dest.run('check', '--read-data')
    report = {
        'reference': args.reference,
        'repository_id': dest.identity(),
        'verification': 'all-data',
        'application_image': manifest['application_image'],
        'snapshots': {role: {'id': row['id'], 'original': row['original']} for role, row in members.items()},
    }
    if GUARD_DIGEST in manifest:
        report[GUARD_DIGEST] = manifest[GUARD_DIGEST]
    print(json.dumps(report, indent=2, sort_keys=True))


if __name__ == '__main__':
    try:
        main()
    except RecoveryError as error:
        raise SystemExit(str(error))
    except (KeyError, OSError, TypeError, ValueError, subprocess.CalledProcessError):
        raise SystemExit('Cloudey could not read the encrypted recovery repository metadata.')

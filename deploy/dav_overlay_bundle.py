#!/usr/bin/env python3
"""Archive or materialize the reviewed Nextcloud 35.0.4 DAV runtime overlay."""

import argparse
import hashlib
from io import BytesIO
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tarfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from build_dav_overlay import SOURCES, build


RELEASE = '35.0.4'
MANIFEST = 'manifest.json'
MAX_SIZE = 512 * 1024
IMAGE_ID = re.compile(r'sha256:[0-9a-f]{64}')


def manifest(image_id):
    if not IMAGE_ID.fullmatch(image_id):
        raise ValueError('An immutable local Docker image ID is required.')
    return {
        'schema': 1,
        'nextcloud_version': RELEASE,
        'image_id': image_id,
        'sha256': {name: checked_hash for name, (_, checked_hash) in SOURCES.items()},
    }


def inspect_source(container):
    source, = json.loads(subprocess.check_output(['docker', 'container', 'inspect', container]))
    if not source['State']['Running'] or f'NEXTCLOUD_VERSION={RELEASE}' not in source['Config']['Env']:
        raise ValueError(f'A running Nextcloud {RELEASE} source container is required.')
    return source


def write_bundle(archive, expected, files):
    data = bundle_bytes(expected, files)
    with archive.open('xb') as stream:
        stream.write(data)


def bundle_bytes(expected, files):
    payload = {MANIFEST: (json.dumps(expected, sort_keys=True) + '\n').encode()}
    payload.update(files)
    output = BytesIO()
    with tarfile.open(fileobj=output, mode='w', format=tarfile.USTAR_FORMAT) as bundle:
        for name, data in payload.items():
            member = tarfile.TarInfo(name)
            member.size = len(data)
            member.mode = 0o444
            bundle.addfile(member, BytesIO(data))
    return output.getvalue()


def pack(container, archive):
    source = inspect_source(container)
    expected = manifest(source['Image'])
    staging = archive.with_name(archive.name + '.sources')
    if archive.exists():
        raise FileExistsError(archive)
    build(source['Id'], staging)
    write_bundle(archive, expected, {name: (staging / name).read_bytes() for name in SOURCES})


def capture(app, cron, archive):
    sources = [inspect_source(role) for role in (app, cron)]
    if sources[0]['Id'] == sources[1]['Id'] or sources[0]['Image'] != sources[1]['Image']:
        raise ValueError('Guard capture requires distinct app and cron containers on the same image.')
    data = capture_bytes(sources)
    with archive.open('xb') as output:
        output.write(data)


def capture_bytes(sources):
    if any(f'NEXTCLOUD_VERSION={RELEASE}' not in source['Config']['Env'] for source in sources):
        raise ValueError(f'The reviewed guard is tied to Nextcloud {RELEASE}.')
    expected = manifest(sources[0]['Image'])
    targets = {f'/var/www/html/{name}': name for name in SOURCES}
    observed = []
    for source in sources:
        mounts = {mount['Destination']: mount for mount in source['Mounts'] if mount['Destination'] in targets}
        if set(mounts) != set(targets) or any(m['Type'] != 'bind' or m['RW'] for m in mounts.values()):
            raise ValueError('Both runtime roles must bind each reviewed file read-only.')
        observed.append({target: mount['Source'] for target, mount in mounts.items()})
    if observed[0] != observed[1]:
        raise ValueError('App and cron must bind the same reviewed files.')

    files = {}
    for source in sources:
        for target, name in targets.items():
            data = subprocess.check_output(['docker', 'exec', source['Id'], 'head', '-c', str(MAX_SIZE + 1), target])
            if len(data) > MAX_SIZE or hashlib.sha256(data).hexdigest() != expected['sha256'][name]:
                raise ValueError(f'The running guard bytes failed verification for {name}.')
            files[name] = data
    return bundle_bytes(expected, files)


def backup_state(app, cron, image_id, archive):
    """Observe the exact running DAV state, and optionally retain its reviewed overlay."""
    if not IMAGE_ID.fullmatch(image_id):
        raise ValueError('An immutable local Docker image ID is required.')
    sources = json.loads(subprocess.check_output(['docker', 'container', 'inspect', app, cron]))
    app_source, cron_source = sources
    if (app_source['Id'] == cron_source['Id'] or any(source['Image'] != image_id
            or not source['State']['Running'] or source['State']['Paused'] for source in sources)):
        raise ValueError('The running app and cron must be distinct containers on the selected image.')
    targets = {name: Path('/var/www/html') / name for name in SOURCES}
    image_files = {name: Path('/usr/src/nextcloud') / name for name in SOURCES}
    parents = {str(path) for target in targets.values() for path in target.parents if str(path) != '/var/www/html'}
    parents.update(str(path) for target in image_files.values() for path in (target, *target.parents))
    mounts = {mount['Destination'] for source in sources for mount in source['Mounts']}
    mounts.update(path for source in sources for path in (source['HostConfig'].get('Tmpfs') or {}))
    if mounts & parents:
        raise ValueError('A separate mount covers the DAV runtime directory. Its contents need their own recovery support.')
    digest = '-'
    if mounts & {str(target) for target in targets.values()}:
        data = capture_bytes(sources)
        digest = hashlib.sha256(data).hexdigest()
        if archive is not None:
            with archive.open('xb') as output:
                output.write(data)
    else:
        for source in sources:
            for name, target in targets.items():
                shipped, running = subprocess.check_output([
                    'docker', 'exec', source['Id'], 'sha256sum', str(image_files[name]), str(target),
                ], text=True).splitlines()
                if shipped.split()[0] != running.split()[0]:
                    raise ValueError(f'The running DAV file {name} differs from its image without a reviewed mount.')
    return app_source['Id'], cron_source['Id'], digest


def restore(archive, image_id, directory, override):
    expected = manifest(image_id)
    names = {MANIFEST, *SOURCES}
    payload = {}
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(archive, flags), 'rb') as stream:
        # The format is fixed and uncompressed. Enforce the overall bound before
        # parsing and read members by name without ever extracting filesystem paths.
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= MAX_SIZE:
            raise ValueError('The DAV overlay archive must be a small regular file.')
        contents = stream.read(MAX_SIZE + 1)
    if len(contents) != info.st_size:
        raise ValueError('The DAV overlay archive changed size while it was read.')
    with tarfile.open(fileobj=BytesIO(contents), mode='r:') as bundle:
        for member in bundle:
            if (member.name not in names or member.name in payload or member.type != tarfile.REGTYPE
                    or not 0 < member.size <= MAX_SIZE):
                raise ValueError('The DAV overlay archive contains an unexpected entry.')
            with bundle.extractfile(member) as data:
                payload[member.name] = data.read()
    if set(payload) != names or json.loads(payload[MANIFEST]) != expected:
        raise ValueError('The DAV overlay manifest does not match the reviewed build and selected image.')
    for name, expected_hash in expected['sha256'].items():
        if hashlib.sha256(payload[name]).hexdigest() != expected_hash:
            raise ValueError(f'The archived overlay bytes failed verification for {name}.')

    directory = directory.absolute()
    if override.exists() or override.is_symlink():
        raise FileExistsError(override)
    directory.mkdir(mode=0o700)
    mounts = []
    for name in SOURCES:
        target = directory / name
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open('xb') as file:
            file.write(payload[name])
        target.chmod(0o444)
        mounts.append({
            'type': 'bind', 'source': str(target).replace('$', '$$'), 'target': '/var/www/html/' + name,
            'read_only': True, 'bind': {'create_host_path': False},
        })
    # JSON is also a Compose input. Both Nextcloud roles must see the same files.
    service = {'image': image_id, 'pull_policy': 'never', 'volumes': mounts}
    with override.open('x') as output:
        json.dump({'services': {'app': service, 'cron': service}}, output, indent=2)
        output.write('\n')


def main():
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    package = commands.add_parser('pack', help='Build an archive from a verified running source')
    package.add_argument('container')
    package.add_argument('archive', type=Path)
    live = commands.add_parser('capture', help='Archive the actual reviewed guard mounts from both running roles')
    live.add_argument('app')
    live.add_argument('cron')
    live.add_argument('archive', type=Path)
    backup = commands.add_parser('backup-state', help='Verify and optionally archive the running DAV deployment')
    backup.add_argument('app')
    backup.add_argument('cron')
    backup.add_argument('image_id')
    backup.add_argument('archive', type=Path, nargs='?')
    materialize = commands.add_parser('restore', help='Verify an archive and render a review Compose override')
    materialize.add_argument('archive', type=Path)
    materialize.add_argument('image_id')
    materialize.add_argument('directory', type=Path)
    materialize.add_argument('override', type=Path)
    args = parser.parse_args()
    if args.command == 'pack':
        pack(args.container, args.archive)
    elif args.command == 'capture':
        capture(args.app, args.cron, args.archive)
    elif args.command == 'backup-state':
        print(*backup_state(args.app, args.cron, args.image_id, args.archive))
    else:
        restore(args.archive, args.image_id, args.directory, args.override)


if __name__ == '__main__':
    try:
        main()
    except (OSError, ValueError, tarfile.TarError, subprocess.CalledProcessError) as error:
        raise SystemExit(str(error)) from None

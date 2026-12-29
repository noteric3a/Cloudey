"""Round-trip recorded backend images through a synthetic encrypted recovery set."""

import argparse
import hashlib
import io
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import tarfile
import tempfile
import time


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'deploy'))
from recovery_runtime import observed_backends, select_backends


CONTENTS = b'CloudDrive deployment image recovery fixture\n'
READ_ROWS = 'SELECT HEX(payload) FROM release_check WHERE id=1;'
CHECKOUT_PINS = f"DB_IMAGE=mariadb:12.1@sha256:{'a' * 64}\nCACHE_IMAGE=redis:8.0@sha256:{'b' * 64}\n"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def run(*command, data=None, timeout=45):
    return subprocess.run(command, input=data, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                          env={key: value for key, value in os.environ.items() if not key.startswith('RESTIC_')},
                          timeout=timeout, check=True).stdout


def docker(*args, **kwargs):
    return run('docker', '--host=unix:///var/run/docker.sock', *args, **kwargs)


def inspect(*containers):
    return json.loads(docker('inspect', '--type=container', *containers))


def wait_for_database(container):
    end = time.monotonic() + 45
    while time.monotonic() < end:
        try:
            docker('exec', container, 'healthcheck.sh', '--connect', '--innodb_initialized', timeout=5)
            return
        except subprocess.CalledProcessError:
            time.sleep(0.5)
    raise RuntimeError('The isolated database did not finish initialization.')


def sql(container, query):
    return docker('exec', '-i', container, 'sh', '-ec',
                  'export MYSQL_PWD=$(cat /run/secrets/db); exec mariadb --user=clouddrive -N clouddrive',
                  data=query.encode())


def archive_deployment(database_image, cache_image):
    archive = io.BytesIO()
    observed = f'Database image {database_image}\nCache image {cache_image}\n'
    with tarfile.open(fileobj=archive, mode='w') as tar:
        for name, value in (('deployment-info', observed), ('deploy/images.env', CHECKOUT_PINS)):
            data = value.encode()
            member = tarfile.TarInfo(name)
            member.size = len(data)
            tar.addfile(member, io.BytesIO(data))
    return archive.getvalue()


def drill(state, restic_binary):
    prefix = 'ee-clouddrive-runtime-qa-' + secrets.token_hex(5)
    containers = []
    database_pass = state / 'database-password'
    root_pass = state / 'database-root'
    restic_pass = state / 'restic-password'
    for path in (database_pass, root_pass, restic_pass):
        with path.open('x') as output:
            output.write(secrets.token_hex(32) + '\n')
        path.chmod(0o400 if path == restic_pass else 0o444)
    restic = (str(restic_binary), '--no-cache', '--no-lock', '--repository-file')
    repository = state / 'repository-location'
    with repository.open('x') as output:
        output.write(str(state / 'encrypted') + '\n')
    restic = (*restic, str(repository), '--password-file', str(restic_pass))

    def start(project, role, image):
        data = state / f'{project}-{role}'
        data.mkdir(mode=0o700)
        target = '/var/lib/mysql' if role == 'db' else '/data'
        mounts = {target: data}
        if role == 'db':
            mounts.update({'/run/secrets/db': database_pass, '/run/secrets/db_root': root_pass})
            options = ('--env', 'MARIADB_DATABASE=clouddrive', '--env', 'MARIADB_USER=clouddrive',
                       '--env', 'MARIADB_PASSWORD_FILE=/run/secrets/db',
                       '--env', 'MARIADB_ROOT_PASSWORD_FILE=/run/secrets/db_root')
            process = ('--innodb-buffer-pool-size=64M',)
        else:
            options = ()
            process = ('redis-server', '--save', '', '--appendonly', 'no')
        command = []
        for destination, source in mounts.items():
            readonly = ',readonly' if destination.startswith('/run/secrets/') else ''
            command.extend(('--mount', f'type=bind,source={source},target={destination}{readonly}'))
        container = docker('create', '--pull=never', '--network=none', '--memory=768m', '--pids-limit=128',
                           '--name', f'{project}-{role}', '--label', f'com.docker.compose.project={project}',
                           '--label', f'com.docker.compose.service={role}', '--label', 'io.ee.purpose=runtime-recovery-qa',
                           *command, *options, image, *process).decode().strip()
        containers.append(container)
        row, = inspect(container)
        require(row['HostConfig']['NetworkMode'] == 'none' and not row['HostConfig']['PortBindings']
                and {(m['Type'], m['Destination'], Path(m['Source'])) for m in row['Mounts']}
                == {('bind', destination, source) for destination, source in mounts.items()},
                'The test container must have only its own scratch mounts and no network.')
        docker('start', container)
        if role == 'db':
            wait_for_database(container)
        return container

    def stop(container):
        if inspect(container)[0]['State']['Running']:
            docker('stop', '--time', '15', container, timeout=25)

    try:
        checkout = select_backends((ROOT / 'deploy/images.env').read_text().splitlines())
        for reference in checkout:
            docker('image', 'inspect', reference)
        source = prefix + '-source'
        source_db, source_cache = [start(source, role, image) for role, image in zip(('db', 'cache'), checkout)]
        observed = observed_backends(inspect(source_db, source_cache), project=source)
        db_id, db_image, db_image_id, _, cache_image, cache_image_id = observed
        for ref, image_id in ((db_image, db_image_id), (cache_image, cache_image_id)):
            require(docker('image', 'inspect', '--format', '{{.Id}}', ref).decode().strip() == image_id,
                    'The local pinned backend differed from the running image.')
        sql(db_id, 'CREATE TABLE release_check (id INT PRIMARY KEY, payload BLOB NOT NULL); '
            f"INSERT INTO release_check VALUES (1, X'{CONTENTS.hex()}');")
        require(docker('exec', source_cache, 'redis-cli', 'SET', 'release-marker', 'initial').strip() == b'OK',
                'The isolated source cache did not accept a fixture.')
        require(observed_backends(inspect(source_db, source_cache), project=source) == observed,
                'The source runtime changed before the database dump.')
        dump = docker('exec', db_id, 'sh', '-ec', 'export MYSQL_PWD=$(cat /run/secrets/db); '
                      'exec mariadb-dump --user=clouddrive --single-transaction --quick --skip-lock-tables clouddrive')
        stop(source_cache)
        stop(source_db)

        run(*restic, 'init')
        for name, body in (('database.sql', dump), ('deployment.tar', archive_deployment(db_image, cache_image))):
            run(*restic, 'backup', '--stdin', f'--stdin-filename={name}', '--tag', name, data=body)
        run(*restic, 'check', '--read-data')

        def recover(name):
            snapshots = json.loads(run(*restic, 'snapshots', '--tag', name, '--json'))
            snapshot, = snapshots
            require(snapshot['paths'] == ['/' + name], 'Unexpected encrypted recovery snapshot scope.')
            return run(*restic, 'dump', snapshot['id'], '/' + name)

        with tarfile.open(fileobj=io.BytesIO(recover('deployment.tar')), mode='r:') as archived:
            runtime = archived.extractfile('deployment-info').read().decode().splitlines()
            candidate = archived.extractfile('deploy/images.env').read().decode().splitlines()
        selected = select_backends(runtime + candidate)
        require(selected == [db_image, cache_image] and select_backends(candidate) != selected,
                'Recovery selected the staged checkout pins instead of the captured backend images.')

        restore = prefix + '-restore'
        restored_db, restored_cache = [start(restore, role, image) for role, image in zip(('db', 'cache'), selected)]
        restored = observed_backends(inspect(restored_db, restored_cache), project=restore)
        require(restored[1:3] == observed[1:3] and restored[4:6] == observed[4:6],
                'Restored backend image references or IDs differed from the source.')
        recovered_dump = recover('database.sql')
        require(recovered_dump == dump, 'The decrypted SQL differed from the source dump.')
        sql(restored_db, recovered_dump.decode())
        require(sql(restored_db, READ_ROWS).strip() == CONTENTS.hex().upper().encode(),
                'The restored database did not return the original test row.')
        require(docker('exec', restored_cache, 'redis-cli', 'DBSIZE').strip() == b'0'
                and docker('exec', restored_cache, 'redis-cli', 'SET', 'restored-marker', 'verified').strip() == b'OK',
                'The restored cache did not start empty and accept a new fixture.')
    finally:
        running = [row['Id'] for row in inspect(*containers) if row['State']['Running']] if containers else []
        if running:
            docker('stop', '--time', '15', *running, timeout=25)
    require(all(not row['State']['Running'] for row in inspect(*containers)), 'A test container remained running.')
    with (state / 'result.json').open('x') as output:
        json.dump({'database_image': db_image, 'cache_image': cache_image, 'repository_check': 'all-data',
                   'captured_images_restored': True, 'conflicting_checkout_pins_ignored': True,
                   'database_dump_sha256': hashlib.sha256(recovered_dump).hexdigest(),
                   'database_row_verified': True, 'cache_started_empty': True, 'containers_stopped': True}, output, indent=2)
        output.write('\n')
    print('Encrypted recovery restored the database row with the recorded backend images and an empty, writable cache.')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--restic', type=Path, required=True, help='Path to an existing Restic executable')
    args = parser.parse_args()
    require(run('findmnt', '-n', '-o', 'FSTYPE', '-T', '/dev/shm').strip() == b'tmpfs',
            'The scratch directory must be memory-backed.')
    os.umask(0o077)
    state = Path(tempfile.mkdtemp(prefix='clouddrive-runtime-recovery-', dir='/dev/shm'))
    print(f'Owner-private synthetic fixtures and evidence: {state}', flush=True)
    try:
        drill(state, args.restic.resolve(strict=True))
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        with (state / 'command-error.log').open('xb') as log:
            log.write(error.stderr or b'')
        raise SystemExit(f'An isolated command failed. See the private evidence directory. ({type(error).__name__})') from None


if __name__ == '__main__':
    main()

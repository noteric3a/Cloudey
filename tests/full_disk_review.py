"""Check capacity failures in the stopped private transfer review stack.

The test records direct-write and chunk assembly results before failing if an
already admitted direct overwrite changed the original bytes.
"""

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import fcntl
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tarfile
import tempfile
from threading import Barrier
import time
from urllib.parse import urlsplit

from history_smoke import metadata, put
from webdav_smoke import Credentials, DAV, MIB, SmokeError, WebDav, digest, member, require


PROJECT = 'ee-clouddrive-transfer-review'
NETWORK = PROJECT + '_backend'
HOST = '127.0.0.1:18883'
STATE = Path.home() / '.local/share/ee-clouddrive/transfer-review'
ROOT = Path(__file__).resolve().parents[1]
OVERLAY_PATHS = ('apps/dav/lib/Connector/Sabre/File.php', 'lib/private/Files/Storage/Local.php')
CAPACITY = 16 * MIB
NEW_FILE = {'If-None-Match': '*', 'Content-Type': 'application/octet-stream'}
SIGNED_IMAGE = re.compile(r'(?:(?:docker\.io/)?library/)?nextcloud:(\d+\.\d+\.\d+)-apache@(sha256:[0-9a-f]{64})')
IMAGE_ID = re.compile(r'sha256:[0-9a-f]{64}')
RUNTIME_FILES = ('version.php', 'core/signature.json', 'apps/dav/appinfo/signature.json', *OVERLAY_PATHS)


def docker(*args, input=None):
    command = subprocess.run(['docker', *args], input=input, capture_output=True, text=True, timeout=45)
    if command.returncode != 0:
        with (STATE / 'capacity-errors.log').open('a') as errors:
            errors.write(command.stdout[-4096:] + '\n' + command.stderr[-4096:] + '\n')
        raise SmokeError(f'Docker {args[0]} failed in the isolated review project. See the private capacity error log.')
    return command.stdout.strip()


def inspected(container):
    (result,) = json.loads(docker('inspect', container))
    return result


class ReviewDav(WebDav):
    def __init__(self, address):
        self.endpoint = urlsplit('http://' + HOST)
        self.root_path = '/remote.php/dav'
        self.address = address
        self.timeout = 18

    def connection(self):
        return http.client.HTTPConnection(self.address, timeout=self.timeout)

    def url(self, path):
        return 'http://' + HOST + path

    def request(self, method, path, account, expected, *, headers=None, **kwargs):
        require(method != 'DELETE', 'The bounded capacity test does not delete files.')
        return super().request(method, path, account, expected, headers={'Host': HOST, **(headers or {})}, **kwargs)


def wait_for(predicate, failure):
    until = time.monotonic() + 30
    while time.monotonic() < until:
        if predicate():
            return
        time.sleep(0.25)
    raise SmokeError(failure)


def verify_overlay_integrity(container):
    for command, changed in (('integrity:check-core', OVERLAY_PATHS[1]),
                             ('integrity:check-app', 'lib/Connector/Sabre/File.php')):
        app = ['dav'] if command == 'integrity:check-app' else []
        result = subprocess.run(['docker', 'exec', '--user', 'www-data', container, 'php', 'occ',
                                 command, *app, '--output=json', '--no-ansi'], capture_output=True,
                                text=True, timeout=45, check=False)
        report_start = result.stdout.find('{')
        require(result.returncode == 1 and report_start >= 0,
                'The signed distribution should detect the reviewed overlay file.')
        report, _ = json.JSONDecoder().raw_decode(result.stdout[report_start:])
        require(set(report) == {'INVALID_HASH'} and
                {name.lstrip('/') for name in report['INVALID_HASH']} == {changed},
                'The signed distribution reported an unexpected integrity difference.')
    print('The official integrity checker detected exactly the two intentional review overlays.', flush=True)


def review_scope():
    original = PROJECT + '-app-1'
    dependencies = [PROJECT + '-db-1', PROJECT + '-cache-1']
    app = inspected(original)
    db, cache, edge = (inspected(PROJECT + suffix) for suffix in ('-db-1', '-cache-1', '-edge-1'))
    for service in (app, db, cache, edge):
        require(service['Config']['Labels'].get('com.docker.compose.project') == PROJECT,
                'Unexpected Docker review project identity.')
        require(not service['State']['Running'], 'The review services must be stopped before the drill.')
    network, = json.loads(docker('network', 'inspect', NETWORK))
    require(network['Internal'] and network['Labels'].get('com.docker.compose.project') == PROJECT,
            'The review backend is not verified as private.')
    require(not network['Containers'], 'The review backend already has a running container.')
    mounts = {(m['Name'], m['Destination']) for m in app['Mounts'] if m['Type'] == 'volume'}
    require(mounts == {(PROJECT + '_test-html', '/var/www/html'),
                       (PROJECT + '_test-files', '/srv/clouddrive')}, 'Unexpected review data mounts.')
    require(app['HostConfig']['PortBindings'] == {'80/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '18883'}]},
            'Unexpected original review service binding.')
    require(not db['HostConfig']['PortBindings'] and not cache['HostConfig']['PortBindings']
            and {(m['Name'], m['Destination']) for m in db['Mounts'] if m['Type'] == 'volume'}
            == {(PROJECT + '_test-db', '/var/lib/mysql')}, 'Unexpected review database or cache scope.')
    return app, db, cache, network


def review_dav(container, network):
    running = inspected(container)
    require(not running['HostConfig']['PortBindings'] and set(running['NetworkSettings']['Networks']) == {NETWORK},
            'The capacity fixture must have no published port or external network.')
    address = running['NetworkSettings']['Networks'][NETWORK]['IPAddress']
    require(ipaddress.IPv4Address(address) in ipaddress.IPv4Network(network['IPAM']['Config'][0]['Subnet']),
            'The capacity fixture IP does not belong to the review backend.')
    return ReviewDav(address)


def status(dav):
    try:
        with closing(dav.connection()) as connection:
            connection.request('GET', '/status.php', headers={'Host': HOST})
            with connection.getresponse() as response:
                if response.status == 200:
                    return json.loads(response.read(4096))
    except (OSError, http.client.HTTPException):
        return None
    return None


def ready(dav):
    current = status(dav)
    return current and current['installed'] and not current['maintenance'] and not current['needsDbUpgrade']


def capacity_configuration(directory):
    override = directory / 'qa-capacity.config.php'
    override.write_text("""<?php
$CONFIG = [
    'trusted_domains' => ['127.0.0.1:18883'],
    'overwritehost' => '127.0.0.1:18883',
    'overwriteprotocol' => 'http',
    'skeletondirectory' => '',
    'localstorage.min_free_space' => 0,
    'part_file_in_storage' => true,
    'appstoreenabled' => false,
    'updatechecker' => false,
];
""")
    override.chmod(0o444)
    return f'type=bind,src={override},dst=/var/www/html/config/zzz-qa-capacity.config.php,readonly'


def prepare_tmpfs(container, user_dir):
    docker('exec', container, 'sh', '-ec', '''
awk -v target="$1/files/limited" '$5 == target && $0 ~ / - tmpfs / { found=1 } END { exit !found }' /proc/self/mountinfo
test "$(stat -f -c %T "$1/files/limited")" = tmpfs
test -z "$(ls -A "$1/files/limited")"
chown 33:33 "$1" "$1/files" "$1/files/limited"
''', 'qa-capacity', user_dir)


def credentials(container, username):
    password = secrets.token_urlsafe(34)
    docker('exec', '-i', '--user', 'www-data', container, 'sh', '-ec',
           'IFS= read -r NC_PASS; export NC_PASS; exec php occ user:add --password-from-env --no-interaction "$1"',
           'qa-capacity', username, input=password + '\n')
    access = base64.b64encode(f'{username}:{password}'.encode()).decode('ascii')
    return Credentials(username, 'Basic ' + access)


@contextmanager
def fault_app(directory, marker, guarded=False):
    app, db, cache, network = review_scope()
    original = app['Name'].lstrip('/')
    dependencies = [service['Name'].lstrip('/') for service in (db, cache)]

    name = PROJECT + '-capacity-' + marker
    username = 'qa-capacity-' + marker
    user_dir = '/srv/clouddrive/' + username
    limited = user_dir + '/files/limited'
    env = ['MYSQL_HOST=db', 'MYSQL_DATABASE=clouddrive', 'MYSQL_USER=clouddrive',
           'MYSQL_PASSWORD_FILE=/run/secrets/database_password', 'REDIS_HOST=cache',
           'REDIS_HOST_PASSWORD_FILE=/run/secrets/cache_password', 'NEXTCLOUD_DATA_DIR=/srv/clouddrive']
    mounts = [
        f'type=volume,src={PROJECT}_test-html,dst=/var/www/html,volume-nocopy',
        f'type=volume,src={PROJECT}_test-files,dst=/srv/clouddrive,volume-nocopy',
        f'type=tmpfs,dst={limited},tmpfs-size={CAPACITY},tmpfs-mode=0750',
        capacity_configuration(directory),
    ]
    for basename in ('database-password', 'cache-password'):
        path = STATE / basename
        require(path.is_file() and not path.is_symlink(), 'Expected private review service secret.')
        mounts.append(f'type=bind,src={path},dst=/run/secrets/{basename.replace("-", "_")},readonly')
    created = False
    original_started = False
    try:
        docker('start', *dependencies)
        for dependency in dependencies:
            wait_for(lambda: inspected(dependency)['State']['Health']['Status'] == 'healthy',
                     'A review dependency failed to become healthy.')
        # Nextcloud refuses to create accounts whose data directories already exist.
        # Create the account before Docker prepares the mount path for the fault app.
        docker('start', original)
        original_started = True
        wait_for(lambda: docker('exec', original, 'test', '-r', '/var/www/html/occ') == '',
                 'The original review app did not start.')
        account = credentials(original, username)
        if guarded:
            overlay = directory / 'overlay'
            subprocess.run([sys.executable, '-IB', ROOT / 'deploy/build_dav_overlay.py', original, overlay], check=True)
            mounts.extend(f'type=bind,src={overlay / path},dst=/var/www/html/{path},readonly'
                          for path in OVERLAY_PATHS)
        docker('stop', '--time', '6', original)
        original_started = False
        docker('create', '--pull', 'never', '--name', name, '--network', NETWORK,
               '--label', 'io.ee.purpose=clouddrive-capacity-qa', '--memory', '768m', '--pids-limit', '100',
               '--security-opt', 'no-new-privileges',
               *(item for mount in mounts for item in ('--mount', mount)),
               *(item for value in env for item in ('--env', value)), app['Image'])
        created = True
        docker('start', name)
        dav = review_dav(name, network)
        prepare_tmpfs(name, user_dir)
        if guarded:
            for path in OVERLAY_PATHS:
                docker('exec', '--user', 'www-data', name, 'php', '-l', '/var/www/html/' + path)

        wait_for(lambda: ready(dav), 'The isolated Nextcloud did not respond.')
        if guarded:
            verify_overlay_integrity(name)
        yield name, limited, dav, account
    finally:
        docker('stop', '--time', '6', *([name] if created else []),
               *([original] if original_started else []), *dependencies)


def signed_image(reference):
    match = SIGNED_IMAGE.fullmatch(reference)
    require(match is not None, 'Use an official nextcloud:<release>-apache@sha256:<digest> reference.')
    version, digest_ref = match.groups()
    image, = json.loads(docker('image', 'inspect', reference))
    require(any(name in (f'nextcloud@{digest_ref}', f'library/nextcloud@{digest_ref}',
                         f'docker.io/library/nextcloud@{digest_ref}') for name in image['RepoDigests'] or ())
            and f'NEXTCLOUD_VERSION={version}' in image['Config']['Env'],
            'The local image lacks the requested official repository digest or release version.')
    return reference, image['Id'], version


def derived_review_image(release, image_id):
    reference, base_id, version = release
    require(IMAGE_ID.fullmatch(image_id) is not None, 'Supply the exact local derivative image ID.')
    base, derived = json.loads(docker('image', 'inspect', base_id, image_id))
    base_layers = base['RootFS']['Layers']
    layers = derived['RootFS']['Layers']
    require(base['Id'] == base_id and derived['Id'] == image_id and 0 < len(base_layers) < len(layers)
            and layers[:len(base_layers)] == base_layers
            and f'NEXTCLOUD_VERSION={version}' in derived['Config']['Env'],
            'The derived image does not match the pinned official base layers and Nextcloud release.')
    print('The local review image extends the pinned official base layers.', flush=True)
    return f'local derivative of {reference}', image_id, version


def verify_signed_source(container, dav, release):
    reference, image_id, version = release
    require(inspected(container)['Image'] == image_id and status(dav)['versionstring'] == version,
            'The running fixture did not report the inspected image and expected version.')
    channel = docker('exec', '--user', 'www-data', container, 'php', '-r',
                     'require "/var/www/html/version.php"; echo $OC_Channel ?? "";')
    require(channel == 'stable', 'The runtime is outside the signed stable release channel.')
    hashes = {}
    for filename in RUNTIME_FILES:
        shipped, running = docker('exec', '--user', 'www-data', container, 'sha256sum',
                                  '/usr/src/nextcloud/' + filename, '/var/www/html/' + filename).splitlines()
        shipped_hash, runtime_hash = shipped.split()[0], running.split()[0]
        require(shipped_hash == runtime_hash, 'The runtime differs from the shipped image at ' + filename)
        hashes[filename] = runtime_hash
    for command in (('integrity:check-core',), ('integrity:check-app', 'dav')):
        output = docker('exec', '--user', 'www-data', container, 'php', 'occ', *command,
                        '--output=json', '--no-ansi')
        require(output == '' or json.loads(output) in ([], {}), 'Stock integrity check failed for ' + command[-1])
    print(f'Stable {version} runtime source hashes and core and DAV signatures verified.', flush=True)
    return {'image': reference, 'image_id': image_id, 'version': version, 'channel': channel,
            'runtime_sha256': hashes, 'core_integrity': 'passed', 'dav_integrity': 'passed'}


def signed_scratch(marker):
    memory = Path('/dev/shm')
    backing = subprocess.run(['findmnt', '-n', '-o', 'FSTYPE', '-T', str(memory)],
                             capture_output=True, text=True, timeout=5)
    require(backing.returncode == 0 and backing.stdout.strip() == 'tmpfs',
            'The signed capacity fixture requires a memory-backed /dev/shm.')
    capacity = os.statvfs(memory)
    require(capacity.f_bavail * capacity.f_frsize >= 2 * 1024 * MIB,
            'The signed capacity fixture requires 2 GiB free in /dev/shm.')
    return Path(tempfile.mkdtemp(prefix='cloudey-capacity-' + marker + '-', dir=memory))


def restore_guard_bundle(seed, scratch, release, restic, compose):
    archive = scratch / 'dav-guard.tar'
    overlay_cli = [sys.executable, '-B', ROOT / 'deploy/dav_overlay_bundle.py']
    subprocess.run([*overlay_cli, 'pack', seed, archive], check=True, timeout=70)

    password = scratch / 'guard-repository-password'
    with password.open('x') as output:
        output.write(secrets.token_hex(32) + '\n')
    environment = {key: value for key, value in os.environ.items() if not key.startswith('RESTIC_')}
    restic_command = [restic, '--repo', scratch / 'guard-repository', '--password-file', password,
                      '--no-cache', '--compression', 'off']
    subprocess.run([*restic_command, 'init'], env=environment, check=True, timeout=45, stdout=subprocess.DEVNULL)
    with archive.open('rb') as source:
        subprocess.run([*restic_command, 'backup', '--stdin', '--stdin-filename', archive.name], stdin=source,
                       env=environment, check=True, timeout=45, stdout=subprocess.DEVNULL)
    subprocess.run([*restic_command, 'check', '--read-data'], env=environment, check=True, timeout=45,
                   stdout=subprocess.DEVNULL)
    restored = scratch / 'restored-dav-guard.tar'
    with restored.open('xb') as output:
        subprocess.run([*restic_command, 'dump', 'latest', '/' + archive.name], env=environment, check=True,
                       timeout=45, stdout=output)
    data = restored.read_bytes()
    require(archive.read_bytes() == data, 'Restic recovered different DAV guard archive bytes.')

    directory = scratch / 'restored-overlay'
    override = scratch / 'guard.compose.json'
    image_id = release[1]
    wrong_image = 'sha256:' + ('0' if image_id[7] != '0' else '1') + image_id[8:]
    changed_archive = scratch / 'changed-dav-guard.tar'
    fifo = scratch / 'dav-guard-test-pipe'
    os.mkfifo(fifo, 0o600)
    with tarfile.open(restored, 'r:') as bundle:
        offset = bundle.getmember(OVERLAY_PATHS[0]).offset_data
    with changed_archive.open('xb') as output:
        output.write(data[:offset] + bytes([data[offset] ^ 1]) + data[offset + 1:])
    for candidate, candidate_image, error in (
        (restored, wrong_image, 'manifest does not match'),
        (changed_archive, image_id, 'overlay bytes failed verification'),
        (fifo, image_id, 'must be a small regular file'),
    ):
        rejected = subprocess.run([*overlay_cli, 'restore', candidate, candidate_image, directory, override],
                                  capture_output=True, text=True, timeout=30, check=False)
        require(rejected.returncode != 0 and error in rejected.stderr and not directory.exists() and not override.exists(),
                'An invalid guard archive was not refused before materializing any files.')
    subprocess.run([*overlay_cli, 'restore', restored, image_id, directory, override], check=True, timeout=45)
    mounts = {str(directory / name): '/var/www/html/' + name for name in OVERLAY_PATHS}
    verify_guard_compose(compose, override, scratch, image_id, mounts)
    evidence = {'encrypted_backup_read_data': 'passed', 'archive_sha256': digest(data), 'wrong_image_rejected': True,
                'changed_archive_rejected': True, 'nonregular_archive_rejected': True,
                'app_and_cron_compose_mounts': 'passed'}
    return mounts, evidence


def verify_guard_compose(compose, override, scratch, image_id, mounts):
    compose_command = [compose, '--project-name', 'cloudey-guard-review', '--env-file', ROOT / 'deploy/images.env',
                       '-f', ROOT / 'compose.yaml', '-f', ROOT / 'compose.production.yaml']
    environment = {'PATH': os.defpath, 'CLOUD_HOST': 'guard-review.example.test',
                   'CLOUD_URL': 'https://guard-review.example.test', 'CLOUD_STATE': str(scratch),
                   'CLOUD_NAS_NETWORK': 'guard-review-placeholder', 'CLOUD_EDGE_IP': '192.0.2.4',
                   'FRONT_SUBNET': '198.51.100.0/28', 'APP_IP': '198.51.100.2',
                   'PROXY_IP': '198.51.100.3', 'PROXY_REGEX': r'^198\.51\.100\.3$'}

    def render(*files):
        return json.loads(subprocess.check_output([*compose_command, *files, 'config', '--format', 'json'],
                                                  env=environment, timeout=45))

    baseline = render()
    candidate = render('-f', override)
    destinations = set(mounts.values())
    for role in ('app', 'cron'):
        service = candidate['services'][role]
        require(service.pop('image') == image_id and service.pop('pull_policy') == 'never',
                'Rendered Compose did not pin the reviewed image for ' + role)
        volumes = service['volumes']
        overlay = [entry for entry in volumes if entry['target'] in destinations]
        require({entry['source']: entry['target'] for entry in overlay} == mounts and len(overlay) == len(mounts)
                and all(entry['type'] == 'bind' and entry['read_only']
                        and entry['bind'].get('create_host_path') is False for entry in overlay),
                'Rendered Compose guard mounts do not match the restored immutable files.')
        service['image'] = baseline['services'][role]['image']
        service['volumes'] = [entry for entry in volumes if entry['target'] not in destinations]
    require(candidate == baseline, 'The guard overlay changed an unrelated setting in the deployment template.')


def verify_guard_mounts(container, image_id, mounts):
    runtime = inspected(container)
    destinations = set(mounts.values())
    overlay = [mount for mount in runtime['Mounts'] if mount['Destination'] in destinations]
    require(runtime['Image'] == image_id and len(overlay) == len(mounts)
            and {entry['Source']: entry['Destination'] for entry in overlay} == mounts
            and all(entry['Type'] == 'bind' and not entry['RW'] for entry in overlay),
            'The running role did not receive both read-only files from the reviewed image.')
    for source, target in mounts.items():
        actual = docker('exec', '--user', 'www-data', container, 'sha256sum', target).split()[0]
        require(actual == digest(Path(source).read_bytes()),
                'The runtime guard file differs from the verified archive.')


@contextmanager
def signed_fault_app(directory, marker, release, package_tools=None):
    _, db, cache, network = review_scope()
    prefix = PROJECT + '-signed-' + marker
    scratch = signed_scratch(marker)
    with (directory / 'scratch-location').open('x') as location:
        location.write(str(scratch) + '\n')
    print(f'Private signed capacity scratch: {scratch}', flush=True)
    containers = []

    def bind(source, target, *, readonly=True):
        access = ',readonly' if readonly else ''
        return f'type=bind,src={source},dst={target}{access}'

    def private_file(name, content):
        path = scratch / name
        with path.open('x') as stream:
            stream.write(content + '\n')
        path.chmod(0o444)
        return path

    def data_mount(role, target):
        data = scratch / role
        data.mkdir(mode=0o755)
        # The private parent contains the scratch tree. Services need access to
        # the individual directory inside their own container.
        data.chmod(0o755)
        return bind(data, target, readonly=False)

    def start(role, image, mounts, env, *, memory='896m', command=()):
        name = prefix + '-' + role
        docker('create', '--pull', 'never', '--name', name, '--network', NETWORK,
               '--label', 'io.ee.purpose=clouddrive-signed-capacity-qa', '--memory', memory,
               '--pids-limit', '140', '--security-opt', 'no-new-privileges',
               *(item for mount in mounts for item in ('--mount', mount)),
               *(item for value in env for item in ('--env', value)), image, *command)
        containers.append(name)
        scoped = inspected(name)
        require(not scoped['HostConfig']['PortBindings'] and scoped['HostConfig']['NetworkMode'] == NETWORK
                and scoped['Config']['Labels'].get('io.ee.purpose') == 'clouddrive-signed-capacity-qa',
                'The signed fixture container did not match its private scope.')
        require(all(mount['Type'] == 'tmpfs' or (mount['Type'] == 'bind'
                    and Path(mount['Source']).is_relative_to(scratch)) for mount in scoped['Mounts']),
                'The signed fixture must use only its own memory-backed mounts.')
        docker('start', name)
        review_dav(name, network)
        return name

    password = private_file('database-password', secrets.token_hex(32))
    db_root = private_file('database-root', secrets.token_hex(32))
    cache_secret = secrets.token_hex(32)
    cache_password = private_file('cache-password', cache_secret)
    cache_config = private_file('redis.conf', f'protected-mode yes\nrequirepass {cache_secret}\nsave ""\nappendonly no')
    db_mounts = [data_mount('database', '/var/lib/mysql'), bind(password, '/run/secrets/db'),
                 bind(db_root, '/run/secrets/db_root')]
    app_mounts = [data_mount('html', '/var/www/html'), data_mount('files', '/srv/clouddrive'),
                  bind(password, '/run/secrets/database_password'), bind(cache_password, '/run/secrets/cache_password')]
    try:
        database = start('db', db['Image'], db_mounts,
                         ['MARIADB_DATABASE=clouddrive', 'MARIADB_USER=clouddrive',
                          'MARIADB_PASSWORD_FILE=/run/secrets/db', 'MARIADB_ROOT_PASSWORD_FILE=/run/secrets/db_root'])
        redis = start('cache', cache['Image'], [bind(cache_config, '/run/secrets/redis.conf'),
                                              'type=tmpfs,dst=/data,tmpfs-size=16777216'], [], memory='192m',
                      command=('redis-server', '/run/secrets/redis.conf'))

        def db_ready():
            result = subprocess.run(['docker', 'exec', database, 'healthcheck.sh', '--connect', '--innodb_initialized'],
                                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
            return result.returncode == 0

        wait_for(db_ready, 'The fresh signed-review database did not become ready.')
        env = [f'MYSQL_HOST={database}', 'MYSQL_DATABASE=clouddrive', 'MYSQL_USER=clouddrive',
               'MYSQL_PASSWORD_FILE=/run/secrets/database_password', f'REDIS_HOST={redis}',
               'REDIS_HOST_PASSWORD_FILE=/run/secrets/cache_password', 'NEXTCLOUD_DATA_DIR=/srv/clouddrive']
        seed = start('seed', release[1], app_mounts, env, memory='1536m')
        seed_dav = review_dav(seed, network)
        wait_for(lambda: status(seed_dav) is not None, 'The fresh signed-review app did not become ready.')
        docker('exec', seed, 'chown', '33:33', '/srv/clouddrive')
        docker('exec', '-i', '--user', 'www-data', seed, 'sh', '-ec', '''
IFS= read -r admin_password
exec php occ maintenance:install --no-interaction --admin-user=qa-capacity-bootstrap --admin-pass="$admin_password" \
    --database=mysql --database-host="$MYSQL_HOST" --database-name="$MYSQL_DATABASE" --database-user="$MYSQL_USER" \
    --database-pass="$(cat "$MYSQL_PASSWORD_FILE")" --data-dir=/srv/clouddrive
''', input=secrets.token_urlsafe(40) + '\n')
        fixtures = []
        fault_mounts = [*app_mounts, capacity_configuration(scratch)]
        for index, chunked in enumerate((False, True), start=1):
            owner = credentials(seed, f'qa-capacity-{marker}-{index}')
            dav_root = '/srv/clouddrive/' + owner.username
            fault_mounts.append(f'type=tmpfs,dst={dav_root}/files/limited,tmpfs-size={CAPACITY},tmpfs-mode=0750')
            fixtures.append((dav_root, owner, chunked))
        identity = verify_signed_source(seed, seed_dav, release) if package_tools else None
        package = None
        if package_tools:
            mounts, package = restore_guard_bundle(seed, scratch, release, *package_tools)
            overlay_mounts = [bind(source, target) for source, target in mounts.items()]
            print('Encrypted archive restored exactly and Compose rendered both read-only guard mounts.', flush=True)
        docker('stop', '--time', '10', seed)
        if package_tools:
            fault_mounts.extend(overlay_mounts)
        tested = start('app', release[1], fault_mounts, env, memory='1536m')
        dav = review_dav(tested, network)
        wait_for(lambda: ready(dav), 'The signed test app is unavailable or would require a migration.')
        destinations = {'/var/www/html': str(scratch / 'html'), '/srv/clouddrive': str(scratch / 'files')}
        require({m['Destination']: m['Source'] for m in inspected(tested)['Mounts'] if m['Destination'] in destinations
                 and m['Type'] == 'bind' and m['RW']} == destinations,
                'The signed app did not receive its own writable memory-backed data mounts.')
        for dav_root, _, _ in fixtures:
            prepare_tmpfs(tested, dav_root)
        if package_tools:
            worker = start('cron-review', release[1], [*app_mounts, *overlay_mounts], env,
                           memory='192m', command=('sleep', '600'))
            for role in (tested, worker):
                verify_guard_mounts(role, release[1], mounts)
            require(status(dav)['versionstring'] == release[2], 'Restored guard app release changed.')
            verify_overlay_integrity(tested)
            stock = start('cron-stock', release[1], app_mounts, env,
                          memory='192m', command=('sleep', '600'))
            archive = scratch / 'active-guard.tar'
            capture = [sys.executable, '-B', ROOT / 'deploy/dav_overlay_bundle.py', 'capture', tested]
            mixed = subprocess.run([*capture, stock, archive], capture_output=True, text=True, timeout=30, check=False)
            require(mixed.returncode != 0 and 'bind each reviewed file read-only' in mixed.stderr and not archive.exists(),
                    'Guard capture accepted mixed guarded and stock roles.')
            subprocess.run([*capture, worker, archive], check=True, timeout=30)
            require(archive.read_bytes() == (scratch / 'restored-dav-guard.tar').read_bytes(),
                    'Active app and worker produced a different guard archive.')
            package.update({'both_runtime_mounts_verified': True, 'expected_signature_differences_only': True})
            package.update({'mixed_runtime_rejected': True, 'running_roles_recapture_byte_match': True})
        else:
            identity = verify_signed_source(tested, dav, release)
        yield tested, dav, identity, fixtures, package
    finally:
        for name in reversed(containers):
            if inspected(name)['State']['Running']:
                docker('stop', '--time', '10', name)
        require(all(not inspected(name)['State']['Running'] for name in containers),
                'A signed-review service remained running.')


def free_bytes(container, directory):
    return int(docker('exec', '--user', 'www-data', container, 'php', '-r',
                      'echo (int) disk_free_space($argv[1]);', directory))


def begin_put(connection, path, owner, tag, size=None):
    connection.putrequest('PUT', path, skip_host=True)
    headers = {'Host': HOST, 'Authorization': owner.authorization, 'If-Match': tag,
               'Content-Type': 'application/octet-stream'}
    if size is None:
        headers['Transfer-Encoding'] = 'chunked'
    else:
        headers['Content-Length'] = str(size)
    for field, value in headers.items():
        connection.putheader(field, value)
    connection.endheaders()


def late_write_fault(container, directory, dav, owner, path, data, original_data, chunked_request=False):
    with dav.request('GET', path, owner, (200,), label='Read the original fixture ETag') as response:
        tag = response.getheader('ETag', '')
    require(re.fullmatch(r'"[\x21\x23-\x7e]+"', tag) is not None, 'Missing original ETag.')
    before = free_bytes(container, directory)
    require(before > len(data), 'The original replacement must fit before injecting the capacity fault.')

    def write_started():
        part = docker('exec', container, 'find', directory, '-maxdepth', '1',
                      '-type', 'f', '-name', '*.ocTransferId*.part', '-size', '+0c', '-printf', 'part')
        current_size = int(docker('exec', container, 'stat', '-c', '%s', directory + '/original.bin'))
        return 'part file' if part else 'in place' if current_size != len(original_data) else None

    def send(connection, block):
        if chunked_request:
            connection.send(f'{len(block):x}\r\n'.encode() + block + b'\r\n')
        else:
            connection.send(block)

    with closing(dav.connection()) as connection:
        begin_put(connection, path, owner, tag, None if chunked_request else len(data))
        first_block = 256 * 1024
        send(connection, data[:first_block])
        write_mode = None

        def started():
            nonlocal write_mode
            write_mode = write_started()
            return write_mode is not None

        wait_for(started, 'Nextcloud did not begin writing before the injected fault.')
        if write_mode == 'part file':
            current = docker('exec', container, 'sha256sum', directory + '/original.bin').split()[0]
            require(current == digest(original_data), 'The staged upload changed the original before publication.')
        reserved = 64 * 1024
        allocate = free_bytes(container, directory) - reserved
        require(0 < allocate < CAPACITY, 'The fault filler must be smaller than the bounded tmpfs.')
        docker('exec', '--user', 'www-data', container, 'fallocate', '-l', str(allocate), directory + '/.qa-capacity-pad')
        remaining = free_bytes(container, directory)
        require(remaining <= reserved, 'The verified tmpfs did not reach the intended free-space limit.')
        allocation = subprocess.run(['docker', 'exec', '--user', 'www-data', container,
                                     'fallocate', '-l', str(2 * reserved), directory + '/.qa-errno-probe'],
                                    capture_output=True, text=True, timeout=10)
        require(allocation.returncode != 0 and 'No space left on device' in allocation.stderr,
                'The kernel did not reject an allocation on the bounded destination with ENOSPC.')
        try:
            send(connection, data[first_block:])
            if chunked_request:
                connection.send(b'0\r\n\r\n')
        except BrokenPipeError:
            pass
        with connection.getresponse() as response:
            rejected = response.status
            response_message = response.read(16384).decode(errors='replace')
    logs = subprocess.run(['docker', 'logs', '--tail', '80', container], capture_output=True, text=True, timeout=10)
    diagnostic = docker('exec', container, 'sh', '-ec', '''
if test -r /srv/clouddrive/nextcloud.log; then
    tail -n 100 /srv/clouddrive/nextcloud.log | grep -F "$1" | grep -Fq 'No space left on device' && printf 'ENOSPC\n'
fi
exit 0
''', 'qa-capacity', owner.username)
    kernel_error = diagnostic == 'ENOSPC' or 'No space left on device' in logs.stdout + logs.stderr + response_message
    return rejected, before, remaining, write_mode, kernel_error


def verify_guard_quota(container, dav, owner):
    path = dav.path('files', owner, 'guarded-quota.bin')
    setting = ('exec', '--user', 'www-data', container, 'php', 'occ', 'user:setting',
               owner.username, 'files', 'quota')
    baseline = docker(*setting, '--default-value=default')
    docker(*setting, '2 MB')
    try:
        initial = b'A' * MIB
        replacement = b'B' * (MIB // 2)
        stamp = int(time.time()) - 120
        put(dav, owner, path, initial, stamp)
        _, original_tag, _ = metadata(dav, owner, path, stamp)
        put(dav, owner, path, replacement, stamp + 60, match=original_tag)
        _, current_tag, _ = metadata(dav, owner, path, stamp + 60)
        dav.send('PUT', path, owner, (413, 507), headers={'If-Match': current_tag}, body=b'C' * (3 * MIB),
                 label='Refuse an over-quota guarded overwrite')
        dav.checksum(path, owner, len(replacement), digest(replacement))
        print('A replacement within quota succeeded and an over-quota write preserved it.', flush=True)
    finally:
        docker(*setting, baseline)


def verify_native_race(dav, owner):
    path = dav.path('files', owner, 'native-race.bin')
    original = b'original for simultaneous replacement'
    stamp = int(time.time()) - 120
    put(dav, owner, path, original, stamp)
    _, tag, _ = metadata(dav, owner, path, stamp)
    bodies = (b'A' * MIB, b'B' * MIB)
    barrier = Barrier(2, timeout=8)

    def write(data):
        with closing(dav.connection()) as connection:
            begin_put(connection, path, owner, tag, len(data))
            try:
                connection.send(data[:256 * 1024])
            except BrokenPipeError:
                pass
            barrier.wait()
            try:
                connection.send(data[256 * 1024:])
            except BrokenPipeError:
                pass
            with connection.getresponse() as response:
                return response.status

    with ThreadPoolExecutor(max_workers=2) as executor:
        statuses = list(executor.map(write, bodies))
    require(statuses.count(204) <= 1 and all(status in (204, 412, 423) for status in statuses),
            f'Concurrent conditional replacements returned unexpected statuses {statuses}.')
    if 204 in statuses:
        winner = bodies[statuses.index(204)]
        dav.send('PUT', path, owner, (412,), headers={'If-Match': tag}, body=original,
                 label='Refuse a stale replacement after the concurrent commit')
    else:
        dav.checksum(path, owner, len(original), digest(original))
        winner = bodies[0]
        dav.send('PUT', path, owner, (204,), headers={'If-Match': tag}, body=winner,
                 label='Retry after the concurrent lock failures')
    dav.checksum(path, owner, len(winner), digest(winner))
    print(f'Concurrent conditional writes returned {statuses}, with one verified final file.', flush=True)


def verify_guard_commit_precondition(container, directory, dav, owner):
    filename = 'guarded-commit-conflict.bin'
    path = dav.path('files', owner, filename)
    original = b'original while the upload stages'
    stamp = int(time.time()) - 120
    replacement = b'R' * MIB
    put(dav, owner, path, original, stamp)
    file_id, original_tag, _ = metadata(dav, owner, path, stamp)
    parent = str(Path(directory).parent)
    with closing(dav.connection()) as connection:
        begin_put(connection, path, owner, original_tag, len(replacement))
        first = 256 * 1024
        connection.send(replacement[:first])
        wait_for(lambda: docker('exec', container, 'find', parent, '-maxdepth', '1', '-type', 'f', '-name',
                                '*.ocTransferId*.part', '-size', '+0c', '-print') != '',
                 'The guarded request did not reach staging.')
        updated_tag = docker('exec', '-i', '--user', 'www-data', container, 'php', '--',
                             owner.username, filename, file_id, input=r'''<?php
require '/var/www/html/lib/base.php';
$user = \OCP\Server::get(\OCP\IUserManager::class)->get($argv[1]);
$home = new \OC\Files\Storage\Home(['user' => $user]);
$cache = $home->getCache();
$entry = $cache->get('files/' . $argv[2]);
if (!$entry || $entry->getId() !== (int)$argv[3]) {
	exit(1);
}
$etag = 'qa-' . bin2hex(random_bytes(10));
$cache->update($entry->getId(), ['etag' => $etag]);
echo '"' . $etag . '"';
''')
        connection.send(replacement[first:])
        with connection.getresponse() as response:
            require(response.status == 412, f'The commit accepted a changed file revision (HTTP {response.status}).')
    _, final_tag, _ = metadata(dav, owner, path, stamp)
    require(final_tag == updated_tag, 'The refused upload changed the competing revision.')
    dav.checksum(path, owner, len(original), digest(original))
    print('A revision change after request admission returned HTTP 412 before publication.', flush=True)


def verify_native_writes(dav, owner):
    path = dav.path('files', owner, 'native-success.bin')
    original = b'original native upload' * 1024
    replacement = b'replacement native upload' * 1024
    first, second = int(time.time()) - 240, int(time.time()) - 120
    put(dav, owner, path, original, first)
    file_id, previous_tag, _ = metadata(dav, owner, path, first)
    put(dav, owner, path, replacement, second, match=previous_tag)
    replaced_id, current_tag, _ = metadata(dav, owner, path, second)
    require(replaced_id == file_id and current_tag != previous_tag, 'A direct overwrite changed the file identity.')
    dav.checksum(path, owner, len(replacement), digest(replacement))
    prior = dav.path('versions', owner, 'versions', file_id, str(first))
    dav.checksum(prior, owner, len(original), digest(original))
    dav.send('PUT', path, owner, (412,), headers={'If-Match': previous_tag}, body=original,
             label='Refuse a stale direct overwrite')
    dav.checksum(path, owner, len(replacement), digest(replacement))

    chunks = dav.path('uploads', owner, 'qa-native-chunked-overwrite')
    parts = b'first native chunk' * 1024, b'second native chunk' * 1024
    data = b''.join(parts)
    headers = {'Destination': dav.url(path), 'OC-Total-Length': str(len(data))}
    dav.send('MKCOL', chunks, owner, (201,), headers=headers)
    for index, part in enumerate(parts, 1):
        dav.send('PUT', chunks + f'/{index:05}', owner, (201, 204),
                 headers={**headers, 'Content-Type': 'application/octet-stream'}, body=part)
    third = second + 60
    dav.send('MOVE', chunks + '/.file', owner, (204,),
             headers={**headers, 'Overwrite': 'T', 'X-OC-MTime': str(third)},
             label='Assemble valid chunks over the existing file')
    assembled_id, assembled_tag, _ = metadata(dav, owner, path, third)
    require(assembled_id == file_id and assembled_tag != current_tag, 'Chunk assembly changed the file identity.')
    dav.checksum(path, owner, len(data), digest(data))
    prior = dav.path('versions', owner, 'versions', file_id, str(second))
    dav.checksum(prior, owner, len(replacement), digest(replacement))
    print('Successful direct PUT, chunk assembly, stale ETag refusal and version bytes verified.', flush=True)


def verify_guarded_writes(container, directory, dav, owner):
    verify_guard_quota(container, dav, owner)
    verify_native_race(dav, owner)
    verify_guard_commit_precondition(container, directory, dav, owner)
    verify_native_writes(dav, owner)
    proof = docker('exec', '-i', '--user', 'www-data', container, 'php', '--', owner.username, input=r'''<?php
namespace OC\Files\Storage {
    function rename($from, $to) {
        if (basename($to) === 'guard-rename-probe.bin' && $GLOBALS['rejectFixtureRename']) {
            $GLOBALS['renameAttempts']++;
            return false;
        }
        return \rename($from, $to);
    }
}
namespace {
    require '/var/www/html/lib/base.php';
    $user = \OCP\Server::get(\OCP\IUserManager::class)->get($argv[1]);
    $home = new \OC\Files\Storage\Home(['user' => $user]);
    $target = 'files/guard-rename-probe.bin';
    $source = 'files/' . hash('xxh128', basename($target)) . '.ocTransferId1.part';
    if ($home->file_exists($source) || $home->file_exists($target)) {
        exit(1);
    }
    $home->file_put_contents($source, 'candidate');
    $home->file_put_contents($target, 'original');
    $GLOBALS['rejectFixtureRename'] = true;
    $GLOBALS['renameAttempts'] = 0;
    if ($home->rename($source, $target) || $GLOBALS['renameAttempts'] !== 1
        || $home->file_get_contents($target) !== 'original' || $home->file_get_contents($source) !== 'candidate') {
        exit(2);
    }
    $GLOBALS['rejectFixtureRename'] = false;
    chmod($home->getSourcePath($target), 0600);
    clearstatcache();
    if ($home->rename($source, $target) || $home->file_get_contents($target) !== 'original') {
        exit(3);
    }
    chmod($home->getSourcePath($source), 0600);
    clearstatcache();
    if (!$home->rename($source, $target) || $home->file_get_contents($target) !== 'candidate'
        || (fileperms($home->getSourcePath($target)) & 0777) !== 0600) {
        exit(4);
    }
    echo 'failed publication preserved both files and a compatible retry retained permissions';
}
''')
    require(proof == 'failed publication preserved both files and a compatible retry retained permissions',
            'The local publish failure test did not prove byte and permission preservation.')
    print('Successful PUT and chunk assembly preserved versions. Stale If-Match and a failed final rename preserved existing files.',
          flush=True)


def verify(container, directory, dav, owner, guarded=False, chunked_request=False):
    if guarded:
        verify_guarded_writes(container, directory, dav, owner)
    limited = dav.path('files', owner, 'limited')
    original = limited + '/original.bin'
    original_data = b'Original synthetic bytes\n' * 800
    original_revision = int(time.time()) - 120
    put(dav, owner, original, original_data, original_revision)
    file_id, original_tag, _ = metadata(dav, owner, original, original_revision)
    parts = [b'A' * (5 * MIB), b'B' * MIB]
    data = b''.join(parts)
    collection = dav.path('uploads', owner, 'qa-capacity-upload')
    pending = limited + '/assembled.bin'
    headers = {'Destination': dav.url(pending), 'OC-Total-Length': str(len(data))}
    dav.send('MKCOL', collection, owner, (201,), headers=headers, label='Open the chunked fixture upload')
    for index, part in enumerate(parts, 1):
        dav.send('PUT', collection + f'/{index:05}', owner, (201, 204),
                 headers={**headers, 'Content-Type': 'application/octet-stream'}, body=part, label='Upload a test chunk')

    first_failure, free_before, free_during, write_mode, app_diagnostic = late_write_fault(
        container, directory, dav, owner, original, b'Z' * (4 * MIB), original_data, chunked_request=chunked_request)
    saved = docker('exec', container, 'sha256sum', directory + '/original.bin').split()[0]
    preserved = saved == digest(original_data)
    print(f'The mount exhausted space during an admitted overwrite (HTTP {first_failure}). Original bytes preserved: {preserved}.', flush=True)
    still_free = free_bytes(container, directory)
    require(still_free < len(data), 'The fault destination must still be below the size of the pending file.')
    refused = limited + '/refused.bin'
    dav.send('PUT', refused, owner, (507,), headers=NEW_FILE, body=b'R' * MIB, label='Refuse a new write when physically full')
    dav.send('HEAD', refused, owner, (404,), label='Refused write did not publish a partial file')
    dav.send('MOVE', collection + '/.file', owner, (507,), headers={**headers, 'Overwrite': 'F'},
             label='Refuse assembling valid chunks onto the full destination')
    dav.send('HEAD', pending, owner, (404,), label='Refused assembly did not publish a partial file')
    staged = dav.lookup(collection, owner)
    for index, part in enumerate(parts, 1):
        attrs = member(staged, collection + f'/{index:05}')
        require(attrs is not None and attrs.get(DAV + 'getcontentlength') == str(len(part)),
                'Accepted chunks did not survive the failed assembly.')
    recovered = dav.path('files', owner, 'recovered.bin')
    dav.send('MOVE', collection + '/.file', owner, (201,), headers={**headers, 'Destination': dav.url(recovered), 'Overwrite': 'F'},
             label='Assemble the already accepted chunks in available storage')
    dav.checksum(recovered, owner, len(data), digest(data))
    recovered_revision = None
    if not preserved:
        history = dav.path('versions', owner, 'versions', file_id, str(original_revision))
        with dav.request('GET', history, owner, (200,), label='Download original version after capacity failure') as response:
            archived = response.read(len(original_data) + 1)
        require(archived == original_data, 'The archived original differs from the expected bytes.')
        revision_copy = dav.path('files', owner, 'original-recovered.bin')
        dav.send('PUT', revision_copy, owner, (201,), headers=NEW_FILE, body=archived,
                 label='Recover archived original to a separate file on available storage')
        recovered_revision = digest(archived)
        dav.checksum(revision_copy, owner, len(original_data), recovered_revision)
        print('Version history recovered the original bytes to a separate available destination.', flush=True)
    current = docker('exec', container, 'sha256sum', directory + '/original.bin').split()[0]
    require(current == saved, 'Recovery unexpectedly changed the overwrite fixture.')
    partials = docker('exec', container, 'find', directory, '-maxdepth', '1', '-type', 'f', '-name',
                      '*.ocTransferId*.part', '-print')
    restored_identity = False
    if preserved:
        try:
            restored_id, restored_tag, _ = metadata(dav, owner, original, original_revision)
            dav.checksum(original, owner, len(original_data), digest(original_data))
            restored_identity = restored_id == file_id and restored_tag == original_tag
        except SmokeError:
            pass
    require(not guarded or write_mode == 'part file', 'The candidate did not stage the failed request.')
    passed = first_failure in (400, 413, 500, 507) and preserved and restored_identity and not partials
    print('Full destination returned HTTP 507 for new writes and chunk assembly. Retry reused the accepted chunks.', flush=True)
    return {'tmpfs_capacity_bytes': CAPACITY, 'free_before_write_bytes': free_before,
            'free_during_write_bytes': free_during, 'kernel_enospc': True,
            'admitted_overwrite_http': first_failure, 'overwrite_write_mode': write_mode,
            'server_enospc_diagnostic': app_diagnostic, 'chunked_http_request': chunked_request,
            'guarded_success_and_rename_failure_verified': guarded,
            'passed': passed, 'original_dav_identity_verified': restored_identity,
            'failed_overwrite_part_files_absent': not partials,
            'original_sha256_preserved': preserved,
            'original_sha256_expected': digest(original_data), 'original_sha256_after_failure': saved,
            'recovered_original_version_sha256': recovered_revision,
            'new_upload_http': 507, 'chunk_commit_http': 507, 'partial_final_files_absent': True,
            'recovered_bytes': len(data), 'recovered_sha256': digest(data)}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group()
    target.add_argument('--guarded', action='store_true', help='Trial the version-bound local overwrite overlay.')
    target.add_argument('--signed-image', help='Gate a locally available official nextcloud:<version>-apache@sha256:<digest>')
    parser.add_argument('--chunked-request', action='store_true', help='Send the failed PUT without Content-Length.')
    parser.add_argument('--packaged-guard', action='store_true', help='Restore and test the guard on the signed image.')
    parser.add_argument('--derived-image', help='Test the immutable ID of a local derivative of the pinned image.')
    parser.add_argument('--restic-bin', default='restic')
    parser.add_argument('--compose-bin', default='docker-compose')
    args = parser.parse_args()
    if args.signed_image and args.chunked_request:
        parser.error('--signed-image always tests both HTTP request framings')
    if args.packaged_guard and not args.signed_image:
        parser.error('--packaged-guard requires --signed-image')
    if args.derived_image and not args.signed_image:
        parser.error('--derived-image requires --signed-image')
    os.umask(0o077)
    require(STATE.is_dir() and not STATE.is_symlink() and STATE.stat().st_mode & 0o077 == 0,
            'Expected an owner-private transfer review state directory.')
    with (STATE / 'capacity-review.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        marker = secrets.token_hex(6)
        evidence = STATE / ('capacity-' + marker)
        evidence.mkdir(mode=0o700)
        print(f'Private capacity evidence: {evidence}', flush=True)
        if args.signed_image:
            release = signed_image(args.signed_image)
            if args.derived_image:
                release = derived_review_image(release, args.derived_image)
            package_tools = (args.restic_bin, args.compose_bin) if args.packaged_guard else None
            with signed_fault_app(evidence, marker, release, package_tools) as (container, dav, identity, fixtures, package):
                workflows = {}
                native_checks = () if args.packaged_guard else (
                    ('healthy_conditional_put_and_chunked_move', verify_native_writes),
                    ('concurrent_conditional_put', verify_native_race),
                )
                for name, check in native_checks:
                    try:
                        check(dav, fixtures[0][1])
                        workflows[name] = 'passed'
                    except SmokeError as error:
                        workflows[name] = str(error)
                cases = {}
                for root, owner, chunked in fixtures:
                    mode = 'streamed' if chunked else 'content_length'
                    try:
                        cases[mode] = verify(container, root + '/files/limited', dav, owner,
                                             guarded=args.packaged_guard, chunked_request=chunked)
                    except SmokeError as error:
                        cases[mode] = {'passed': False, 'error': str(error)}
            mode = 'packaged_guard' if args.packaged_guard else 'signed_release'
            if args.derived_image:
                mode += '_derived_image'
            result = {'mode': mode, 'source': identity,
                      'native_workflows': workflows, 'capacity': cases,
                      'passed': all(case['passed'] for case in cases.values())
                      and all(check == 'passed' for check in workflows.values())}
            if package is not None:
                result['package'] = package
        else:
            with fault_app(evidence, marker, guarded=args.guarded) as (container, directory, dav, owner):
                result = verify(container, directory, dav, owner, guarded=args.guarded,
                                chunked_request=args.chunked_request)
        with (evidence / 'result.json').open('x') as output:
            json.dump(result, output, indent=2)
        print('The isolated capacity test and its database/cache services are stopped.', flush=True)
        require(result['passed'], 'The native overwrite release checks failed. See the retained scope and results.')


if __name__ == '__main__':
    try:
        main()
    except SmokeError as error:
        raise SystemExit(str(error)) from None

"""Synthetic workload for the private NVMe preview rehearsal."""

import base64
from contextlib import closing
import hashlib
import http.client
import ipaddress
import json
from pathlib import Path
import re
import secrets
import struct
import subprocess
import sys
import time
from urllib.parse import urlsplit
import zlib

from webdav_smoke import Credentials, SmokeError, WebDav, require


class CloneDAV(WebDav):
    def __init__(self, address):
        self.endpoint = urlsplit('http://localhost')
        self.root_path = '/remote.php/dav'
        self.address = address
        self.timeout = 15

    def connection(self):
        return http.client.HTTPConnection(self.address, timeout=self.timeout)

    def request(self, method, path, account, expected, *, headers=None, **options):
        require(method != 'DELETE', 'The thumbnail rehearsal does not remove fixtures.')
        return super().request(method, path, account, expected, headers={**(headers or {}), 'Host': 'localhost'},
                               **options)


def docker(*args, input=None):
    result = subprocess.run(('docker', *args), input=input, capture_output=True, text=True, timeout=45)
    require(result.returncode == 0, f'Docker {args[0]} failed in the preview rehearsal.')
    return result.stdout.strip()


def png(tone):
    def chunk(kind, data):
        return struct.pack('!I', len(data)) + kind + data + struct.pack('!I', zlib.crc32(kind + data))

    width, height = 1920, 1280
    color_row = bytes((index * (tone + 1) // 12) % 255 for index in range(3 * width))
    rows = b''.join(b'\0' + color_row[shift:] + color_row[:shift] for shift in range(height))
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', struct.pack('!IIBBBBB', width, height, 8, 2, 0, 0, 0))
            + chunk(b'IDAT', zlib.compress(rows, level=3)) + chunk(b'IEND', b''))


def add_account(app):
    name = 'qa-preview-' + secrets.token_hex(5)
    password = secrets.token_urlsafe(36)
    docker('exec', '-i', '--user', 'www-data', app, 'sh', '-ec',
           'IFS= read -r NC_PASS; export NC_PASS; exec php occ user:add --password-from-env --no-interaction "$1"',
           'preview-qa', name, input=password + '\n')
    auth = base64.b64encode(f'{name}:{password}'.encode()).decode()
    return Credentials(name, 'Basic ' + auth)


def run(project, app, db, cron, state):
    require(re.fullmatch(r'ee-clouddrive-preview-jobs-[a-z0-9]+', project) is not None,
            'Expected a dedicated preview project.')
    containers = json.loads(docker('inspect', app, db, cron))
    network, = json.loads(docker('network', 'inspect', project + '_isolated'))
    require(network['Internal'] and all(
        item['Config']['Labels'].get('com.docker.compose.project') == project
        and not item['HostConfig']['PortBindings']
        and item['HostConfig']['NetworkMode'] == network['Name'] for item in containers),
        'The preview rehearsal must only use its own internal network.')
    require(not containers[2]['State']['Running'] and containers[2]['HostConfig']['NanoCpus'] == 750_000_000,
            'Expected a stopped, CPU-capped preview runner.')
    address = containers[0]['NetworkSettings']['Networks'][network['Name']]['IPAddress']
    require(ipaddress.ip_address(address) in ipaddress.ip_network(network['IPAM']['Config'][0]['Subnet']),
            'The test app does not have the expected isolated address.')
    dav = CloneDAV(address)
    with closing(dav.connection()) as connection:
        connection.request('GET', '/status.php', headers={'Host': 'localhost'})
        with connection.getresponse() as response:
            require(response.status == 200 and json.load(response)['installed'], 'The preview app is not ready.')

    def sql(statement):
        return docker('exec', db, 'sh', '-ec', 'MYSQL_PWD=$(cat /run/secrets/database_root); export MYSQL_PWD;'
                      ' exec mariadb -uroot --batch --skip-column-names clouddrive --execute "$1"', 'qa', statement)

    users = [add_account(app), add_account(app)]
    expected = {}
    written = []
    for user_index, user in enumerate(users):
        for index in range(4):
            name = f'thumbnail-{index}.png'
            path = dav.path('files', user, name)
            body = png(user_index * 4 + index)
            with dav.request('PUT', path, user, (201,), headers={'Content-Type': 'image/png'}, body=body):
                pass
            if index == 0:
                with dav.request('PUT', path, user, (204,), headers={'Content-Type': 'image/png'}, body=body):
                    pass
            expected[user.username, name] = 1
            written.append((user, path, len(body), hashlib.sha256(body).hexdigest()))
    dav.send('GET', written[0][1], users[1], (401, 403, 404), label='Peer thumbnail original remains private')

    pending = [line.split('\t') for line in sql(
        'SELECT p.uid,c.name,p.file_id,COUNT(*) FROM oc_preview_generation p'
        ' JOIN oc_filecache c ON p.file_id=c.fileid GROUP BY p.uid,c.name,p.file_id').splitlines()]
    require({(row[0], row[1]): int(row[3]) for row in pending} == expected and len(pending) == len(expected),
            'Queued previews are missing or repeated uploads created duplicate work.')
    file_ids = tuple(int(row[2]) for row in pending)
    ids = ','.join(map(str, file_ids))
    require(sql(f'SELECT COUNT(*) FROM oc_previews WHERE file_id IN ({ids})') == '0',
            'The test thumbnail cache was already populated before cron.')
    memories_before = int(sql(f'SELECT COUNT(DISTINCT fileid) FROM oc_memories WHERE fileid IN ({ids})'))
    job_filter = "class = 'OCA\\\\PreviewGenerator\\\\BackgroundJob\\\\PreviewJob'"
    require(sql(f'SELECT COUNT(*) FROM oc_jobs WHERE {job_filter}') == '1',
            'Expected a single registered preview background job.')

    docker('start', cron)
    require(docker('exec', cron, 'cat', '/sys/fs/cgroup/cpu.max') == '75000 100000',
            'The rehearsal cron CPU budget is not enforced.')

    def cpu():
        return dict(line.split() for line in docker('exec', cron, 'cat', '/sys/fs/cgroup/cpu.stat').splitlines())

    start = time.monotonic()
    before = cpu()
    while time.monotonic() < start + 100:
        cache = sql(f'SELECT file_id,COUNT(*),SUM(size) FROM oc_previews WHERE file_id IN ({ids}) GROUP BY file_id')
        released = sql(f'SELECT COUNT(*) FROM oc_jobs WHERE {job_filter} AND last_run > 0 AND reserved_at = 0')
        if (released == '1' and len(cache.splitlines()) == len(expected)
                and sql('SELECT COUNT(*) FROM oc_preview_generation') == '0'):
            break
        time.sleep(1)
    else:
        raise SmokeError('The scheduled preview job did not drain the synthetic queue and populate its cache.')
    elapsed = time.monotonic() - start
    after = cpu()
    observed = {int(row[0]): (int(row[1]), int(row[2])) for row in (line.split('\t') for line in cache.splitlines())}
    require(set(observed) == set(file_ids) and all(count > 0 and size > 0 for count, size in observed.values()),
            'A preview cache entry is missing or empty.')

    for file_id in file_ids:
        shard = '/'.join(hashlib.md5(str(file_id).encode(), usedforsecurity=False).hexdigest()[:7])
        nonempty = docker('exec', app, 'sh', '-ec',
                          'find /srv/clouddrive/appdata_*/preview/"$1"/"$2" -type f -size +0c | wc -l',
                          'qa', shard, str(file_id))
        require(int(nonempty) == observed[file_id][0], 'The cache rows and stored rendition files do not agree.')

    raw = docker('exec', app, 'tail', '-n', '4000', '/srv/clouddrive/nextcloud.log')
    generations = [entry.get('message', '') for entry in map(json.loads, raw.splitlines())
                   if entry.get('app') == 'previewgenerator']
    for name, file in expected:
        require(generations.count(f'Generating previews for /{name}/files/{file}') == 1,
                'A synthetic image was not generated exactly once.')
    logs = docker('logs', cron)
    launches = len(re.findall(r'cmd php -f /var/www/html/cron\.php', logs))
    require(launches >= 2, 'The cron log did not record both scheduled launches.')
    indexed = int(sql(f'SELECT COUNT(DISTINCT fileid) FROM oc_memories WHERE fileid IN ({ids})'))
    require(indexed == len(expected), 'Memories did not index all synthetic images.')
    for user, path, size, digest in written:
        dav.checksum(path, user, size, digest)

    result = {
        'synthetic_pngs': len(expected),
        'registered_preview_jobs': 1,
        'scheduled_cron_launches_observed': launches,
        'preview_generations_per_file': 1,
        'renditions': sum(count for count, size in observed.values()),
        'rendition_bytes': sum(size for count, size in observed.values()),
        'memories_indexed_before_cron': memories_before,
        'memories_indexed': indexed,
        'cpu_budget_cores': 0.75,
        'worker_cpu_seconds': (int(after['usage_usec']) - int(before['usage_usec'])) / 1_000_000,
        'worker_throttled_periods': int(after['nr_throttled']) - int(before['nr_throttled']),
        'worker_peak_memory_bytes': int(docker('exec', cron, 'cat', '/sys/fs/cgroup/memory.peak')),
        'seconds_waiting_for_cron_and_cache': round(elapsed, 2),
    }
    (state / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    try:
        require(len(sys.argv) == 6, 'Run the workload using tests/preview_jobs_rehearsal.')
        run(*sys.argv[1:5], Path(sys.argv[5]))
    except SmokeError as error:
        sys.exit(str(error))

"""Synthetic workload for the private NVMe preview rehearsal."""

import argparse
import base64
from contextlib import closing
from datetime import datetime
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


def media_command(app, *args, data=None):
    result = subprocess.run(('docker', 'exec', '-i', '--user', 'www-data', app, *args),
                            input=data, capture_output=True, timeout=45)
    require(result.returncode == 0, f'{Path(args[0]).name} failed in the isolated media rehearsal.')
    return result.stdout


def media_inputs(app, raw_path):
    require(raw_path.is_file() and raw_path.suffix.lower() == '.arw' and 0 < raw_path.stat().st_size <= 64 * 1024**2,
            'Provide an approved Sony ARW sample no larger than 64 MiB.')
    raw = raw_path.read_bytes()
    exif, = json.loads(media_command(app, '/usr/bin/exiftool', '-j', '-FileType', '-Model', '-Make',
                                      '-DateTimeOriginal', '-ISO', '-', data=raw))
    require(exif.get('FileType') == 'ARW' and exif.get('Make', '').upper() == 'SONY'
            and all(exif.get(key) for key in ('Model', 'DateTimeOriginal', 'ISO')),
            'The RAW sample lacks the required Sony capture metadata.')
    creation = '2023-07-01T14:30:15Z'
    clip = media_command(app, '/usr/bin/ffmpeg', '-hide_banner', '-loglevel', 'error', '-nostdin',
                         '-f', 'lavfi', '-i', 'testsrc2=size=1280x720:rate=24', '-t', '6',
                         '-an', '-c:v', 'libx264', '-threads', '1', '-preset', 'veryfast', '-pix_fmt', 'yuv420p',
                         '-metadata', 'creation_time=' + creation,
                         '-movflags', 'frag_keyframe+empty_moov', '-f', 'mp4', 'pipe:1')
    probe = json.loads(media_command(app, '/usr/bin/ffprobe', '-v', 'error', '-show_streams', '-show_format',
                                     '-of', 'json', '-i', 'pipe:0', data=clip))
    stream, = probe['streams']
    require(stream['codec_name'] == 'h264' and stream['codec_type'] == 'video'
            and probe['format']['tags']['creation_time'].startswith(creation.removesuffix('Z'))
            and 5.9 <= float(probe['format']['duration']) <= 6.1,
            'The generated clip did not match the silent H.264 test profile.')

    date = datetime.strptime(exif['DateTimeOriginal'], '%Y:%m:%d %H:%M:%S').date().isoformat()
    return (
        [[('thumbnail.ARW', 'image/x-dcraw', raw)], [('thumbnail.mp4', 'video/mp4', clip)]],
        {
            'thumbnail.ARW': ('image/x-dcraw', date, '0', {key: exif[key]
                              for key in ('Make', 'Model', 'DateTimeOriginal', 'ISO')}),
            'thumbnail.mp4': ('video/mp4', creation[:10], '1', {}),
        },
    )


def verify_media_metadata(sql, pending, expected):
    for _, name, file_id, _ in pending:
        mime, date, video, exif = expected[name]
        row = sql('SELECT t.mimetype,m.datetaken,m.isvideo,HEX(m.exif) FROM oc_memories m'
                  ' JOIN oc_filecache c ON m.fileid=c.fileid JOIN oc_mimetypes t ON c.mimetype=t.id'
                  f' WHERE m.fileid={int(file_id)}').split('\t')
        require(len(row) == 4 and row[0] == mime and row[1].split(' ', 1)[0] == date and row[2] == video,
                'Memories did not preserve the expected media type or capture date.')
        if exif:
            saved = json.loads(bytes.fromhex(row[3]))
            require(all(str(saved.get(key)) == str(value) for key, value in exif.items()),
                    'Memories did not preserve the reference camera EXIF.')


def add_account(app):
    name = 'qa-preview-' + secrets.token_hex(5)
    password = secrets.token_urlsafe(36)
    docker('exec', '-i', '--user', 'www-data', app, 'sh', '-ec',
           'IFS= read -r NC_PASS; export NC_PASS; exec php occ user:add --password-from-env --no-interaction "$1"',
           'preview-qa', name, input=password + '\n')
    auth = base64.b64encode(f'{name}:{password}'.encode()).decode()
    return Credentials(name, 'Basic ' + auth)


def run(project, app, db, cron, state, raw_path=None):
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
    inputs, media_metadata = media_inputs(app, raw_path) if raw_path else (
        [[(f'thumbnail-{index}.png', 'image/png', png(user * 4 + index)) for index in range(4)]
         for user in range(len(users))], {},
    )
    expected = {}
    written = []
    for user, fixtures in zip(users, inputs, strict=True):
        for index, (name, mime, body) in enumerate(fixtures):
            path = dav.path('files', user, name)
            with dav.request('PUT', path, user, (201,), headers={'Content-Type': mime}, body=body):
                pass
            if index == 0:
                with dav.request('PUT', path, user, (204,), headers={'Content-Type': mime}, body=body):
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
    previous_run = int(sql(f'SELECT last_run FROM oc_jobs WHERE {job_filter}'))

    def cron_launches():
        return len(re.findall(r'cmd php -f /var/www/html/cron\.php', docker('logs', cron)))

    previous_launches = cron_launches()

    docker('start', cron)
    require(docker('exec', cron, 'cat', '/sys/fs/cgroup/cpu.max') == '75000 100000',
            'The rehearsal cron CPU budget is not enforced.')
    require(docker('exec', cron, 'cat', '/sys/fs/cgroup/pids.max') == '64',
            'The rehearsal cron task budget is not enforced.')

    def cpu():
        return dict(line.split() for line in docker('exec', cron, 'cat', '/sys/fs/cgroup/cpu.stat').splitlines())

    start = time.monotonic()
    before = cpu()
    while time.monotonic() < start + 100:
        cache = sql(f'SELECT file_id,COUNT(*),SUM(size) FROM oc_previews WHERE file_id IN ({ids}) GROUP BY file_id')
        released = sql(f'SELECT COUNT(*) FROM oc_jobs WHERE {job_filter}'
                       f' AND last_run > {previous_run} AND reserved_at = 0')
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
        renditions = docker('exec', '--user', 'www-data', app, 'php', '-r', '''
            $files = glob('/srv/clouddrive/appdata_*/preview/' . $argv[1] . '/' . $argv[2] . '/*');
            $bytes = 0;
            foreach ($files as $path) {
                if (!is_file($path) || !@getimagesize($path)) exit(1);
                $bytes += filesize($path);
            }
            echo count($files), ' ', $bytes;
        ''', shard, str(file_id))
        require(tuple(map(int, renditions.split())) == observed[file_id],
                'The cache rows and stored rendition files do not agree.')

    raw = docker('exec', app, 'tail', '-n', '4000', '/srv/clouddrive/nextcloud.log')
    generations = [entry.get('message', '') for entry in map(json.loads, raw.splitlines())
                   if entry.get('app') == 'previewgenerator']
    for name, file in expected:
        require(generations.count(f'Generating previews for /{name}/files/{file}') == 1,
                'A synthetic image was not generated exactly once.')
    launches = cron_launches() - previous_launches
    require(launches >= 2, 'The cron log did not record both scheduled launches.')
    indexed = int(sql(f'SELECT COUNT(DISTINCT fileid) FROM oc_memories WHERE fileid IN ({ids})'))
    require(indexed == len(expected), 'Memories did not index all synthetic images.')
    if media_metadata:
        verify_media_metadata(sql, pending, media_metadata)
        clip = inputs[1][0][2]
        user, path, _, _ = written[1]
        with dav.request('GET', path, user, (206,), headers={'Range': 'bytes=200-799'},
                         label='Read the generated video byte range') as response:
            require(response.getheader('Content-Range') == f'bytes 200-799/{len(clip)}'
                    and response.read() == clip[200:800], 'The returned video range did not match the original.')
        dav.send('GET', path, users[0], (401, 403, 404), label='Peer video original remains private')
    for user, path, size, digest in written:
        dav.checksum(path, user, size, digest)

    result = {
        'fixtures': sorted({name.rsplit('.', 1)[-1].lower() for _, name in expected}),
        'input_count': len(expected),
        'registered_preview_jobs': 1,
        'scheduled_cron_launches_observed': launches,
        'preview_generations_per_file': 1,
        'renditions': sum(count for count, size in observed.values()),
        'rendition_bytes': sum(size for count, size in observed.values()),
        'memories_indexed_before_cron': memories_before,
        'memories_indexed': indexed,
        'cpu_budget_cores': 0.75,
        'worker_task_budget': 64,
        'worker_task_limit_hits': int(dict(line.split() for line in
            docker('exec', cron, 'cat', '/sys/fs/cgroup/pids.events').splitlines())['max']),
        'worker_cpu_seconds': (int(after['usage_usec']) - int(before['usage_usec'])) / 1_000_000,
        'worker_throttled_periods': int(after['nr_throttled']) - int(before['nr_throttled']),
        'worker_peak_memory_bytes': int(docker('exec', cron, 'cat', '/sys/fs/cgroup/memory.peak')),
        'seconds_waiting_for_cron_and_cache': round(elapsed, 2),
    }
    if media_metadata:
        result['renditions_by_format'] = {name.rsplit('.', 1)[-1].lower(): observed[int(file_id)][0]
                                          for _, name, file_id, _ in pending}
        result['capture_metadata_verified'] = True
        result['video_byte_range_verified'] = True
        result['original_bytes_verified'] = sum(size for _, _, size, _ in written)
    evidence = state / ('raw-video-result.json' if media_metadata else 'result.json')
    with evidence.open('x') as output:
        json.dump(result, output, indent=2)
        output.write('\n')
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    try:
        parser = argparse.ArgumentParser(description=__doc__)
        for item in ('project', 'app', 'db', 'cron'):
            parser.add_argument(item)
        parser.add_argument('state', type=Path)
        parser.add_argument('--raw', dest='raw_path', type=Path,
                            help='Approved Sony ARW specimen for the RAW and video workload.')
        run(**vars(parser.parse_args()))
    except SmokeError as error:
        sys.exit(str(error))

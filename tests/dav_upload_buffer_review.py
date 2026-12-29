"""Verify the production Nginx template in the stopped private transfer review project."""

from contextlib import ExitStack, closing, contextmanager
from datetime import date, timedelta
import fcntl
import http.client
import ipaddress
import json
import os
from pathlib import Path
import secrets
import socket
import ssl
import subprocess
import tempfile
import time
from urllib.parse import urlsplit

from full_disk_review import (NETWORK, PROJECT, ROOT, STATE, ReviewDav, credentials, docker, inspected,
                              ready, review_scope, wait_for)
from history_smoke import metadata, put
from sharing_smoke import Shares, verify_file_request
from webdav_smoke import Credentials, MIB, SmokeError, WebDav, require


TLS_HOST = '127.0.0.1'
TLS_PORT = 18883
TLS_URL = f'https://{TLS_HOST}:{TLS_PORT}'
TEMP_PATH = '/dav-request-body'
SPOOL_BYTES = MIB


class ProxyConnection(http.client.HTTPSConnection):
    def __init__(self, edge, context):
        super().__init__(TLS_HOST, TLS_PORT, timeout=15, context=context)
        self.edge = edge

    def connect(self):
        conn = socket.create_connection((self.edge, self.port), self.timeout)
        try:
            conn.sendall(f'PROXY TCP4 192.0.2.10 {self.edge} 42100 {self.port}\r\n'.encode())
            self.sock = self._context.wrap_socket(conn, server_hostname=self.host)
        except BaseException:
            conn.close()
            raise


class ProxyDav(WebDav):
    def __init__(self, edge, certificate):
        super().__init__(TLS_URL, certificate, timeout=15)
        self.edge = edge

    def connection(self):
        return ProxyConnection(self.edge, self.context)


def network_ip(service, network):
    networks = inspected(service)['NetworkSettings']['Networks']
    require(set(networks) in ({NETWORK}, {NETWORK, PROJECT + '_frontend'}), 'Unexpected review address scope.')
    address = networks[NETWORK]['IPAddress']
    require(ipaddress.IPv4Address(address) in ipaddress.IPv4Network(network['IPAM']['Config'][0]['Subnet']),
            'A service is outside the private review subnet.')
    return address


@contextmanager
def isolated_app():
    app, db, cache, network = review_scope()
    app, db, cache = [item['Name'].lstrip('/') for item in (app, db, cache)]
    started = []
    try:
        for service in (db, cache, app):
            docker('start', service)
            started.append(service)
            if service != app:
                wait_for(lambda: inspected(service)['State']['Health']['Status'] == 'healthy',
                         'An isolated dependency failed to become ready.')
        upstream = network_ip(app, network)
        wait_for(lambda: ready(ReviewDav(upstream)), 'The isolated Nextcloud did not become ready.')
        for args in (('integrity:check-core',), ('integrity:check-app', 'dav')):
            report = docker('exec', '--user', 'www-data', app, 'php', 'occ', *args, '--output=json', '--no-ansi')
            require(report == '' or json.loads(report) in ({}, []), 'Nextcloud source integrity check failed.')
        yield app, network, upstream
    finally:
        if started:
            docker('stop', '--time', '10', *reversed(started))


@contextmanager
def test_edge(work, suffix, network, upstream):
    cert = work / 'server.crt'
    subprocess.run(['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-nodes', '-days', '1',
                    '-subj', f'/CN={TLS_HOST}', '-addext', f'subjectAltName=IP:{TLS_HOST}',
                    '-keyout', str(work / 'server.key'), '-out', str(cert)],
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=True, timeout=10)
    gateway = network['IPAM']['Config'][0]['Gateway']
    template = (ROOT / 'deploy/nginx.conf').read_text()
    config = work / 'nginx.conf'
    config.write_text(template.replace('@CLOUD_TAILNET_HOST@', TLS_HOST).replace('@APP_IP@', upstream)
                      .replace('@CLOUD_TAILSCALE_PEER_IP@', gateway).replace('9445', str(TLS_PORT)))
    image = next(line.split('=', 1)[1] for line in (ROOT / 'deploy/images.env').read_text().splitlines()
                 if line.startswith('PROXY_IMAGE='))
    name = f'{PROJECT}-request-buffer-{suffix}'
    edge = docker('create', '--pull=never', '--read-only', '--name', name, '--network', NETWORK,
                  '--label', 'io.ee.purpose=clouddrive-request-buffer-qa', '--memory=256m', '--pids-limit=70',
                  '--mount', f'type=bind,source={config},target=/etc/nginx/nginx.conf,readonly',
                  '--mount', f'type=bind,source={work},target=/tls,readonly',
                  '--mount', f'type=tmpfs,destination={TEMP_PATH},tmpfs-size={SPOOL_BYTES},tmpfs-mode=0700',
                  '--tmpfs', '/run:size=1m', '--tmpfs', '/var/cache/nginx:size=1m', image)
    config = inspected(edge)['HostConfig']
    require(config['NetworkMode'] == NETWORK and not config['PortBindings'] and config['ReadonlyRootfs'],
            'The rehearsal edge must use the private network without published ports.')
    try:
        docker('start', edge)
        docker('exec', edge, 'nginx', '-t')
        dav = ProxyDav(network_ip(edge, network), cert)
        wait_for(lambda: ready(dav), 'The certificate-verified edge could not reach Nextcloud.')
        yield edge, dav
    finally:
        if inspected(edge)['State']['Running']:
            docker('stop', '--time', '10', edge)


def used_spool(edge):
    return int(docker('exec', edge, 'df', '-k', TEMP_PATH).splitlines()[-1].split()[2]) * 1024


def partial_put(connection, path, account, etag, size, block, *, chunked=False):
    connection.putrequest('PUT', path)
    connection.putheader('Authorization', account.authorization)
    connection.putheader('If-Match', etag)
    connection.putheader('Content-Type', 'application/octet-stream')
    if chunked:
        connection.putheader('Transfer-Encoding', 'chunked')
        block = f'{len(block):x}\r\n'.encode() + block + b'\r\n'
    else:
        connection.putheader('Content-Length', str(size))
    connection.endheaders(block)


def read_fixture(dav, owner, path):
    with dav.request('GET', path, owner, (200,), label='Read the existing fixture') as reply:
        return reply.read(4 * MIB)


def verify_buffer(edge, dav, owner, other, marker):
    filename = 'request-buffer-' + marker + '.bin'
    template = dav.path('files', owner, filename)
    original = b'A' * (32 * 1024 + 7)
    replacement = b'B' * (256 * 1024 + 11)
    first_revision = int(time.time()) - 600
    put(dav, owner, template, original, first_revision)
    original_meta = metadata(dav, owner, template, first_revision)
    etag = original_meta[1]
    empty = used_spool(edge)

    def unchanged():
        require(read_fixture(dav, owner, template) == original
                and metadata(dav, owner, template, first_revision) == original_meta,
                'An incomplete request changed the original bytes or metadata.')

    interrupted = ((template, False), (template, True), ('/index.php' + template, False),
                   ('/remote.php/webdav/' + filename, False))
    for path, chunked in interrupted:
        with closing(dav.connection()) as connection:
            partial_put(connection, path, owner, etag, len(replacement), replacement[:128 * 1024], chunked=chunked)
            wait_for(lambda: used_spool(edge) > empty, 'The request did not enter the disk buffer.')
            unchanged()
        wait_for(lambda: used_spool(edge) == empty, 'The disconnected request still occupies the buffer.')
        unchanged()

    dav.send('PUT', template, owner, (500,), headers={'If-Match': etag, 'Content-Type': 'application/octet-stream'},
             body=b'F' * (2 * SPOOL_BYTES), label='Exhaust the isolated request buffer')
    unchanged()
    wait_for(lambda: used_spool(edge) == empty, 'The exhausted request buffer did not drain.')

    with ExitStack() as held:
        occupied = empty
        for _ in range(16):
            connection = held.enter_context(closing(dav.connection()))
            partial_put(connection, template, owner, etag, len(replacement), replacement[:32 * 1024])
            wait_for(lambda: used_spool(edge) > occupied, 'A direct upload did not occupy a buffer slot.')
            occupied = used_spool(edge)
        dav.send('PUT', template, owner, (429,), headers={'If-Match': etag}, body=b'blocked',
                 label='Apply backpressure to the next direct upload')
        unchanged()
    wait_for(lambda: used_spool(edge) == empty, 'Disconnected concurrent requests did not drain.')

    next_revision = first_revision + 100
    put(dav, owner, template, replacement, next_revision, match=etag)
    current = metadata(dav, owner, template, next_revision)
    require(current[0] == original_meta[0] and current[1] != etag
            and read_fixture(dav, owner, template) == replacement, 'A complete replacement did not keep the original ID.')
    dav.send('PUT', template, owner, (412,), headers={'If-Match': etag}, body=b'stale', label='Reject a stale replacement')
    require(read_fixture(dav, owner, template) == replacement, 'A stale request changed the replacement.')
    dav.send('GET', template, other, (401, 403, 404), label='Deny an unrelated review user')

    with closing(dav.connection()) as connection:
        connection.request('PUT', template, body=original, headers={
            'Authorization': owner.authorization, 'If-Match': current[1], 'Content-Type': 'application/octet-stream',
        })
    def completed_without_ack():
        with dav.request('GET', template, owner, (200, 423), label='Observe the completed body') as reply:
            return reply.status == 200 and reply.read(4 * MIB) == original

    wait_for(completed_without_ack,
             'A fully sent body did not finish after the client left before receiving its response.')

    path = dav.path('files', owner, 'streamed-chunk-' + marker + '.bin')
    upload = dav.path('uploads', owner, 'ee-cloud-buffer-' + marker)
    chunk = b'C' * (2 * SPOOL_BYTES + 29)
    destination = {'Destination': dav.url(path), 'OC-Total-Length': str(len(chunk))}
    dav.send('MKCOL', upload, owner, (201,), headers=destination, label='Create an isolated upload collection')
    dav.send('PUT', upload + '/00001', owner, (201, 204), headers=destination, body=chunk,
             label='Stream a DAV chunk larger than the entire request buffer')
    dav.send('MOVE', upload + '/.file', owner, (201,), headers={**destination, 'Overwrite': 'F'},
             label='Publish the verified streamed chunk')
    require(read_fixture(dav, owner, path) == chunk and used_spool(edge) == empty,
            'The streamed DAV chunk did not preserve its bytes or bypass the request buffer.')
    namespace = 'request-buffer-drop-' + marker
    folder = dav.path('files', owner, namespace)
    dav.send('MKCOL', folder, owner, (201,), label='Create an isolated File Drop fixture')
    expiration = (date.today() + timedelta(days=1)).isoformat()
    _, drop, _ = verify_file_request(Shares(dav), owner, namespace, folder + '/request', expiration, set(), [], [])
    log = subprocess.check_output(['docker', 'logs', edge], stderr=subprocess.STDOUT, text=True, timeout=10)
    require('status=500 upstream=-' in log and 'status=429 upstream=-' in log
            and template not in log and drop not in log,
            'The edge must log pre-admission failures without recording file paths or share tokens.')


def main():
    os.umask(0o077)
    require(subprocess.check_output(['findmnt', '-n', '-o', 'FSTYPE', '-T', '/dev/shm']).strip() == b'tmpfs',
            'Use a memory-backed fixture directory.')
    work = Path(tempfile.mkdtemp(prefix='clouddrive-request-buffer-', dir='/dev/shm'))
    marker = secrets.token_hex(5)
    print(f'Private proxy rehearsal directory: {work}', flush=True)
    with (STATE / 'capacity-review.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with isolated_app() as (app, network, upstream), test_edge(work, marker, network, upstream) as (edge, dav):
            owner = credentials(app, 'qa-buffer-' + marker)
            other = credentials(app, 'qa-buffer-peer-' + marker)
            try:
                with dav.request('GET', '/status.php', owner, (200,), label='Check private HTTPS and HSTS') as reply:
                    require(reply.getheader('Strict-Transport-Security') == 'max-age=15552000', 'Missing HTTPS policy.')
                    version = json.load(reply)['versionstring']
                dav.send('GET', '/status.php', owner, (421,), headers={'Host': 'invalid.example'},
                         label='Reject a mismatched HTTP host')
                dav.send('GET', dav.path('files', owner) + '/', Credentials('-', ''), (401, 403),
                         label='Reject an unsigned WebDAV request')
                verify_buffer(edge, dav, owner, other, marker)
            finally:
                for account in (owner, other):
                    docker('exec', '--user', 'www-data', app, 'php', 'occ', 'user:disable', account.username)
    result = {'nextcloud': version, 'tls_host_verified': True, 'interrupted_framings': ['length', 'chunked'],
              'spool_exhaustion_status': 500, 'concurrent_direct_puts': 16, 'backpressure_status': 429,
              'retained_id_and_metadata': True, 'acknowledgement_disconnect_recovered': True,
              'webdav_aliases_buffered': True, 'file_drop_verified': True, 'failure_logs_exclude_paths': True,
              'streamed_chunk_bytes': 2 * SPOOL_BYTES + 29}
    (work / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
    print(json.dumps(result))


if __name__ == '__main__':
    try:
        main()
    except (OSError, SmokeError, subprocess.SubprocessError) as error:
        raise SystemExit(f'Private proxy rehearsal failed: {error}') from None

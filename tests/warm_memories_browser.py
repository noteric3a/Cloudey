"""Open the pre-generated RAW and video fixtures in narrow Memories sessions.

Run with the Playwright environment and the private state directory from
`tests/preview_jobs_rehearsal --raw ...`. The rehearsal clone must be stopped.
Its two generated accounts receive fresh test credentials in memory.
"""

from contextlib import closing, contextmanager
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import select
import socket
import socketserver
import sys
import tempfile
from threading import Thread
import time
from urllib.parse import parse_qs, quote, urlsplit

from playwright.sync_api import expect, sync_playwright

from preview_jobs_workload import docker
from webdav_smoke import SmokeError, require


MEMORIES = '/apps/memories'
API = MEMORIES + '/api'
PHOTO = 'thumbnail.ARW'
VIDEO = 'thumbnail.mp4'
DENIED = (401, 403, 404)


@contextmanager
def rehearsal(state):
    require(state.is_dir() and not state.is_symlink() and state.stat().st_uid == os.getuid()
            and state.stat().st_mode & 0o077 == 0, 'Use the private preview state directory.')
    require(re.fullmatch(r'preview-jobs-[a-zA-Z0-9]+', state.name) is not None,
            'Use an existing preview rehearsal directory.')
    source = json.loads((state / 'raw-video-result.json').read_text())
    require(source['fixtures'] == ['arw', 'mp4'] and source['capture_metadata_verified']
            and source['input_count'] == 2, 'Expected a completed mixed-media preview rehearsal.')
    project = 'ee-clouddrive-' + state.name.lower()
    app, db, cache, cron = (project + role for role in ('-app-1', '-db-1', '-cache-1', '-cron-1'))
    network, = json.loads(docker('network', 'inspect', project + '_isolated'))
    require(network['Internal'] and network['Labels'].get('com.docker.compose.project') == project
            and not network['Containers'], 'The dedicated review network must be private and inactive.')
    mounts = {
        app: {'/var/www/html': 'html', '/srv/clouddrive': 'files'},
        db: {'/var/lib/mysql': 'database'},
        cache: {},
        cron: {'/var/www/html': 'html', '/srv/clouddrive': 'files', '/var/spool/cron/crontabs': 'cron'},
    }
    for entry in json.loads(docker('inspect', app, db, cache, cron)):
        name = entry['Name'].lstrip('/')
        config = entry['HostConfig']
        volumes = [mount for mount in config['Mounts'] or [] if mount['Type'] == 'volume']
        require(entry['Config']['Labels'].get('com.docker.compose.project') == project
                and config['NetworkMode'] == network['Name'] and not config['PortBindings']
                and not entry['State']['Running'] and all(mount['Source'] == 'ee-nvme' for mount in volumes)
                and {mount['Target']: mount['VolumeOptions']['Subpath'] for mount in volumes}
                == {target: f'CloudDriveRecoveryDrills/{project}/{subpath}' for target, subpath in mounts[name].items()},
                'A rehearsal service is active or its storage/network scope changed.')

    started = []
    try:
        for container in (db, cache, app):
            docker('start', container)
            started.append(container)
            if container != app:
                deadline = time.monotonic() + 35
                while time.monotonic() < deadline:
                    if docker('inspect', '--format', '{{.State.Health.Status}}', container) == 'healthy':
                        break
                    time.sleep(0.5)
                else:
                    raise SmokeError('A preview rehearsal dependency did not become ready.')
        address = docker('inspect', '--format',
                         '{{with index .NetworkSettings.Networks "' + network['Name'] + '"}}{{.IPAddress}}{{end}}', app)
        require(ipaddress.ip_address(address) in ipaddress.ip_network(network['IPAM']['Config'][0]['Subnet']),
                'The review app has an unexpected address.')
        deadline = time.monotonic() + 35
        while time.monotonic() < deadline:
            try:
                with closing(http.client.HTTPConnection(address, timeout=2)) as connection:
                    connection.request('GET', '/status.php', headers={'Host': 'localhost'})
                    with connection.getresponse() as response:
                        if response.status == 200 and json.load(response)['installed']:
                            break
            except (OSError, ValueError):
                pass
            time.sleep(0.5)
        else:
            raise SmokeError('The preview rehearsal app did not become ready.')
        yield app, db, address, source
    finally:
        if started:
            docker('stop', '--time', '8', *reversed(started))


@contextmanager
def loopback(address):
    class Relay(socketserver.BaseRequestHandler):
        def handle(self):
            with socket.create_connection((address, 80), timeout=20) as upstream:
                self.request.settimeout(20)
                peers = {self.request: upstream, upstream: self.request}
                while ready := select.select(list(peers), [], [], 20)[0]:
                    for endpoint in ready:
                        received = endpoint.recv(65536)
                        if not received:
                            return
                        peers[endpoint].sendall(received)

    class Listener(socketserver.ThreadingTCPServer):
        daemon_threads = True

        def handle_error(self, _request, _client):
            # Browser sessions can include synthetic credentials in headers.
            pass

    with Listener(('127.0.0.1', 0), Relay) as relay:
        worker = Thread(target=relay.serve_forever, daemon=True)
        worker.start()
        try:
            yield f'http://localhost:{relay.server_address[1]}'
        finally:
            relay.shutdown()
            worker.join()


def sql(db, statement):
    return docker('exec', db, 'sh', '-ec', 'MYSQL_PWD=$(cat /run/secrets/database_root); export MYSQL_PWD;'
                  ' exec mariadb -uroot --batch --skip-column-names clouddrive --execute "$1"', 'qa', statement)


def find_fixtures(db):
    rows = [line.split('\t') for line in sql(db,
        "SELECT SUBSTRING(s.id,7), f.name, f.fileid FROM oc_filecache f JOIN oc_storages s ON f.storage=s.numeric_id"
        " WHERE f.path IN ('files/thumbnail.ARW','files/thumbnail.mp4') AND s.id LIKE 'home::qa-preview-%'"
    ).splitlines()]
    require(len(rows) == 2 and {name for _, name, _ in rows} == {PHOTO, VIDEO}
            and len({account for account, _, _ in rows}) == 2
            and all(re.fullmatch(r'qa-preview-[a-f0-9]{10}', account) and fileid.isdecimal()
                    for account, _, fileid in rows), 'The previous synthetic media fixtures could not be identified.')
    return {name: (account, fileid) for account, name, fileid in rows}


def cache_snapshot(app, db, fileid):
    entries = sql(db, 'SELECT id,width,height,size,mtime FROM oc_previews'
                  f' WHERE file_id={int(fileid)} ORDER BY id')
    shard = '/'.join(hashlib.md5(fileid.encode(), usedforsecurity=False).hexdigest()[:7])
    leaves = docker('exec', '--user', 'www-data', app, 'php', '-r', '''
        $result = [];
        foreach (glob('/srv/clouddrive/appdata_*/preview/' . $argv[1] . '/' . $argv[2] . '/*') as $path) {
            if (!is_file($path)) exit(1);
            $result[basename($path)] = [filesize($path), filemtime($path), hash_file('sha256', $path)];
        }
        echo json_encode($result);
    ''', shard, fileid)
    return entries, json.loads(leaves)


def prepare_account(app, account, version):
    password = secrets.token_urlsafe(36)
    docker('exec', '-i', '--user', 'www-data', app, 'sh', '-ec',
           'IFS= read -r NC_PASS; export NC_PASS; exec php occ user:resetpassword --password-from-env "$1"',
           'qa', account, input=password + '\n')
    docker('exec', '--user', 'www-data', app, 'php', 'occ', 'user:setting',
           account, 'firstrunwizard', 'show', version)
    return password


def mobile_page(browser, origin):
    context = browser.new_context(base_url=origin, viewport={'width': 390, 'height': 844},
                                  screen={'width': 390, 'height': 844}, device_scale_factor=2,
                                  is_mobile=True, has_touch=True, locale='en-US', accept_downloads=False,
                                  service_workers='block')
    context.route('**/*', lambda route: route.continue_()
                  if route.request.url.startswith(origin + '/') and route.request.method != 'DELETE'
                  else route.abort())
    return context.new_page()


def authenticate(page, account, password):
    # Avoid a Files landing page warming the test asset before the timeline.
    page.goto('/login?redirect_url=' + quote('/settings/user'), wait_until='domcontentloaded')
    page.locator('input[name=user]:visible').fill(account)
    page.locator('input[type=password]:visible').fill(password)
    page.locator('form:has(input[type=password]:visible) button[type=submit]').click()
    page.wait_for_url(lambda url: not urlsplit(url).path.endswith('/login'))
    token = page.locator('head').get_attribute('data-requesttoken')
    require(token, 'The isolated browser sign-in did not provide a request token.')
    headers = {'requesttoken': token, 'X-Requested-With': 'XMLHttpRequest'}
    response = page.request.put(API + '/config/timelinePath', data={'value': '/'}, headers=headers,
                                max_redirects=0)
    require(response.status == 200, 'Could not open the synthetic account’s root timeline.')
    return headers


def see_thumbnail(page, fileid, other_id, scheduled):
    def thumbnail_response(response):
        url = urlsplit(response.url)
        matches = (url.path.endswith('/image/preview/' + fileid)
                   or (url.path.endswith('/core/preview') and parse_qs(url.query).get('fileId') == [fileid]))
        return matches and response.status == 200 and response.headers.get('content-type', '').startswith('image/')

    with page.expect_response(thumbnail_response, timeout=15000) as thumbnail:
        page.goto(MEMORIES + '/', wait_until='domcontentloaded')
    page.wait_for_function('(id) => document.querySelector(".memories-thumb-" + id)?.naturalWidth >= 128',
                           arg=fileid, timeout=15000)
    require(page.locator(f'.memories-thumb-{other_id}').count() == 0, 'An unshared peer item appeared in the timeline.')
    require(page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1'),
            'The timeline overflowed the narrow viewport.')
    digest = hashlib.sha256(thumbnail.value.body()).hexdigest()
    require(digest in scheduled, 'The visible timeline thumbnail did not reuse a scheduled rendition.')


def verify_playback(page):
    video = page.locator('video:visible').first
    expect(video).to_be_visible(timeout=15000)
    outcome = video.evaluate('''async video => {
        video.muted = true;
        const wait = (type, action) => new Promise((resolve, reject) => {
            const timeout = setTimeout(() => reject(new Error(type)), 7000);
            video.addEventListener(type, () => { clearTimeout(timeout); resolve() }, { once: true });
            action?.();
        });
        const play = () => Promise.race([video.play(),
            new Promise((_, reject) => setTimeout(() => reject(new Error('playback timeout')), 7000))]);
        if (video.readyState < 2) await wait('loadeddata');
        await play();
        const start = video.currentTime;
        await new Promise(resolve => setTimeout(resolve, 350));
        const playback = video.currentTime - start > 0.15;
        video.pause();
        const target = video.duration * 0.72;
        await wait('seeked', () => { video.currentTime = target });
        const seeking = Math.abs(video.currentTime - target) < 0.2 && video.readyState >= 2;
        await play();
        await new Promise(resolve => setTimeout(resolve, 350));
        const resumed = video.currentTime - target > 0.15;
        video.pause();
        return {playback, seeking, resumed, width: video.videoWidth, height: video.videoHeight,
                duration_seconds: video.duration};
    }''')
    require(all(outcome[key] for key in ('playback', 'seeking', 'resumed'))
            and 5.9 <= outcome['duration_seconds'] <= 6.1
            and (outcome['width'], outcome['height']) == (1280, 720),
            'The Memories player did not decode the expected frames before and after seeking.')
    return outcome


def deny_media(page, name, owner, fileid):
    preview = page.request.get(API + f'/image/preview/{fileid}?x=256&y=256', max_redirects=0)
    original = page.request.get(f'/remote.php/dav/files/{quote(owner, safe="")}/{quote(name, safe="")}',
                                max_redirects=0)
    require(preview.status in DENIED and original.status in DENIED,
            'An unauthorized session accessed another account’s original or thumbnail.')


def run(state):
    with rehearsal(state) as (app, db, address, source), loopback(address) as origin:
        fixtures = find_fixtures(db)
        data = {name: cache_snapshot(app, db, fileid) for name, (_, fileid) in fixtures.items()}
        original_tick = (state / 'raw-video-result.json').stat().st_mtime
        scheduled = {name: {digest for _, modified, digest in leaf.values() if modified <= original_tick}
                     for name, (_, leaf) in data.items()}
        require(all(len(scheduled[name]) == source['renditions_by_format'][name.rsplit('.', 1)[1].lower()]
                    for name in fixtures), 'The scheduled thumbnails are no longer at their expected baseline.')
        artifacts = Path(tempfile.mkdtemp(prefix='warm-memories-', dir=state))
        version = json.loads(docker('exec', '--user', 'www-data', app, 'php', 'occ',
                                    'status', '--output=json'))['versionstring']
        with sync_playwright() as sdk:
            browser = sdk.chromium.launch(args=['--no-proxy-server'])
            pages = {name: mobile_page(browser, origin) for name in fixtures}
            for name, (owner, fileid) in fixtures.items():
                page = pages[name]
                headers = authenticate(page, owner, prepare_account(app, owner, version))
                other = VIDEO if name == PHOTO else PHOTO
                see_thumbnail(page, fileid, fixtures[other][1], scheduled[name])
                tile = page.locator('.img-outer').filter(has=page.locator(f'.memories-thumb-{fileid}'))
                if name == PHOTO:
                    info = page.request.get(API + '/image/info/' + fileid, params={'current': 'true'},
                                            headers=headers, max_redirects=0)
                    require(info.status == 200 and info.json().get('current', {}).get('Model') == 'ILCE-7M3',
                            'The Memories UI API did not return the expected RAW EXIF.')
                    page.screenshot(path=artifacts / 'raw-timeline.png')
                    with page.expect_response(lambda response: response.status == 200
                            and urlsplit(response.url).path.endswith('/image/preview/' + fileid)
                            and response.headers.get('content-type', '').startswith('image/'),
                            timeout=15000) as image:
                        tile.click(timeout=10000)
                    page.wait_for_function('''() => Array.from(document.images).some(image =>
                        image.naturalWidth >= 768 && image.getBoundingClientRect().width > 140)''', timeout=15000)
                    require(hashlib.sha256(image.value.body()).hexdigest() in scheduled[name],
                            'The large RAW viewer image did not reuse a scheduled rendition.')
                    page.screenshot(path=artifacts / 'raw-viewer.png')
                else:
                    media_ranges = []

                    def track_range(response):
                        if response.status == 206 and response.request.resource_type == 'media':
                            media_ranges.append(response.headers.get('content-range'))

                    page.on('response', track_range)
                    tile.click(timeout=10000)
                    playback = verify_playback(page)
                    playback['range_response_observed'] = any(media_ranges)
                    page.remove_listener('response', track_range)
                    page.screenshot(path=artifacts / 'video-player.png')
            guest = mobile_page(browser, origin)
            for name, (owner, fileid) in fixtures.items():
                deny_media(pages[VIDEO if name == PHOTO else PHOTO], name, owner, fileid)
                deny_media(guest, name, owner, fileid)
            browser.close()
        require(all(cache_snapshot(app, db, fileid) == data[name] for name, (_, fileid) in fixtures.items()),
                'The scheduled thumbnail cache changed during browser playback or preview.')
        result = {'viewport': '390 × 844 CSS px at DPR 2', 'warm_thumbnails': 2, 'raw_viewer_and_exif': True,
                  'same_cache_hashes_and_mtimes': True, 'different_user_denied': True,
                  'anonymous_denied': True, 'video': playback}
        (artifacts / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(json.dumps(result, indent=2))
        print(f'Private browser evidence: {artifacts}')


if __name__ == '__main__':
    try:
        require(len(sys.argv) == 2, 'Usage: warm_memories_browser.py private-preview-state-directory')
        run(Path(sys.argv[1]))
    except SmokeError as error:
        sys.exit(str(error))
    except Exception as error:
        sys.exit(f'Warm Memories rehearsal failed with {type(error).__name__}.')

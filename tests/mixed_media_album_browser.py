"""Verify the Memories album ZIP action with the isolated RAW/video fixtures.

Pass the private state directory from preview_jobs_rehearsal --raw. Run with
Playwright. The ZIP stays in memory and the generated folder and album remain
in the stopped rehearsal.
"""

import base64
from datetime import datetime, UTC
import hashlib
import io
import json
from pathlib import Path
import re
import secrets
import sys
import tempfile
from urllib.parse import quote
import zipfile

from playwright.sync_api import expect, sync_playwright

from preview_jobs_workload import CloneDAV, add_account, docker, media_command
from warm_memories_browser import (API, MEMORIES, PHOTO, VIDEO, authenticate, find_fixtures, loopback,
                                   prepare_account, rehearsal, sql)
from webdav_smoke import Credentials, SmokeError, require


MARKED = {
    PHOTO: ('Sony capture.ARW', 'image/x-dcraw', '2021-02-06T12:20:24'),
    VIDEO: ('Motion clip.mp4', 'video/mp4', '2022-04-08T14:30:36'),
}
RAW_TAGS = ('FileType', 'Make', 'Model', 'DateTimeOriginal', 'ISO')


def password_for(account):
    return base64.b64decode(account.authorization.removeprefix('Basic ')).decode().split(':', 1)[1]


def fixture_folder(app, db, address, version):
    fixtures = find_fixtures(db)
    dav = CloneDAV(address)
    owner = add_account(app)
    outsider = add_account(app)
    marker = secrets.token_hex(5)
    folder = 'Mixed originals ' + marker
    directory = dav.path('files', owner, folder)
    dav.send('MKCOL', directory, owner, (201,), label='Create the isolated mixed-media folder')
    saved = {}
    for source, (name, mime, date) in MARKED.items():
        user, _ = fixtures[source]
        secret = prepare_account(app, user, version)
        auth = base64.b64encode(f'{user}:{secret}'.encode()).decode()
        source_user = Credentials(user, 'Basic ' + auth)
        expected_size = (64 if source == PHOTO else 2) * 1024**2
        with dav.request('GET', dav.path('files', source_user, source), source_user, (200,),
                         label='Read prior synthetic media') as response:
            payload = response.read(expected_size + 1)
        require(0 < len(payload) <= expected_size, 'An existing media fixture was missing or oversized.')
        mtime = datetime.fromisoformat(date).replace(tzinfo=UTC)
        destination = directory + '/' + quote(name, safe='')
        with dav.request('PUT', destination, owner, (201,), body=payload, headers={
            'Content-Type': mime, 'X-OC-Mtime': str(int(mtime.timestamp())), 'If-None-Match': '*',
        }, label='Create synthetic album input') as response:
            require(response.getheader('X-OC-MTime') == 'accepted', 'Could not set the synthetic file modification time.')
        saved[name] = (payload, mtime, destination)
    require(re.fullmatch(r'qa-preview-[a-f0-9]{10}', owner.username) is not None, 'Expected a new synthetic owner.')
    rows = sql(db, 'SELECT f.name,f.fileid FROM oc_filecache f JOIN oc_storages s ON f.storage=s.numeric_id'
               f" WHERE s.id='home::{owner.username}' AND f.path LIKE 'files/{folder}/%'").splitlines()
    ids = dict(row.split('\t') for row in rows)
    require(ids.keys() == saved.keys() and all(value.isdecimal() for value in ids.values()),
            'The two new synthetic media files were not indexed.')
    return owner, outsider, folder, ids, saved


def signed_page(browser, origin, app, version, account):
    context = browser.new_context(base_url=origin, viewport={'width': 1152, 'height': 800},
                                  locale='en-US', accept_downloads=True, service_workers='block',
                                  reduced_motion='reduce')
    context.set_default_timeout(12000)
    context.route('**/*', lambda route: route.continue_()
                  if route.request.url.startswith(origin + '/') and route.request.method != 'DELETE'
                  else route.abort())
    page = context.new_page()
    if not account:
        return page, {}
    docker('exec', '--user', 'www-data', app, 'php', 'occ', 'user:setting',
           account.username, 'firstrunwizard', 'show', version)
    return page, authenticate(page, account.username, password_for(account))


def create_album(page, headers, folder, ids, artifacts):
    response = page.request.put(API + '/config/timelinePath', data={'value': '/' + folder}, headers=headers,
                                max_redirects=0)
    require(response.status == 200, 'Could not scope the new owner timeline to its test folder.')
    album = folder + ' album'
    page.goto(MEMORIES + '/', wait_until='domcontentloaded')
    page.get_by_role('link', name='Albums', exact=True).click(timeout=12000)
    page.get_by_role('button', name='Create new album', exact=True).first.click()
    page.get_by_role('dialog').locator('input[name=name]').fill(album)
    page.get_by_role('button', name='Create album', exact=True).click()
    page.get_by_text(album, exact=True).first.wait_for()
    page.get_by_role('link', name='Timeline', exact=True).click()
    for fileid in ids.values():
        tile = page.locator('.p-outer').filter(has=page.locator(f'.memories-thumb-{fileid}'))
        tile.hover(timeout=12000)
        tile.locator('.select').click()
    add = page.get_by_role('button', name='Add to album', exact=True)
    if not add.is_visible():
        page.get_by_role('button', name='Actions', exact=True).first.click()
        add = page.get_by_text('Add to album', exact=True).last
    add.click()
    picker = page.get_by_role('dialog')
    picker.get_by_text(album, exact=True).click()
    picker.get_by_role('button', name='Save changes', exact=True).click()
    picker.wait_for(state='hidden')
    page.get_by_role('link', name='Albums', exact=True).click()
    page.get_by_text(album, exact=True).last.click()
    for fileid in ids.values():
        expect(page.locator(f'.memories-thumb-{fileid}')).to_be_visible()
    listing = page.request.get(API + '/clusters/albums', headers=headers, max_redirects=0)
    require(listing.status == 200, 'Could not read the owner album to check membership.')
    matches = [item for item in listing.json() if item.get('name') == album]
    require(len(matches) == 1 and int(matches[0].get('count', 0)) == len(ids),
            'The album does not contain exactly the RAW and video fixtures.')
    page.screenshot(path=artifacts / 'mixed-album.png', animations='disabled')
    return matches[0]['cluster_id']


def capture_archive(page, origin, max_bytes):
    menu = page.get_by_role('button', name='Actions', exact=True).filter(visible=True)
    proxy = page.get_by_role('button', name=re.compile(r'^Download( album)?$', re.I)).filter(visible=True)
    if not proxy.count():
        require(menu.count() == 1, 'Could not locate the album action menu.')
        menu.click(timeout=12000)
        proxy = page.get_by_text(re.compile(r'^Download( album)?$', re.I), exact=True).filter(visible=True)
    require(proxy.count() == 1, 'Could not locate the album download action.')
    with page.expect_download(timeout=35000) as event:
        proxy.click(timeout=12000)
    download = event.value
    require(re.fullmatch(re.escape(origin + API) + r'/download/[A-Za-z0-9]{40,100}', download.url)
            and download.suggested_filename.endswith('.zip'), 'The album action did not start a private ZIP download.')
    path = download.path()
    require(0 < path.stat().st_size <= max_bytes, 'The album ZIP is empty or exceeded the fixture limit.')
    return path.read_bytes()


def raw_metadata(app, content):
    raw, = json.loads(media_command(app, '/usr/bin/exiftool', '-j',
                                    *('-' + tag for tag in RAW_TAGS), '-', data=content))
    require(raw.get('FileType') == 'ARW' and raw.get('Make', '').upper() == 'SONY'
            and all(raw.get(key) for key in RAW_TAGS), 'The Sony RAW lacks the expected capture metadata.')
    return {key: raw[key] for key in RAW_TAGS}


def verify_archive(app, payload, saved):
    with zipfile.ZipFile(io.BytesIO(payload)) as archive:
        require(sorted(archive.namelist()) == sorted(saved), 'The album ZIP contains missing or unexpected entries.')
        extracted = {}
        for entry in archive.infolist():
            original, mtime, _ = saved[entry.filename]
            require(entry.file_size == len(original), 'An archive member reports an unexpected size.')
            body = archive.read(entry)
            require(hashlib.sha256(body).digest() == hashlib.sha256(original).digest(),
                    'An archived original does not match its source SHA-256.')
            require(entry.date_time == tuple(mtime.timetuple()[:6]), 'The ZIP did not retain the member modification time.')
            extracted[entry.filename] = body

    raw_file = MARKED[PHOTO][0]
    raw = raw_metadata(app, extracted[raw_file])
    require(raw == raw_metadata(app, saved[raw_file][0]), 'The archived RAW changed the reference camera metadata.')
    clip = json.loads(media_command(app, '/usr/bin/ffprobe', '-v', 'error', '-show_streams', '-show_format',
                                    '-of', 'json', '-i', 'pipe:0', data=extracted[MARKED[VIDEO][0]]))
    stream, = clip['streams']
    require(stream['codec_type'] == 'video' and stream['codec_name'] == 'h264'
            and (stream['width'], stream['height']) == (1280, 720)
            and 5.9 <= float(clip['format']['duration']) <= 6.1
            and clip['format']['tags']['creation_time'].startswith('2023-07-01T14:30:15'),
            'The archived clip did not preserve the reference media metadata.')
    return raw


def verify_denial(page, headers, cluster, saved):
    endpoint = API + '/clusters/albums/download'
    response = page.request.post(endpoint, headers=headers, params={'name': cluster}, max_redirects=0)
    denial = (401, 403, 404) if headers else (401, 403, 404, 412)
    require(response.status in denial,
            f'An unauthorized album export request returned HTTP {response.status}.')
    statuses = {'album_export': response.status, 'originals': {}}
    for name, (_, _, path) in saved.items():
        response = page.request.head(path, headers=headers, max_redirects=0)
        require(response.status in (401, 403, 404), 'An unauthorized user obtained access to a private original.')
        statuses['originals'][name] = response.status
    return statuses


def run(state):
    with rehearsal(state) as (app, db, address, _), loopback(address) as origin:
        version = json.loads(docker('exec', '--user', 'www-data', app, 'php', 'occ',
                                    'status', '--output=json'))['versionstring']
        owner, outsider, folder, ids, saved = fixture_folder(app, db, address, version)
        artifacts = Path(tempfile.mkdtemp(prefix='mixed-album-', dir=state))
        with sync_playwright() as api:
            browser = api.chromium.launch(args=['--no-proxy-server'], downloads_path='/dev/shm')
            page, headers = signed_page(browser, origin, app, version, owner)
            cluster = create_album(page, headers, folder, ids, artifacts)
            original_bytes = sum(len(content) for content, _, _ in saved.values())
            archive = capture_archive(page, origin, original_bytes + 1024**2)
            raw = verify_archive(app, archive, saved)
            denials = {}
            for kind, account in (('other_account', outsider), ('anonymous', None)):
                peer, peer_headers = signed_page(browser, origin, app, version, account)
                denials[kind] = verify_denial(peer, peer_headers, cluster, saved)
            result = {'members': sorted(saved), 'original_bytes': original_bytes, 'archive_bytes': len(archive),
                      'original_sha256_match': True, 'member_mtimes_match': True,
                      'raw_exif': raw, 'video_metadata_match': True, 'access_denial_status': denials}
            (artifacts / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
            print(json.dumps(result, indent=2))
            print(f'Private album evidence: {artifacts}')
            browser.close()


if __name__ == '__main__':
    try:
        require(len(sys.argv) == 2, 'Usage: mixed_media_album_browser.py private-preview-state-directory')
        run(Path(sys.argv[1]))
    except SmokeError as error:
        sys.exit(str(error))
    except Exception as error:
        sys.exit(f'Mixed album browser check failed with {type(error).__name__}.')

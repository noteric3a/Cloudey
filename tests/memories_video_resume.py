"""Check interrupted direct video delivery in the stopped RAW/video rehearsal.

Run with Playwright and the private state directory from preview_jobs_rehearsal
--raw. The existing synthetic videos stay on the clone, and the test reads at
most 2 MiB per response. It does not enable transcoding.
"""

import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
import hashlib
import http.client
import json
from pathlib import Path
import re
import secrets
import sys
import tempfile
from threading import Barrier
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from preview_jobs_workload import CloneDAV, docker
from warm_memories_browser import (API, DENIED, MEMORIES, PHOTO, VIDEO, authenticate, cache_snapshot, find_fixtures,
                                   loopback, mobile_page, prepare_account, rehearsal)
from webdav_smoke import Credentials, SmokeError, require


INTERRUPT_AT = 65_537
MAX_BYTES = 2 * 1024**2


@contextmanager
def stream(port, path, cookie='', **headers):
    with closing(http.client.HTTPConnection('localhost', port, timeout=12)) as connection:
        request_headers = {'Accept-Encoding': 'identity', 'Connection': 'close', **headers}
        if cookie:
            request_headers['Cookie'] = cookie
        connection.request('GET', path, headers=request_headers)
        with connection.getresponse() as response:
            yield response


def body(response, count):
    require(response.getheader('Content-Length') == str(count), 'The response advertises an unexpected length.')
    content = response.read(count + 1)
    require(len(content) == count, 'The response ended before the advertised length.')
    return content


def check_range(response, start, end, size, etag):
    require(response.status == 206 and response.getheader('Content-Range') == f'bytes {start}-{end}/{size}'
            and response.getheader('ETag') == etag, 'The byte-range status, bounds or validator did not match.')
    return body(response, end - start + 1)


def interrupted_resume(port, path, cookie, source):
    with stream(port, path, cookie) as response:
        etag = response.getheader('ETag', '')
        require(response.status == 200 and response.getheader('Content-Length') == str(len(source))
                and response.getheader('Accept-Ranges') == 'bytes'
                and response.getheader('Content-Type') == 'video/mp4'
                and response.getheader('Content-Disposition', '').startswith('inline;')
                and re.fullmatch(r'"[^"]+"', etag), 'The player stream is missing its expected media or range headers.')
        prefix = response.read(INTERRUPT_AT)
        require(prefix == source[:INTERRUPT_AT], 'The received video prefix differed from WebDAV.')
        # Leave the response with unread data to close the TCP connection before retrying.
    with stream(port, path, cookie, Range=f'bytes={len(prefix)}-', **{'If-Range': etag}) as response:
        tail = check_range(response, len(prefix), len(source) - 1, len(source), etag)
    require(hashlib.sha256(prefix + tail).digest() == hashlib.sha256(source).digest(),
            'The interrupted and resumed video did not reconstruct the original bytes.')
    return etag


def verify_seeks(port, path, cookie, source, etag):
    size = len(source)
    ranges = (
        ('bytes=1-4096', 1, 4096),
        ('bytes=65549-98321', 65549, 98321),
        ('bytes=-8191', size - 8191, size - 1),
        (f'bytes={size - 2000}-{size + 2000}', size - 2000, size - 1),
    )
    ready = Barrier(len(ranges), timeout=12)

    def check(seek):
        header, start, end = seek
        ready.wait()
        with stream(port, path, cookie, Range=header) as response:
            payload = check_range(response, start, end, size, etag)
        require(payload == source[start:end + 1], 'A concurrent seek returned incorrect bytes.')

    with ThreadPoolExecutor(max_workers=len(ranges)) as workers:
        list(workers.map(check, ranges))
    with stream(port, path, cookie, Range=f'bytes={size}-') as response:
        require(response.status == 416 and response.getheader('Content-Range') == f'bytes */{size}'
                and body(response, 0) == b'', 'A past-EOF seek did not return an empty HTTP 416 response.')
    return len(ranges)


def check_validators(port, path, cookie, dav, dav_path, account, source, etag, dav_etag):
    start = INTERRUPT_AT
    end = len(source) - 1
    with dav.request('GET', dav_path, account, (206,),
                     headers={'Range': f'bytes={start}-', 'If-Range': dav_etag},
                     label='Resume WebDAV with a matching validator') as response:
        require(check_range(response, start, end, len(source), dav_etag) == source[start:],
                'WebDAV conditional resume returned incorrect bytes.')

    stale = f'"unmatched-{secrets.token_hex(16)}"'
    headers = {'Range': f'bytes={start}-', 'If-Range': stale}
    with stream(port, path, cookie, **headers) as response:
        direct_status = response.status
        if direct_status == 200:
            require(body(response, len(source)) == source, 'A stale direct validator failed to return the full video.')
        else:
            require(direct_status == 206 and response.getheader('ETag') != stale
                    and check_range(response, start, end, len(source), etag) == source[start:],
                    'A stale direct validator did not expose a recoverable response.')
    with dav.request('GET', dav_path, account, (200,), headers=headers,
                     label='Check stale If-Range fallback on WebDAV') as response:
        require(not response.getheader('Content-Range') and body(response, len(source)) == source,
                'WebDAV did not restart with the complete original after a stale If-Range validator.')
    return {'memories_stream': direct_status, 'webdav': 200}


def cookie_header(page, origin):
    cookies = page.context.cookies([origin])
    require(cookies, 'No session cookies were available after the isolated sign-in.')
    return '; '.join(f"{cookie['name']}={cookie['value']}" for cookie in cookies)


def direct_path(page, origin, fileid):
    page.goto(MEMORIES + '/', wait_until='domcontentloaded')
    page.locator('.img-outer').filter(has=page.locator(f'.memories-thumb-{fileid}')).click(timeout=15000)
    page.wait_for_function('() => [...document.querySelectorAll("video")].some(video => video.currentSrc)',
                           timeout=15000)
    src = page.locator('video:visible').first.evaluate('video => video.currentSrc')
    path = urlsplit(src)
    require(src.startswith(origin + '/') and path.path == API + '/stream/' + fileid,
            'The player did not use the expected direct video stream in the private clone.')
    return path.path


def access_status(port, path, cookie):
    with stream(port, path, cookie, Range='bytes=0-31') as response:
        require(response.status in DENIED and not response.getheader('Content-Range')
                and not response.getheader('Content-Type', '').startswith('video/'),
                f'An unauthorized seek returned HTTP {response.status} or a media response.')
        return response.status


def run(state):
    with rehearsal(state) as (app, db, address, _), loopback(address) as origin:
        port = urlsplit(origin).port
        fixtures = find_fixtures(db)
        owner, fileid = fixtures[VIDEO]
        peer, _ = fixtures[PHOTO]
        before = cache_snapshot(app, db, fileid)
        version = json.loads(docker('exec', '--user', 'www-data', app, 'php', 'occ',
                                    'status', '--output=json'))['versionstring']
        password = prepare_account(app, owner, version)
        authorization = base64.b64encode(f'{owner}:{password}'.encode()).decode()
        account = Credentials(owner, 'Basic ' + authorization)
        dav = CloneDAV(address)
        dav_path = dav.path('files', account, VIDEO)
        with dav.request('GET', dav_path, account, (200,), label='Read the unchanged synthetic video') as response:
            dav_etag = response.getheader('ETag', '')
            source = response.read(MAX_BYTES + 1)
        require(128 * 1024 <= len(source) <= MAX_BYTES and re.fullmatch(r'"[^"]+"', dav_etag),
                'The synthetic video lacked a strong WebDAV validator or was outside the bounded fixture size.')
        with sync_playwright() as api:
            browser = api.chromium.launch(args=['--no-proxy-server'])
            owner_page = mobile_page(browser, origin)
            authenticate(owner_page, owner, password)
            path = direct_path(owner_page, origin, fileid)
            owner_cookie = cookie_header(owner_page, origin)
            etag = interrupted_resume(port, path, owner_cookie, source)
            seeks = verify_seeks(port, path, owner_cookie, source, etag)
            stale = check_validators(port, path, owner_cookie, dav, dav_path, account, source, etag, dav_etag)
            peer_page = mobile_page(browser, origin)
            authenticate(peer_page, peer, prepare_account(app, peer, version))
            denied = {'other_account': access_status(port, path, cookie_header(peer_page, origin)),
                      'anonymous': access_status(port, path, '')}
            browser.close()
        require(cache_snapshot(app, db, fileid) == before, 'The preview cache changed during the range test.')

        result = {'fixture_bytes': len(source), 'interrupt_after_bytes': INTERRUPT_AT,
                  'resumed_bytes': len(source) - INTERRUPT_AT, 'reconstructed_sha256_match': True,
                  'parallel_ranges': seeks, 'past_eof_status': 416, 'webdav_matching_if_range_status': 206,
                  'stale_if_range_statuses': stale,
                  'private_range_denial_statuses': denied, 'preview_cache_unchanged': True}
        artifacts = Path(tempfile.mkdtemp(prefix='video-resume-', dir=state))
        (artifacts / 'result.json').write_text(json.dumps(result, indent=2) + '\n')
        print(json.dumps(result, indent=2))
        print(f'Private range-resume evidence: {artifacts}')


if __name__ == '__main__':
    try:
        require(len(sys.argv) == 2, 'Usage: memories_video_resume.py private-preview-state-directory')
        run(Path(sys.argv[1]))
    except SmokeError as error:
        sys.exit(str(error))
    except Exception as error:
        sys.exit(f'Video resume check failed with {type(error).__name__}.')

"""Verify parallel uploads on the isolated review server or private HTTPS."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
from urllib.parse import quote, unquote, urlsplit

from playwright.sync_api import expect, sync_playwright

from backup_timeline_live import verified_leaf_pin
from browser_smoke import BRIDGE, HOST, URL
from rename_focus_stage import REVIEW_URL, validate_review_target
from transfer_folder_resume import APP, ASSET, PAGE
from webdav_smoke import Credentials, require


def run(account_file, evidence, *, live=False):
    identity = Credentials.read(account_file)
    prefix = 'qa-parallel-live-' if live else 'qa-parallel-'
    require(re.fullmatch(prefix + r'[a-f0-9]{10}', identity.username),
            'Use a dedicated parallel upload QA account.')
    password = base64.b64decode(identity.authorization.split(' ', 1)[1]).decode().split(':', 1)[1]
    origin = URL if live else REVIEW_URL
    engine = 'chromium' if live else os.environ.get('CLOUD_TEST_BROWSER', 'chromium')
    require(engine in ('chromium', 'firefox', 'webkit'), 'Unexpected browser engine.')
    if live:
        options = {'args': ['--no-proxy-server', f'--host-resolver-rules=MAP {HOST} {BRIDGE[0]}:{BRIDGE[1]}',
                            f'--ignore-certificate-errors-spki-list={verified_leaf_pin()}']}
    else:
        validate_review_target()
        options = {'args': ['--no-proxy-server']} if engine == 'chromium' else {}
        if engine == 'webkit' and os.environ.get('CLOUD_TEST_WEBKIT_LAUNCHER'):
            options['executable_path'] = os.environ['CLOUD_TEST_WEBKIT_LAUNCHER']
    folder = 'Parallel review ' + secrets.token_hex(5)
    user = quote(identity.username, safe='')
    destination = '/remote.php/dav/files/' + user + '/' + quote(folder, safe='')
    upload_path = r'/remote.php/dav/uploads/' + re.escape(user) + r'/ee-cloud-[a-f0-9-]{36}'
    chunks = re.compile(upload_path + '/00001$')
    asset = (APP / 'js/queue.js').read_bytes()
    asset_path = ASSET + 'js/queue.js'
    payloads = [bytes([65 + index]) * (102400 + index) for index in range(4)]
    sources = ['photo.bin', 'photo.bin', 'notes.bin', 'video.bin']
    pending = []
    folder_attempts = []
    collisions = []
    hold = True

    def intercept(route):
        request = route.request
        path = urlsplit(request.url).path.removeprefix('/index.php')
        if not request.url.startswith(origin + '/') or request.method == 'DELETE':
            return route.abort()
        if live:
            if request.method == 'MKCOL':
                allowed = path == destination or re.fullmatch(upload_path, path)
            elif request.method in ('PUT', 'MOVE'):
                allowed = (re.fullmatch(upload_path + r'/(00001|\.file)', path)
                           and (request.header_value('destination') or '').startswith(origin + destination + '/'))
            else:
                allowed = request.method in ('GET', 'HEAD', 'PROPFIND') or (request.method == 'POST' and path == '/login')
            if not allowed:
                return route.abort()
        if not live and path == asset_path:
            return route.fulfill(body=asset, content_type='text/javascript')
        if path == destination and request.method == 'MKCOL':
            folder_attempts.append(path)
        if hold and request.method == 'PUT' and chunks.fullmatch(path):
            target = unquote(urlsplit(request.header_value('destination')).path).rsplit('/', 1)[-1]
            pending.append((target, route))
            return
        return route.continue_()

    with sync_playwright() as api:
        browser = getattr(api, engine).launch(**options)
        page = browser.new_page(viewport={'width': 390, 'height': 844}, service_workers='block')
        page.route('**/*', intercept)

        def record(response):
            if response.request.method == 'MOVE' and response.status == 412:
                collisions.append(response.status)

        page.on('response', record)
        page.goto(origin + '/login', wait_until='domcontentloaded')
        page.locator('input[name=user]:visible').fill(identity.username)
        page.locator('input[type=password]:visible').fill(password)
        page.locator('form:has(input[type=password]:visible) button[type=submit]').click()
        page.wait_for_url(lambda address: urlsplit(address).path.removeprefix('/index.php').startswith('/apps/'))
        with page.expect_response(lambda reply: urlsplit(reply.url).path == asset_path and reply.ok) as loaded:
            page.goto(origin + PAGE, wait_until='networkidle')
        require(hashlib.sha256(loaded.value.body()).digest() == hashlib.sha256(asset).digest(),
                'The browser did not load the expected upload queue source.')
        token = page.evaluate('window.OC?.requestToken || document.head.dataset.requesttoken')
        require(token, 'The test needs a browser session token.')
        page.locator('#ee-transfer-directory:enabled').fill(folder)
        for filename, contents in zip(sources, payloads):
            page.locator('#ee-transfer-files-input').set_input_files({
                'name': filename, 'mimeType': 'application/octet-stream', 'buffer': contents,
            })
        rows = page.locator('#ee-transfer-items [data-transfer-id]')
        expect(page.locator('[data-state=queued]')).to_have_count(4)

        def next_chunk(action, target):
            with page.expect_request(lambda req: req.method == 'PUT' and chunks.fullmatch(urlsplit(req.url).path)
                                     and unquote(urlsplit(req.header_value('destination')).path).endswith('/' + target)):
                action()

        def check_slots(active, queued):
            expect(page.locator('[data-state=uploading]')).to_have_count(active)
            expect(page.locator('[data-state=queued]')).to_have_count(queued)

        next_chunk(lambda: page.get_by_role('button', name='Start uploads', exact=True).click(), 'photo.bin')
        check_slots(2, 2)
        # The request event precedes route interception, so wait for both held routes.
        for _ in range(60):
            if len(pending) >= 2:
                break
            page.wait_for_timeout(100)
        require([target for target, _ in pending] == ['photo.bin', 'photo.bin'],
                'Both same-name uploads must reach WebDAV before a third upload starts.')
        require(len(folder_attempts) == 1, 'The two active uploads did not share folder creation.')
        page.screenshot(path=evidence / f'parallel-{engine}.png')

        next_chunk(lambda: rows.nth(0).get_by_role('button', name='Pause for photo.bin', exact=True).click(), 'notes.bin')
        expect(rows.nth(0)).to_have_attribute('data-state', 'paused')
        expect(rows.nth(1)).to_have_attribute('data-state', 'uploading')
        check_slots(2, 1)
        paused_id = rows.nth(0).get_attribute('data-transfer-id')
        sibling = next(route for target, route in pending[:2] if paused_id not in route.request.url)
        next_chunk(sibling.continue_, 'video.bin')
        expect(rows.nth(1)).to_have_attribute('data-state', 'done')
        check_slots(2, 0)
        hold = False
        for _, route in pending[2:]:
            route.continue_()
        expect(page.locator('[data-state=done]')).to_have_count(3)
        rows.nth(0).get_by_role('button', name='Resume for photo.bin', exact=True).click()
        expect(page.locator('[data-state=done]')).to_have_count(4, timeout=30_000)
        require(collisions == [412], 'The resumed upload did not exercise the guarded name conflict.')

        hashes = {}
        for index, filename in enumerate(['photo (2).bin', 'photo.bin', 'notes.bin', 'video.bin']):
            status, digest = page.evaluate('''async ({path, token}) => {
                const reply = await fetch(path, {cache: 'no-store', redirect: 'error', headers: {requesttoken: token}});
                const bytes = await crypto.subtle.digest('SHA-256', await reply.arrayBuffer());
                return [reply.status, [...new Uint8Array(bytes)].map(byte => byte.toString(16).padStart(2, '0')).join('')];
            }''', {'path': destination + '/' + quote(filename, safe=''), 'token': token})
            require(status == 200 and digest == hashlib.sha256(payloads[index]).hexdigest(),
                    'The completed upload differs from the selected file.')
            hashes[filename] = digest
        print(json.dumps({'browser': engine, 'version': browser.version, 'live': live, 'concurrency': 2, 'conflict': 412,
                          'candidate_sha256': hashlib.sha256(asset).hexdigest(), 'files': hashes}))
        browser.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('account', type=Path)
    parser.add_argument('evidence', type=Path)
    parser.add_argument('--live', action='store_true', help='Verify the deployed module through the private TLS bridge.')
    arguments = parser.parse_args()
    arguments.evidence.mkdir(parents=True, exist_ok=True, mode=0o700)
    run(arguments.account, arguments.evidence, live=arguments.live)

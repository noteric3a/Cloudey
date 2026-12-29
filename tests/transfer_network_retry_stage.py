"""Verify bounded browser reconnects on the isolated review site or private HTTPS."""

import argparse
import base64
from contextlib import suppress
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
from urllib.parse import quote, unquote, urlsplit

from playwright.sync_api import Error, expect, sync_playwright

from backup_timeline_live import verified_leaf_pin
from browser_smoke import BRIDGE, HOST, URL
from rename_focus_stage import REVIEW_URL, validate_review_target
from transfer_folder_resume import APP, ASSET, MAIN, PAGE, replace_markup
from webdav_smoke import Credentials, MIB, require


def run(account_file, evidence, *, live=False):
    identity = Credentials.read(account_file)
    prefix = 'qa-reconnect-live-' if live else 'qa-reconnect-'
    require(re.fullmatch(prefix + r'[a-f0-9]{10}', identity.username), 'Use the dedicated reconnect QA account.')
    password = base64.b64decode(identity.authorization.split(' ', 1)[1]).decode().split(':', 1)[1]
    if not live:
        validate_review_target()
    origin = URL if live else REVIEW_URL
    engine = 'chromium' if live else os.environ.get('CLOUD_TEST_BROWSER', 'chromium')
    require(engine in ('chromium', 'firefox', 'webkit'), 'Unexpected browser engine.')
    options = {'args': ['--no-proxy-server']} if engine == 'chromium' else {}
    if live:
        options['args'] += [f'--host-resolver-rules=MAP {HOST} {BRIDGE[0]}:{BRIDGE[1]}',
                            f'--ignore-certificate-errors-spki-list={verified_leaf_pin()}']
    if engine == 'webkit' and os.environ.get('CLOUD_TEST_WEBKIT_LAUNCHER'):
        options['executable_path'] = os.environ['CLOUD_TEST_WEBKIT_LAUNCHER']
    user = quote(identity.username, safe='')
    folder = 'Reconnect review ' + secrets.token_hex(5)
    destination = '/remote.php/dav/files/' + user + '/' + quote(folder, safe='')
    upload_root = r'/remote.php/dav/uploads/' + re.escape(user) + r'/ee-cloud-[a-f0-9-]{36}'
    chunk_path = re.compile(upload_root + r'/(\d{5})$')
    assets = {ASSET + path: (APP / path).read_bytes() for path in ('js/entry.mjs', 'js/queue.js')}
    template = MAIN.search((APP / 'templates/index.php').read_text())[0]
    workspace = evidence / folder.replace(' ', '-')
    workspace.mkdir(mode=0o700, parents=True)
    files = {}
    for name, contents in {
        'resumed.bin': b'R' * (16 * MIB) + b'the recovered second part',
        'paused.bin': b'P' * 2017,
        'retry.bin': b'T' * 3017,
    }.items():
        local = workspace / name
        local.write_bytes(contents)
        files[name] = (local, hashlib.sha256(contents).hexdigest())
    recorded = {name: [] for name in files}
    asset_hashes = {}
    held = []
    drop_name = None
    failed_head = False

    def route_request(route):
        nonlocal failed_head
        req = route.request
        path = urlsplit(req.url).path.removeprefix('/index.php')
        method = req.method
        target = req.header_value('destination') or ''
        owned_target = target.startswith(origin + destination + '/')
        chunk = chunk_path.fullmatch(path)
        if not req.url.startswith(origin + '/') or method == 'DELETE':
            return route.abort()
        if live:
            if method == 'PUT':
                allowed = chunk and owned_target
            elif method == 'MOVE':
                allowed = re.fullmatch(upload_root + r'/\.file', path) and owned_target
            elif method == 'MKCOL':
                allowed = path == destination or (re.fullmatch(upload_root, path) and owned_target)
            else:
                allowed = method in ('GET', 'HEAD', 'PROPFIND') or (method == 'POST' and path == '/login')
            if not allowed:
                return route.abort()
        if not live and path in assets:
            return route.fulfill(body=assets[path], content_type='text/javascript')
        if not live and path == PAGE and method == 'GET':
            response = route.fetch(max_redirects=0)
            if response.ok:
                return route.fulfill(response=response, body=replace_markup(response.text(), template))
            return route.fulfill(response=response)
        if method == 'HEAD' and path == destination + '/retry.bin' and not failed_head:
            failed_head = True
            return route.abort('connectionreset')
        if method == 'PUT' and chunk and owned_target:
            name = unquote(urlsplit(target).path.rsplit('/', 1)[-1])
            require(name in files, 'The staged write must address a generated fixture.')
            number = int(chunk[1])
            recorded[name].append(number)
            if name == drop_name and number == (2 if name == 'resumed.bin' else 1):
                held.append(route)
                return
        return route.continue_()

    with sync_playwright() as api:
        browser = getattr(api, engine).launch(**options)
        context = browser.new_context(viewport={'width': 390, 'height': 844}, service_workers='block')
        page = context.new_page()
        page.route('**/*', route_request)

        def record_asset(reply):
            path = urlsplit(reply.url).path
            if path in assets and reply.ok:
                asset_hashes[path] = hashlib.sha256(reply.body()).hexdigest()

        page.on('response', record_asset)
        page.goto(origin + '/login', wait_until='domcontentloaded')
        page.locator('input[name=user]:visible').fill(identity.username)
        page.locator('input[type=password]:visible').fill(password)
        page.locator('form:has(input[type=password]:visible) button[type=submit]').click()
        page.wait_for_url(lambda url: urlsplit(url).path.removeprefix('/index.php').startswith('/apps/'))
        page.goto(origin + PAGE, wait_until='networkidle')
        require(asset_hashes == {path: hashlib.sha256(data).hexdigest() for path, data in assets.items()},
                'The browser did not receive the expected queue and display modules.')
        page.locator('#ee-transfer-directory:enabled').fill(folder)
        start = page.get_by_role('button', name='Start uploads', exact=True)

        def add(name):
            page.locator('#ee-transfer-files-input').set_input_files(str(files[name][0]))
            row = page.locator('[data-transfer-id]').filter(has=page.get_by_role('heading', name=name, exact=True))
            try:
                expect(row).to_have_attribute('data-state', 'queued', timeout=5000)
            except AssertionError:
                issue = page.locator('#ee-transfer-error').text_content() or 'No queue error was shown.'
                raise AssertionError(f'The generated file did not queue. {issue}') from None
            return row

        def disconnect(name):
            nonlocal drop_name
            row = add(name)
            drop_name = name
            start.click()
            for _ in range(150):
                if held:
                    break
                page.wait_for_timeout(100)
            require(len(held) == 1, 'The browser did not reach the intended interrupted chunk.')
            context.set_offline(True)
            drop_name = None
            with suppress(Error):
                held.pop().abort('internetdisconnected')
            expect(row).to_have_attribute('data-state', 'waiting-network', timeout=15_000)
            return row

        resumed = disconnect('resumed.bin')
        resumed.get_by_text('Waiting to reconnect', exact=True).screenshot(path=workspace / 'waiting.png')
        require(recorded['resumed.bin'] == [1, 2], 'The first chunk was not confirmed before the interruption.')
        context.set_offline(False)
        try:
            expect(resumed).to_have_attribute('data-state', 'done', timeout=40_000)
        except AssertionError:
            online = page.evaluate('navigator.onLine')
            raise AssertionError(f'Reconnection did not finish. Browser online hint: {online}. '
                                 f'Attempted chunks: {recorded["resumed.bin"]}.') from None
        require(recorded['resumed.bin'] == [1, 2, 2], 'Reconnect sent previously confirmed chunk bytes again.')

        paused = disconnect('paused.bin')
        paused.get_by_role('button', name='Pause for paused.bin').click()
        context.set_offline(False)
        expect(paused).to_have_attribute('data-state', 'paused')
        page.wait_for_timeout(2400)
        require(recorded['paused.bin'] == [1], 'Reconnecting restarted an explicitly paused upload.')
        paused.get_by_role('button', name='Resume for paused.bin').click()
        expect(paused).to_have_attribute('data-state', 'done', timeout=30_000)

        retry = add('retry.bin')
        start.click()
        expect(retry).to_have_attribute('data-state', 'waiting-network')
        expect(retry).to_have_attribute('data-state', 'done', timeout=30_000)
        require(failed_head and recorded['retry.bin'] == [1], 'Timed retry duplicated a chunk or missed the transport fault.')

        for name, (_, wanted) in files.items():
            status, digest = page.evaluate('''async path => {
                const response = await fetch(path, {cache: 'no-store', redirect: 'error'});
                const bytes = await crypto.subtle.digest('SHA-256', await response.arrayBuffer());
                return [response.status, [...new Uint8Array(bytes)].map(n => n.toString(16).padStart(2, '0')).join('')];
            }''', destination + '/' + quote(name, safe=''))
            require(status == 200 and digest == wanted, 'The reconnected upload did not match the original.')
        print(json.dumps({'browser': engine, 'version': browser.version, 'live': live, 'confirmed_chunk_reused': True,
                          'explicit_pause_preserved': True, 'timed_retry_verified': True, 'files': len(files),
                          'asset_sha256': asset_hashes}))
        browser.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('account', type=Path)
    parser.add_argument('evidence', type=Path)
    parser.add_argument('--live', action='store_true', help='Use the private TLS bridge and deployed modules.')
    options = parser.parse_args()
    run(options.account, options.evidence, live=options.live)

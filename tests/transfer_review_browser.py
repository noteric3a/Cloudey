#!/usr/bin/env python3
"""Exercise duplicate detection, folder selection and guarded collision recovery on loopback."""
import base64
import hashlib
import http.client
import json
import os
from pathlib import Path
import secrets
import sys
from urllib.parse import quote, urlsplit

from playwright.sync_api import sync_playwright


HOST, PORT = '127.0.0.1', 18883
URL = f'http://{HOST}:{PORT}'


class Dav:
    def __init__(self, credentials):
        self.username = credentials['username']
        assert self.username in ('qa-review-a', 'qa-review-b')
        token = base64.b64encode(f"{self.username}:{credentials['password']}".encode()).decode()
        self.headers = {'Authorization': 'Basic ' + token}

    def send(self, method, path, expected, data=None, headers=None):
        link = http.client.HTTPConnection(HOST, PORT, timeout=20)
        path = '/remote.php/dav/files/' + self.username + '/' + quote(path)
        try:
            link.request(method, path, body=data, headers={**self.headers, **(headers or {})})
            with link.getresponse() as response:
                assert response.status == expected, f'{method} expected {expected}, got {response.status}'
                return response.read()
        finally:
            link.close()


def run(first, second, artifacts):
    owner, other = Dav(first), Dav(second)
    assert owner.username != other.username
    marker = secrets.token_hex(5)
    existing, rival, output = 'Proof A ' + marker, 'Proof B ' + marker, 'Queue ' + marker
    artifacts.mkdir(mode=0o700, exist_ok=True)
    work = artifacts / ('transfer-review-' + marker)
    work.mkdir(mode=0o700)

    # The same-length decoy matches the prefix and first 32 MiB range.
    original = hashlib.shake_256(marker.encode()).digest(33 * 1024**2 + 71)
    difference = len(original) - 256 * 1024
    decoy = original[:difference] + bytes([original[difference] ^ 1]) + original[difference + 1:]
    selected = work / 'selected.bin'
    selected.write_bytes(original)
    owner.send('MKCOL', existing, 201)
    other.send('MKCOL', rival, 201)
    other.send('PUT', rival + '/other-account.bin', 201, original)
    owner.send('PUT', existing + '/same-length.bin', 201, decoy)

    with sync_playwright() as api:
        name = os.environ.get('CLOUD_TEST_BROWSER', 'chromium')
        assert name in ('chromium', 'firefox', 'webkit'), 'Browser test configuration'
        options = {'args': ['--no-proxy-server']} if name == 'chromium' else {}
        if name == 'webkit' and os.environ.get('CLOUD_TEST_WEBKIT_LAUNCHER'):
            options['executable_path'] = os.environ['CLOUD_TEST_WEBKIT_LAUNCHER']
        browser = getattr(api, name).launch(**options)
        print(f'Testing with {name} {browser.version}.', flush=True)
        page = browser.new_page(viewport={'width': 1100, 'height': 800})
        page.route('**/*', lambda route: route.continue_() if route.request.url.startswith(URL + '/') else route.abort())
        page.goto(URL + '/login')
        page.locator('input[name=user]').fill(first['username'])
        page.locator('input[type=password]').fill(first['password'])
        page.locator('form:has(input[type=password]) button[type=submit]').click()
        page.wait_for_url(lambda address: urlsplit(address).path.startswith('/apps/'))
        page.goto(URL + '/apps/ee_cloud_transfers/')
        page.locator('#ee-transfer-directory:enabled').fill(output)
        with page.expect_file_chooser() as chooser:
            page.get_by_role('button', name='Choose files', exact=True).click()
        chooser.value.set_files(str(selected))
        row = page.locator('[data-transfer-id]').filter(has=page.get_by_role('heading', name=selected.name))
        row.get_by_role('button', name='Check duplicates for ' + selected.name).click()
        row.get_by_text('No identical file found in My files.', exact=True).wait_for()
        assert row.locator('[data-part=duplicate-link]').is_hidden()
        print('Rejected a same-size file differing after 32 MiB and hid the other account’s exact match.', flush=True)

        owner.send('PUT', existing + '/different-name.bin', 201, original)
        row.get_by_role('button', name='Check duplicates for ' + selected.name).click()
        match = row.get_by_role('link', name=existing + '/different-name.bin', exact=True)
        match.wait_for()
        assert match.get_attribute('href').rsplit('/', 1)[-1].isdigit()
        page.screenshot(path=str(work / 'confirmed-duplicate.png'))
        row.get_by_role('button', name='Cancel for ' + selected.name).click()
        page.get_by_text('Cancelled', exact=True).wait_for()
        owner.send('HEAD', output, 404)
        assert hashlib.sha256(owner.send('GET', existing + '/different-name.bin', 200)).digest() == hashlib.sha256(original).digest()
        print('Found the same bytes in a different folder, offered a file link, and skipped the queued copy.', flush=True)

        folder = work / ('Folder ' + marker)
        (folder / 'nested').mkdir(parents=True, mode=0o700)
        incoming = original[:17 * 1024**2 + 31]
        (folder / 'race.bin').write_bytes(incoming)
        (folder / 'nested' / 'deep.txt').write_bytes(b'Nested folder fixture\n')
        long_name = 'é' * 123 + '.txt'
        long_content = b'Local file with a long Unicode name.\n'
        (folder / long_name).write_bytes(long_content)
        competing = b'Another client chose this destination while the browser was uploading.\n'
        remote_folder = output + '/' + folder.name
        owner.send('MKCOL', output, 201)
        owner.send('MKCOL', remote_folder, 201)
        owner.send('PUT', remote_folder + '/' + long_name, 201, competing)
        race_target = remote_folder + '/race.bin'
        inserted, moves, put_paths = False, [], []

        def observe(response):
            request = response.request
            if '/dav/uploads/' not in request.url:
                return
            if request.method == 'PUT':
                put_paths.append(urlsplit(request.url).path)
            elif request.method == 'MOVE':
                moves.append(response.status)

        def concurrent_write(route):
            nonlocal inserted
            request = route.request
            destination = request.headers.get('destination', '')
            if request.method == 'MOVE' and '/dav/uploads/' in request.url and destination.endswith('/race.bin') and not inserted:
                owner.send('PUT', race_target, 201, competing, {'If-None-Match': '*'})
                inserted = True
                route.fulfill(status=423)
                return
            route.continue_()

        page.on('response', observe)
        page.route(URL + '/**', concurrent_write)
        with page.expect_file_chooser() as chooser:
            page.get_by_role('button', name='Choose a folder', exact=True).click()
        chooser.value.set_files(str(folder))
        page.locator('#ee-transfer-start:enabled').click()
        active_rows = page.locator('[data-transfer-id][data-state=done]')
        active_rows.nth(2).wait_for(timeout=60000)
        assert inserted and moves.count(423) == 1 and moves.count(412) == 1 and moves.count(201) == 3, 'Expected a transient lock, guarded conflict and three completions'
        assert len(put_paths) == 4 and len(set(put_paths)) == 4, 'A confirmed chunk was sent again'
        assert owner.send('GET', race_target, 200) == competing
        alternative = remote_folder + '/race (2).bin'
        assert hashlib.sha256(owner.send('GET', alternative, 200)).digest() == hashlib.sha256(incoming).digest()
        assert owner.send('GET', remote_folder + '/nested/deep.txt', 200) == b'Nested folder fixture\n'
        assert owner.send('GET', remote_folder + '/' + long_name, 200) == competing
        assert owner.send('GET', remote_folder + '/' + 'é' * 121 + ' (2).txt', 200) == long_content
        page.set_viewport_size({'width': 390, 'height': 820})
        page.emulate_media(color_scheme='dark', reduced_motion='reduce')
        assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
        page.screenshot(path=str(work / 'folder-at-390.png'))
        print('Recovered from a simulated lock and real concurrent 412, preserving the winner and the long-name collision without resending blocks.', flush=True)
        browser.close()


if __name__ == '__main__':
    if len(sys.argv) != 4:
        raise SystemExit('Usage: transfer_review_browser.py first-account.json second-account.json evidence-folder')
    try:
        accounts = [json.loads(Path(path).read_text()) for path in sys.argv[1:3]]
        run(*accounts, Path(sys.argv[3]))
    except AssertionError as error:
        print(f'Transfer review assertion failed. {error}', file=sys.stderr)
        raise SystemExit(1)
    except Exception as error:
        print(f'Transfer review stopped ({type(error).__name__}).', file=sys.stderr)
        raise SystemExit(1)

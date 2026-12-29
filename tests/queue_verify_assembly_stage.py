"""Verify completed upload contents after losing the final response on loopback."""

import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sys
import traceback
from urllib.parse import quote, urlsplit

from playwright.sync_api import expect, sync_playwright

from folder_picker_stage import ORIGIN, StageDav
from webdav_smoke import Credentials


CHUNK = 16 * 1024**2
TRANSFERS = ORIGIN + '/apps/ee_cloud_transfers/'


def set_digest_ack(page, scope, transfer_id, accepted):
    return page.evaluate('''({scope, transferId, accepted}) => new Promise((resolve, reject) => {
        const request = indexedDB.open('ee-clouddrive-uploads');
        request.onerror = () => reject(request.error);
        request.onsuccess = () => {
            const db = request.result;
            const tx = db.transaction('chunks', 'readwrite');
            tx.oncomplete = () => { db.close(); resolve(); };
            tx.onerror = tx.onabort = () => { db.close(); reject(tx.error); };
            const store = tx.objectStore('chunks');
            const read = store.get([scope, transferId, 1]);
            read.onsuccess = () => {
                if (!read.result) { tx.abort(); return; }
                store.put({...read.result, accepted});
            };
        };
    })''', {'scope': scope, 'transferId': transfer_id, 'accepted': accepted})


def run(account_file, evidence):
    identity = Credentials.read(account_file)
    assert re.fullmatch(r'qa-verify-[a-f0-9]{10}', identity.username), 'Use the isolated verifier account'
    account = json.loads(account_file.read_text())
    marker = secrets.token_hex(5)
    work = evidence / ('verify-assembly-' + marker)
    work.mkdir(parents=True, mode=0o700)
    folder = 'QA verification ' + marker
    user = quote(identity.username, safe='')
    target = ORIGIN + '/remote.php/dav/files/' + user + '/' + quote(folder, safe='') + '/'
    scope = ORIGIN + '/remote.php/dav/' + user
    dav = StageDav()
    guard = '/remote.php/dav/uploads/' + user + '/qa-verify-guard-' + marker
    dav.send('PROPFIND', guard, identity, (404,), label='Find the absent guard probe target')
    with dav.request('DELETE', guard, identity, (403,), label='Check the isolated DELETE block') as response:
        assert response.getheader('X-CloudDrive-QA-Delete') == 'blocked'

    fixture = work / 'lost-move.bin'
    with fixture.open('xb') as output:
        output.write(marker.encode())
        output.seek(4 * CHUNK + 63)
        output.write(b'Original tail\n')
    with fixture.open('rb') as source:
        wanted = hashlib.file_digest(source, 'sha256').hexdigest()

    final_requests, verification_requests, review_writes = [], [], []
    reviewing = False
    simulate_stale_version = False
    competing = b'A different file of the same size.'
    local = b'E' * len(competing)
    assert len(competing) == len(local) and competing != local

    def intercept(route):
        request = route.request
        if not request.url.startswith(ORIGIN + '/'):
            return route.abort()
        if request.method in ('PUT', 'MOVE', 'MKCOL', 'DELETE') and reviewing:
            review_writes.append(request.method)
            return route.abort()
        if request.method == 'DELETE':
            return route.abort()
        if request.method == 'POST' and urlsplit(request.url).path.endswith('/apps/ee_cloud_transfers/uploads/verify'):
            payload = request.post_data_json
            if simulate_stale_version and payload['offset'] > 0:
                response = route.fetch(post_data={**payload, 'fileId': '9999999999999'}, max_redirects=0)
            else:
                response = route.fetch(max_redirects=0)
            verification_requests.append((payload['offset'], response.status))
            return route.fulfill(response=response)
        if request.method == 'MOVE' and request.header_value('destination') == target + 'same-size.bin':
            # A competing writer creates only its own fresh fixture at this path.
            dav.send('PUT', urlsplit(target + 'same-size.bin').path, identity, (201,), body=competing,
                     headers={'If-None-Match': '*'}, label='Create the separate conflicting fixture')
            final_requests.append(('MOVE-conflict', 503))
            return route.fulfill(status=503)
        if ((request.method == 'MOVE' and request.header_value('destination') == target + fixture.name)
                or (request.method == 'PUT' and request.url == target + 'empty.txt')):
            response = route.fetch(max_redirects=0)
            final_requests.append((request.method, response.status))
            return route.fulfill(status=502)
        return route.continue_()

    with sync_playwright() as api:
        engine = os.environ.get('CLOUD_TEST_BROWSER', 'chromium')
        assert engine in ('chromium', 'firefox', 'webkit'), 'Browser test configuration'
        options = {'args': ['--no-proxy-server']} if engine == 'chromium' else {}
        if engine == 'webkit' and os.environ.get('CLOUD_TEST_WEBKIT_LAUNCHER'):
            options['executable_path'] = os.environ['CLOUD_TEST_WEBKIT_LAUNCHER']
        browser = getattr(api, engine).launch(**options)
        page = browser.new_page(viewport={'width': 390, 'height': 844})
        page.route('**/*', intercept)
        page.goto(ORIGIN + '/login')
        page.locator('input[name=user]:visible').fill(identity.username)
        page.locator('input[type=password]:visible').fill(account['password'])
        page.locator('form:has(input[type=password]:visible) button[type=submit]').click()
        page.wait_for_url(lambda address: urlsplit(address).path.startswith('/apps/'))
        page.goto(TRANSFERS)

        def queue_file(name, payload):
            page.locator('#ee-transfer-directory:enabled').fill(folder)
            with page.expect_file_chooser() as chooser:
                page.get_by_role('button', name='Choose files', exact=True).click()
            chooser.value.set_files(payload)
            card = page.locator('[data-transfer-id]').filter(has=page.get_by_role('heading', name=name, exact=True))
            page.get_by_role('button', name='Start uploads', exact=True).click()
            expect(card).to_have_attribute('data-state', 'needs-review', timeout=60000)
            return card

        def verify_file(card, name):
            card.get_by_role('button', name='Verify upload for ' + name, exact=True).click()

        large = queue_file(fixture.name, str(fixture))
        assert final_requests == [('MOVE', 201)]
        transfer_id = large.get_attribute('data-transfer-id')
        page.reload()
        expect(large).to_have_attribute('data-state', 'needs-review')
        reviewing = True

        set_digest_ack(page, scope, transfer_id, False)
        verify_file(large, fixture.name)
        expect(large.locator('[data-part=error]')).to_contain_text('missing upload checksums')
        assert not verification_requests
        set_digest_ack(page, scope, transfer_id, True)

        page.evaluate('''() => {
            const original = window.fetch;
            window.fetch = (url, options) => {
                if (!url.endsWith('/apps/ee_cloud_transfers/uploads/verify')) return original(url, options);
                window.fetch = original;
                return new Promise((resolve, reject) => {
                    options.signal.addEventListener('abort', () => reject(options.signal.reason), {once: true});
                    document.documentElement.dataset.qaVerifyWaiting = 'true';
                });
            };
        }''')
        verify_file(large, fixture.name)
        expect(page.locator('html')).to_have_attribute('data-qa-verify-waiting', 'true')
        large.get_by_role('button', name='Stop verification for ' + fixture.name, exact=True).click()
        expect(large.locator('[data-part=error]')).to_contain_text('Verification stopped')
        assert not verification_requests

        simulate_stale_version = True
        verify_file(large, fixture.name)
        expect(large.locator('[data-part=error]')).to_contain_text('destination changed')
        assert verification_requests == [(0, 200), (4 * CHUNK, 409)]
        simulate_stale_version = False

        verify_file(large, fixture.name)
        expect(large).to_have_attribute('data-state', 'verified', timeout=40000)
        assert verification_requests[-2:] == [(0, 200), (4 * CHUNK, 200)]
        dav.checksum(urlsplit(target + fixture.name).path, identity, fixture.stat().st_size, wanted)
        page.screenshot(path=work / 'verified-after-move.png')
        page.reload()
        expect(large).to_have_attribute('data-state', 'verified')

        reviewing = False
        empty = queue_file('empty.txt', {'name': 'empty.txt', 'mimeType': 'text/plain', 'buffer': b''})
        assert final_requests[-1] == ('PUT', 201)
        reviewing = True
        verify_file(empty, 'empty.txt')
        expect(empty).to_have_attribute('data-state', 'verified')
        dav.checksum(urlsplit(target + 'empty.txt').path, identity, 0, hashlib.sha256(b'').hexdigest())

        reviewing = False
        conflict = queue_file('same-size.bin', {'name': 'same-size.bin', 'mimeType': 'application/octet-stream', 'buffer': local})
        assert final_requests[-1] == ('MOVE-conflict', 503)
        reviewing = True
        verify_file(conflict, 'same-size.bin')
        expect(conflict.locator('[data-part=error]')).to_contain_text('different contents')
        expect(conflict).to_have_attribute('data-state', 'needs-review')
        dav.checksum(urlsplit(target + 'same-size.bin').path, identity, len(competing), hashlib.sha256(competing).hexdigest())
        assert not review_writes, 'Verification must not modify any file or upload collection'
        page.unroute_all(behavior='ignoreErrors')
        browser.close()
    print(f'{engine}: verified a stored upload after a lost MOVE response and an empty file after a lost PUT response.')
    print('Incomplete journal evidence, a stale file ID and a same-size mismatch all stayed in review.')
    print(f'The {fixture.stat().st_size:,}-byte file matched SHA-256. Private evidence is retained in {work}.')


if __name__ == '__main__':
    if len(sys.argv) != 3:
        raise SystemExit('Usage: queue_verify_assembly_stage.py stage-qa-account.json private-evidence-directory')
    try:
        run(Path(sys.argv[1]), Path(sys.argv[2]))
    except Exception as error:
        line = next((frame.lineno for frame in reversed(traceback.extract_tb(error.__traceback__))
                     if frame.filename == __file__), 0)
        print(f'Assembly verification failed on line {line} ({type(error).__name__}).', file=sys.stderr)
        raise SystemExit(1)

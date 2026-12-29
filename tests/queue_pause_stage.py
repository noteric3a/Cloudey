"""Use the visible Pause and Resume controls during a loopback staging upload."""

import hashlib
import json
from pathlib import Path
import re
import secrets
import sys
from urllib.parse import quote, urlsplit
from xml.etree import ElementTree

from playwright.sync_api import expect, sync_playwright

from webdav_smoke import Credentials, DAV


ORIGIN = 'http://127.0.0.1:18880'
CHUNK = 16 * 1024**2


def run(account_path):
    access = Credentials.read(account_path)
    assert re.fullmatch(r'qa-pause-[a-zA-Z0-9-]+', access.username), 'Use a dedicated staging QA account'
    account = json.loads(account_path.read_text())
    nonce = secrets.token_hex(6)
    folder = 'QA pause ' + nonce
    evidence = Path('artifacts') / ('queue-pause-' + nonce)
    evidence.mkdir(mode=0o700, parents=True)
    fixture = evidence / 'pause-test.bin'
    content = hashlib.shake_256(nonce.encode()).digest(2 * CHUNK + 4 * 1024**2 + 257)
    wanted = hashlib.sha256(content).hexdigest()
    with fixture.open('xb') as output:
        output.write(content)

    username = quote(access.username, safe='')
    uploads = '/remote.php/dav/uploads/' + username + '/'
    destination = ORIGIN + '/remote.php/dav/files/' + username + '/' + quote(folder, safe='') + '/' + fixture.name
    started, accepted, delete_requests = [], [], []
    resumed = False

    def chunk_number(request):
        path = urlsplit(request.url).path
        if request.method == 'PUT' and path.startswith(uploads):
            match = re.fullmatch(r'[^/]+/(\d{5})', path[len(uploads):])
            if match:
                return int(match[1])
        return None

    with sync_playwright() as sdk:
        browser = sdk.chromium.launch(args=['--no-proxy-server'])
        page = browser.new_page(viewport={'width': 1120, 'height': 800})
        page.set_default_timeout(15000)

        def intercept(route):
            request = route.request
            if not request.url.startswith(ORIGIN + '/'):
                return route.abort()
            if request.method == 'DELETE':
                delete_requests.append(request.method)
                return route.abort()
            number = chunk_number(request)
            if number is not None:
                started.append(number)
                if number == 3 and not resumed:
                    # Hold this request to model a slow network. The Pause
                    # control must abort it without the test injecting an error.
                    return None
            return route.continue_()

        def confirm(response):
            number = chunk_number(response.request)
            if number is not None and response.status in (201, 204):
                accepted.append(number)

        page.route('**/*', intercept)
        page.on('response', confirm)
        page.goto(ORIGIN + '/login')
        page.locator('input[name=user]:visible').fill(access.username)
        page.locator('input[type=password]:visible').fill(account['password'])
        page.locator('form:has(input[type=password]:visible) button[type=submit]').click()
        page.wait_for_url(lambda url: urlsplit(url).path.startswith('/apps/'))
        page.goto(ORIGIN + '/apps/ee_cloud_transfers/')
        page.locator('#ee-transfer-directory:enabled').fill(folder)
        page.set_input_files('#ee-transfer-files-input', str(fixture))
        card = page.locator('#ee-transfer-items [data-transfer-id]')
        with page.expect_request(lambda request: chunk_number(request) == 3) as pending:
            page.locator('#ee-transfer-start:enabled').click()
        interrupted = pending.value
        expect(card).to_have_attribute('data-state', 'uploading')
        assert accepted == [1, 2], f'Confirmed before Pause: {accepted}'
        with page.expect_event('requestfailed', predicate=lambda request: request == interrupted):
            card.get_by_role('button', name='Pause for ' + fixture.name, exact=True).click()
        expect(card).to_have_attribute('data-state', 'paused')
        expect(card.locator('[data-part=state]')).to_have_text('Paused')
        expect(card.locator('[data-part=details]')).to_have_text('32 MiB of 36 MiB')
        progress = card.get_by_role('progressbar').evaluate('(bar) => bar.value')
        assert abs(progress - 2 * CHUNK / len(content)) < 1e-8, f'Paused progress value: {progress}'
        assert started == [1, 2, 3], f'Unexpected chunk request before Resume: {started}'

        collection = interrupted.url.rsplit('/', 1)[0]
        token = interrupted.header_value('requesttoken')
        assert token, 'Expected a browser request token on the upload'
        headers = {'requesttoken': token}
        props = f'<d:propfind xmlns:d="{DAV[1:-1]}"><d:prop><d:getcontentlength/></d:prop></d:propfind>'
        listing = page.request.fetch(collection, method='PROPFIND', data=props, max_redirects=0,
                                     headers={**headers, 'Depth': '1', 'Content-Type': 'application/xml'})
        assert listing.status == 207, f'Paused collection listing returned {listing.status}'
        chunk_resources = {}
        for response in ElementTree.fromstring(listing.body()).findall(DAV + 'response'):
            tail = response.findtext(DAV + 'href', '').rstrip('/').rsplit('/', 1)[-1]
            if re.fullmatch(r'\d{5}', tail):
                chunk_resources[int(tail)] = int(response.findtext('.//' + DAV + 'getcontentlength'))
        assert chunk_resources == {1: CHUNK, 2: CHUNK}, chunk_resources
        assert page.request.get(destination, headers=headers, max_redirects=0).status == 404
        page.screenshot(path=evidence / 'paused.png')

        resumed = True
        card.get_by_role('button', name='Resume for ' + fixture.name, exact=True).click()
        expect(card).to_have_attribute('data-state', 'done', timeout=45000)
        assert started == [1, 2, 3, 3] and accepted == [1, 2, 3], (started, accepted)
        download = page.request.get(destination, headers=headers, max_redirects=0)
        assert download.status == 200, f'Completed file returned {download.status}'
        assert len(download.body()) == len(content) and hashlib.sha256(download.body()).hexdigest() == wanted
        assert not delete_requests, 'Unexpected DELETE request during Pause and Resume'
        page.screenshot(path=evidence / 'resumed.png')
        browser.close()
    print(f'Pause preserved two confirmed chunks. Resume sent only chunk 3. {len(content):,} bytes match SHA-256 {wanted}.')
    print(f'Synthetic upload and evidence retained at {evidence}.')


if __name__ == '__main__':
    if len(sys.argv) != 2:
        raise SystemExit('Usage: queue_pause_stage.py staging-qa-pause-account.json')
    run(Path(sys.argv[1]))

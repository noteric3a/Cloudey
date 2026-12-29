"""Restart Chromium during a 110 GB upload and verify the live bytes over TLS."""
import hashlib
import json
import math
from pathlib import Path
import re
import secrets
import sys
from urllib.parse import unquote, urlsplit

from playwright.sync_api import sync_playwright

from browser_smoke import BRIDGE, CA, HOST, URL, verify_peer
from webdav_smoke import Credentials, NC, WebDav


SIZE = 110_058_634_491
CHUNK = 16 * 1024**2
BREAK_BEFORE = 33
USER = 'cloud-qa-a'


def fixture(path, nonce):
    with path.open('xb') as output:
        output.truncate(SIZE)
        for offset in range(0, SIZE, 64 * 1024**2):
            output.seek(offset)
            output.write(hashlib.sha256(f'{nonce}:{offset}'.encode()).digest())
        output.seek(SIZE - 32)
        output.write(hashlib.sha256(nonce.encode()).digest())


def browser_transfer(sdk, profile, account, source, folder, reuse):
    def open_browser():
        return sdk.chromium.launch_persistent_context(
            profile, headless=True, ignore_https_errors=True,
            args=['--no-proxy-server', f'--host-resolver-rules=MAP {HOST} 127.0.0.1:{BRIDGE[1]}, MAP * ~NOTFOUND'],
        )

    sent = set()

    def chunk_number(request):
        if request.method == 'PUT' and '/dav/uploads/' in request.url:
            match = re.search(r'/(\d{5})$', urlsplit(request.url).path)
            if match:
                return int(match[1])
        return None

    def route_request(route):
        req = route.request
        if not req.url.startswith(URL + '/'):
            return route.abort()
        number = chunk_number(req)
        if number == BREAK_BEFORE:
            return route.abort('internetdisconnected')
        if number is not None:
            sent.add(number)
        return route.continue_()

    def accept_chunk(response):
        number = chunk_number(response.request)
        if number is not None and response.status in (201, 204):
            sent.add(number)
            if number % 256 == 0:
                print(f'Confirmed chunk {number:,} of {math.ceil(SIZE / CHUNK):,}', flush=True)

    def open_queue(context, interrupt):
        if interrupt:
            context.route('**/*', route_request)
        page = context.pages[0]
        if not interrupt:
            page.on('response', accept_chunk)
        page.goto(URL + '/login')
        username = page.locator('input[name=user]:visible')
        if username.count():
            username.fill(account['username'])
            page.locator('input[type=password]:visible').fill(account['password'])
            page.locator('form:has(input[type=password]:visible) button[type=submit]').click()
            page.wait_for_url(lambda address: urlsplit(address).path.startswith('/apps/'))
        page.goto(URL + '/apps/ee_cloud_transfers/')
        return page

    if not reuse:
        first = open_browser()
        try:
            page = open_queue(first, interrupt=True)
            page.locator('#ee-transfer-directory:enabled').fill(folder)
            page.set_input_files('#ee-transfer-files-input', str(source))
            page.locator('#ee-transfer-start:enabled').click()
            page.locator('#ee-transfer-items [data-state=error]').wait_for(timeout=180000)
            assert sent == set(range(1, BREAK_BEFORE)), 'Interrupted chunks'
            print(f'Browser closed after {len(sent)} chunks ({len(sent) * CHUNK:,} bytes).', flush=True)
        finally:
            first.close()

    sent.clear()
    second = open_browser()
    try:
        page = open_queue(second, interrupt=False)
        with page.expect_file_chooser() as picker:
            page.locator('#ee-transfer-items [data-action=attach]:visible').click()
        picker.value.set_files(str(source))
        page.locator('#ee-transfer-start:enabled').click()
        result = page.locator('#ee-transfer-items :is([data-state=done],[data-state=error],[data-state=needs-review])')
        result.wait_for(timeout=3600000)
        state = result.get_attribute('data-state')
        assert state == 'done', f'Browser finished with {state}'
        expected_first = min(sent) if reuse else BREAK_BEFORE
        assert expected_first >= BREAK_BEFORE and sent == set(range(expected_first, math.ceil(SIZE / CHUNK) + 1)), 'Only missing chunks resent'
        print(f'Chromium reused {expected_first - 1:,} confirmed chunks after restart.', flush=True)
    finally:
        second.close()


def trash_fixture(dav, owner, folder, filename):
    location = folder + '/' + filename
    path = dav.path('files', owner, folder, filename)
    trash = dav.path('trashbin', owner, 'trash')

    def trash_path(original, allow_missing=False):
        choices = [item for item, fields in dav.lookup(trash, owner).items()
                   if (fields.get(NC + 'trashbin-original-location') or '').strip('/') == original]
        if allow_missing and not choices:
            return None
        assert len(choices) == 1 and unquote(choices[0].rstrip('/').rsplit('/', 1)[0]) == unquote(trash)
        return choices[0]

    dav.send('DELETE', path, owner, (204,))
    trashed = trash_path(location)
    target = dav.path('trashbin', owner, 'restore', unquote(trashed.rsplit('/', 1)[1]))
    dav.send('MOVE', trashed, owner, (201, 204), headers={'Destination': dav.url(target)})
    with dav.request('HEAD', path, owner, (200,)) as restored:
        assert int(restored.getheader('Content-Length')) == SIZE, 'Trash restored length'
    dav.send('DELETE', path, owner, (204,))
    dav.send('DELETE', trash_path(location), owner, (204,))
    folder_path = dav.path('files', owner, folder)
    records = dav.lookup(folder_path, owner)
    assert all(unquote(child).rstrip('/') == unquote(folder_path) for child in records)
    dav.send('DELETE', folder_path, owner, (204,))
    empty_folder = trash_path(folder, allow_missing=True)
    if empty_folder is not None:
        dav.send('DELETE', empty_folder, owner, (204,))
    print('Restored from Trash, verified length and removed only the generated remote fixture.', flush=True)


def verify(account_path, interrupted_run):
    owner = Credentials.read(account_path)
    account = json.loads(account_path.read_text())
    assert owner.username == USER == account['username']
    verify_peer()
    nonce = interrupted_run or secrets.token_hex(8)
    assert re.fullmatch(r'[0-9a-f]{16}', nonce), 'Generated fixture ID'
    folder = 'QA browser recovery ' + nonce
    temp = account_path.parent / ('browser-large-' + nonce)
    source = temp / 'synthetic-transfer.bin'
    if interrupted_run:
        assert not source.is_symlink() and source.stat().st_size == SIZE, 'Original synthetic fixture'
        print(f'Resuming {SIZE:,}-byte browser recovery fixture {nonce}.', flush=True)
    else:
        temp.mkdir(mode=0o700)
        fixture(source, nonce)
        print(f'Beginning {SIZE:,}-byte browser recovery fixture {nonce}.', flush=True)
    with sync_playwright() as sdk:
        browser_transfer(sdk, temp / 'chromium', account, source, folder, reuse=bool(interrupted_run))
    print(f'Browser assembled all {math.ceil(SIZE / CHUNK):,} chunks. Verifying the private download.', flush=True)
    with source.open('rb') as stream:
        expected = hashlib.file_digest(stream, 'sha256').hexdigest()
    dav = WebDav(URL, str(CA), 120)
    dav.checksum(dav.path('files', owner, folder, source.name), owner, SIZE, expected)
    print(f'All {SIZE:,} bytes matched SHA-256 {expected}.', flush=True)
    trash_fixture(dav, owner, folder, source.name)


if __name__ == '__main__':
    if len(sys.argv) not in (2, 3):
        raise SystemExit('Usage: queue_large_browser.py qa-account.json [interrupted-fixture-id]')
    try:
        verify(Path(sys.argv[1]), sys.argv[2] if len(sys.argv) == 3 else None)
    except AssertionError as error:
        print(f'Large browser transfer check failed. {error}', file=sys.stderr)
        raise SystemExit(1)
    except Exception as error:
        # Keep browser tracebacks and session material out of diagnostics.
        print(f'Large browser transfer check failed ({type(error).__name__}).', file=sys.stderr)
        raise SystemExit(1)

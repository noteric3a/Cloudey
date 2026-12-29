"""Reattach an interrupted directory upload on the isolated review site or private HTTPS."""

import argparse
import base64
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sys
import traceback
from urllib.parse import quote, unquote, urlsplit
from xml.etree import ElementTree

from playwright.sync_api import expect, sync_playwright

from backup_timeline_live import verified_leaf_pin
from browser_smoke import BRIDGE, HOST, URL
from rename_focus_stage import REVIEW_URL, validate_review_target
from webdav_smoke import Credentials, DAV, MIB, SmokeError, require


APP = Path(__file__).resolve().parents[1] / 'apps/ee_cloud_transfers'
PAGE = '/apps/ee_cloud_transfers/'
ASSET = '/custom_apps/ee_cloud_transfers/'
MAIN = re.compile(r'<main class="ee-transfers".*?</main>', re.S)


def replace_markup(html, template):
    stock = MAIN.search(html)
    require(stock is not None, 'The review site did not render the Transfers page.')
    files_link = re.search(r'<a class="ee-transfer-files" href="([^"]+)">', stock[0])
    require(files_link is not None, 'The review page did not contain the Files link.')
    candidate = template.replace("<?php p($_['filesUrl']); ?>", files_link[1])
    return html[:stock.start()] + candidate + html[stock.end():]


def fixture(directory, album, sections, size):
    files = {}
    for index, section in enumerate(sections):
        path = directory / album / section / 'frame.bin'
        path.parent.mkdir(mode=0o700, parents=True)
        with path.open('xb') as output:
            output.write(f'Original photograph {index}\n'.encode())
            output.seek(size - 1)
            output.write(b'\n')
        os.utime(path, (1770000000, 1770000000))
        with path.open('rb') as source:
            files[section] = hashlib.file_digest(source, 'sha256').hexdigest()
    return files


def run(account_file, evidence, *, live=False):
    identity = Credentials.read(account_file)
    prefix = 'qa-folder-resume-live-' if live else 'qa-folder-resume-'
    require(re.fullmatch(prefix + r'[a-f0-9]{10}', identity.username),
            'Use a dedicated folder-resume QA account.')
    password = base64.b64decode(identity.authorization.split(' ', 1)[1]).decode().split(':', 1)[1]
    if not live:
        validate_review_target()
    origin = URL if live else REVIEW_URL
    engine = 'chromium' if live else os.environ.get('CLOUD_TEST_BROWSER', 'chromium')
    require(engine in ('chromium', 'firefox', 'webkit'), 'Unexpected browser engine.')
    if live:
        options = {'args': ['--no-proxy-server', f'--host-resolver-rules=MAP {HOST} {BRIDGE[0]}:{BRIDGE[1]}',
                            f'--ignore-certificate-errors-spki-list={verified_leaf_pin()}']}
    else:
        options = {'args': ['--no-proxy-server']} if engine == 'chromium' else {}
        if engine == 'webkit' and os.environ.get('CLOUD_TEST_WEBKIT_LAUNCHER'):
            options['executable_path'] = os.environ['CLOUD_TEST_WEBKIT_LAUNCHER']
    marker = secrets.token_hex(5)
    album = 'Photo trip ' + marker
    folder = 'Folder resume ' + marker
    sections = ('East', 'West')
    workspace = evidence / ('folder-resume-' + marker)
    workspace.mkdir(parents=True, mode=0o700)
    size = 128 * 1024 + 23 if live else 16 * MIB + 4099
    wanted = fixture(workspace, album, sections, size)
    fixture(workspace / 'wrong', 'Different folder', sections, size)
    assets = {name: (APP / name).read_bytes() for name in ('js/entry.mjs', 'js/queue.js')}
    template = MAIN.search((APP / 'templates/index.php').read_text())[0]
    user = quote(identity.username, safe='')
    chunks = re.compile(r'/remote.php/dav/uploads/' + re.escape(user) + r'/(ee-cloud-[a-f0-9-]+)/(\d{5})$')
    transfers = []
    blocked = not live
    writes = []
    asset_hashes = {}

    def chunk(request):
        return chunks.fullmatch(urlsplit(request.url).path) if request.method == 'PUT' else None

    def intercept(route):
        request = route.request
        path = urlsplit(request.url).path.removeprefix('/index.php')
        if not request.url.startswith(origin + '/') or request.method == 'DELETE':
            return route.abort()
        if not live and path.removeprefix(ASSET) in assets:
            return route.fulfill(body=assets[path.removeprefix(ASSET)], content_type='text/javascript')
        if not live and path == PAGE and request.method == 'GET':
            response = route.fetch(max_redirects=0)
            if response.status == 200:
                return route.fulfill(response=response, body=replace_markup(response.text(), template))
            return route.fulfill(response=response)
        match = chunk(request)
        if request.method in ('MKCOL', 'PUT', 'MOVE'):
            writes.append(request.method)
        if match:
            transfers.append((match[1], int(match[2])))
            if blocked and match[2] == '00002':
                return
        return route.continue_()

    with sync_playwright() as api:
        browser = getattr(api, engine).launch(**options)
        page = browser.new_page(viewport={'width': 390, 'height': 844}, color_scheme='dark', service_workers='block')
        page.route('**/*', intercept)

        def record(response):
            asset = urlsplit(response.url).path.removeprefix(ASSET)
            if asset in assets and response.ok:
                asset_hashes[asset] = hashlib.sha256(response.body()).hexdigest()

        if live:
            page.on('response', record)
        page.goto(origin + '/login', wait_until='domcontentloaded')
        page.locator('input[name=user]:visible').fill(identity.username)
        page.locator('input[type=password]:visible').fill(password)
        page.locator('form:has(input[type=password]:visible) button[type=submit]').click()
        page.wait_for_url(lambda address: urlsplit(address).path.removeprefix('/index.php').startswith('/apps/'))
        page.goto(origin + PAGE, wait_until='networkidle')
        token = page.evaluate("window.OC?.requestToken || document.head.dataset.requesttoken")
        require(token, 'The test session needs its browser token.')

        def request(method, *parts, data=None, extra=None):
            path = '/remote.php/dav/files/' + user + '/' + '/'.join(quote(part, safe='') for part in parts)
            headers = {'requesttoken': token, **(extra or {})}
            if not live:
                response = page.request.fetch(origin + path, method=method, max_redirects=0, data=data, headers=headers)
                return response.status, response.body()
            response = page.evaluate('''async ({path, method, headers, data}) => {
                const result = await fetch(path, {method, headers, body: data, redirect: 'error', cache: 'no-store'});
                return [result.status, [...new Uint8Array(await result.arrayBuffer())]];
            }''', {'path': path, 'method': method, 'headers': headers, 'data': data.decode() if data else None})
            return response[0], bytes(response[1])

        for parts in ((folder,), (folder, album), *((folder, album, name) for name in sections)):
            require(request('MKCOL', *parts)[0] == 201, 'The isolated folder creation failed.')
        winner = b'Existing photograph; keep this version.'
        for name in sections:
            response = request('PUT', folder, album, name, 'frame.bin', data=winner, extra={'If-None-Match': '*'})
            require(response[0] == 201, 'The existing-name fixture was not created.')

        directory = page.locator('#ee-transfer-directory:enabled')
        directory.fill(folder)
        page.locator('#ee-transfer-folders-input').set_input_files(str(workspace / album))
        rows = page.locator('#ee-transfer-items [data-transfer-id]')
        expect(rows.filter(has=page.get_by_role('heading', name='frame.bin'))).to_have_count(2)
        start = page.get_by_role('button', name='Start uploads', exact=True)
        interrupted = None
        changed_section = None
        if not live:
            with page.expect_request(lambda req: (found := chunk(req)) and found[2] == '00002') as pending:
                start.click()
            interrupted = chunk(pending.value)[1]
            changed_section = unquote(urlsplit(pending.value.header_value('destination')).path).split('/')[-2]
            require(changed_section in sections, 'The active chunk must target one of the two test folders.')
            collection = pending.value.url.rsplit('/', 1)[0]
            props = '<d:propfind xmlns:d="DAV:"><d:prop><d:getcontentlength/></d:prop></d:propfind>'
            listing = page.request.fetch(collection, method='PROPFIND', data=props, max_redirects=0,
                                         headers={'requesttoken': token, 'Depth': '1', 'Content-Type': 'application/xml'})
            require(listing.status == 207, 'The staged upload collection did not return a DAV listing.')
            entries = ElementTree.fromstring(listing.body()).findall(DAV + 'response')
            lengths = [item.findtext('.//' + DAV + 'getcontentlength') for item in entries
                       if item.findtext(DAV + 'href', '').endswith('/00001')]
            require(lengths == [str(16 * MIB)], 'The listing did not contain the confirmed first chunk.')

        page.reload(wait_until='domcontentloaded')
        expect(page.locator('[data-state=awaiting-file]')).to_have_count(2)
        button = page.get_by_role('button', name='Choose original folder', exact=True)
        status = page.locator('#ee-transfer-folder-resume-status')
        writes_before = len(writes)
        with page.expect_file_chooser() as rejected:
            button.click()
        rejected.value.set_files(str(workspace / 'wrong' / 'Different folder'))
        expect(status).to_have_text('No waiting uploads matched this folder.')
        expect(page.locator('[data-state=awaiting-file]')).to_have_count(2)
        if interrupted:
            modified_root = workspace / 'modified' / album
            fixture(modified_root.parent, album, [changed_section], size)
            altered = modified_root / changed_section / 'frame.bin'
            with altered.open('r+b') as output:
                output.write(b'Changed photo prefix\n')
            os.utime(altered, (1770000000, 1770000000))
            with page.expect_file_chooser() as changed:
                button.click()
            changed.value.set_files(str(modified_root))
            expect(status).to_have_text('1 original attached.')
            expect(page.locator('[data-state=queued]')).to_have_count(1)
            start.click()
            expect(page.locator('[data-part=error]').filter(has_text='The selected file differs')).to_be_visible()
            expect(page.locator('[data-state=awaiting-file]')).to_have_count(2)
            require(len(writes) == writes_before, 'A changed original sent bytes before its confirmed digest check.')
        with page.expect_file_chooser() as original:
            button.click()
        original.value.set_files(str(workspace / album))
        expect(status).to_have_text('2 originals attached.')
        expect(page.locator('[data-state=queued]')).to_have_count(2)
        expect(button).to_be_hidden()
        require(len(writes) == writes_before, 'Choosing a folder started a write before Start uploads.')
        require(page.evaluate('''() => {
            const queue = document.querySelector('.ee-transfer-queue');
            return queue.scrollWidth <= queue.clientWidth + 1;
        }'''), 'The queue overflowed its mobile layout.')
        status.screenshot(path=workspace / 'originals-attached.png')
        page.screenshot(path=workspace / 'group-ready-mobile.png')
        cutoff = len(transfers)
        blocked = False
        start.click()
        expect(page.locator('[data-state=done]')).to_have_count(2, timeout=55000)
        if interrupted:
            resumed = [number for collection, number in transfers[cutoff:] if collection == interrupted]
            require(resumed == [2], 'The resumed transfer did not reuse the first confirmed chunk.')
        for section in sections:
            existing = request('GET', folder, album, section, 'frame.bin')
            version = request('GET', folder, album, section, 'frame (2).bin')
            require(existing == (200, winner), 'The existing destination was overwritten.')
            require(version[0] == 200 and hashlib.sha256(version[1]).hexdigest() == wanted[section],
                    'The resumed file did not match its original directory and bytes.')

        if live:
            require(asset_hashes == {name: hashlib.sha256(data).hexdigest() for name, data in assets.items()},
                    'The served transfer modules did not match the deployed checkout.')
        else:
            for suffix in (' A', ' B'):
                page.locator('#ee-transfer-directory:enabled').fill(folder + suffix)
                page.locator('#ee-transfer-folders-input').set_input_files(str(workspace / album))
            expect(page.locator('[data-state=queued]')).to_have_count(4)
            page.reload()
            expect(page.locator('[data-state=awaiting-file]')).to_have_count(4)
            writes_before = len(writes)
            with page.expect_file_chooser() as duplicate:
                button.click()
            duplicate.value.set_files(str(workspace / album))
            expect(status).to_contain_text('Choose originals individually')
            expect(page.locator('[data-state=awaiting-file]')).to_have_count(4)
            require(len(writes) == writes_before, 'An ambiguous selection triggered an upload.')
        page.unroute_all(behavior='ignoreErrors')
        browser.close()
    (workspace / 'result.json').write_text(json.dumps({
        'browser': engine, 'live': live, 'confirmed_chunk_reused': bool(interrupted),
        'verified_originals': wanted, 'asset_hashes': asset_hashes,
    }, indent=2) + '\n')
    print(f'{engine}: reselected one folder for two matching uploads and verified both files by SHA-256.')
    if interrupted:
        print('A changed original sent no new chunks, and the exact original reused its confirmed chunk.')
    print(f'Private synthetic evidence retained at {workspace}.')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('account', type=Path)
    parser.add_argument('evidence', type=Path)
    parser.add_argument('--live', action='store_true', help='Use the deployed assets through the private TLS bridge.')
    args = parser.parse_args()
    try:
        run(args.account, args.evidence, live=args.live)
    except Exception as error:
        line = next((frame.lineno for frame in reversed(traceback.extract_tb(error.__traceback__))
                     if frame.filename == __file__), 0)
        message = str(error) if isinstance(error, SmokeError) else type(error).__name__
        print(f'Folder resume check failed on line {line}. {message}', file=sys.stderr)
        raise SystemExit(1) from None

"""Smoke-test the deployed Transfers page with a dedicated private QA account."""

import hashlib
import json
from pathlib import Path
import re
import secrets
import sys
import traceback
from urllib.parse import quote, urljoin, urlsplit

from playwright.sync_api import expect, sync_playwright

from browser_smoke import BRIDGE, HOST, URL, verify_peer
from webdav_smoke import Credentials


def verify(account_file, evidence):
    identity = Credentials.read(account_file)
    assert re.fullmatch(r'qa-picker-live-[a-f0-9]{10}', identity.username), 'Use a dedicated production QA account'
    account = json.loads(account_file.read_text())
    folder = 'Folder Picker QA ' + secrets.token_hex(5)
    filename = 'release-check.txt'
    content = b'CloudDrive private production QA fixture.\n' * 12
    path = '/remote.php/dav/files/' + quote(identity.username, safe='') + '/' + quote(folder, safe='')
    verify_peer()
    with sync_playwright() as api:
        browser = api.chromium.launch(args=[
            '--no-proxy-server', f'--host-resolver-rules=MAP {HOST} {BRIDGE[0]}:{BRIDGE[1]}',
        ])
        # verify_peer checked the private CA and exact hostname on this bridge.
        page = browser.new_page(ignore_https_errors=True, viewport={'width': 390, 'height': 844})
        stages = []
        review_writes = []
        reviewing = False

        def intercept(route):
            request = route.request
            if not request.url.startswith(URL + '/'):
                return route.abort()
            if reviewing and request.method in ('PUT', 'MOVE', 'MKCOL', 'DELETE'):
                review_writes.append(request.method)
                return route.abort()
            if '/remote.php/dav/uploads/' in request.url:
                stages.append(request.method)
            if request.method == 'DELETE':
                return route.abort()
            return route.continue_()

        page.route('**/*', intercept)
        page.goto(URL + '/login')
        page.locator('input[name=user]:visible').fill(identity.username)
        page.locator('input[type=password]:visible').fill(account['password'])
        with page.expect_response(lambda response: response.request.method == 'POST'
                                  and urlsplit(response.url).path == '/login') as sign_in:
            page.locator('form:has(input[type=password]:visible) button[type=submit]').click()
        redirect = urlsplit(urljoin(URL, sign_in.value.headers.get('location', '/')))
        actual_origin = (redirect.scheme, redirect.netloc)
        expected_origin = ('https', urlsplit(URL).netloc)
        assert actual_origin == expected_origin, 'Sign-in redirect must preserve the private origin and port'
        page.goto(URL + '/apps/ee_cloud_transfers/')
        expect(page.get_by_role('heading', name='Transfers', exact=True)).to_be_visible()
        created = page.evaluate('''async (path) => {
            const token = window.OC?.requestToken || document.head.dataset.requesttoken;
            const response = await fetch(path, {method: 'MKCOL', redirect: 'error', headers: {
                requesttoken: token, 'X-Requested-With': 'XMLHttpRequest',
            }});
            return response.status;
        }''', path)
        assert created == 201, 'Create only the unique production QA folder'
        page.get_by_role('button', name='Browse folders', exact=True).click()
        dialog = page.get_by_role('dialog', name='Choose a destination')
        dialog.get_by_role('button', name=folder, exact=True).click()
        expect(dialog.get_by_role('status')).to_have_text('No subfolders.')
        page.screenshot(path=evidence / 'folder-picker.png')
        dialog.get_by_role('button', name='Use this folder').click()
        expect(page.get_by_role('textbox', name='Destination folder')).to_have_value(folder)
        with page.expect_file_chooser() as picker:
            page.get_by_role('button', name='Choose files', exact=True).click()
        picker.value.set_files({'name': filename, 'mimeType': 'text/plain', 'buffer': content})
        page.evaluate('''(target) => {
            const fetch = window.fetch.bind(window);
            window.fetch = async (url, options) => {
                const response = await fetch(url, options);
                if (options?.method === 'MOVE' && new Headers(options.headers).get('Destination') === target
                        && response.status === 201) {
                    document.documentElement.dataset.qaAssemblySucceeded = 'true';
                    throw new TypeError('Simulated lost completion response');
                }
                return response;
            };
        }''', URL + path + '/' + quote(filename, safe=''))
        page.get_by_role('button', name='Start uploads', exact=True).click()
        row = page.locator('#ee-transfer-items [data-transfer-id]')
        expect(row).to_have_attribute('data-state', 'needs-review', timeout=30000)
        expect(page.locator('html')).to_have_attribute('data-qa-assembly-succeeded', 'true')
        reviewing = True
        page.reload()
        row.get_by_role('button', name='Verify upload for ' + filename, exact=True).click()
        expect(row).to_have_attribute('data-state', 'verified', timeout=30000)
        assert not review_writes, 'Verifying a deployed upload must not perform write operations'
        reviewing = False
        download = page.evaluate('''async (path) => {
            const response = await fetch(path, {redirect: 'error', cache: 'no-store'});
            return response.ok ? Array.from(new Uint8Array(await response.arrayBuffer())) : null;
        }''', path + '/' + filename)
        assert download is not None and bytes(download) == content, 'The selected folder must serve the original bytes'

        stages.clear()
        unused = 'unsent-release-check.txt'
        with page.expect_file_chooser() as unsent:
            page.get_by_role('button', name='Choose files', exact=True).click()
        unsent.value.set_files({'name': unused, 'mimeType': 'text/plain', 'buffer': content})
        unsent_row = page.locator('#ee-transfer-items [data-transfer-id]').filter(has=page.get_by_role('heading', name=unused))
        unsent_row.get_by_role('button', name='Check duplicates for ' + unused).click()
        expect(unsent_row.get_by_text('Identical file found.', exact=True)).to_be_visible()
        unsent_row.get_by_role('button', name='Cancel for ' + unused).click()
        expect(unsent_row).to_have_attribute('data-state', 'cancelled')
        assert not stages, 'An unsent transfer must not open or contact an upload collection'
        page.screenshot(path=evidence / 'unsent-cancelled.png')
        page.unroute_all(behavior='wait')
        browser.close()
    print(f'Private HTTPS production verification passed after a lost MOVE acknowledgement. {len(content)} bytes matched SHA-256 {hashlib.sha256(content).hexdigest()}.')
    print('The mobile-width test scrolled to an unsent item and cancelled it without contacting staging storage.')


if __name__ == '__main__':
    if len(sys.argv) != 3:
        raise SystemExit('Usage: folder_picker_live.py private-qa-account.json private-evidence-directory')
    try:
        verify(Path(sys.argv[1]), Path(sys.argv[2]))
    except Exception as error:
        line = next((frame.lineno for frame in reversed(traceback.extract_tb(error.__traceback__))
                     if frame.filename == __file__), 0)
        print(f'Production folder picker check failed on line {line} ({type(error).__name__}).', file=sys.stderr)
        raise SystemExit(1)

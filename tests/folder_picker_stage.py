"""Test the Transfers destination picker on a dedicated loopback CloudDrive fixture."""

import hashlib
import http.client
import json
import os
from pathlib import Path
import secrets
import sys
import traceback
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from sharing_smoke import Shares
from webdav_smoke import Credentials, WebDav


ORIGIN = 'http://127.0.0.1:18885'


class StageDav(WebDav):
    def __init__(self):
        self.endpoint = urlsplit(ORIGIN)
        self.root_path = '/remote.php/dav'

    def connection(self):
        return http.client.HTTPConnection(self.endpoint.hostname, self.endpoint.port, timeout=10)


def verify(owner_file, collaborator_file, artifacts):
    owner, collaborator = Credentials.read(owner_file), Credentials.read(collaborator_file)
    assert all(account.username.startswith('qa-picker-') for account in (owner, collaborator))
    assert owner.username != collaborator.username
    marker = secrets.token_hex(5)
    dav = StageDav()
    folder = 'Photos & été ' + marker
    ancestor = 'a' * 245
    nested = 'Déjà vu #2'
    shared = 'Read-only ' + marker
    hidden = 'Other account ' + marker
    for account, parts in ((owner, (folder,)), (owner, (folder, ancestor)), (owner, (folder, ancestor, nested)),
                           (collaborator, (shared,)), (collaborator, (hidden,))):
        dav.send('MKCOL', dav.path('files', account, *parts), account, (201,))
    ordinary_file = 'File at root ' + marker + '.txt'
    dav.send('PUT', dav.path('files', owner, ordinary_file), owner, (201,), body=b'Existing text fixture.')
    shares = Shares(dav)
    share_id, _ = shares.create(collaborator, '/' + shared, 0, set(), shareWith=owner.username, permissions=1)
    pending = shares.call('GET', owner, '/pending', label='List recipient invitations')
    if any(str(item['id']) == share_id for item in pending or []):
        shares.call('POST', owner, '/pending/' + share_id, label='Accept the read-only folder fixture')

    name = 'Camera note ' + marker + '.txt'
    content = b'Stage destination picker rehearsal.\n' * 1257
    workspace = artifacts / ('destination-picker-' + marker)
    workspace.mkdir(mode=0o700, parents=True)
    account = json.loads(owner_file.read_text())
    with sync_playwright() as api:
        engine = os.environ.get('CLOUD_TEST_BROWSER', 'chromium')
        assert engine in ('chromium', 'firefox', 'webkit'), 'Browser test configuration'
        options = {'args': ['--no-proxy-server']} if engine == 'chromium' else {}
        if engine == 'webkit' and os.environ.get('CLOUD_TEST_WEBKIT_LAUNCHER'):
            options['executable_path'] = os.environ['CLOUD_TEST_WEBKIT_LAUNCHER']
        browser = getattr(api, engine).launch(**options)
        page = browser.new_page(viewport={'width': 320, 'height': 820}, color_scheme='dark')
        root_dav = dav.path('files', owner)
        failed_first = False
        fail_listing = False

        def intercept(route):
            nonlocal failed_first
            if not route.request.url.startswith(ORIGIN + '/'):
                return route.abort()
            if (fail_listing and not failed_first and route.request.method == 'PROPFIND'
                    and urlsplit(route.request.url).path.rstrip('/') == root_dav):
                failed_first = True
                return route.fulfill(status=503)
            return route.continue_()

        page.route('**/*', intercept)
        page.goto(ORIGIN + '/login')
        page.locator('input[name=user]:visible').fill(owner.username)
        page.locator('input[type=password]:visible').fill(account['password'])
        page.locator('form:has(input[type=password]:visible) button[type=submit]').click()
        page.wait_for_url(lambda url: urlsplit(url).path.startswith('/apps/'))
        page.goto(ORIGIN + '/apps/ee_cloud_transfers/')
        field = page.get_by_role('textbox', name='Destination folder', exact=True)
        field.fill('A newly typed folder')
        fail_listing = True
        browse = page.get_by_role('button', name='Browse folders', exact=True)
        browse.focus()
        page.keyboard.press('Enter')
        dialog = page.get_by_role('dialog', name='Choose a destination')
        choose = dialog.get_by_role('button', name='Use this folder')
        retry = dialog.get_by_role('button', name='Try again')
        expect(retry).to_be_visible()
        expect(choose).to_be_disabled()
        retry.click()
        expect(choose).to_be_enabled()
        expect(dialog.get_by_text(ordinary_file, exact=True)).to_have_count(0)
        expect(dialog.get_by_text(hidden, exact=True)).to_have_count(0)
        dialog.get_by_role('button', name=shared, exact=True).click()
        expect(dialog.get_by_role('status')).to_have_text('You cannot upload to this folder.')
        expect(choose).to_be_disabled()
        page.keyboard.press('Escape')
        expect(dialog).to_be_hidden()
        expect(browse).to_be_focused()
        expect(field).to_have_value('A newly typed folder')

        browse.click()
        dialog.get_by_role('button', name=folder, exact=True).click()
        dialog.get_by_role('button', name=ancestor, exact=True).click()
        dialog.get_by_role('button', name=nested, exact=True).click()
        expect(dialog.get_by_role('status')).to_have_text('No subfolders.')
        expect(dialog.locator('[aria-current=location]')).to_have_text(nested)
        assert dialog.evaluate('element => element.getBoundingClientRect().right <= innerWidth')
        assert dialog.evaluate('element => element.scrollWidth <= element.clientWidth + 1')
        page.screenshot(path=workspace / 'destination-phone.png')
        choose.click()
        destination = '/'.join((folder, ancestor, nested))
        expect(field).to_have_value(destination)
        expect(browse).to_be_focused()
        browse.click()
        expect(dialog.locator('[aria-current=location]')).to_have_text(nested)
        page.evaluate('''() => {
            document.querySelector('#ee-transfer-folder-close').click();
            document.querySelector('#ee-transfer-browse').click();
        }''')
        expect(choose).to_be_enabled()
        expect(dialog.get_by_role('heading', name='Choose a destination')).to_be_focused()
        dialog.get_by_role('button', name='Cancel', exact=True).click()

        with page.expect_file_chooser() as picker:
            page.get_by_role('button', name='Choose files', exact=True).click()
        picker.value.set_files({'name': name, 'mimeType': 'text/plain', 'buffer': content})
        row = page.locator('#ee-transfer-items [data-transfer-id]').filter(has=page.get_by_role('heading', name=name))
        expect(row.locator('[data-part=path]')).to_have_text(destination + '/' + name)
        page.get_by_role('button', name='Start uploads').click()
        expect(row).to_have_attribute('data-state', 'done', timeout=30000)
        dav.checksum(dav.path('files', owner, folder, ancestor, nested, name), owner, len(content), hashlib.sha256(content).hexdigest())
        dav.send('HEAD', dav.path('files', owner, name), owner, (404,))
        page.unroute_all(behavior='wait')
        browser.close()
    print(f'{engine}: picker recovered from a failed listing, respected read-only access, and uploaded {len(content):,} verified bytes to the selected folder.')
    print(f'Private evidence is retained in {workspace}.')


if __name__ == '__main__':
    if len(sys.argv) != 4:
        raise SystemExit('Usage: folder_picker_stage.py qa-owner.json qa-collaborator.json private-artifacts-directory')
    try:
        verify(*(Path(argument) for argument in sys.argv[1:]))
    except Exception as error:
        line = next((frame.lineno for frame in reversed(traceback.extract_tb(error.__traceback__))
                     if frame.filename == __file__), 0)
        print(f'Folder picker check failed on line {line} ({type(error).__name__}).', file=sys.stderr)
        raise SystemExit(1)

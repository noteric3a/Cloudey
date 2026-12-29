"""Verify the native Files workflow with a dedicated staging-only QA account."""

import hashlib
import json
from pathlib import Path
import re
import secrets
import sys
from urllib.parse import parse_qs, quote, urlsplit

from playwright.sync_api import expect, sync_playwright


ORIGIN = 'http://127.0.0.1:18880'
ROW = '[data-cy-files-list-row]'
FILENAME = '[data-cy-files-list-row-name-link]'
NEW_BUTTON = '.files-list__header-upload-button button.button-vue--vue-primary'


def row(page, name):
    return page.locator(f'{ROW}[data-cy-files-list-row-name="{name}"]')


def new_folder(page, name):
    page.locator(NEW_BUTTON).click()
    page.get_by_text('New folder', exact=True).click()
    name_input = page.locator('[data-cy-files-new-node-dialog] input:visible')
    expect(name_input).to_be_focused()
    name_input.fill(name)
    name_input.press('Enter')
    expect(row(page, name)).to_be_visible()


def folder_is_open(page, path):
    page.wait_for_url(lambda address: parse_qs(urlsplit(address).query).get('dir') == [path])
    expect(page.get_by_role('navigation', name='Current directory path')).to_be_visible()
    expect(page.get_by_role('heading', name=path.rsplit('/', 1)[-1] + ' - All files', exact=True)).to_be_visible()


def assert_digest(page, account, namespace, filename, content):
    path = '/remote.php/dav/files/' + '/'.join(quote(part, safe='') for part in (
        account['username'], namespace, *filename.split('/'),
    ))
    response = page.request.get(ORIGIN + path, max_redirects=0)
    assert response.status == 200, f'{filename} returned HTTP {response.status}'
    assert hashlib.sha256(response.body()).digest() == hashlib.sha256(content).digest(), filename


def run(account):
    assert re.fullmatch(r'qa-files-[a-zA-Z0-9-]+', account['username']), 'Use a dedicated staging QA account'
    namespace = 'Files QA ' + secrets.token_hex(6)
    artifact_directory = Path('artifacts') / namespace.lower().replace(' ', '-')
    artifact_directory.mkdir(mode=0o700, parents=True)
    alpha = ('Project notes for ' + namespace + '\n').encode()
    zulu = ('A longer inventory for ' + namespace + '\n').encode() * 50
    dropped = ('Dropped into staging ' + namespace + '\n').encode()
    rejected_deletes = []
    crashes = []

    print(f'Stage-only fixture: {namespace}', flush=True)
    with sync_playwright() as sdk:
        browser = sdk.chromium.launch(args=['--no-proxy-server'])
        page = browser.new_page(viewport={'width': 1320, 'height': 900}, color_scheme='light')
        page.set_default_timeout(12000)

        def record_page_error(error):
            if (error.message == 'OCA.Files.Sidebar.Tab is not a constructor'
                    and '/music/' in (error.stack or '')):
                print('Observed the documented Music sidebar error.', flush=True)
                return
            crashes.append(error.message.replace(account['password'], '[redacted]'))

        page.on('pageerror', record_page_error)

        def restrict_requests(route):
            request = route.request
            if request.method == 'DELETE':
                rejected_deletes.append(request.method)
                return route.abort()
            if not request.url.startswith(ORIGIN + '/'):
                return route.abort()
            return route.continue_()

        page.route('**/*', restrict_requests)
        page.goto(ORIGIN + '/login', wait_until='domcontentloaded')
        page.locator('input[name=user]:visible').fill(account['username'])
        page.locator('input[type=password]:visible').fill(account['password'])
        page.locator('form:has(input[type=password]:visible) button[type=submit]').click()
        page.wait_for_url(lambda address: urlsplit(address).path.startswith('/apps/'))
        page.goto(ORIGIN + '/apps/files/', wait_until='domcontentloaded')
        grid_view = page.get_by_role('button', name='Switch to grid view', exact=True)
        list_view = page.get_by_role('button', name='Switch to list view', exact=True)
        expect(grid_view.or_(list_view)).to_be_visible()
        if list_view.is_visible():
            list_view.click()
        expect(grid_view).to_be_visible()

        print('Creating and entering folders by keyboard.', flush=True)
        new_folder(page, namespace)
        row(page, namespace).locator(FILENAME).press('Enter')
        folder_is_open(page, '/' + namespace)
        new_folder(page, 'Archive')
        new_folder(page, 'Inbox')
        row(page, 'Inbox').locator(FILENAME).press('Enter')
        folder_is_open(page, '/' + namespace + '/Inbox')
        expect(row(page, 'Archive')).to_have_count(0)
        breadcrumb = page.get_by_role('navigation', name='Current directory path')
        breadcrumb.get_by_text(namespace, exact=True).click()
        folder_is_open(page, '/' + namespace)
        expect(row(page, 'Archive')).to_be_visible()

        print('Uploading with the file picker and drag-and-drop.', flush=True)
        page.locator(NEW_BUTTON).click()
        with page.expect_file_chooser() as chooser:
            page.get_by_text('Upload files', exact=True).click()
        chooser.value.set_files([
            {'name': 'Alpha.txt', 'mimeType': 'text/plain', 'buffer': alpha},
            {'name': 'Zulu.txt', 'mimeType': 'text/plain', 'buffer': zulu},
        ])
        expect(row(page, 'Alpha.txt')).to_be_visible()
        expect(row(page, 'Zulu.txt')).to_be_visible()
        payload = page.evaluate_handle("""text => {
            const data = new DataTransfer();
            data.items.add(new File([text], 'Dropped.txt', {type: 'text/plain'}));
            return data;
        }""", dropped.decode())
        list_area = page.locator('[data-cy-files-list]')
        list_area.dispatch_event('dragenter', {'dataTransfer': payload})
        list_area.dispatch_event('dragover', {'dataTransfer': payload})
        overlay = page.locator('[data-cy-files-drag-drop-area]')
        expect(overlay).to_be_visible()
        overlay.dispatch_event('drop', {'dataTransfer': payload})
        expect(row(page, 'Dropped.txt')).to_be_visible()

        print('Sorting and putting two files in the batch selection by keyboard.', flush=True)
        name_header = page.get_by_role('columnheader', name='Name')
        sorter = name_header.get_by_role('button', name='Name', exact=True)
        names = ['Alpha.txt', 'Dropped.txt', 'Zulu.txt']
        for _ in range(2):
            before = name_header.get_attribute('aria-sort')
            sorter.press('Space')
            after = 'descending' if before == 'ascending' else 'ascending'
            expect(name_header).to_have_attribute('aria-sort', after)
            ordered = page.locator(ROW).evaluate_all('(rows) => rows.map(r => r.dataset.cyFilesListRowName)')
            assert [name for name in ordered if name.endswith('.txt')] == (
                names if after == 'ascending' else names[::-1]
            )
        for name in ('Alpha.txt', 'Zulu.txt'):
            checkbox = row(page, name).get_by_role('checkbox')
            checkbox.press('Space')
            expect(checkbox).to_be_checked()
        expect(page.get_by_text('2 selected', exact=True)).to_be_visible()
        page.screenshot(path=artifact_directory / 'desktop-selection.png')
        for name in ('Alpha.txt', 'Zulu.txt'):
            row(page, name).get_by_role('checkbox').press('Space')

        print('Renaming, copying and moving through Files context menus.', flush=True)
        more_actions = row(page, 'Zulu.txt').get_by_role('button', name='Actions', exact=True)
        rename = page.get_by_role('menuitem', name='Rename', exact=True)
        more_actions.press('Space')
        expect(rename).to_be_visible()
        page.keyboard.press('Escape')
        expect(rename).to_be_hidden()
        name_input = row(page, 'Alpha.txt').get_by_role('textbox', name='Filename')
        row(page, 'Alpha.txt').click(button='right')
        rename.click()
        expect(name_input).to_be_visible()
        if not name_input.evaluate('(input) => input === document.activeElement'):
            print('Rename opened an inline input without moving focus to it.', flush=True)
        name_input.click()
        name_input.fill('Renamed.txt')
        name_input.press('Enter')
        expect(row(page, 'Renamed.txt')).to_be_visible()
        expect(row(page, 'Alpha.txt')).to_have_count(0)
        for action, dirname in (('Copy', 'Archive'), ('Move', 'Inbox')):
            row(page, 'Renamed.txt').click(button='right')
            page.get_by_role('menuitem', name='Move or copy', exact=True).click()
            picker = page.get_by_role('dialog')
            picker.get_by_text(namespace, exact=True).click()
            picker.get_by_text(dirname, exact=True).click()
            with page.expect_response(lambda result: result.request.method == action.upper()
                                      and urlsplit(result.url).path.endswith('/Renamed.txt')) as operation:
                picker.get_by_role('button', name=f'{action} to {dirname}', exact=True).click()
            assert operation.value.status in (201, 204), f'{action} returned HTTP {operation.value.status}'
            expect(picker).to_be_hidden()
            assert_digest(page, account, namespace, dirname + '/Renamed.txt', alpha)
        expect(row(page, 'Renamed.txt')).to_have_count(0)
        assert_digest(page, account, namespace, 'Dropped.txt', dropped)

        print('Downloading the copied file and checking its SHA-256.', flush=True)
        row(page, 'Archive').locator(FILENAME).click()
        folder_is_open(page, '/' + namespace + '/Archive')
        row(page, 'Renamed.txt').click(button='right')
        with page.expect_download() as pending:
            page.get_by_role('menuitem', name='Download', exact=True).click()
        download = pending.value
        assert download.suggested_filename == 'Renamed.txt'
        assert hashlib.sha256(download.path().read_bytes()).digest() == hashlib.sha256(alpha).digest()
        download.save_as(artifact_directory / 'downloaded.txt')
        page.get_by_role('navigation', name='Current directory path').get_by_text(namespace, exact=True).click()
        folder_is_open(page, '/' + namespace)

        print('Checking keyboard focus, desktop grid and phone layouts.', flush=True)
        close_toast = page.get_by_role('status').get_by_role('button', name='Close', exact=True)
        while close_toast.count():
            close_toast.first.click()
        grid_view.focus()
        page.keyboard.press('Tab')
        assert not grid_view.evaluate('(button) => button === document.activeElement')
        page.keyboard.press('Shift+Tab')
        expect(grid_view).to_be_focused()
        page.keyboard.press('Space')
        expect(page.locator('[data-cy-files-list]')).to_have_class(re.compile(r'\bfiles-list--grid\b'))
        page.screenshot(path=artifact_directory / 'desktop-grid-light.png')
        search_input = page.locator('.unified-search-input__resting')
        assert search_input.evaluate('(el) => parseFloat(getComputedStyle(el).transitionDuration) > 0')
        page.emulate_media(reduced_motion='reduce')
        assert search_input.evaluate('(el) => getComputedStyle(el).transitionProperty === "none"')
        for width, color, motion in ((390, 'dark', 'reduce'), (320, 'light', 'reduce')):
            page.set_viewport_size({'width': width, 'height': 844})
            page.emulate_media(color_scheme=color, reduced_motion=motion)
            expect(row(page, 'Archive')).to_be_visible()
            assert page.evaluate('document.documentElement.scrollWidth <= innerWidth + 1')
            assert page.evaluate("matchMedia('(prefers-reduced-motion: reduce)').matches")
            page.wait_for_function(r"""({dark, folder}) => {
                const channel = (element, property) => Number(getComputedStyle(element)[property].match(/\d+/)[0]);
                const main = document.querySelector('main');
                const breadcrumb = Array.from(document.querySelectorAll('[data-cy-files-content-breadcrumbs] button'))
                    .find(button => button.textContent.includes(folder));
                if (!breadcrumb) return false;
                return dark
                    ? channel(main, 'backgroundColor') < 80 && channel(breadcrumb, 'color') > 160
                    : channel(main, 'backgroundColor') > 180 && channel(breadcrumb, 'color') < 120;
            }""", arg={'dark': color == 'dark', 'folder': namespace})
            page.screenshot(path=artifact_directory / f'phone-{width}-{color}.png')
        list_view.click()
        expect(grid_view).to_be_visible()
        expect(row(page, 'Inbox')).to_be_visible()

        assert not rejected_deletes, 'A workflow attempted a DELETE request'
        assert not crashes, f'Uncaught browser errors: {crashes}'
        browser.close()
    print(f'Files workflow passed. Retained synthetic files and evidence at {artifact_directory}.')


if __name__ == '__main__':
    if len(sys.argv) != 2:
        raise SystemExit('Usage: files_stage_browser.py staging-qa-files-account.json')
    run(json.loads(Path(sys.argv[1]).read_text()))

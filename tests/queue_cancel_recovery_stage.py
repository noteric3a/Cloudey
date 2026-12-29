"""Cancel an active upload while the browser loses the cleanup response."""

import json
import os
from pathlib import Path
import re
import secrets
import sys
import traceback
from urllib.parse import quote, urlsplit
from xml.etree import ElementTree

from playwright.sync_api import expect, sync_playwright

from folder_picker_stage import StageDav
from webdav_smoke import Credentials, DAV


ORIGIN = 'http://127.0.0.1:18885'
TRANSFERS = ORIGIN + '/apps/ee_cloud_transfers/'
CHUNK = 16 * 1024**2


def verify(account_file, evidence):
    identity = Credentials.read(account_file)
    assert re.fullmatch(r'qa-cancel-[a-f0-9]{10}', identity.username), 'Use the dedicated loopback QA account'
    account = json.loads(account_file.read_text())
    marker = secrets.token_hex(5)
    user = quote(identity.username, safe='')
    dav = StageDav()
    guard = '/remote.php/dav/uploads/' + user + '/qa-delete-guard-' + marker
    dav.send('PROPFIND', guard, identity, (404,), label='Verify the guard probe target is absent')
    with dav.request('DELETE', guard, identity, (403,), label='Check the isolated server DELETE block') as response:
        assert response.getheader('X-CloudDrive-QA-Delete') == 'blocked', 'Enable the dedicated Apache test guard'
    work = evidence / ('cancel-recovery-' + marker)
    work.mkdir(mode=0o700, parents=True)
    fixture = work / 'cancel-test.bin'
    with fixture.open('xb') as output:
        output.write(marker.encode('ascii'))
        output.seek(CHUNK + 72)
        output.write(b'\n')
    folder = 'QA cancel ' + marker
    uploads = ORIGIN + '/remote.php/dav/uploads/' + user + '/'
    destination = ORIGIN + '/remote.php/dav/files/' + user + '/' + quote(folder, safe='') + '/' + fixture.name
    collection = ''
    late_collection = ''
    late_cleanup = []
    cleanups = []
    writes = []

    def intercept(route):
        request = route.request
        url = request.url
        if not url.startswith(ORIGIN + '/'):
            return route.abort()
        if request.method == 'DELETE':
            if url == late_collection:
                late_cleanup.append(url)
                return route.fulfill(status=404)
            cleanups.append(url)
            # Intercept every cleanup. The actual staging collection stays intact.
            if not collection or url != collection:
                return route.abort()
            if len(cleanups) == 1:
                return route.abort()  # Drop confirmation of the initial cleanup.
            return route.fulfill(status=503 if len(cleanups) == 2 else 404)
        if request.method == 'MOVE' and url.startswith(uploads):
            writes.append('MOVE')
            return route.abort()
        if request.method == 'PUT' and url.startswith(uploads):
            number = url.rsplit('/', 1)[-1]
            writes.append(number)
            if number == '00002':
                return None  # Leave an actual chunk request in flight until Cancel.
        return route.continue_()

    def pending_card(page, identifier):
        card = page.locator(f'[data-transfer-id="{identifier}"]')
        expect(card).to_have_attribute('data-state', 'cancel-pending')
        expect(card.get_by_role('button', name='Finish cancellation for ' + fixture.name)).to_be_visible()
        expect(card.get_by_role('button', name=re.compile(r'^(Choose original|Retry|Resume)'))).to_have_count(0)
        return card

    with sync_playwright() as api:
        engine = os.environ.get('CLOUD_TEST_BROWSER', 'chromium')
        assert engine in ('chromium', 'firefox', 'webkit'), 'Browser test configuration'
        options = {'args': ['--no-proxy-server']} if engine == 'chromium' else {}
        if engine == 'webkit' and os.environ.get('CLOUD_TEST_WEBKIT_LAUNCHER'):
            options['executable_path'] = os.environ['CLOUD_TEST_WEBKIT_LAUNCHER']
        browser = getattr(api, engine).launch(**options)
        context = browser.new_context(viewport={'width': 390, 'height': 844})
        context.route('**/*', intercept)
        page = context.new_page()
        page.goto(ORIGIN + '/login')
        page.locator('input[name=user]:visible').fill(identity.username)
        page.locator('input[type=password]:visible').fill(account['password'])
        page.locator('form:has(input[type=password]:visible) button[type=submit]').click()
        page.wait_for_url(lambda address: urlsplit(address).path.startswith('/apps/'))
        page.goto(TRANSFERS)
        page.locator('#ee-transfer-directory:enabled').fill(folder)
        page.set_input_files('#ee-transfer-files-input', str(fixture))
        card = page.locator('[data-transfer-id]').filter(has=page.get_by_role('heading', name=fixture.name))
        with page.expect_request(lambda request: request.method == 'PUT' and request.url.startswith(uploads)
                                 and request.url.endswith('/00002')) as inflight:
            page.get_by_role('button', name='Start uploads', exact=True).click()
        interrupted = inflight.value
        identifier = card.get_attribute('data-transfer-id')
        assert re.fullmatch('[a-f0-9-]{36}', identifier)
        collection = interrupted.url.rsplit('/', 1)[0]
        assert collection == uploads + 'ee-cloud-' + identifier
        assert writes == ['00001', '00002']

        stale = context.new_page()
        stale.goto(TRANSFERS)
        stale_card = stale.locator(f'[data-transfer-id="{identifier}"]')
        expect(stale_card).to_have_attribute('data-state', 'awaiting-file')
        with page.expect_request(lambda request: request.method == 'DELETE' and request.url == collection):
            with page.expect_event('requestfailed', predicate=lambda request: request == interrupted):
                card.get_by_role('button', name='Cancel for ' + fixture.name, exact=True).click()
        pending_card(page, identifier)

        recovered = context.new_page()
        recovered.goto(TRANSFERS)
        pending = pending_card(recovered, identifier)
        page.close()

        # A tab opened before cancellation still offers the original attachment until it checks the journal.
        with stale.expect_file_chooser() as original:
            stale_card.get_by_role('button', name='Choose original for ' + fixture.name, exact=True).click()
        original.value.set_files(str(fixture))
        stale.get_by_role('button', name='Start uploads', exact=True).click()
        pending_card(stale, identifier)
        assert writes == ['00001', '00002'] and cleanups == [collection]

        recovered.bring_to_front()
        recovered.screenshot(path=work / 'cancellation-pending.png')
        pending.get_by_role('button', name='Finish cancellation for ' + fixture.name).click(timeout=12000)
        ready = pending_card(recovered, identifier)
        expect(ready.locator('[data-part=error]')).to_contain_text('HTTP 503')
        assert cleanups == [collection, collection]
        recovered.reload()
        ready = pending_card(recovered, identifier)
        ready.get_by_role('button', name='Finish cancellation for ' + fixture.name).click()
        expect(ready).to_have_attribute('data-state', 'cancelled')
        recovered.reload()
        expect(recovered.locator(f'[data-transfer-id="{identifier}"]')).to_have_attribute('data-state', 'cancelled')

        props = f'<d:propfind xmlns:d="{DAV[1:-1]}"><d:prop><d:getcontentlength/></d:prop></d:propfind>'
        with dav.request('PROPFIND', urlsplit(collection).path, identity, (207,), body=props,
                         headers={'Depth': '1', 'Content-Type': 'application/xml'},
                         label='Verify the real staging collection is preserved') as listing:
            document = ElementTree.fromstring(listing.read())
        chunks = {urlsplit(item.findtext(DAV + 'href', '')).path.rsplit('/', 1)[-1]:
                  item.findtext('.//' + DAV + 'getcontentlength')
                  for item in document.findall(DAV + 'response')}
        assert chunks.get('00001') == str(CHUNK) and '00002' not in chunks
        dav.send('HEAD', urlsplit(destination).path, identity, (404,), label='Verify the final path is absent')
        assert writes == ['00001', '00002'] and cleanups == [collection] * 3
        recovered.screenshot(path=work / 'cancelled.png')

        recovered.locator('#ee-transfer-directory').fill(folder)
        with recovered.expect_file_chooser() as new_file:
            recovered.get_by_role('button', name='Choose files', exact=True).click()
        late_name = 'pending-collection.txt'
        new_file.value.set_files({'name': late_name, 'mimeType': 'text/plain', 'buffer': b'Synthetic QA fixture.'})
        late_card = recovered.locator('[data-transfer-id]').filter(has=recovered.get_by_role('heading', name=late_name))
        late_collection = uploads + 'ee-cloud-' + late_card.get_attribute('data-transfer-id')
        recovered.evaluate('''(collection) => {
            const fetch = window.fetch.bind(window);
            window.fetch = async (url, options) => {
                if (url === collection && options?.method === 'MKCOL') {
                    await new Promise(resolve => {
                        window.releaseQaCollection = resolve;
                        document.documentElement.dataset.qaCollectionHeld = 'true';
                    });
                }
                return fetch(url, options);
            };
        }''', late_collection)
        recovered.get_by_role('button', name='Start uploads', exact=True).click()
        expect(recovered.locator('html')).to_have_attribute('data-qa-collection-held', 'true')
        late_card.get_by_role('button', name='Cancel for ' + late_name, exact=True).click()
        expect(late_card).to_have_attribute('data-state', 'cancelling')
        assert not late_cleanup
        with recovered.expect_request(lambda request: request.method == 'DELETE' and request.url == late_collection):
            recovered.evaluate('() => window.releaseQaCollection()')
        expect(late_card).to_have_attribute('data-state', 'cancelled')
        assert late_cleanup == [late_collection] and writes == ['00001', '00002']

        context.unroute_all(behavior='ignoreErrors')
        browser.close()
    print(f'{engine}: active cancellation survived closing the first tab, a stale tab, HTTP 503 and reload.')
    print('Cleanup waited for collection creation. The server guard was active and the confirmed chunk was retained.')
    print(f'Private evidence is retained in {work}.')


if __name__ == '__main__':
    if len(sys.argv) != 3:
        raise SystemExit('Usage: queue_cancel_recovery_stage.py private-qa-account.json private-evidence-directory')
    try:
        verify(Path(sys.argv[1]), Path(sys.argv[2]))
    except Exception as error:
        line = next((frame.lineno for frame in reversed(traceback.extract_tb(error.__traceback__))
                     if frame.filename == __file__), 0)
        print(f'Cancellation check failed on line {line} ({type(error).__name__}).', file=sys.stderr)
        raise SystemExit(1)

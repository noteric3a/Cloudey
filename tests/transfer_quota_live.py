"""Verify the deployed quota readout and upload through the private Tailscale bridge."""

import base64
import hashlib
import json
from pathlib import Path
import re
import secrets
import sys
import traceback
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright

from backup_timeline_live import verified_leaf_pin
from browser_smoke import BRIDGE, HOST, URL
from webdav_smoke import Credentials, require


ROOT = Path(__file__).resolve().parents[1]
TRANSFER_PAGE = '/apps/ee_cloud_transfers/'
ASSETS = ('js/entry.mjs', 'css/transfers.css')


def current_quota(page):
    return page.evaluate('''async () => {
        const response = await fetch('/ocs/v2.php/cloud/user?format=json', {
            headers: { Accept: 'application/json', 'OCS-APIRequest': 'true' },
            cache: 'no-store',
        });
        if (!response.ok) throw new Error('The user quota request failed');
        return (await response.json()).ocs.data.quota;
    }''')


def run(credential_path, evidence):
    identity = Credentials.read(credential_path)
    require(re.fullmatch(r'qa-quota-live-[a-f0-9]{10}', identity.username), 'Use a dedicated production QA account.')
    password = base64.b64decode(identity.authorization.split(' ', 1)[1]).decode().split(':', 1)[1]
    pin = verified_leaf_pin()
    filename = 'quota-live-' + secrets.token_hex(5) + '.bin'
    contents = b'\x6b' * (2 * 1024 * 1024)
    source_sha = hashlib.sha256(contents).hexdigest()
    assets = {}
    with sync_playwright() as api:
        browser = api.chromium.launch(args=[
            '--no-proxy-server', f'--host-resolver-rules=MAP {HOST} {BRIDGE[0]}:{BRIDGE[1]}',
            f'--ignore-certificate-errors-spki-list={pin}',
        ])
        page = browser.new_page(viewport={'width': 390, 'height': 844}, locale='en-US', service_workers='block')
        page.route('**/*', lambda route: route.continue_()
                   if route.request.url.startswith(URL + '/') and route.request.method != 'DELETE' else route.abort())
        page.goto(URL + '/login', wait_until='domcontentloaded')
        page.locator('input[name=user]:visible').fill(identity.username)
        page.locator('input[type=password]:visible').fill(password)
        page.locator('form:has(input[type=password]:visible) button[type=submit]').click()
        page.wait_for_url(lambda url: urlsplit(url).path.removeprefix('/index.php').startswith('/apps/'))

        def record(response):
            path = urlsplit(response.url).path
            for asset in ASSETS:
                if path.endswith('/ee_cloud_transfers/' + asset) and response.ok:
                    assets[asset] = hashlib.sha256(response.body()).hexdigest()

        page.on('response', record)
        page.goto(URL + TRANSFER_PAGE, wait_until='networkidle')
        readout = page.locator('#ee-transfer-storage-status')
        expect(readout).to_have_text(re.compile(r'left in .* quota'))
        initial_text = readout.inner_text()
        before = current_quota(page)
        require(before['quota'] == 64 * 1024 * 1024 and before['quota'] - before['used'] >= len(contents),
                'The 64 MiB QA account needs room for the upload alongside its starter files.')
        for asset in ASSETS:
            deployed = (ROOT / 'apps/ee_cloud_transfers' / asset).read_bytes()
            require(assets.get(asset) == hashlib.sha256(deployed).hexdigest(), f'Live asset did not match {asset}.')

        with page.expect_file_chooser() as upload:
            page.get_by_role('button', name='Choose files', exact=True).click()
        upload.value.set_files({'name': filename, 'mimeType': 'application/octet-stream', 'buffer': contents})
        page.get_by_role('button', name='Start uploads', exact=True).click()
        expect(page.locator('[data-transfer-id]').filter(has_text=filename)).to_have_attribute(
            'data-state', 'done', timeout=35000,
        )
        expect(readout).not_to_have_text(initial_text, timeout=12000)
        after = current_quota(page)
        require(after['quota'] == before['quota'] and after['used'] - before['used'] == len(contents),
                'The signed quota API did not reflect the completed upload.')
        payload = page.evaluate('''async path => {
            const response = await fetch(path, { cache: 'no-store' });
            if (!response.ok) throw new Error('The uploaded bytes are unavailable');
            const hash = await crypto.subtle.digest('SHA-256', await response.arrayBuffer());
            return Array.from(new Uint8Array(hash), b => b.toString(16).padStart(2, '0')).join('');
        }''', f'/remote.php/dav/files/{identity.username}/{filename}')
        require(payload == source_sha, 'The uploaded fixture failed its SHA-256 verification.')
        readout.screenshot(path=evidence / 'quota-mobile.png')
        (evidence / 'result.json').write_text(json.dumps({
            'upload_bytes': len(contents), 'upload_sha256': source_sha,
            'initial_text': initial_text, 'refreshed_text': readout.inner_text(), 'asset_hashes': assets,
        }, indent=2) + '\n')
        browser.close()
    print('Live private HTTPS quota readout refreshed after a checksum-verified upload. Both served assets matched.')


if __name__ == '__main__':
    if len(sys.argv) != 3:
        raise SystemExit('Usage: transfer_quota_live.py private-qa-credentials.json private-evidence-directory')
    try:
        run(Path(sys.argv[1]), Path(sys.argv[2]))
    except Exception as error:
        line = next((frame.lineno for frame in reversed(traceback.extract_tb(error.__traceback__))
                     if frame.filename == __file__), 0)
        print(f'Production quota check failed on line {line} ({type(error).__name__}).', file=sys.stderr)
        raise SystemExit(1) from None

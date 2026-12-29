"""Exercise the Transfers account quota summary on the fixed loopback stage.

Run with the repository's Playwright environment. The browser substitutes
candidate assets from this checkout. Two generated users and their fixtures
remain in staging. Screenshots are saved to an owner-private directory.
"""

import base64
import hashlib
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
import tempfile
from urllib.parse import quote, urlsplit

from playwright.sync_api import Error as BrowserError, expect, sync_playwright

from sharing_smoke import OCS_HEADERS, Shares
from transfer_safety_stage import STAGE, StageDAV, stage_ready
from webdav_smoke import Credentials, MIB, SmokeError, require


APP = Path(__file__).resolve().parent.parent / 'apps/ee_cloud_transfers'
PAGE = '/apps/ee_cloud_transfers/'
ASSET_PREFIX = '/custom_apps/ee_cloud_transfers/'
CURRENT = '/ocs/v2.php/cloud/user'
STAGE_APP = 'ee-clouddrive-stage-app-1'
STATE = Path.home() / '.local/share/ee-clouddrive/stage'


def occ(*options, password=None):
    args = ['docker', 'exec', '-i', '--user', 'www-data', STAGE_APP]
    if password is not None:
        args += ['sh', '-ec', 'IFS= read -r NC_PASS; export NC_PASS; exec php occ "$@"', 'qa-storage']
    else:
        args += ['php', 'occ']
    result = subprocess.run(args + list(options), input=password + '\n' if password is not None else None,
                            text=True, capture_output=True, timeout=30)
    require(result.returncode == 0, 'Could not set up a synthetic staging account.')


def account(quota):
    name = 'qa-storage-' + secrets.token_hex(6)
    secret = secrets.token_urlsafe(32)
    occ('user:add', '--display-name=Synthetic storage QA', '--password-from-env', '--no-interaction',
        name, password=secret)
    occ('user:setting', name, 'files', 'quota', quota)
    auth = base64.b64encode(f'{name}:{secret}'.encode()).decode()
    return Credentials(name, 'Basic ' + auth), secret


def own_data(dav, user):
    with dav.request('GET', CURRENT + '?format=json', user, (200,), headers=OCS_HEADERS) as response:
        result = json.load(response)['ocs']
    require(result['meta']['status'] == 'ok' and result['data']['id'] == user.username,
            'The staging OCS route did not return the signed-in user.')
    return result['data']


def summary(quota):
    def units(value):
        for unit in ('B', 'KiB', 'MiB', 'GiB', 'TiB'):
            if value < 1024 or unit == 'TiB':
                return f'{value:,.1f}'.removesuffix('.0') + ' ' + unit
            value /= 1024

    limit = quota['quota']
    return units(max(0, limit - quota['used'])) + ' left in ' + units(limit) + ' quota'


def candidate_routes(page):
    template = (APP / 'templates/index.php').read_text()
    match = re.search(r'<p class="ee-transfer-storage">.*?</p>', template, re.S)
    require(match is not None, 'Could not find the candidate quota summary markup.')
    assets = {
        ASSET_PREFIX + 'js/entry.mjs': (APP / 'js/entry.mjs', 'text/javascript'),
        ASSET_PREFIX + 'css/transfers.css': (APP / 'css/transfers.css', 'text/css'),
    }
    settings = {'quota_result': None, 'hold_next': False, 'held': None}
    seen = set()

    def intercept(route):
        url = route.request.url
        path = urlsplit(url).path.removeprefix('/index.php')
        method = route.request.method
        if not url.startswith(STAGE + '/') or method == 'DELETE':
            return route.abort()
        if path in assets:
            file, mime = assets[path]
            seen.add(path)
            return route.fulfill(body=file.read_text(), content_type=mime)
        if path == PAGE and method == 'GET':
            response = route.fetch(max_redirects=0)
            if response.status == 200:
                html = response.text()
                if 'id="ee-transfer-storage-status"' not in html:
                    before = '<div class="ee-transfer-drop" id="ee-transfer-drop">'
                    require(html.count(before) == 1, 'Could not insert the candidate markup.')
                    html = html.replace(before, match[0] + '\n    ' + before)
                return route.fulfill(response=response, body=html)
            return route.fulfill(response=response)
        if path == CURRENT and method == 'GET':
            if settings['hold_next']:
                settings['hold_next'] = False
                settings['held'] = route
                return
            if settings['quota_result'] is not None:
                return route.fulfill(**settings['quota_result'])
        return route.continue_()

    page.route('**/*', intercept)
    return settings, seen


def sign_in(page, user, secret):
    page.goto(STAGE + '/login')
    page.locator('input[name=user]:visible').fill(user.username)
    page.locator('input[type=password]:visible').fill(secret)
    page.locator('form:has(input[type=password]:visible) button[type=submit]').click()
    page.wait_for_url(lambda address: urlsplit(address).path.startswith('/apps/'))
    candidate = candidate_routes(page)
    page.goto(STAGE + PAGE)
    return candidate


def quota_payload(data):
    return {'ocs': {'meta': {'status': 'ok', 'statuscode': 200}, 'data': data}}


def main():
    dav = StageDAV()
    stage_ready(dav)
    owner, owner_password = account('256 MB')
    peer, peer_password = account('512 MB')
    owner_before, peer_before = (own_data(dav, user) for user in (owner, peer))
    require(owner_before['quota']['quota'] == 256 * MIB and peer_before['quota']['quota'] == 512 * MIB,
            'The two synthetic quotas were not set correctly.')
    dav.send('GET', '/ocs/v2.php/cloud/users/' + quote(peer.username) + '?format=json',
             owner, (401, 403, 404), headers=OCS_HEADERS, label='The account cannot read a peer quota')

    marker = secrets.token_hex(5)
    folder = 'Shared quota ' + marker
    dav.send('MKCOL', dav.path('files', peer, folder), peer, (201,), label='Create shared synthetic destination')
    shares = Shares(dav)
    share, _ = shares.create(peer, '/' + folder, 0, set(), shareWith=owner.username, permissions=15)
    pending = shares.call('GET', owner, '/pending', label='List synthetic invitations')
    if any(str(item['id']) == share for item in pending or []):
        shares.call('POST', owner, '/pending/' + share, label='Accept synthetic invitation')

    require(STATE.is_dir() and not STATE.is_symlink() and STATE.stat().st_mode & 0o077 == 0,
            'Expected a private staging state directory for screenshots.')
    artifacts = Path(tempfile.mkdtemp(prefix='transfer-quota-', dir=STATE))
    with sync_playwright() as api:
        browser = api.chromium.launch(args=['--no-proxy-server'])
        page = browser.new_page(locale='en-US', viewport={'width': 1080, 'height': 760})
        settings, seen = sign_in(page, owner, owner_password)
        readout = page.locator('#ee-transfer-storage-status')
        expect(readout).to_have_text(summary(owner_before['quota']))
        require(ASSET_PREFIX + 'js/entry.mjs' in seen and ASSET_PREFIX + 'css/transfers.css' in seen,
                'The browser did not load both candidate assets.')
        expect(page.locator('.ee-transfer-storage strong')).to_have_text('My files')
        page.locator('#ee-transfers').screenshot(path=artifacts / 'quota-desktop.png')

        page.get_by_role('button', name='Browse folders').click()
        dialog = page.get_by_role('dialog', name='Choose a destination')
        dialog.get_by_role('button', name=folder, exact=True).click()
        dialog.get_by_role('button', name='Use this folder').click()
        expect(page.get_by_role('textbox', name='Destination folder')).to_have_value(folder)
        expect(readout).to_have_text(summary(owner_before['quota']))
        page.set_viewport_size({'width': 320, 'height': 790})
        page.emulate_media(color_scheme='dark')
        require(page.locator('#ee-transfers').evaluate('el => el.scrollWidth <= el.clientWidth + 1'),
                'The Transfers view overflowed the narrow viewport.')
        page.locator('#ee-transfers').screenshot(path=artifacts / 'quota-shared-phone.png')

        peer_page = browser.new_page(locale='en-US')
        sign_in(peer_page, peer, peer_password)
        expect(peer_page.locator('#ee-transfer-storage-status')).to_have_text(summary(peer_before['quota']))
        for response in (
            {'status': 403},
            {'json': quota_payload({'id': owner.username, 'quota': {'quota': 256 * MIB, 'used': -2}})},
            {'json': quota_payload(peer_before)},
        ):
            settings['quota_result'] = response
            page.reload()
            expect(readout).to_have_text('Quota information unavailable')
            expect(page.get_by_role('button', name='Choose files')).to_be_enabled()

        settings.update(quota_result=None, hold_next=True)
        page.reload(wait_until='domcontentloaded')
        expect(readout).to_have_text('Checking quota…')
        payload = hashlib.shake_256(marker.encode()).digest(4 * MIB)
        name = 'Own quota ' + marker + '.bin'
        page.locator('#ee-transfer-files-input').set_input_files(
            {'name': name, 'mimeType': 'application/octet-stream', 'buffer': payload})
        page.get_by_role('button', name='Start uploads').click()
        expect(page.locator('#ee-transfer-items [data-part=state]')).to_have_text('Complete', timeout=30000)
        owner_after = own_data(dav, owner)
        require(owner_after['quota']['used'] == owner_before['quota']['used'] + len(payload),
                'The quota backend did not record the completed upload size.')
        expect(readout).to_have_text(summary(owner_after['quota']))
        require(settings['held'] is not None, 'The earlier quota response was not delayed.')
        try:
            settings['held'].fulfill(json=quota_payload(owner_before))
        except BrowserError:
            # Chromium may already have released the aborted route.
            pass
        expect(readout).to_have_text(summary(owner_after['quota']))
        dav.checksum(dav.path('files', owner, name), owner, len(payload), hashlib.sha256(payload).hexdigest())

        occ('user:setting', peer.username, 'files', 'quota', 'none')
        require(own_data(dav, peer)['quota']['quota'] == -3, 'The unlimited quota marker did not match.')
        peer_page.reload()
        expect(peer_page.locator('#ee-transfer-storage-status')).to_have_text('No account quota')
        browser.close()
    print('Staging quota states, shared destination scope, stale response protection and upload SHA-256 passed.')
    print(f'Private QA screenshots saved in {artifacts}')


if __name__ == '__main__':
    try:
        main()
    except SmokeError as error:
        sys.exit(str(error))
    except Exception as error:
        sys.exit(f'Transfers quota check failed with {type(error).__name__}.')

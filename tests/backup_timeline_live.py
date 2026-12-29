#!/usr/bin/env python3
"""Verify the production backup timeline and administrator ACL through the private test bridge."""

import argparse
import base64
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import stat
import subprocess
import sys
import traceback
from urllib.parse import urlsplit

from playwright.sync_api import sync_playwright

from browser_smoke import BRIDGE, HOST, URL, verify_peer
from webdav_smoke import Credentials, require, SmokeError


STATE = Path.home() / '.local/share/ee-clouddrive/production'
ADMIN_QA = STATE / 'qa/admin.json'
SNAPSHOT = STATE / 'dashboard/host-snapshot.json'
ADMIN_PAGE = '/settings/admin/ee_nas_status'
OUTCOMES = {'verified': 'Verified', 'failed': 'Check failed', 'deferred': 'Deferred'}


def verified_leaf_pin():
    leaf = verify_peer()
    require(leaf, 'No leaf certificate was returned by the verified private peer.')
    pubkey = subprocess.check_output(['openssl', 'x509', '-inform', 'DER', '-pubkey', '-noout'],
                                     input=leaf, timeout=5, stderr=subprocess.DEVNULL)
    spki = subprocess.check_output(['openssl', 'pkey', '-pubin', '-outform', 'DER'], input=pubkey,
                                  timeout=5, stderr=subprocess.DEVNULL)
    return base64.b64encode(hashlib.sha256(spki).digest()).decode('ascii')


def expected_timeline(path):
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW), 'rb') as file:
        metadata = os.fstat(file.fileno())
        require(stat.S_ISREG(metadata.st_mode) and metadata.st_uid == os.getuid(),
                'The sanitized dashboard snapshot must be a regular file owned by the NAS user.')
        raw = file.read(32769)
    require(len(raw) <= 32768, 'The sanitized dashboard snapshot is too large.')
    snapshot = json.loads(raw)
    items = snapshot.get('backup_history')
    require(snapshot.get('schema') == 1 and isinstance(items, list) and 1 <= len(items) <= 8,
            'Publish the deployed dashboard with at least one backup outcome before testing.')
    expected = [{'state': OUTCOMES[entry['status']], 'time': entry['checked_at']} for entry in items]
    require(all(re.fullmatch(r'\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}\+00:00', item['time']) for item in expected),
            'The dashboard snapshot contains an invalid backup timestamp.')
    require(expected == sorted(expected, key=lambda item: item['time'], reverse=True),
            'Dashboard backup outcomes are not ordered newest first.')
    return snapshot['generated_at'], expected


@contextmanager
def browser_session(browser, credentials):
    context = browser.new_context(viewport={'width': 1320, 'height': 900}, service_workers='block',
                                  accept_downloads=False)
    page = context.new_page()

    def restrict(route):
        request = route.request
        path = urlsplit(request.url).path.removeprefix('/index.php')
        authenticated_request = request.method == 'POST' and path == '/login'
        if request.url.startswith(URL + '/') and (request.method in ('GET', 'HEAD') or authenticated_request):
            return route.continue_()
        return route.abort()

    page.route('**/*', restrict)
    try:
        page.goto(URL + '/login', wait_until='domcontentloaded')
        password = base64.b64decode(credentials.authorization.split(' ', 1)[1]).decode().split(':', 1)[1]
        page.locator('input[name=user]:visible').fill(credentials.username)
        page.locator('input[type=password]:visible').fill(password)
        page.locator('form:has(input[type=password]:visible) button[type=submit]').click()
        page.wait_for_url(lambda address: urlsplit(address).path.removeprefix('/index.php').startswith('/apps/'),
                          timeout=24000)
        yield page
    finally:
        page.unroute_all(behavior='wait')
        context.close()


def dashboard_timeline(page, snapshot_path):
    section = page.locator('section[aria-labelledby=ee-nas-backup-history]')
    for _ in range(3):
        response = page.goto(URL + ADMIN_PAGE, wait_until='networkidle')
        status = response.status if response else 'no response'
        require(status == 200, f'The administrator dashboard returned {status}.')
        section.get_by_role('heading', name='Recent backup attempts', exact=True).wait_for(timeout=10000)
        shown = page.locator('.ee-nas-snapshot-time time').get_attribute('datetime')
        generated, expected = expected_timeline(snapshot_path)
        if shown == generated:
            break
    else:
        raise RuntimeError('The dashboard collector refreshed during all snapshot comparisons.')

    rows = section.locator('ul > li').evaluate_all('''items => items.map(item => ({
        state: item.querySelector('strong').textContent.trim(),
        time: item.querySelector('time').getAttribute('datetime'),
    }))''')
    require(rows == expected, 'The rendered timeline differed from the sanitized dashboard snapshot.')
    return section, rows


def run(regular_file, artifacts):
    admin = Credentials.read(ADMIN_QA)
    regular = Credentials.read(regular_file)
    require(re.fullmatch(r'qa-timeline-live-[a-f0-9]{10}', regular.username) and regular.username != admin.username,
            'Provide a dedicated standard production timeline QA account.')
    expected_timeline(SNAPSHOT)
    pin = verified_leaf_pin()
    workspace = artifacts / ('backup-timeline-live-' + secrets.token_hex(5))
    workspace.mkdir(mode=0o700, parents=True)
    with sync_playwright() as api:
        browser = api.chromium.launch(args=[
            '--no-proxy-server', f'--host-resolver-rules=MAP {HOST} {BRIDGE[0]}:{BRIDGE[1]}',
            f'--ignore-certificate-errors-spki-list={pin}',
        ])
        with browser_session(browser, admin) as administrator:
            timeline, rows = dashboard_timeline(administrator, SNAPSHOT)
            for width, color in ((1320, 'light'), (390, 'dark')):
                administrator.set_viewport_size({'width': width, 'height': 900})
                administrator.emulate_media(color_scheme=color)
                require(timeline.evaluate('''section => {
                    const bounds = section.getBoundingClientRect();
                    return bounds.width > 0 && bounds.left >= -1 && bounds.right <= innerWidth + 1
                        && section.scrollWidth <= section.clientWidth + 1;
                }'''), f'The timeline overflowed a {width}-pixel viewport.')
                timeline.screenshot(path=workspace / f'timeline-{width}.png')

        with browser_session(browser, regular) as standard:
            response = standard.goto(URL + ADMIN_PAGE, wait_until='networkidle')
            status = response.status if response else 'no response'
            require(status == 403, f'The standard account received {status} instead of HTTP 403.')
            require(standard.locator('section[aria-labelledby=ee-nas-backup-history]').count() == 0
                    and standard.get_by_role('heading', name='NAS status', exact=True).count() == 0,
                    'The denied dashboard rendered administrator content.')
        browser.close()

    result = {'administrator_status': 200, 'standard_status': 403, 'timeline': rows,
              'viewports_without_overflow': [1320, 390]}
    with (workspace / 'result.json').open('x') as output:
        json.dump(result, output, indent=2)
        output.write('\n')
    print(f'Deployed timeline matched {len(rows)} snapshot entries, fit both widths, and was denied to the standard account.')
    print('Retained sanitized timeline evidence in', workspace)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('regular_credentials', type=Path, help='Private JSON for a dedicated regular production QA account')
    parser.add_argument('artifacts', type=Path, help='Private local evidence directory')
    args = parser.parse_args()
    try:
        run(args.regular_credentials, args.artifacts)
    except SmokeError as error:
        print(f'Production backup timeline check failed. {error}', file=sys.stderr)
        raise SystemExit(1)
    except Exception as error:
        line = next((frame.lineno for frame in reversed(traceback.extract_tb(error.__traceback__))
                     if frame.filename == __file__), 0)
        print(f'Production backup timeline check failed on line {line} ({type(error).__name__}).', file=sys.stderr)
        raise SystemExit(1)

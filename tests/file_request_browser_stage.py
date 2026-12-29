"""Exercise a protected File Drop in Chromium against the loopback-only stage."""

import argparse
from contextlib import closing
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import secrets
import socket
import subprocess
import sys
import traceback
from urllib.parse import quote, unquote, urlsplit

from playwright.sync_api import expect, sync_playwright

from sharing_smoke import DAV_HEADERS, NEW_FILE_HEADERS, Shares, link_credentials, verify_expiration
from tag_privacy_stage import StageDav
from webdav_smoke import Credentials, SmokeError, digest, payload, require


ORIGIN = 'http://127.0.0.1:18880'
STAGE = 'ee-clouddrive-stage-app-1'
DROP = '[data-cy-files-sharing-file-drop]'
PASSWORD = 'input[name=password]:visible'
FILE = 'same-name.txt'
RETRY_FILE = 'interrupted.txt'


def verify_stage():
    app, = json.loads(subprocess.check_output(['docker', 'inspect', STAGE], timeout=10))
    labels = app['Config']['Labels']
    networks = set(app['NetworkSettings']['Networks'])
    require(labels['com.docker.compose.project'] == 'ee-clouddrive-stage'
            and labels['com.docker.compose.service'] == 'app' and app['State']['Running']
            and app['HostConfig']['PortBindings'] == {'80/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '18880'}]}
            and networks and all(name.startswith('ee-clouddrive-stage_') for name in networks),
            'The private stage identity or loopback binding does not match.')


def browser_page(browser, width, rejected):
    page = browser.new_page(viewport={'width': width, 'height': 852}, service_workers='block')
    page.set_default_timeout(12000)

    def allow_local(route):
        request = route.request
        if request.method == 'DELETE':
            rejected.append(request.method)
            return route.abort()
        if not request.url.startswith(ORIGIN + '/'):
            return route.abort()
        return route.continue_()

    page.route('**/*', allow_local)
    return page


def enter_password(page, password):
    field = page.locator(PASSWORD)
    expect(field).to_be_visible()
    field.fill(password)
    with page.expect_navigation(wait_until='domcontentloaded') as result:
        field.press('Enter')
    return result.value.status


def enter_name(page, name):
    field = page.get_by_role('textbox', name='Name', exact=True)
    expect(field).to_be_visible()
    field.fill(name)
    page.get_by_role('button', name='Submit name', exact=True).click()
    expect(field).to_be_hidden()


def submit_file(page, public, content, expected, *, name=FILE, contributor=None):
    def is_upload(response):
        return response.request.method == 'PUT' and urlsplit(response.url).path == public + '/' + name

    picker = page.locator(f'{DROP} input[type=file]:not([webkitdirectory])')
    with page.expect_response(is_upload) as result:
        picker.set_input_files({'name': name, 'mimeType': 'text/plain', 'buffer': content})
    response = result.value
    require(response.status in expected, f'File Drop upload returned HTTP {response.status}.')
    if contributor is not None:
        delivered = unquote(response.request.headers.get('x-nc-nickname', ''))
        require(delivered == contributor, 'File Drop did not send the entered contributor name.')
        expect(page.get_by_role('heading', name='Successfully uploaded files')).to_be_visible()
        expect(page.locator(DROP).get_by_text(name, exact=True)).to_be_visible()
    return response.status


def probe_permissions(dav, public, password, child):
    auth = link_credentials(password)
    with dav.request('PROPFIND', public, auth, (403, 404, 405), headers={**DAV_HEADERS, 'Depth': '1'},
                     label='Contributor directory list') as response:
        listing = response.status
    with dav.request('GET', public + '/' + child, auth, (403, 404, 405), headers=DAV_HEADERS,
                     label='Contributor read of an owner fixture') as response:
        return listing, response.status


def short_upload(dav, public, password, nickname, content):
    account = link_credentials(password)
    with closing(dav.connection()) as connection:
        connection.putrequest('PUT', public + '/' + RETRY_FILE)
        connection.putheader('Authorization', account.authorization)
        connection.putheader('X-Requested-With', 'XMLHttpRequest')
        connection.putheader('If-None-Match', '*')
        connection.putheader('X-NC-Nickname', quote(nickname))
        connection.putheader('Content-Type', 'application/octet-stream')
        connection.putheader('Content-Length', str(len(content)))
        connection.endheaders(content[:16384])
        connection.sock.shutdown(socket.SHUT_WR)
        with connection.getresponse() as response:
            require(response.status == 400, f'The incomplete upload returned HTTP {response.status}.')
            return response.status


def exercise(credentials):
    verify_stage()
    owner = Credentials.read(credentials)
    require(re.fullmatch(r'qa-file-request-[a-f0-9]{12}', owner.username) is not None,
            'Use a fresh stage-only qa-file-request account with a 12-digit hexadecimal suffix.')
    dav = StageDav()
    shares = Shares(dav)
    namespace = 'file-request-browser-' + secrets.token_hex(6)
    expiration = (datetime.now(timezone.utc).date() + timedelta(days=2)).isoformat()
    folder = dav.path('files', owner, namespace)
    private_name = 'owner-only.txt'
    password = 'Qa.7!' + secrets.token_urlsafe(24)
    replacement = 'Qa.7!' + secrets.token_urlsafe(24)
    retry_fixture = payload(namespace, 4, 131071)
    fixtures = {
        private_name: payload(namespace, 0, 2717),
        'QA Alice': payload(namespace, 1, 4558),
        'QA Bob': payload(namespace, 2, 6331),
        'QA Carol': payload(namespace, 3, 4189),
    }

    dav.send('MKCOL', folder, owner, (201,), label='Create generated File Drop')
    dav.send('PUT', folder + '/' + private_name, owner, (201,), headers=NEW_FILE_HEADERS,
             body=fixtures[private_name], label='Seed a file only the owner may read')
    share_id, record = shares.create(owner, '/' + namespace, 3, set(), permissions=4, password=password,
                                    expireDate=expiration, attributes=json.dumps([
                                        {'scope': 'fileRequest', 'key': 'enabled', 'value': True},
                                    ]))
    public = shares.public_path(record)
    link = ORIGIN + '/s/' + public.rsplit('/', 1)[1]
    require(str(record['permissions']) == '4', 'The generated share is not upload-only.')
    verify_expiration(record, expiration)
    rejected = []

    with sync_playwright() as api:
        browser = api.chromium.launch(args=['--no-proxy-server'])
        alice = browser_page(browser, 390, rejected)
        gate = alice.goto(link, wait_until='domcontentloaded').status
        require(gate == 200, f'The anonymous password page returned HTTP {gate}.')
        expect(alice.locator(PASSWORD)).to_be_visible()
        expect(alice.locator(DROP)).to_have_count(0)
        wrong = enter_password(alice, 'Wrong.' + secrets.token_urlsafe(12))
        require(wrong in (200, 401, 403), f'Wrong browser password returned HTTP {wrong}.')
        expect(alice.locator(PASSWORD)).to_be_visible()
        expect(alice.locator(DROP)).to_have_count(0)
        enter_password(alice, password)
        enter_name(alice, 'QA Alice')
        expect(alice.locator(DROP).get_by_text(private_name, exact=True)).to_have_count(0)
        alice_status = submit_file(alice, public, fixtures['QA Alice'], (201,), contributor='QA Alice')
        partial = short_upload(dav, public, password, 'QA Alice', retry_fixture)
        retry_target = dav.path('files', owner, namespace, 'QA Alice', RETRY_FILE)
        dav.send('HEAD', retry_target, owner, (404,), label='Incomplete upload did not create a file')
        retried = submit_file(alice, public, retry_fixture, (201,), name=RETRY_FILE, contributor='QA Alice')

        bob = browser_page(browser, 1200, rejected)
        bob.goto(link, wait_until='domcontentloaded')
        enter_password(bob, password)
        enter_name(bob, 'QA Bob')
        expect(bob.locator(DROP).get_by_text(FILE, exact=True)).to_have_count(0)
        expect(bob.locator(DROP).get_by_text(private_name, exact=True)).to_have_count(0)
        bob_status = submit_file(bob, public, fixtures['QA Bob'], (201,), contributor='QA Bob')
        propfind, download = probe_permissions(dav, public, password, private_name)

        rotated = shares.call('PUT', owner, '/' + share_id, form={'password': replacement}, label='Rotate share password')
        require(shares.public_path(rotated) == public and str(rotated['permissions']) == '4',
                'Password rotation changed the generated link or permissions.')
        verify_expiration(rotated, expiration)
        stale = submit_file(alice, public, fixtures['QA Alice'], (401,), name='stale-browser.txt')
        alice.goto(link, wait_until='domcontentloaded')
        expect(alice.locator(PASSWORD)).to_be_visible()
        expect(alice.locator(DROP)).to_have_count(0)
        with dav.request('PUT', public + '/stale-basic.txt', link_credentials(password), (401,),
                         headers={**DAV_HEADERS, **NEW_FILE_HEADERS, 'X-NC-Nickname': 'QA Alice'},
                         body=fixtures['QA Alice'], label='Old File Drop Basic credential') as response:
            old_basic = response.status

        carol = browser_page(browser, 390, rejected)
        carol.goto(link, wait_until='domcontentloaded')
        enter_password(carol, replacement)
        enter_name(carol, 'QA Carol')
        expect(carol.locator(DROP).get_by_text(FILE, exact=True)).to_have_count(0)
        carol_status = submit_file(carol, public, fixtures['QA Carol'], (201,), contributor='QA Carol')
        browser_version = browser.version
        browser.close()

    require(not rejected, 'The browser attempted to send DELETE.')
    expected_children = {private_name} | {name for name in fixtures if name != private_name}
    children = {unquote(path).rstrip('/').rsplit('/', 1)[1] for path in dav.lookup(folder, owner)
                if path.rstrip('/') != folder}
    require(children == expected_children, 'The owner inbox contents differ from the generated fixtures.')
    for name, content in fixtures.items():
        path = folder + '/' + private_name if name == private_name else dav.path('files', owner, namespace, name, FILE)
        dav.checksum(path, owner, len(content), digest(content))
    for denied_name in ('stale-browser.txt', 'stale-basic.txt'):
        dav.send('HEAD', dav.path('files', owner, namespace, 'QA Alice', denied_name), owner, (404,),
                 label='Rejected stale upload is absent from the owner inbox')
    dav.checksum(retry_target, owner, len(retry_fixture), digest(retry_fixture))
    return {'browser': browser_version, 'anonymous_landing_http': gate, 'wrong_password_http': wrong,
            'old_browser_upload_http': stale, 'old_basic_upload_http': old_basic, 'list_http': propfind,
            'other_file_read_http': download, 'upload_http': [alice_status, bob_status, carol_status],
            'short_upload_http': partial, 'retry_http': retried, 'retry_sha256': digest(retry_fixture),
            'owner_sha256': {name: digest(content) for name, content in fixtures.items()}}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('credentials', type=Path)
    parser.add_argument('--evidence', type=Path)
    args = parser.parse_args()
    try:
        result = json.dumps(exercise(args.credentials), indent=2)
        if args.evidence:
            os.umask(0o077)
            with args.evidence.open('x') as evidence:
                evidence.write(result + '\n')
        print(result)
    except SmokeError as error:
        raise SystemExit(str(error)) from None
    except Exception as error:
        # Browser errors can include the generated share URL or credential fields.
        frame = traceback.extract_tb(error.__traceback__)[-1]
        print(f'File Drop failed in {frame.name} at line {frame.lineno} ({type(error).__name__}).', file=sys.stderr)
        raise SystemExit(1) from None


if __name__ == '__main__':
    main()

"""Verify the native-client login, scoped session and revocation on loopback."""
import base64
import json
from pathlib import Path
import sys
from urllib.parse import quote

from playwright.sync_api import sync_playwright


URL = 'http://127.0.0.1:18880'


def verify(account):
    assert account['username'].startswith('qa-queue-')
    with sync_playwright() as api:
        browser = api.chromium.launch(args=['--no-proxy-server'])
        page = browser.new_page()
        page.route('**/*', lambda route: route.continue_()
                   if route.request.url.startswith(URL + '/') else route.abort())
        client = api.request.new_context(base_url=URL, user_agent='CloudDrive QA desktop login check')
        session = client.post('/index.php/login/v2', max_redirects=0)
        assert session.status == 200, 'Create client login'
        flow = session.json()
        poll = flow['poll']['endpoint']
        login = flow['login']
        assert poll in (URL + '/login/v2/poll', URL + '/index.php/login/v2/poll')
        assert login.startswith((URL + '/login/v2/flow/', URL + '/index.php/login/v2/flow/'))
        form = {'token': flow['poll']['token']}
        assert client.post(poll, form=form, max_redirects=0).status == 404, 'Unapproved device'

        page.goto(login)
        page.get_by_role('button', name='Log in', exact=True).first.click()
        page.locator('input[name=user]:visible').fill(account['username'])
        page.locator('input[type=password]:visible').fill(account['password'])
        page.locator('form:has(input[type=password]:visible) button[type=submit]').click()
        page.get_by_role('button', name='Grant access', exact=True).click()

        response = client.post(poll, form=form, max_redirects=0)
        assert response.status == 200, 'Approved device'
        device = response.json()
        assert device['server'].rstrip('/') == URL
        assert device['loginName'] == account['username']
        assert device['appPassword'] != account['password']
        credentials = f"{device['loginName']}:{device['appPassword']}".encode()
        headers = {'Authorization': 'Basic ' + base64.b64encode(credentials).decode()}
        dav = '/remote.php/dav/files/' + quote(account['username'], safe='') + '/'
        settings = '/ocs/v2.php/core/apppassword'
        ocs_headers = {**headers, 'OCS-APIRequest': 'true'}
        try:
            assert client.post(poll, form=form, max_redirects=0).status == 404, 'One-time poll'
            read = client.fetch(dav, method='PROPFIND', headers={**headers, 'Depth': '0'}, max_redirects=0)
            assert read.status == 207, 'Approved client has file access'
        finally:
            revoked = client.delete(settings, headers=ocs_headers, max_redirects=0)
            assert revoked.status == 200, 'Revoke the generated test credential'
        rejected = client.fetch(dav, method='PROPFIND', headers={**headers, 'Depth': '0'}, max_redirects=0)
        assert rejected.status == 401, 'Revoked client loses file access'
        browser.close()
        client.dispose()
    print('Device login required browser approval. Its one-time credential worked and revocation blocked WebDAV.')


if __name__ == '__main__':
    if len(sys.argv) != 2:
        raise SystemExit('Usage: device_login_stage.py staging-queue-account.json')
    try:
        verify(json.loads(Path(sys.argv[1]).read_text()))
    except Exception as error:
        # Playwright exceptions can include headers or the device approval URL.
        print(f'Device login check failed ({type(error).__name__}).', file=sys.stderr)
        raise SystemExit(1)

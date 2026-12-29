"""Verify browser session disconnect and logout on the loopback stage."""

import json
from pathlib import Path
import re
import sys
import time
import traceback
from urllib.parse import urlsplit

from playwright.sync_api import expect, sync_playwright


ORIGIN = 'http://127.0.0.1:18880'
FILES = ORIGIN + '/apps/files/'


def sign_in(browser, account, user_agent=None):
    page = browser.new_page(user_agent=user_agent)
    page.route('**/*', lambda route: route.continue_()
               if route.request.url.startswith(ORIGIN + '/') else route.abort())
    page.goto(ORIGIN + '/login')
    page.locator('input[name=user]:visible').fill(account['username'])
    page.locator('input[type=password]:visible').fill(account['password'])
    page.locator('form:has(input[type=password]:visible) button[type=submit]').click()
    page.wait_for_url(lambda address: urlsplit(address).path.startswith('/apps/'))
    return page


def assert_files_available(page):
    assert page.request.get(FILES, max_redirects=0).status == 200, 'Files access must be active'


def assert_signed_out(page, wait_seconds=0):
    deadline = time.monotonic() + wait_seconds
    while True:
        page.goto(FILES, wait_until='domcontentloaded')
        if urlsplit(page.url).path.removeprefix('/index.php') == '/login':
            break
        assert time.monotonic() < deadline, 'Files must return to sign-in'
        page.wait_for_timeout(1000)
    expect(page.locator('input[name=user]:visible')).to_be_visible()


def verify(account):
    assert re.fullmatch(r'qa-session-[a-z0-9-]+', account['username']), 'Use a fresh QA account'
    with sync_playwright() as api:
        browser = api.chromium.launch(args=['--no-proxy-server'])
        # Distinguish the two Chromium test contexts in Nextcloud's session list.
        other = sign_in(browser, account, 'Mozilla/5.0 (X11; Linux x86_64) Gecko/20100101 Firefox/147.0')
        current = sign_in(browser, account)
        assert_files_available(other)
        assert_files_available(current)

        current.goto(ORIGIN + '/settings/user/security')
        target = current.get_by_role('row', name=re.compile(r'Firefox.*147'))
        expect(target).to_have_count(1)
        target.get_by_role('button', name='Device settings').click()
        current.get_by_role('menuitem', name='Revoke', exact=True).click()
        current.get_by_role('dialog').get_by_role('button', name='Revoke', exact=True).click()
        password_prompt = current.get_by_role('dialog', name='Authentication required')
        password_prompt.locator('input[type=password]').fill(account['password'])
        with current.expect_response(lambda reply: reply.request.method == 'DELETE'
                                     and '/settings/personal/authtokens/' in urlsplit(reply.url).path) as result:
            password_prompt.get_by_role('button', name='Confirm', exact=True).click()
        assert result.value.ok, 'Browser session revocation must succeed on the server'
        expect(target).to_have_count(0)
        # A browser worker may retain the upstream ten-second token cache.
        assert_signed_out(other, wait_seconds=20)
        assert_files_available(current)

        current.get_by_role('button', name='Settings menu', exact=True).click()
        current.get_by_text('Log out', exact=True).click()
        assert_signed_out(current)
        browser.close()
    print('Disconnect closed the selected browser session only. Logging out returned the current browser to sign-in.')


if __name__ == '__main__':
    if len(sys.argv) != 2:
        raise SystemExit('Usage: browser_sessions_stage.py fresh-stage-session-account.json')
    try:
        verify(json.loads(Path(sys.argv[1]).read_text()))
    except Exception as error:
        # Browser errors can include request URLs and settings data.
        check = traceback.extract_tb(error.__traceback__)[-1]
        print(f'Browser session check failed in {check.name} at line {check.lineno} ({type(error).__name__}).',
              file=sys.stderr)
        raise SystemExit(1)

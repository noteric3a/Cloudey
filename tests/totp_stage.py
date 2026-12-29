"""Exercise TOTP enrollment and login with a loopback-only staging account."""
import base64
import hmac
import json
from pathlib import Path
import struct
import sys
import time
from urllib.parse import parse_qs, urlsplit
from playwright.sync_api import sync_playwright

URL = "http://127.0.0.1:18880"

def current_code(key, algorithm):
    counter = int(time.time()) // 30
    digest = hmac.digest(key, struct.pack(">Q", counter), algorithm.lower())
    offset = digest[-1] & 15
    value = int.from_bytes(digest[offset:offset + 4], "big") & 0x7FFFFFFF
    return f"{value % 1_000_000:06}"

def login(page, account):
    page.route("**/*", lambda route: route.continue_()
               if route.request.url.startswith(URL + "/") else route.abort())
    page.goto(URL + "/login")
    page.locator("input[name=user]:visible").fill(account["username"])
    page.locator("input[type=password]:visible").fill(account["password"])
    page.locator("form:has(input[type=password]:visible) button[type=submit]").click()

def files_path(address):
    return urlsplit(address).path.startswith("/apps/")

def submit_recovery_code(browser, account, recovery_code):
    page = browser.new_page()
    login(page, account)
    page.wait_for_url(lambda address: "challenge" in urlsplit(address).path)
    page.locator('a[href*="/challenge/backup_codes"]').click()
    form = page.locator('form.challenge-form')
    form.locator('input[name=challenge]').fill(recovery_code)
    form.get_by_role('button', name='Submit', exact=True).click()
    return page

def verify(account):
    assert account["username"].startswith("qa-mfa-")
    with sync_playwright() as api:
        browser = api.chromium.launch()
        page = browser.new_page()
        login(page, account)
        page.wait_for_url(files_path)
        page.goto(URL + "/settings/user/security", wait_until="domcontentloaded")
        token = page.evaluate("window.OC?.requestToken || document.documentElement.dataset.requesttoken")
        assert token
        headers = {"requesttoken": token, "X-Requested-With": "XMLHttpRequest"}
        result = page.request.post(URL + "/login/confirm", headers=headers, data={"password": account["password"]})
        assert result.ok, result.status
        setup = URL + "/apps/twofactor_totp/settings/enable"
        enrollment = page.request.post(setup, headers=headers, data={"state": 1})
        assert enrollment.ok, enrollment.status
        payload = enrollment.json()
        algorithm = parse_qs(urlsplit(payload["qrUrl"]).query)["algorithm"][0]
        assert algorithm in {"SHA1", "SHA256", "SHA512"}
        encoded = payload["secret"]
        key = base64.b32decode(encoded + "=" * (-len(encoded) % 8), casefold=True)
        enabled = page.request.post(setup, headers=headers,
                                    data={"state": 2, "code": current_code(key, algorithm)})
        assert enabled.ok and enabled.json()["state"] == 2
        recovery = page.request.post(URL + '/apps/twofactor_backupcodes/settings/create', headers=headers)
        assert recovery.ok, 'Generate recovery codes for the signed-in QA account'
        codes = recovery.json()['codes']
        assert len(codes) == len(set(codes)) == 10
        page.context.close()

        fresh = browser.new_page()
        login(fresh, account)
        fresh.wait_for_url(lambda address: "challenge" in urlsplit(address).path)
        challenge = fresh.locator("input[name=challenge]")
        if not challenge.count():
            fresh.get_by_text("TOTP", exact=False).first.click()
        challenge.wait_for()
        response = fresh.request.get(URL + "/apps/files/", max_redirects=0)
        assert response.status in (302, 303, 401, 403), response.status
        time.sleep(31 - time.time() % 30)
        challenge.fill(current_code(key, algorithm))
        fresh.locator("form.totp-form button[type=submit]").click()
        fresh.wait_for_url(files_path, timeout=16000)
        assert fresh.request.get(URL + "/apps/files/").ok
        print("A fresh account session required TOTP before granting access to Files.")
        fresh.context.close()

        recovered = submit_recovery_code(browser, account, codes[0])
        recovered.wait_for_url(files_path, timeout=16000)
        assert recovered.request.get(URL + '/apps/files/', max_redirects=0).status == 200
        recovered.context.close()
        reused = submit_recovery_code(browser, account, codes[0])
        assert 'challenge/backup_codes' in urlsplit(reused.url).path
        assert reused.request.get(URL + '/apps/files/', max_redirects=0).status in (302, 303, 401, 403)
        reused.context.close()
        print('One recovery code granted file access exactly once.')
        browser.close()

if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: totp_stage.py staging-test-account.json")
    try:
        verify(json.loads(Path(sys.argv[1]).read_text()))
    except Exception as error:
        # Browser diagnostics may include authenticator secrets or recovery codes.
        print(f'Two-factor check failed ({type(error).__name__}).', file=sys.stderr)
        raise SystemExit(1)

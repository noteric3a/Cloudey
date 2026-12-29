"""Verify that the live NAS settings section is restricted to full administrators."""
import json
import os
from pathlib import Path
import sys
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright
from browser_smoke import URL, HOST, verify_peer

def run(credential_paths):
    verify_peer()
    with sync_playwright() as api:
        browser = api.chromium.launch(args=[
            f"--host-resolver-rules=MAP {HOST} 127.0.0.1:19445", "--no-proxy-server",
        ])
        for filename, admin in zip(credential_paths, (True, False), strict=True):
            context = browser.new_context(ignore_https_errors=True, viewport={"width":1320, "height":900})
            page = context.new_page()
            page.route("**/*", lambda route: route.continue_()
                       if route.request.url.startswith(URL + "/") else route.abort())
            data = json.loads(Path(filename).read_text())
            page.goto(URL + "/login")
            page.locator("input[name=user]:visible").fill(data["username"])
            page.locator("input[type=password]:visible").fill(data["password"])
            page.locator("form:has(input[type=password]:visible) button[type=submit]").click()
            page.wait_for_url(lambda address: urlsplit(address).path.startswith("/apps/"), timeout=24000)
            response = page.goto(URL + "/settings/admin/ee_nas_status", wait_until="networkidle")
            heading = page.get_by_role("heading", name="NAS status", exact=True)
            if admin:
                heading.wait_for(timeout=10000)
                assert page.get_by_text("Host activity during the sample").is_visible()
                assert page.get_by_text("Seagate 12 TB", exact=True).is_visible()
                if os.environ.get('CLOUD_CHECK_ADMIN_ALERT') == 'yes':
                    assert page.get_by_text('Last verified', exact=False).is_visible()
                    alert = page.evaluate('''async () => {
                        const response = await fetch('/ocs/v2.php/apps/notifications/api/v2/notifications', {
                            headers: { 'OCS-APIRequest': 'true', Accept: 'application/json' },
                        });
                        if (!response.ok) return false;
                        const { ocs } = await response.json();
                        return ocs.data.some(item => item.subject === 'CloudDrive NAS needs attention');
                    }''')
                    assert alert, 'Private NAS administrator alert was missing'
                    print('Verified the NAS alert in the administrator account')
                for width, theme in ((1320, "light"), (390, "dark")):
                    page.set_viewport_size({"width": width, "height": 900})
                    page.emulate_media(color_scheme=theme)
                    page.wait_for_timeout(350)
                    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth+2"), (width, theme)
                    page.screenshot(path=f"artifacts/admin-{width}-{theme}.png")
                print("Verified live administrator dashboard with drive readings")
            else:
                assert heading.count() == 0
                assert "Seagate 12 TB" not in page.content()
                print("Regular account denied administrator dashboard", response.status)
            context.close()
        browser.close()

if __name__ == "__main__":
    if len(sys.argv) != 3:
        raise SystemExit("Usage: admin_browser.py admin-credentials.json account-credentials.json")
    try:
        run(sys.argv[1:])
    except Exception as error:
        print(f'NAS dashboard check failed ({type(error).__name__}).', file=sys.stderr)
        raise SystemExit(1)

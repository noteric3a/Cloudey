"""Interrupt a synthetic browser upload, reload, reselect and verify the bytes."""
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import sys
from urllib.parse import quote, urlsplit
from playwright.sync_api import sync_playwright
from browser_smoke import URL, HOST, verify_peer

PRODUCTION = os.environ.get("CLOUD_TEST_PRODUCTION") == "yes"
LOCAL = URL if PRODUCTION else "http://127.0.0.1:18880"

def run(secret):
    if PRODUCTION:
        assert secret["username"] == "cloud-qa-b"
        verify_peer()
    else:
        assert secret["username"].startswith("qa-queue-")
    nonce = secrets.token_hex(6)
    path = Path("artifacts") / ("queue-" + nonce + ".bin")
    path.parent.mkdir(mode=0o700, exist_ok=True)
    content = hashlib.shake_256(nonce.encode()).digest(33 * 1024**2 + 123)
    with path.open("xb") as output:
        output.write(content)
    digest = hashlib.sha256(content).hexdigest()
    target = f'QA transfers {nonce}'
    parts = []
    failed = False
    resumed = False
    with sync_playwright() as sdk:
        arguments = ["--no-proxy-server"]
        if PRODUCTION:
            arguments.append(f"--host-resolver-rules=MAP {HOST} 127.0.0.1:19445")
        browser = sdk.chromium.launch(args=arguments)
        page = browser.new_page(ignore_https_errors=PRODUCTION, viewport={"width":1100,"height":800})
        page.set_default_timeout(20000)

        def throttle(route):
            nonlocal failed
            request = route.request
            if not request.url.startswith(LOCAL + "/"):
                return route.abort()
            if request.method == "PUT" and "/dav/uploads/" in request.url:
                match = re.search(r"/(\d{1,6})$", urlsplit(request.url).path)
                if match:
                    part = int(match.group(1))
                    parts.append(part)
                    if part == 2 and not resumed:
                        failed = True
                        return route.abort("internetdisconnected")
            return route.continue_()

        page.route("**/*", throttle)
        page.goto(LOCAL + "/login")
        page.locator("input[name=user]:visible").fill(secret["username"])
        page.locator("input[type=password]:visible").fill(secret["password"])
        page.locator("form:has(input[type=password]:visible) button[type=submit]").click()
        page.wait_for_url(lambda address: urlsplit(address).path.startswith("/apps/"))
        page.goto(LOCAL + "/apps/ee_cloud_transfers/")
        page.locator("#ee-transfer-directory:enabled").fill(target)
        page.set_input_files("#ee-transfer-files-input", str(path))
        page.locator("#ee-transfer-start:enabled").click()
        page.locator("#ee-transfer-items [data-part=error]:visible").wait_for(timeout=70000)
        assert failed and 1 in parts and 2 in parts
        print("Browser upload stopped after the first chunk and before the second.", flush=True)
        resumed = True
        page.reload()
        chooser_button = page.locator("#ee-transfer-items [data-action=attach]:visible")
        with page.expect_file_chooser() as chooser:
            chooser_button.click()
        chooser.value.set_files(str(path))
        try:
            page.locator("#ee-transfer-start:enabled").click()
        except Exception:
            print("Reselection state", page.locator("#ee-transfer-items [data-part=state]").all_text_contents(),
                  page.locator("#ee-transfer-error").text_content())
            raise
        page.locator("#ee-transfer-items [data-part=state]").get_by_text(
            re.compile("Complete|Uploaded|Done", re.I)).wait_for(timeout=100000)
        assert parts.count(1) == 1 and parts.count(2) >= 2, parts
        remote = "/remote.php/dav/files/" + quote(secret["username"], safe="") + "/" + quote(target, safe="") + "/" + quote(path.name, safe="")
        outcome = page.evaluate("""async path=>{
            const response=await fetch(path);
            if(!response.ok) return {status:response.status};
            const bytes=await response.arrayBuffer();
            const digest=await crypto.subtle.digest('SHA-256',bytes);
            return {status:response.status,size:bytes.byteLength,
                    hash:Array.from(new Uint8Array(digest),n=>n.toString(16).padStart(2,'0')).join('')};
        }""",remote)
        assert (outcome["status"],outcome.get("size"),outcome.get("hash")) == (200,len(content),digest)
        page.screenshot(path="artifacts/transfer-resumed-desktop.png")
        if os.environ.get('CLOUD_CHECK_DUPLICATES') == 'yes':
            page.locator('#ee-transfer-directory').fill(target + ' second copy')
            page.set_input_files('#ee-transfer-files-input', str(path))
            pending = page.locator('[data-transfer-id][data-state=queued]')
            pending.locator('button[data-action=duplicate]').click()
            pending.get_by_role('link', name=target + '/' + path.name, exact=True).wait_for()
            pending.locator('button[data-action=cancel]').click()
            pending.wait_for(state='detached')
            print('Confirmed the previously uploaded file as a cross-folder duplicate over the same HTTPS route.', flush=True)
        page.set_viewport_size({"width":390,"height":844})
        page.emulate_media(color_scheme="dark")
        assert page.evaluate("document.documentElement.scrollWidth<=innerWidth+1")
        page.screenshot(path="artifacts/transfer-resumed-phone.png")
        print(f"Reload and reselect reused the confirmed chunk. {len(content):,} bytes verified.")
        browser.close()

if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: queue_browser.py test-account.json")
    try:
        run(json.loads(Path(sys.argv[1]).read_text()))
    except Exception as error:
        # Report test failure without request headers or authentication material.
        print(f"Browser queue check failed: {type(error).__name__}", file=sys.stderr)
        raise SystemExit(1)

"""Exercise the authenticated CloudDrive Files UI through the private test bridge."""
import json
from pathlib import Path
import socket
import ssl
import os
import sys
from urllib.parse import urlsplit
from playwright.sync_api import sync_playwright

HOST = os.environ.get("CLOUD_TAILNET_HOST", "cloud.example.invalid")
URL = f"https://{HOST}:9445"
ARTIFACTS = Path("artifacts")
CA = Path.home() / "downloads/CloudDrive-CA.crt"
BRIDGE = ("127.0.0.1", 19445)

def verify_peer():
    context = ssl.create_default_context(cafile=str(CA))
    with socket.create_connection(BRIDGE, timeout=5) as raw:
        with context.wrap_socket(raw, server_hostname=HOST) as secure:
            assert secure.version() in {"TLSv1.2", "TLSv1.3"}
            return secure.getpeercert(binary_form=True)

def run(credentials):
    secret = json.loads(Path(credentials).read_text())
    verify_peer()
    ARTIFACTS.mkdir(mode=0o700, exist_ok=True)
    with sync_playwright() as api:
        browser = api.chromium.launch(args=[
            f"--host-resolver-rules=MAP {HOST} 127.0.0.1:{BRIDGE[1]}",
            "--no-proxy-server",
        ])
        # Python verified the dedicated CA before Chromium opened the same test bridge.
        context = browser.new_context(ignore_https_errors=True, viewport={"width": 1320, "height": 900})
        page = context.new_page()
        crashes = []
        page.on("pageerror", lambda error: crashes.append(type(error).__name__))
        page.route("**/*", lambda route: route.continue_()
                   if route.request.url.startswith(URL + "/") else route.abort())
        page.goto(URL + "/login", wait_until="domcontentloaded")
        assert "CloudDrive" in page.title()
        page.locator("input[name=user]:visible").fill(secret["username"])
        page.locator("input[type=password]:visible").fill(secret["password"])
        with page.expect_response(lambda reply: reply.request.method == "POST" and
                                  urlsplit(reply.url).path == "/login") as submitted:
            page.locator("form:has(input[type=password]:visible) button[type=submit]").click()
        reply = submitted.value
        assert reply.status in (302, 303), reply.status
        target = urlsplit(reply.headers.get("location", "/"))
        assert not target.scheme or (target.scheme, target.netloc) == ("https", f"{HOST}:9445"), (
            target.scheme, target.netloc
        )
        page.wait_for_url(lambda address: urlsplit(address).path.startswith("/apps/"), timeout=25000)
        page.goto(URL + "/apps/files/", wait_until="networkidle")
        assert "CloudDrive" in page.title()
        assert "Files" in page.title()
        for width, height, theme in ((1320, 900, "light"), (390, 844, "light"),
                                     (390, 844, "dark"), (768, 1024, "dark")):
            page.emulate_media(color_scheme=theme)
            page.set_viewport_size({"width": width, "height": height})
            page.wait_for_timeout(350)
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth + 1"), (width, theme)
            page.screenshot(path=str(ARTIFACTS / f"files-{width}-{theme}.png"))
        assert not crashes, crashes
        context.close()
        browser.close()
        print("Private HTTPS, authenticated Files and four responsive layouts passed")

if __name__ == "__main__":
    if len(sys.argv) != 2:
        raise SystemExit("Usage: browser_smoke.py path/to/test-credentials.json")
    run(sys.argv[1])

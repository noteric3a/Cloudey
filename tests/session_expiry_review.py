#!/usr/bin/env python3
"""Verify signed-in browser inactivity on the isolated transfer-review profile."""

import argparse
import base64
import json
import re
import secrets
import subprocess
import sys
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout, sync_playwright

from webdav_smoke import Credentials, require, SmokeError


APP = "ee-clouddrive-transfer-review-app-1"
PROJECT = "ee-clouddrive-transfer-review"
URL = "http://127.0.0.1:18883"
FILES = "/apps/files/"
SESSION_FLAGS = ("session_lifetime", "session_keepalive", "auto_logout")
REMEMBER_COOKIES = {"nc_username", "nc_token", "nc_session_id"}


def exec_review(label, *args):
    result = subprocess.run(["docker", "exec", "-u", "33:33", APP, *args], check=False,
                            stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, timeout=20)
    require(result.returncode == 0, f"{label} failed with exit status {result.returncode}.")
    return result.stdout.strip()


def verify_target():
    args = ["docker", "inspect", APP, "--format", '{{index .Config.Labels "com.docker.compose.project"}}\n'
            '{{json .HostConfig.PortBindings}}\n{{.State.Running}}']
    target = subprocess.check_output(args, text=True, timeout=10).splitlines()
    require(len(target) == 3 and target[0] == PROJECT and target[2] == "true"
            and json.loads(target[1]) == {"80/tcp": [{"HostIp": "127.0.0.1", "HostPort": "18883"}]},
            "Start only the private transfer-review fixture on the expected loopback endpoint.")


def configure(lifetime, keepalive, auto_logout):
    values = {"session_lifetime": ("integer", str(lifetime)),
              "session_keepalive": ("boolean", str(keepalive).lower()),
              "auto_logout": ("boolean", str(auto_logout).lower()),
              "session_relaxed_expiry": ("boolean", "false"),
              "remember_login_cookie_lifetime": ("integer", "0")}
    for name, (kind, value) in values.items():
        exec_review(f"Setting {name} on transfer-review", "php", "occ", "config:system:set", name,
                    "--type=" + kind, "--value=" + value)


def open_files(browser, account, flags):
    page = browser.new_context(base_url=URL, accept_downloads=False, viewport={"width": 1100, "height": 780}).new_page()
    page.set_default_timeout(15_000)
    state = {"idle": None, "heartbeats": [], "logout": False}

    def restrict(route):
        request = route.request
        if request.method == "DELETE" or not request.url.startswith(URL + "/"):
            return route.abort()
        path = urlsplit(request.url).path.removeprefix("/index.php")
        if state["idle"] is not None and not state["logout"] and path not in ("/csrftoken", "/logout", "/login"):
            return route.abort()
        return route.continue_()

    def response_seen(response):
        if state["idle"] is None:
            return
        path = urlsplit(response.url).path.removeprefix("/index.php")
        if path == "/csrftoken":
            state["heartbeats"].append({"after_seconds": round(time.monotonic() - state["idle"], 1),
                                        "status": response.status})
        if path == "/logout" and response.status in (200, 302, 303):
            state["logout"] = True

    page.route("**/*", restrict)
    page.on("response", response_seen)
    page.goto("/login", wait_until="domcontentloaded")
    password = base64.b64decode(account.authorization.split(" ", 1)[1]).decode().split(":", 1)[1]
    page.locator("input[name=user]:visible").fill(account.username)
    page.locator("input[type=password]:visible").fill(password)
    page.locator("form:has(input[type=password]:visible) button[type=submit]").click()
    page.wait_for_url(lambda address: urlsplit(address).path.startswith("/apps/"))
    page.goto(FILES, wait_until="networkidle")
    require(not REMEMBER_COOKIES.intersection(cookie["name"] for cookie in page.context.cookies()),
            "The test browser unexpectedly received a remember-me cookie.")
    rendered = page.locator("#initial-state-core-config").get_attribute("value")
    require(rendered, "Nextcloud did not render the browser session flags.")
    config = json.loads(base64.b64decode(rendered))
    require(tuple(config.get(flag) for flag in SESSION_FLAGS) == flags,
            "Nextcloud did not render the requested settings from the isolated profile.")
    return page, state


def private_probe(page, remote, original):
    response = page.request.get(remote, max_redirects=0)
    return {"status": response.status, "original_returned": response.status == 200 and response.body() == original}


def await_wall_time(page, start, target, *, step=5):
    while time.monotonic() - start < target:
        page.wait_for_timeout(1000 * min(step, max(0, target - (time.monotonic() - start))))


def no_keepalive(browser, account, remote, original, workspace):
    lifetime = 10
    configure(lifetime, False, False)
    page, state = open_files(browser, account, (lifetime, False, False))
    token = page.locator("head").get_attribute("data-requesttoken")
    require(token, "The synthetic test browser did not receive a request token.")
    response = page.request.put(remote, data=original, headers={"requesttoken": token,
                                "Content-Type": "text/plain", "If-None-Match": "*"}, max_redirects=0)
    require(response.status == 201, f"Writing the synthetic session marker returned HTTP {response.status}.")
    require(private_probe(page, remote, original)["original_returned"], "The private proof was unavailable before idle.")
    state["idle"] = time.monotonic()
    await_wall_time(page, state["idle"], lifetime + 2)
    elapsed = round(time.monotonic() - state["idle"], 1)
    result = private_probe(page, remote, original)
    require(result["status"] in (401, 403, 404) and not result["original_returned"],
            "The old browser session retained access after the server idle limit.")
    require(not state["heartbeats"] and not state["logout"], "An unexpected automatic session request occurred.")
    require(urlsplit(page.url).path.startswith(FILES), "The idle tab unexpectedly navigated on its own.")
    state["idle"] = None
    page.goto(FILES, wait_until="domcontentloaded")
    page.locator("input[name=user]:visible").wait_for()
    page.screenshot(path=workspace / "server-expiry-sign-in.png")
    page.context.close()
    return {"configured_seconds": lifetime, "idle_seconds": elapsed, "heartbeat_responses": [],
            "private_file_after_idle": result, "files_redirected_to_sign_in": True}


def with_keepalive(browser, account, remote, original):
    lifetime = 65  # Nextcloud's client polls no more frequently than once a minute.
    configure(lifetime, True, False)
    page, state = open_files(browser, account, (lifetime, True, False))
    require(private_probe(page, remote, original)["original_returned"], "The kept-alive browser could not read the proof.")
    state["idle"] = time.monotonic()
    await_wall_time(page, state["idle"], lifetime + 4)
    result = private_probe(page, remote, original)
    elapsed = round(time.monotonic() - state["idle"], 1)
    require(result["original_returned"] and any(beat["status"] == 200 for beat in state["heartbeats"]),
            "The browser did not retain the authenticated session with its normal heartbeat.")
    page.context.close()
    return {"configured_seconds": lifetime, "idle_seconds": elapsed, "heartbeat_responses": state["heartbeats"],
            "private_file_after_idle": result}


def browser_logout(browser, account, remote, original, workspace):
    lifetime = 12
    configure(lifetime, True, True)
    page, state = open_files(browser, account, (lifetime, True, True))
    state["idle"] = time.monotonic()
    await_wall_time(page, state["idle"], 7)
    before = private_probe(page, remote, original)
    require(before["original_returned"], "The background request failed before the browser idle limit.")
    try:
        page.wait_for_url(lambda address: urlsplit(address).path.removeprefix("/index.php") == "/login",
                          timeout=12_000, wait_until="domcontentloaded")
    except BrowserTimeout:
        raise SmokeError("The idle browser did not reach the sign-in page.") from None
    elapsed = round(time.monotonic() - state["idle"], 1)
    require(state["logout"], "The browser did not make a normal logout request on its own.")
    state["idle"] = None
    require(page.locator("input[name=user]:visible").count() == 1 or page.reload(wait_until="networkidle").ok,
            "Reloading the sign-in page failed after the browser logged out.")
    page.locator("input[name=user]:visible").wait_for()
    after = private_probe(page, remote, original)
    require(after["status"] in (401, 403, 404) and not after["original_returned"],
            "The old session could still access the private file after the automatic logout.")
    page.screenshot(path=workspace / "automatic-sign-in.png")
    page.context.close()
    return {"configured_seconds": lifetime, "idle_seconds_at_sign_in": elapsed,
            "foreground_input_events": 0, "background_access_before_logout": before,
            "automatic_logout_request": True, "private_file_after_logout": after}


def run(account):
    require(account.username.startswith("qa-session-review-"), "Use a dedicated transfer-review session QA account.")
    verify_target()
    marker = secrets.token_hex(5)
    workspace = Path("artifacts") / ("session-expiry-review-" + marker)
    workspace.mkdir(mode=0o700, parents=True)
    remote = "/remote.php/dav/files/" + quote(account.username, safe="") + "/session-proof-" + marker + ".txt"
    original = ("Synthetic browser session proof " + marker + "\n").encode()
    backup = exec_review("Saving the fixture's configuration privately", "sh", "-c",
                         'umask 077; session_backup=$(mktemp /tmp/clouddrive-session-baseline.XXXXXXXX) && '
                         'cat config/config.php > "$session_backup" && printf "%s" "$session_backup"')
    require(re.fullmatch(r"/tmp/clouddrive-session-baseline\.[A-Za-z0-9]{8}", backup),
            "The fixture configuration backup did not return its private filename.")
    try:
        with sync_playwright() as sdk:
            browser = sdk.chromium.launch(args=["--no-proxy-server"])
            print("Checking server expiry with the heartbeat disabled.", flush=True)
            result = {"server_expiry": no_keepalive(browser, account, remote, original, workspace)}
            print("Checking a genuine heartbeat across the server idle limit.", flush=True)
            result["keepalive"] = with_keepalive(browser, account, remote, original)
            print("Checking browser auto-logout after recent authenticated background activity.", flush=True)
            result["browser_auto_logout"] = browser_logout(browser, account, remote, original, workspace)
            browser.close()
    finally:
        exec_review("Restoring the exact original fixture configuration", "sh", "-c",
                    'cp -- "$1" config/config.php && cmp --silent -- "$1" config/config.php', "sh", backup)
    result["fixture_configuration_restored_exactly"] = True
    with (workspace / "result.json").open("x") as output:
        json.dump(result, output, indent=2)
        output.write("\n")
    print(json.dumps(result, indent=2))
    print("Retained synthetic evidence in", workspace)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("credentials", type=Path, help="Private JSON for an isolated transfer-review QA account")
    args = parser.parse_args()
    try:
        run(Credentials.read(args.credentials))
    except SmokeError as error:
        print(f"Session expiry review stopped: {error}", file=sys.stderr)
        sys.exit(1)
    except (BrowserError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Session expiry review stopped: {type(error).__name__}", file=sys.stderr)
        sys.exit(1)

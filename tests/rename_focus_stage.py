#!/usr/bin/env python3
"""Check focus after Nextcloud Files rename activation on loopback stage."""

import argparse
import json
import secrets
import subprocess
import sys
from pathlib import Path
from urllib.parse import quote, urlsplit

from playwright.sync_api import Error as BrowserError, expect, sync_playwright

from media_stage_browser import DAV, URL, file_ids
from photo_albums_stage import open_browser
from webdav_smoke import Credentials, require, SmokeError


REVIEW_PROJECT = "ee-clouddrive-folder-picker-jeavnfn0"
REVIEW_URL = "http://127.0.0.1:18885"
FOCUS_TRACE = r"""(() => {
    window.renameFocusTrace = [];
    window.renameFocusCalls = [];
    const focus = HTMLElement.prototype.focus;
    HTMLElement.prototype.focus = function (...args) {
        const matches = [...(new Error().stack || '').matchAll(/\/dist\/([^?:\/\s]+)(?:\?[^:\s]*)?:([0-9]+):([0-9]+)/g)];
        if (matches.length && (this.closest('.files-list__row-rename') || this.matches('[role=menuitem]'))) {
            window.renameFocusCalls.push({
                target: this.closest('.files-list__row-rename') ? 'filename input' : 'menu item',
                callSites: matches.slice(0, 3).map(match => match.slice(1, 4).join(':')),
            });
        }
        return focus.apply(this, args);
    };
    document.addEventListener('focusin', ({target}) => {
        const role = target.getAttribute('role');
        const label = target.getAttribute('aria-label');
        const description = target.closest('.files-list__row-rename') ? 'filename input' :
            role === 'menuitem' ? 'menu item' : label === 'Actions' ? 'Actions trigger' : target.tagName;
        window.renameFocusTrace.push(description);
    });
})()"""


def new_folder(page, headers, account, folder, names):
    remote = DAV + quote(account.username, safe="") + "/" + quote(folder, safe="")
    response = page.request.fetch(remote, method="MKCOL", headers=headers, max_redirects=0)
    require(response.status == 201, f"Creating the stage rename folder returned HTTP {response.status}.")
    for name in names:
        response = page.request.put(remote + "/" + name, data=(name + "\n").encode(), max_redirects=0,
                                    headers={**headers, "Content-Type": "text/plain", "If-None-Match": "*"})
        require(response.status == 201, f"Creating the stage rename fixture returned HTTP {response.status}.")
    return remote


def activate_rename(page, row, mode):
    if mode == "f2":
        row.locator(".files-list__row-name-link").focus()
        page.keyboard.press("F2")
        return

    if mode == "actions-keyboard":
        row.get_by_role("button", name="Actions", exact=True).press("Space")
        page.locator('[role="menuitem"]:focus').wait_for()
        rename = page.get_by_role("menuitem", name="Rename", exact=True)
        for _ in range(24):
            if rename.evaluate("item => item === document.activeElement"):
                page.keyboard.press("Enter")
                return
            page.keyboard.press("ArrowDown")
        raise SmokeError("The Files action menu did not make Rename reachable with arrow keys.")

    row.click(button="right")
    rename = page.get_by_role("menuitem", name="Rename", exact=True)
    if mode == "context-pointer":
        rename.click()
    else:
        rename.press("Enter")


def escape_restores_focus(page, row):
    trigger = row.get_by_role("button", name="Actions", exact=True)
    trigger.press("Space")
    page.locator('[role="menuitem"]:focus').wait_for()
    page.keyboard.press("Escape")
    page.get_by_role("menuitem", name="Rename", exact=True).wait_for(state="hidden")
    expect(trigger).to_be_focused()


def validate_review_target():
    app, = json.loads(subprocess.check_output(['docker', 'inspect', REVIEW_PROJECT + '-app-1'], timeout=5))
    require(app['State']['Running'] and app['Config']['Labels']['com.docker.compose.project'] == REVIEW_PROJECT
            and app['HostConfig']['PortBindings'] == {'80/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '18885'}]}
            and any(item['Destination'] == '/srv/clouddrive' and item.get('Name') == REVIEW_PROJECT + '_test-files'
                    for item in app['Mounts']), 'Start only the isolated folder-picker review profile on loopback.')


def run(account, strict, candidate, origin):
    require(account.username.startswith("qa-rename-focus-"), "Use a dedicated staging rename QA account.")
    modes = ("context-pointer", "context-keyboard", "actions-keyboard", "f2")
    marker = secrets.token_hex(5)
    folder = "QA Rename " + marker
    workspace = Path("artifacts") / f"rename-focus-stage-{marker}"
    workspace.mkdir(mode=0o700, parents=True)
    results = {}
    with sync_playwright() as sdk:
        browser = sdk.chromium.launch(args=["--no-proxy-server"])
        page, headers = open_browser(browser, account, origin=origin)
        names = [mode + ".txt" for mode in modes]
        remote = new_folder(page, headers, account, folder, names)
        ids = file_ids(page, remote, headers)
        require(all(name in ids for name in names), "Stage WebDAV did not list all rename fixtures.")
        served_candidate = False

        def restrict(route):
            nonlocal served_candidate
            request = route.request
            if request.method == "DELETE" or not request.url.startswith(origin + "/"):
                return route.abort()
            if candidate is not None and urlsplit(request.url).path == "/dist/core-common.js":
                served_candidate = True
                return route.fulfill(status=200, content_type="application/javascript", body=candidate)
            return route.continue_()

        page.route("**/*", restrict)
        page.add_init_script(FOCUS_TRACE)
        for mode, name in zip(modes, names, strict=True):
            print(f"Checking {mode} rename focus.")
            route = "/apps/files/files/" + ids[name][0] if mode == "f2" else "/apps/files/"
            page.goto(route + "?dir=" + quote("/" + folder, safe=""), wait_until="domcontentloaded")
            row = page.locator(f'[data-cy-files-list-row-name="{name}"]')
            row.wait_for()
            if mode == "f2":
                row.and_(page.locator(".files-list__row--active")).wait_for()
            if mode == "actions-keyboard":
                escape_restores_focus(page, row)
                results["escape_focus_return"] = True
            page.evaluate("window.renameFocusTrace.length = 0")
            activate_rename(page, row, mode)
            editor = row.get_by_role("textbox", name="Filename")
            editor.wait_for()
            page.get_by_role("menuitem", name="Rename", exact=True).wait_for(state="hidden")
            focused = editor.evaluate("input => input === document.activeElement")
            selection = editor.evaluate("input => input.value.slice(input.selectionStart, input.selectionEnd)")
            results[mode] = {"focused": focused, "filename_selected": selection == mode,
                             "focus_trace": page.evaluate("window.renameFocusTrace"),
                             "focus_call_sites": page.evaluate("window.renameFocusCalls")}
            print(json.dumps(results[mode]))
            page.screenshot(path=workspace / f"{mode}.png")
            if focused:
                page.keyboard.insert_text(mode + "-verified")
                final_name = mode + "-verified.txt"
                with page.expect_response(lambda event: event.request.method == "MOVE"
                                          and urlsplit(event.url).path.endswith("/" + name)) as operation:
                    page.keyboard.press("Enter")
                require(operation.value.status in (201, 204),
                        f"Stage WebDAV rename returned HTTP {operation.value.status}.")
                page.locator(f'[data-cy-files-list-row-name="{final_name}"]').wait_for()
                response = page.request.get(remote + "/" + final_name, headers=headers, max_redirects=0)
                require(response.status == 200 and response.body() == (name + "\n").encode(),
                        "Keyboard rename changed the original fixture bytes.")
                results[mode]["keyboard_rename_preserved_bytes"] = True
            else:
                editor.press("Escape")
        page.unroute_all(behavior="wait")
        browser.close()
        require(candidate is None or served_candidate, "The browser did not load the staging candidate.")
    with (workspace / "result.json").open("x") as output:
        json.dump(results, output, indent=2)
        output.write("\n")
    print(json.dumps(results, indent=2))
    print("Retained synthetic evidence in", workspace)
    require(results["f2"]["focused"] and results["f2"]["keyboard_rename_preserved_bytes"],
            "The documented F2 keyboard rename did not pass.")
    if strict:
        require(all(results[mode]["focused"] and results[mode]["filename_selected"]
                    and results[mode].get("keyboard_rename_preserved_bytes") for mode in modes),
                "One or more action paths lost focus after opening the rename input.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("credentials", type=Path, help="Private JSON for a staging rename QA account")
    parser.add_argument("--strict", action="store_true", help="Require every rename path to retain focus")
    parser.add_argument("--candidate", type=Path, help="Use a local core-common.js in this test browser only")
    parser.add_argument("--folder-picker-review", action="store_true", help="Use the isolated review stack on port 18885")
    args = parser.parse_args()
    try:
        candidate = None
        if args.candidate:
            require(args.candidate.is_file() and not args.candidate.is_symlink()
                    and args.candidate.stat().st_size <= 12_000_000, "Provide a small, local candidate JS bundle.")
            candidate = args.candidate.read_bytes()
        if args.folder_picker_review:
            validate_review_target()
        run(Credentials.read(args.credentials), args.strict, candidate, REVIEW_URL if args.folder_picker_review else URL)
    except SmokeError as error:
        print(f"Rename focus check stopped: {error}", file=sys.stderr)
        sys.exit(1)
    except (AssertionError, BrowserError, OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Rename focus check stopped: {type(error).__name__}", file=sys.stderr)
        sys.exit(1)

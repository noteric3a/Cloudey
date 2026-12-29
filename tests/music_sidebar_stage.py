#!/usr/bin/env python3
"""Check inline audio playback and the Music playlist sidebar on loopback stage."""

import argparse
import io
import json
import re
import secrets
import sys
import wave
from pathlib import Path
from urllib.parse import quote, urlsplit

from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout, sync_playwright

from media_stage_browser import DAV, URL
from photo_albums_stage import open_browser
from webdav_smoke import Credentials, SmokeError, require


FIRST = "first-silent.wav"
SECOND = "second-silent.wav"
PLAYLIST = "local-playlist.m3u8"
OLD_PLAYER_PATH = "/custom_apps/music/dist/webpack.files_music_player.6e9c41ccc075eef9b64b.js"


def silent_wav(seconds):
    data = io.BytesIO()
    with wave.open(data, "wb") as wav:
        wav.setparams((1, 2, 16_000, 0, "NONE", "not compressed"))
        wav.writeframes(bytes(seconds * 32_000))
    return data.getvalue()


def create_fixtures(page, headers, username, folder):
    files = {
        FIRST: (silent_wav(12), "audio/wav"),
        SECOND: (silent_wav(16), "audio/wav"),
        PLAYLIST: (f"#EXTM3U\n{FIRST}\n{SECOND}\n".encode(), "audio/mpegurl"),
    }
    remote = DAV + quote(username, safe="") + "/" + quote(folder, safe="")
    created = page.request.fetch(remote, method="MKCOL", headers=headers, max_redirects=0)
    require(created.status == 201, f"The synthetic audio folder returned HTTP {created.status}.")
    for name, (data, mime) in files.items():
        response = page.request.put(remote + "/" + name, data=data, max_redirects=0,
                                    headers={**headers, "Content-Type": mime, "If-None-Match": "*"})
        require(response.status == 201, f"The synthetic fixture {name} returned HTTP {response.status}.")
    return remote, files


def play_action(page, name):
    action = page.locator(f'[data-cy-files-list-row-name="{name}"] .files-list__row-name-link')
    action.wait_for()
    require(action.get_attribute("aria-label") == f"Play: {name}", f"Music did not register Play for {name}.")
    action.click()


def wait_audio(page, duration):
    page.wait_for_function(
        """duration => window.stageAudio.some(audio => audio.tagName === 'AUDIO' && !audio.paused
            && Math.abs(audio.duration - duration) < 0.1 && audio.currentTime > 0.1)""",
        arg=duration,
    )


def run_browser(browser, account, folder, workspace, candidate=None):
    page, _ = open_browser(browser, account)
    result = {"js_errors": 0, "legacy_sidebar_exception": False, "sidebar_constructor_reused": False,
              "candidate_served": False, "inline_wav_played": False, "playlist_menu_opened_sidebar": False,
              "playlist_track_played": False}

    def record_error(error):
        result["js_errors"] += 1
        if "OCA.Files.Sidebar.Tab is not a constructor" in str(error):
            result["legacy_sidebar_exception"] = True

    def record_console(message):
        if message.type == "error" and "Failed to get sidebar tab web component" in message.text:
            result["sidebar_constructor_reused"] = True

    def restrict(route):
        request = route.request
        if request.method == "DELETE" or not request.url.startswith(URL + "/"):
            return route.abort()
        if candidate is not None and urlsplit(request.url).path == OLD_PLAYER_PATH:
            result["candidate_served"] = True
            return route.fulfill(status=200, content_type="application/javascript", body=candidate)
        return route.continue_()

    page.on("pageerror", record_error)
    page.on("console", record_console)
    page.route("**/*", restrict)
    page.add_init_script("""(() => {
        window.stageAudio = [];
        const original = HTMLMediaElement.prototype.play;
        HTMLMediaElement.prototype.play = function (...args) {
            window.stageAudio.push(this);
            return original.apply(this, args);
        };
    })()""")
    page.goto("/apps/files/?dir=" + quote("/" + folder, safe=""), wait_until="domcontentloaded")
    print("Checking Files playback with", "the rebuilt bundle" if candidate else "the signed release")
    play_action(page, FIRST)
    wait_audio(page, 12)
    result["inline_wav_played"] = True
    print("Inline audio played. Opening the playlist sidebar.")
    play_action(page, PLAYLIST)
    page.locator("#menu-container > button").click()
    page.locator("#playlist-menu-show a").click()
    try:
        page.locator("#music-playlist-item-0").wait_for(timeout=4_000)
        page.locator("#music-playlist-item-1").wait_for(timeout=4_000)
        result["playlist_menu_opened_sidebar"] = True
        page.locator("#music-playlist-item-1").click()
        wait_audio(page, 16)
        result["playlist_track_played"] = True
        page.screenshot(path=workspace / "playlist-sidebar.png")
    except BrowserTimeout:
        pass
    page.context.close()
    return result


def run(account, candidate_path):
    require(account.username.startswith(("qa-photo-owner-", "qa-music-")),
            "Use a dedicated staging QA account for this test.")
    candidate = None
    if candidate_path:
        require(re.fullmatch(r"webpack\.files_music_player\.[0-9a-f]{20}\.js", candidate_path.name)
                and candidate_path.is_file() and not candidate_path.is_symlink()
                and candidate_path.stat().st_size < 2_000_000,
                "Use the locally rebuilt Music Files player bundle for the comparison.")
        candidate = candidate_path.read_bytes()
    marker = secrets.token_hex(5)
    folder = "QA Music " + marker
    workspace = Path("artifacts") / f"music-sidebar-stage-{marker}"
    workspace.mkdir(mode=0o700, parents=True)
    results = {}
    with sync_playwright() as sdk:
        browser = sdk.chromium.launch(args=["--no-proxy-server"])
        owner, headers = open_browser(browser, account)
        remote, files = create_fixtures(owner, headers, account.username, folder)
        if candidate is not None:
            results["released_3_3_1"] = run_browser(browser, account, folder, workspace)
        results["under_test"] = run_browser(browser, account, folder, workspace, candidate)
        for name, (data, _) in files.items():
            response = owner.request.get(remote + "/" + name, max_redirects=0)
            require(response.status == 200 and response.body() == data, f"Fixture bytes changed for {name}.")
        results["original_files_preserved"] = len(files)
        browser.close()
    with (workspace / "result.json").open("x") as output:
        json.dump(results, output, indent=2)
        output.write("\n")
    print(json.dumps(results, indent=2))
    print("Retained synthetic evidence in", workspace)
    if candidate is not None:
        baseline = results["released_3_3_1"]
        require(baseline["inline_wav_played"] and baseline["legacy_sidebar_exception"]
                and not baseline["playlist_menu_opened_sidebar"],
                "The signed Music 3.3.1 baseline did not reproduce the expected failure.")
    result = results["under_test"]
    require((candidate is None or result["candidate_served"]) and result["inline_wav_played"]
            and result["playlist_menu_opened_sidebar"] and result["playlist_track_played"]
            and not result["js_errors"] and not result["sidebar_constructor_reused"],
            "Audio playback and the playlist sidebar did not meet the staging acceptance checks.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("credentials", type=Path, help="Private JSON for a dedicated stage QA account")
    parser.add_argument("--candidate", type=Path, help="Use a rebuilt bundle only in one test browser context")
    args = parser.parse_args()
    try:
        run(Credentials.read(args.credentials), args.candidate)
    except SmokeError as error:
        print(f"Music staging check stopped: {error}", file=sys.stderr)
        sys.exit(1)
    except (BrowserError, OSError, ValueError) as error:
        print(f"Music staging check stopped: {type(error).__name__}", file=sys.stderr)
        sys.exit(1)

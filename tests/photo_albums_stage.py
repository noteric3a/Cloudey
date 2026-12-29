#!/usr/bin/env python3
"""Exercise Memories with generated photographs and two dedicated stage accounts."""

import argparse
import base64
import hashlib
import io
import json
import re
import secrets
import subprocess
import sys
import zipfile
from pathlib import Path
from urllib.parse import quote, urlsplit

from playwright.sync_api import Error as BrowserError, sync_playwright

from media_stage_browser import DAV, STAGE_APP, URL, file_ids
from webdav_smoke import Credentials, MISSING_OR_DENIED, SmokeError, require


MEMORIES = "/apps/memories"
API = MEMORIES + "/api"
CAMERA = "Synthetic Camera"
PHOTOS = {
    "z-march.jpg": ("2024:03:21 10:20:30", "#5B478F"),
    "a-april.jpg": ("2021:04:05 09:10:11", "#36818A"),
    "m-september.jpg": ("2022:09:18 11:21:31", "#BF653A"),
}


def photo(date, color):
    container = ["docker", "exec", "-i", "-u", "33:33", STAGE_APP]
    data = subprocess.check_output(
        container + ["php", "-r", """
            $image = new Imagick();
            $image->newImage(160, 120, $argv[1]);
            $image->setImageFormat('jpeg');
            echo $image;
        """, color],
        timeout=10,
    )
    return subprocess.check_output(
        container + ["/usr/bin/exiftool", "-Make=CloudDrive QA", f"-Model={CAMERA}",
                     f"-DateTimeOriginal={date}", f"-CreateDate={date}", "-ISO=200", "-o", "-", "-"],
        input=data, timeout=10,
    )


def open_browser(browser, credentials, *, origin=URL):
    context = browser.new_context(base_url=origin, accept_downloads=False, viewport={"width": 1260, "height": 900})
    context.set_default_timeout(12_000)
    context.route("**/*", lambda route: route.continue_()
                  if route.request.url.startswith(origin + "/") else route.abort())
    page = context.new_page()
    if credentials is None:
        return page, {}

    decoded = base64.b64decode(credentials.authorization.split(" ", 1)[1]).decode()
    password = decoded.split(":", 1)[1]
    page.goto("/login", wait_until="domcontentloaded")
    page.locator("input[name=user]:visible").fill(credentials.username)
    page.locator("input[type=password]:visible").fill(password)
    page.locator("form:has(input[type=password]:visible) button[type=submit]").click()
    page.wait_for_url("**/apps/**")
    token = page.locator("head").get_attribute("data-requesttoken")
    require(token, "Stage did not issue a request token.")
    return page, {"requesttoken": token, "X-Requested-With": "XMLHttpRequest"}


def upload(page, headers, owner, folder, files):
    remote = DAV + quote(owner, safe="") + "/" + quote(folder, safe="")
    created = page.request.fetch(remote, method="MKCOL", headers=headers, max_redirects=0)
    require(created.status == 201, f"Creating the synthetic photo folder returned HTTP {created.status}.")
    for name, data in files.items():
        response = page.request.put(
            remote + "/" + name, data=data,
            headers={**headers, "Content-Type": "image/jpeg", "If-None-Match": "*"}, max_redirects=0,
        )
        require(response.status == 201, f"Uploading {name} returned HTTP {response.status}.")
    ids = file_ids(page, remote, headers)
    require(files.keys() <= ids.keys(), "WebDAV did not list all synthetic JPEGs.")
    return remote, {name: ids[name][0] for name in files}


def read_json(response, action):
    require(response.status == 200, f"{action} returned HTTP {response.status}.")
    return response.json()


def timeline(page, headers, ids, workspace):
    page.goto(MEMORIES + "/", wait_until="domcontentloaded")
    expected = sorted(PHOTOS, key=lambda name: PHOTOS[name][0], reverse=True)
    page.get_by_role("link", name="Timeline", exact=True).wait_for()
    for name in expected:
        page.wait_for_function("selector => document.querySelector(selector)?.naturalWidth > 0",
                               arg=f".memories-thumb-{ids[name]}")
    thumbnails = page.locator('img[class*="memories-thumb-"]').evaluate_all(
        "images => images.map(image => [...image.classList].find(value => value.startsWith('memories-thumb-')))",
    )
    require(thumbnails == [f"memories-thumb-{ids[name]}" for name in expected],
            "The timeline did not display the expected newest-first capture sequence.")
    days = read_json(page.request.get(API + "/days", headers=headers), "Loading the isolated timeline")
    captures = []
    for name, day in zip(expected, days, strict=True):
        info = read_json(page.request.get(API + "/image/info/" + ids[name], params={"current": "true"},
                                          headers=headers), "Reading the synthetic metadata")
        capture = info.get("current", {})
        require(info.get("dayid") == day.get("dayid") and int(day.get("count", 0)) == 1
                and capture.get("DateTimeOriginal") == PHOTOS[name][0]
                and capture.get("Model") == CAMERA and capture.get("ISO") == 200,
                f"The timeline or embedded EXIF did not match the generated photo {name}.")
        captures.append({"file": name, "capture": capture["DateTimeOriginal"], "iso": capture["ISO"]})
    page.screenshot(path=workspace / "timeline.png")
    return captures


def create_album(page, headers, album, ids, included, workspace):
    page.get_by_role("link", name="Albums", exact=True).click()
    page.get_by_role("button", name="Create new album", exact=True).first.click()
    page.locator('[role=dialog] input[name="name"]').fill(album)
    page.get_by_role("button", name="Create album", exact=True).click()
    page.get_by_text(album, exact=True).first.wait_for()
    page.get_by_role("link", name="Timeline", exact=True).click()

    def image(name):
        return page.locator(".p-outer").filter(has=page.locator(f".memories-thumb-{ids[name]}"))

    for name in included:
        tile = image(name)
        tile.hover()
        tile.locator(".select").click()
    add = page.get_by_role("button", name="Add to album", exact=True)
    if not add.is_visible():
        page.get_by_role("button", name="Actions", exact=True).first.click()
        add = page.get_by_text("Add to album", exact=True).last
    add.click()
    picker = page.get_by_role("dialog")
    picker.get_by_text(album, exact=True).click()
    picker.get_by_role("button", name="Save changes", exact=True).click()
    picker.wait_for(state="hidden")

    page.get_by_role("link", name="Albums", exact=True).click()
    page.get_by_text(album, exact=True).last.click()
    for name in included:
        image(name).wait_for()
    for excluded in ids.keys() - set(included):
        require(image(excluded).count() == 0, "An unselected photo appeared in the album.")
    page.screenshot(path=workspace / "album.png")
    image(included[0]).locator(".img-outer").click()
    page.get_by_role("button", name="Info", exact=True).click()
    page.get_by_text(CAMERA, exact=False).last.wait_for()
    page.get_by_text("Mar 21, 2024", exact=True).last.wait_for()
    page.get_by_text("ISO200", exact=True).last.wait_for()
    page.screenshot(path=workspace / "viewer-metadata.png")

    clusters = read_json(page.request.get(API + "/clusters/albums", headers=headers), "Listing the test album")
    matches = [row for row in clusters if row.get("name") == album]
    require(len(matches) == 1 and int(matches[0].get("count", 0)) == len(included),
            "The saved album did not contain precisely the two selected photos.")
    return matches[0]["cluster_id"]


def export_album(page, headers, cluster, expected):
    response = page.request.post(API + "/clusters/albums/download", data={"name": cluster}, headers=headers,
                                 max_redirects=0)
    handle = read_json(response, "Requesting the synthetic album archive").get("handle", "")
    require(re.fullmatch(r"[A-Za-z0-9]{40,100}", handle), "Memories did not issue an album download handle.")
    archive = page.request.get(API + "/download/" + handle, headers=headers, max_redirects=0)
    require(archive.status == 200, f"Downloading the synthetic album archive returned HTTP {archive.status}.")
    with zipfile.ZipFile(io.BytesIO(archive.body())) as download:
        require(sorted(download.namelist()) == sorted(expected), "The album archive has unexpected contents.")
        for name, data in expected.items():
            require(download.read(name) == data, f"Album export changed the original bytes of {name}.")
    return {name: hashlib.sha256(data).hexdigest() for name, data in expected.items()}


def check_access(page, headers, cluster, one_id, remote):
    days = page.request.get(API + "/days", params={"albums": cluster}, headers=headers, max_redirects=0)
    cover = page.request.get(API + "/clusters/albums/preview", params={"name": cluster}, headers=headers,
                             max_redirects=0)
    info = page.request.get(API + "/image/info/" + one_id, headers=headers, max_redirects=0)
    preview = page.request.get(API + "/image/preview/" + one_id, headers=headers, max_redirects=0)
    original = page.request.get(remote + "/z-march.jpg", headers=headers, max_redirects=0)
    responses = {"album": days, "cover": cover, "metadata": info, "preview": preview, "original": original}
    results = {name: response.status for name, response in responses.items()}
    denied = MISSING_OR_DENIED if headers else (*MISSING_OR_DENIED, 412)
    require(all(response.status in denied or (
        response.status in (302, 303) and urlsplit(response.headers.get("location", "")).path == "/login"
    ) for response in responses.values()),
            f"A private photo or album was returned to an unauthorized viewer: {results}.")
    return results


def cache_entries(file_id):
    output = subprocess.check_output(
        ["docker", "exec", "-u", "33:33", STAGE_APP, "php", "-r", """
            require 'config/config.php';
            $id = $argv[1];
            $hash = implode('/', str_split(substr(md5($id), 0, 7)));
            $root = $CONFIG['datadirectory'] . '/appdata_' . $CONFIG['instanceid'] . '/preview/';
            $entries = [];
            foreach (glob($root . $hash . '/' . $id . '/*') as $file) {
                if (is_file($file)) {
                    $entries[hash_file('sha256', $file)] = [filesize($file), filemtime($file), fileinode($file)];
                }
            }
            echo json_encode((object)$entries, JSON_THROW_ON_ERROR);
        """, file_id],
        timeout=10,
    )
    return json.loads(output)


def check_cache(page, file_id):
    require(file_id.isdecimal(), "The invalid synthetic file identifier cannot be checked in the cache.")
    before = cache_entries(file_id)
    params = {"fileId": file_id, "x": "73", "y": "57", "a": "1", "forceIcon": "0", "mimeFallback": "0"}
    cold = page.request.get("/core/preview", params=params, max_redirects=0)
    stored = cache_entries(file_id)
    warm = page.request.get("/core/preview", params=params, max_redirects=0)
    digest = hashlib.sha256(cold.body()).hexdigest()
    require(cold.status == warm.status == 200 and warm.body() == cold.body()
            and cold.headers.get("content-type", "").startswith("image/")
            and digest not in before and digest in stored and stored == cache_entries(file_id),
            "The core preview did not create and reuse the on-disk synthetic thumbnail.")
    return {"status": warm.status, "cached_bytes": stored[digest][0]}


def run(owner, observer):
    require(owner.username.startswith("qa-photo-owner-") and observer.username.startswith("qa-photo-observer-"),
            "Use dedicated stage QA owner and observer accounts.")
    require(owner.username != observer.username, "Use separate QA accounts.")
    marker = secrets.token_hex(5)
    folder = "QA Photo " + marker
    workspace = Path("artifacts") / ("photo-albums-stage-" + marker)
    workspace.mkdir(mode=0o700)
    files = {name: photo(*properties) for name, properties in PHOTOS.items()}
    for name, data in files.items():
        with (workspace / name).open("xb") as output:
            output.write(data)

    with sync_playwright() as sdk:
        browser = sdk.chromium.launch(args=["--no-proxy-server"])
        page, headers = open_browser(browser, owner)
        remote, ids = upload(page, headers, owner.username, folder, files)
        configured = page.request.put(API + "/config/timelinePath", data={"value": "/" + folder},
                                      headers=headers, max_redirects=0)
        require(configured.status == 200, f"Setting the isolated photo timeline returned HTTP {configured.status}.")
        album = "QA Album " + marker
        included = ("z-march.jpg", "a-april.jpg")
        result = {"timeline": timeline(page, headers, ids, workspace)}
        cluster = create_album(page, headers, album, ids, included, workspace)
        result["album_ui"] = {"photos_added": len(included), "visible_camera": CAMERA,
                              "visible_iso": 200, "visible_date": "Mar 21, 2024"}
        result["archive_originals"] = export_album(page, headers, cluster, {name: files[name] for name in included})
        for name, data in files.items():
            original = page.request.get(remote + "/" + name, headers=headers, max_redirects=0)
            require(original.status == 200 and original.body() == data, f"The original photo changed: {name}.")
        result["original_downloads"] = len(files)
        result["cached_thumbnail"] = check_cache(page, ids[included[0]])
        for label, credentials in (("unshared_account", observer), ("anonymous", None)):
            outsider, outsider_headers = open_browser(browser, credentials)
            result[label] = check_access(outsider, outsider_headers, cluster, ids[included[0]], remote)
        browser.close()

    with (workspace / "result.json").open("x") as output:
        json.dump(result, output, indent=2)
        output.write("\n")
    print(json.dumps(result, indent=2))
    print("Retained synthetic evidence in", workspace)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("owner", type=Path, help="Private stage QA owner credential JSON")
    parser.add_argument("observer", type=Path, help="Private stage QA observer credential JSON")
    args = parser.parse_args()
    try:
        run(Credentials.read(args.owner), Credentials.read(args.observer))
    except SmokeError as error:
        print(f"Staging photo album check stopped: {error}", file=sys.stderr)
        sys.exit(1)
    except (BrowserError, OSError, ValueError, subprocess.SubprocessError, zipfile.BadZipFile) as error:
        print(f"Staging photo album check stopped: {type(error).__name__}", file=sys.stderr)
        sys.exit(1)

#!/usr/bin/env python3
"""Test synthetic media through the isolated CloudDrive staging UI.

This check expects the HEIC and OpenDocument preview providers, the bundled PDF
viewer, and Music's Files player. It retains all fixtures and evidence.
"""

import argparse
import base64
import hashlib
import io
import json
import secrets
import struct
import subprocess
import sys
import wave
import zipfile
import zlib
from pathlib import Path
from urllib.parse import quote
from xml.etree import ElementTree

from playwright.sync_api import Error as BrowserError, TimeoutError as BrowserTimeout, sync_playwright
from webdav_smoke import Credentials, require


URL = "http://127.0.0.1:18880"
DAV = "/remote.php/dav/files/"
STAGE_APP = "ee-clouddrive-stage-app-1"
MEDIA_PROPS = b"""<?xml version="1.0"?>
<d:propfind xmlns:d="DAV:" xmlns:oc="http://owncloud.org/ns">
 <d:prop><oc:fileid/><d:getcontenttype/></d:prop>
</d:propfind>"""


def preview_image():
    """Pack one encoded HEVC frame as a synthetic primary HEIF image."""
    width, height = 192, 128
    pixels = (bytes.fromhex("164A87") * (width // 2) + bytes.fromhex("F8C45D") * (width // 2)) * height
    encoded = subprocess.check_output(
        ["docker", "exec", "-i", "-u", "33:33", STAGE_APP, "ffmpeg", "-v", "error", "-f", "rawvideo",
         "-pixel_format", "rgb24", "-video_size", f"{width}x{height}", "-i", "pipe:0", "-frames:v", "1",
         "-pix_fmt", "yuv420p", "-c:v", "libx265", "-tag:v", "hvc1",
         "-x265-params", "log-level=error:pools=1:frame-threads=1",
         "-movflags", "empty_moov+frag_keyframe+default_base_moof", "-f", "mp4", "pipe:1"],
        input=pixels,
        stderr=subprocess.DEVNULL,
        timeout=20,
    )

    def box(kind, data):
        return struct.pack("!I", 8 + len(data)) + kind + data

    def full(kind, data, version=0):
        return box(kind, bytes([version, 0, 0, 0]) + data)

    def encoded_box(kind):
        start = encoded.find(kind) - 4
        require(start >= 0, "The encoder did not return its configuration and frame.")
        length = struct.unpack_from("!I", encoded, start)[0]
        require(8 < length <= len(encoded) - start, "The encoder returned an invalid frame box.")
        return encoded[start:start + length]

    config = encoded_box(b"hvcC")
    frame = encoded_box(b"mdat")
    header = box(b"ftyp", b"heic\x00\x00\x00\x00mif1heic")
    handler = full(b"hdlr", bytes(4) + b"pict" + bytes(12) + b"CloudDrive\x00")
    primary = full(b"pitm", struct.pack("!H", 1))
    item = full(b"infe", struct.pack("!HH", 1, 0) + b"hvc1Synthetic\x00", version=2)
    information = full(b"iinf", struct.pack("!H", 1) + item)
    spatial = full(b"ispe", struct.pack("!II", width, height))
    channels = full(b"pixi", bytes([3, 8, 8, 8]))
    association = full(b"ipma", struct.pack("!IHB", 1, 1, 3) + bytes([0x81, 0x82, 0x03]))
    properties = box(b"iprp", box(b"ipco", config + spatial + channels) + association)

    def metadata(offset):
        location = full(b"iloc", bytes([0x44, 0]) + struct.pack("!HHHHII", 1, 1, 0, 1, offset, len(frame) - 8))
        return full(b"meta", handler + primary + location + information + properties)

    return header + metadata(len(header) + len(metadata(0)) + 8) + frame


def letter():
    content = b"0.09 0.29 0.53 rg 45 535 350 28 re f BT /F1 18 Tf 45 495 Td (CloudDrive synthetic PDF) Tj ET"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 450 600] /Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >>",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"\nendstream",
    ]
    data = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
    offsets = []
    for number, value in enumerate(objects, 1):
        offsets.append(len(data))
        data += f"{number} 0 obj\n".encode() + value + b"\nendobj\n"
    index = len(data)
    data += b"xref\n0 6\n0000000000 65535 f \n"
    for offset in offsets:
        data += f"{offset:010d} 00000 n \n".encode()
    data += f"trailer\n<< /Root 1 0 R /Size 6 >>\nstartxref\n{index}\n%%EOF\n".encode()
    return bytes(data)


def silence():
    data = io.BytesIO()
    with wave.open(data, "wb") as stream:
        stream.setparams((1, 2, 16_000, 0, "NONE", "not compressed"))
        stream.writeframes(bytes(3 * 32_000))
    return data.getvalue()


def open_document():
    def chunk(tag, data):
        return struct.pack("!I", len(data)) + tag + data + struct.pack("!I", zlib.crc32(tag + data))

    thumbnail = b"\x89PNG\r\n\x1a\n"
    thumbnail += chunk(b"IHDR", struct.pack("!2I5B", 96, 96, 8, 2, 0, 0, 0))
    thumbnail += chunk(b"IDAT", zlib.compress((b"\x00" + b"\x16\x4a\x87" * 96) * 96))
    thumbnail += chunk(b"IEND", b"")
    content = """<?xml version="1.0" encoding="UTF-8"?>
<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0"
 xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0" office:version="1.2">
 <office:body><office:text><text:p>CloudDrive synthetic document</text:p></office:text></office:body>
</office:document-content>"""
    manifest = """<?xml version="1.0" encoding="UTF-8"?>
<manifest:manifest xmlns:manifest="urn:oasis:names:tc:opendocument:xmlns:manifest:1.0" manifest:version="1.2">
 <manifest:file-entry manifest:full-path="/" manifest:media-type="application/vnd.oasis.opendocument.text"/>
 <manifest:file-entry manifest:full-path="content.xml" manifest:media-type="text/xml"/>
 <manifest:file-entry manifest:full-path="Thumbnails/thumbnail.png" manifest:media-type="image/png"/>
</manifest:manifest>"""
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("mimetype", "application/vnd.oasis.opendocument.text", compress_type=zipfile.ZIP_STORED)
        archive.writestr("content.xml", content)
        archive.writestr("META-INF/manifest.xml", manifest)
        archive.writestr("Thumbnails/thumbnail.png", thumbnail)
    return data.getvalue()


def file_ids(page, remote, headers):
    response = page.request.fetch(
        remote, method="PROPFIND", data=MEDIA_PROPS,
        headers={**headers, "Depth": "1", "Content-Type": "application/xml; charset=utf-8"},
        max_redirects=0,
    )
    require(response.status == 207, f"Media WebDAV listing returned HTTP {response.status}.")
    root = ElementTree.fromstring(response.body())
    namespaces = {"d": "DAV:", "oc": "http://owncloud.org/ns"}
    found = {}
    for row in root.findall("d:response", namespaces):
        href = row.findtext("d:href", namespaces=namespaces)
        for propstat in row.findall("d:propstat", namespaces):
            status = propstat.findtext("d:status", "", namespaces)
            if " 200 " not in status:
                continue
            identifier = propstat.findtext("d:prop/oc:fileid", namespaces=namespaces)
            mime = propstat.findtext("d:prop/d:getcontenttype", namespaces=namespaces)
            if identifier and identifier.isdecimal() and mime:
                found[href.rstrip("/").rsplit("/", 1)[-1]] = (identifier, mime)
    return found


def preview(page, identifier, expected_image=False):
    response = page.request.get(
        f"/core/preview?fileId={identifier}&x=144&y=144&a=1&forceIcon=0&mimeFallback=0",
        max_redirects=0,
    )
    content_type = response.headers.get("content-type", "").partition(";")[0]
    if response.status != 200 or content_type not in {"image/png", "image/jpeg", "image/webp"}:
        return {"status": response.status, "rendered": False}
    info = page.evaluate(
        """async ({data, mime}) => {
          const bytes = Uint8Array.from(atob(data), value => value.charCodeAt(0));
          const photo = await createImageBitmap(new Blob([bytes], {type: mime}));
          const canvas = document.createElement('canvas');
          canvas.width = photo.width;
          canvas.height = photo.height;
          const ctx = canvas.getContext('2d');
          ctx.drawImage(photo, 0, 0);
          const left = ctx.getImageData(Math.floor(photo.width / 4), Math.floor(photo.height / 2), 1, 1).data;
          const right = ctx.getImageData(Math.floor(photo.width * 3 / 4), Math.floor(photo.height / 2), 1, 1).data;
          return {width: photo.width, height: photo.height,
                  hasPhotoColors: left[2] > left[0] + 25 && right[0] > right[2] + 35};
        }""",
        {"data": base64.b64encode(response.body()).decode(), "mime": content_type},
    )
    rendered = info["width"] >= 32 and info["height"] >= 32
    if expected_image:
        rendered = rendered and info["hasPhotoColors"]
    return {"status": response.status, "rendered": rendered, "width": info["width"], "height": info["height"]}


def view_pdf(page, folder_url, workspace):
    page.goto(folder_url, wait_until="domcontentloaded")
    try:
        page.get_by_role("button", name="View: sample-letter.pdf", exact=True).click()
        frame = page.frame_locator("iframe[src*='files_pdfviewer']").first
        canvas = frame.locator(".page canvas").first
        canvas.wait_for(state="visible", timeout=12_000)
        colors = canvas.evaluate(
            """canvas => {
               const data = canvas.getContext('2d').getImageData(0, 0, canvas.width, canvas.height).data;
               let blue = 0;
               for (let i = 0; i < data.length; i += 40) {
                 if (data[i + 2] > data[i] + 45 && data[i + 1] > data[i] + 20) blue++;
               }
               return blue;
            }"""
        )
        if colors < 30:
            return False
        page.screenshot(path=str(workspace / "pdf-in-files.png"))
        return True
    except BrowserTimeout:
        return False


def play_wav(page, folder_url, remote, workspace, *, allow_decode_fallback=True):
    sidebar_warning = False

    def observe(error):
        nonlocal sidebar_warning
        if "OCA.Files.Sidebar.Tab is not a constructor" in str(error):
            sidebar_warning = True

    page.on("pageerror", observe)
    page.add_init_script(
        """(() => {
          window.mediaObservations = [];
          const play = HTMLMediaElement.prototype.play;
          HTMLMediaElement.prototype.play = function(...args) {
            window.mediaObservations.push(this);
            return play.apply(this, args);
          };
        })()"""
    )
    page.goto(folder_url, wait_until="networkidle")
    step = "find_player_action"
    try:
        action = page.locator('[data-cy-files-list-row-name="sample-silent.wav"] .files-list__row-name-link')
        action.wait_for(timeout=6_000)
        if action.get_attribute("aria-label") != "Play: sample-silent.wav":
            raise BrowserError("Inline audio is unavailable.")
        step = "click_player_action"
        action.click(timeout=6_000)
        step = "advance_audio"
        page.wait_for_function(
            """() => window.mediaObservations?.some(audio => audio.tagName === 'AUDIO'
              && audio.duration >= 2.9 && audio.duration <= 3.1 && audio.currentTime > 0.1 && !audio.paused)""",
            timeout=7_000,
        )
        page.screenshot(path=str(workspace / "audio-in-files.png"))
        return {"files_player": True, "browser_decode": True, "music_sidebar_warning": sidebar_warning}
    except BrowserError:
        pass
    if not allow_decode_fallback:
        return {"files_player": False, "player_wait_step": step, "music_sidebar_warning": sidebar_warning}
    # A playable original still does not prove a Files-integrated audio player.
    page.goto(folder_url, wait_until="domcontentloaded")
    response = page.request.get(remote, max_redirects=0)
    if response.status != 200:
        return {"files_player": False, "browser_decode": False, "original_status": response.status}
    duration = page.evaluate(
        """async data => {
          const bytes = Uint8Array.from(atob(data), value => value.charCodeAt(0));
          const uri = URL.createObjectURL(new Blob([bytes], {type: 'audio/wav'}));
          const audio = document.createElement('audio');
          try {
            return await new Promise(resolve => {
              audio.addEventListener('loadedmetadata', () => resolve(audio.duration), {once: true});
              audio.addEventListener('error', () => resolve(null), {once: true});
              setTimeout(() => resolve(null), 5000);
              audio.src = uri;
            });
          } finally {
            URL.revokeObjectURL(uri);
          }
        }""",
        base64.b64encode(response.body()).decode(),
    )
    return {
        "files_player": False,
        "browser_decode": duration is not None and 2.9 <= duration <= 3.1,
        "player_wait_step": step,
        "music_sidebar_warning": sidebar_warning,
    }


def play_video(page, folder_url, workspace):
    page.goto(folder_url, wait_until="networkidle")
    try:
        row = page.locator('[data-cy-files-list-row-name="sample-motion.mp4"]')
        row.locator(".files-list__row-name-link").click()
        video = page.locator("video:visible").first
        video.wait_for(timeout=10_000)
        result = video.evaluate(
            """async video => {
                video.muted = true;
                const playback = await Promise.race([
                    video.play().then(() => true).catch(() => false),
                    new Promise(resolve => setTimeout(() => resolve(false), 5000)),
                ]);
                if (!playback || video.videoWidth <= 0 || !Number.isFinite(video.duration)) {
                    return {played: false, seeked: false};
                }
                await new Promise(resolve => setTimeout(resolve, 160));
                const played = video.currentTime > 0.05;
                video.pause();
                const seek = video.duration * 0.7;
                const seeked = await new Promise(resolve => {
                    const timeout = setTimeout(() => resolve(false), 5000);
                    video.addEventListener('seeked', () => {
                        clearTimeout(timeout);
                        resolve(video.readyState >= 2 && Math.abs(video.currentTime - seek) < 0.25);
                    }, {once: true});
                    video.currentTime = seek;
                });
                return {played, seeked, width: video.videoWidth, height: video.videoHeight};
            }"""
        )
        if result["played"] and result["seeked"]:
            page.screenshot(path=str(workspace / "video-in-files.png"))
        return result
    except BrowserError:
        return {"played": False, "seeked": False}


def run(credentials, include_video):
    secret = Credentials.read(credentials)
    require(secret.username.startswith(("qa-queue-", "qa-media-")), "Use an isolated staging test account.")
    _, password = base64.b64decode(secret.authorization.removeprefix("Basic ")).decode().split(":", 1)
    marker = secrets.token_hex(5)
    folder = "QA Media " + marker
    workspace = Path("artifacts") / ("media-stage-" + marker)
    workspace.mkdir(mode=0o700)
    files = {
        "sample-photo.heic": (preview_image(), "image/heic"),
        "sample-letter.pdf": (letter(), "application/pdf"),
        "sample-silent.wav": (silence(), "audio/wav"),
        "sample-document.odt": (open_document(), "application/vnd.oasis.opendocument.text"),
    }
    if include_video:
        fixture = Path("artifacts/test-motion.mp4")
        require(fixture.is_file() and not fixture.is_symlink() and fixture.stat().st_size <= 8 * 1024**2,
                "Provide the existing synthetic test-motion.mp4 fixture.")
        data = fixture.read_bytes()
        require(data[4:8] == b"ftyp", "Invalid synthetic Motion MP4 fixture.")
        files["sample-motion.mp4"] = (data, "video/mp4")
    for name, (data, _) in files.items():
        with (workspace / name).open("xb") as output:
            output.write(data)

    remote = DAV + quote(secret.username, safe="") + "/" + quote(folder, safe="")
    folder_url = URL + "/apps/files/?dir=" + quote("/" + folder, safe="")
    results = {}
    with sync_playwright() as sdk:
        browser = sdk.chromium.launch(args=["--no-proxy-server"])
        context = browser.new_context(base_url=URL, accept_downloads=False, viewport={"width": 1160, "height": 780})
        context.set_default_timeout(15_000)
        context.route("**/*", lambda route: route.continue_()
                      if route.request.url.startswith(URL + "/") else route.abort())
        page = context.new_page()
        page.goto(URL + "/login", wait_until="domcontentloaded")
        page.locator("input[name=user]:visible").fill(secret.username)
        page.locator("input[type=password]:visible").fill(password)
        page.locator("form:has(input[type=password]:visible) button[type=submit]").click()
        page.wait_for_url("**/apps/**")
        token = page.locator("head").get_attribute("data-requesttoken")
        require(token, "The staging browser could not obtain a request token.")
        headers = {"requesttoken": token, "X-Requested-With": "XMLHttpRequest"}
        created = page.request.fetch(remote, method="MKCOL", headers=headers, max_redirects=0)
        require(created.status == 201, f"Creating the synthetic media folder returned HTTP {created.status}.")
        for name, (data, mime) in files.items():
            response = page.request.put(
                remote + "/" + name, data=data,
                headers={**headers, "If-None-Match": "*", "Content-Type": mime}, max_redirects=0,
            )
            require(response.status == 201, f"Uploading {name} returned HTTP {response.status}.")
        ids = file_ids(page, remote, headers)
        require(files.keys() <= ids.keys(), "The staging media file listing was incomplete.")
        for name in files:
            results[name] = {
                "mime": ids[name][1],
                "thumbnail": preview(page, ids[name][0], name.endswith(".heic")),
            }

        pdf = context.new_page()
        results["sample-letter.pdf"]["files_pdf_viewer"] = view_pdf(pdf, folder_url, workspace)
        pdf.close()
        audio = context.new_page()
        results["sample-silent.wav"].update(play_wav(audio, folder_url, remote + "/sample-silent.wav", workspace))
        audio.close()
        if include_video:
            video = context.new_page()
            results["sample-motion.mp4"].update(play_video(video, folder_url, workspace))
            video.close()
        for name, (data, _) in files.items():
            response = page.request.get(remote + "/" + name, max_redirects=0)
            digest = hashlib.sha256(data).hexdigest()
            original = response.status == 200 and hashlib.sha256(response.body()).hexdigest() == digest
            require(original, f"The staged copy of {name} did not preserve the original bytes.")
            results[name]["original_bytes"] = len(data)
            results[name]["sha256"] = digest
        browser.close()
    summary = {"folder": folder, "media": results}
    with (workspace / "result.json").open("x") as output:
        json.dump(summary, output, indent=2)
        output.write("\n")
    print(json.dumps(summary, indent=2))
    print("Retained synthetic evidence in", workspace)
    require(
        results["sample-photo.heic"]["thumbnail"]["rendered"]
        and results["sample-document.odt"]["thumbnail"]["rendered"]
        and results["sample-letter.pdf"]["files_pdf_viewer"]
        and results["sample-silent.wav"]["files_player"]
        and (not include_video or (results["sample-motion.mp4"]["played"] and results["sample-motion.mp4"]["seeked"])),
        "One or more staged media workflows did not render. Review the retained result.",
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("credentials", type=Path, help="Private JSON for a staging QA account")
    parser.add_argument("--video", action="store_true", help="include the existing synthetic test-motion.mp4")
    args = parser.parse_args()
    try:
        run(args.credentials, args.video)
    except Exception as error:
        # Keep browser call logs and form fields out of test output.
        print(f"Staging media check stopped: {type(error).__name__}", file=sys.stderr)
        sys.exit(1)

"""Open the generated media_smoke fixtures on CloudDrive's private browser route."""
import json
from pathlib import Path
import re
import sys
from urllib.parse import quote, urlsplit

from playwright.sync_api import sync_playwright

from browser_smoke import BRIDGE, HOST, URL, verify_peer
from media_stage_browser import MEDIA_PROPS, play_video, play_wav, view_pdf


def run(account_path, folder_record):
    account = json.loads(account_path.read_text())
    folder = folder_record.read_text().strip()
    assert account['username'] == 'cloud-qa-a' and re.fullmatch(r'media-smoke-[0-9a-f]{16}', folder)
    verify_peer()
    remote = '/remote.php/dav/files/cloud-qa-a/' + folder
    files = URL + '/apps/files/?dir=' + quote('/' + folder, safe='')
    evidence = Path('artifacts') / (folder + '-live')
    evidence.mkdir(mode=0o700)
    with sync_playwright() as api:
        browser = api.chromium.launch(args=[
            '--no-proxy-server', f'--host-resolver-rules=MAP {HOST} 127.0.0.1:{BRIDGE[1]}, MAP * ~NOTFOUND',
        ])
        context = browser.new_context(ignore_https_errors=True, viewport={'width': 1160, 'height': 780})
        page = context.new_page()
        page.goto(URL + '/login')
        page.locator('input[name=user]:visible').fill(account['username'])
        page.locator('input[type=password]:visible').fill(account['password'])
        page.locator('form:has(input[type=password]:visible) button[type=submit]').click()
        page.wait_for_url(lambda address: urlsplit(address).path.startswith('/apps/'))
        photo = page.evaluate(r'''async ({path, xml}) => {
            const listing = await fetch(path, {method: 'PROPFIND', body: xml, headers: {
                Depth: '0', 'Content-Type': 'application/xml', requesttoken: document.head.dataset.requesttoken,
            }});
            if (listing.status !== 207) return false;
            const doc = new DOMParser().parseFromString(await listing.text(), 'application/xml');
            const id = doc.getElementsByTagNameNS('http://owncloud.org/ns', 'fileid')[0]?.textContent ?? '';
            if (!/^\d+$/.test(id)) return false;
            const preview = await fetch('/core/preview?fileId=' + id + '&x=144&y=144&a=1&forceIcon=0&mimeFallback=0');
            if (!preview.ok) return false;
            const image = await createImageBitmap(await preview.blob());
            return image.width >= 96 && image.height >= 96;
        }''', {'path': remote + '/sample-photo.heic', 'xml': MEDIA_PROPS.decode()})
        audio = play_wav(context.new_page(), files, remote + '/sample-silent.wav', evidence,
                         allow_decode_fallback=False)
        pdf = view_pdf(context.new_page(), files, evidence)
        video = play_video(context.new_page(), files, evidence)
        results = {'heic_thumbnail': photo, 'pdf_rendered': pdf, 'audio': audio, 'video': video}
        (evidence / 'result.json').write_text(json.dumps(results, indent=2) + '\n')
        assert photo and pdf and audio['files_player'] and video['played'] and video['seeked']
        browser.close()
    print('Private browser route verified HEIC preview, PDF rendering, WAV playback and MP4 seeking.')


if __name__ == '__main__':
    if len(sys.argv) != 3:
        raise SystemExit('Usage: media_live_release.py qa-account.json synthetic-folder-record')
    try:
        run(Path(sys.argv[1]), Path(sys.argv[2]))
    except Exception as error:
        print(f'Media release check failed ({type(error).__name__}).', file=sys.stderr)
        raise SystemExit(1)

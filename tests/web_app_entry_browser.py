#!/usr/bin/env python3
"""Verify the signed-out Cloudey web app entry on a loopback test fixture."""

import argparse
from pathlib import Path
import re
from urllib.parse import urljoin, urlsplit

from playwright.sync_api import sync_playwright


ENTRY = '/apps/ee_cloud_transfers/install'
LOGIN = re.compile(r'/login(?:[?#]|$)')


def run(url, executable, artifacts):
    resolved = urlsplit(url)
    if (resolved.scheme not in ('http', 'https') or resolved.hostname != '127.0.0.1'
            or resolved.username or resolved.password or resolved.path not in ('', '/')
            or resolved.query or resolved.fragment):
        raise SystemExit('Use the origin of a loopback Nextcloud test fixture.')
    origin = url.rstrip('/')
    if artifacts:
        artifacts.mkdir(mode=0o700)

    with sync_playwright() as sdk:
        browser = sdk.webkit.launch(executable_path=executable)
        for width, color in ((390, 'light'), (320, 'dark')):
            context = browser.new_context(
                viewport={'width': width, 'height': 844}, device_scale_factor=2,
                is_mobile=True, has_touch=True, color_scheme=color,
            )
            context.route('**/*', lambda route: route.continue_()
                          if route.request.url.startswith(origin + '/') else route.abort())
            page = context.new_page()
            errors = []
            page.on('pageerror', lambda _: errors.append('page error'))
            response = page.goto(origin + ENTRY, wait_until='load')
            assert response.status == 200 and page.title() == 'Install Cloudey'
            assert page.get_by_role('heading', name='Install Cloudey', exact=True).is_visible()
            assert page.locator('form, script').count() == 0
            assert page.evaluate('window.isSecureContext && !localStorage.length && !sessionStorage.length')
            assert page.evaluate('document.documentElement.scrollWidth <= window.innerWidth')
            assert page.evaluate('getComputedStyle(document.body).display === "grid"')

            manifest = page.locator('link[rel="manifest"]')
            assert manifest.count() == 1
            manifest_url = manifest.evaluate('(link) => link.href')
            assert manifest_url.startswith(origin + '/apps/theming/manifest')
            data = page.evaluate('''async (url) => {
                const response = await fetch(url);
                if (!response.ok) throw new Error('The themed web manifest did not load.');
                return response.json();
            }''', manifest_url)
            assert data['name'] == data['short_name'] == 'Cloudey'
            assert data['display'] == 'standalone'
            start = urljoin(manifest_url, data['start_url']).rstrip('/')
            assert start == origin
            assert any(icon['type'] == 'image/png' and '512x512' in icon['sizes']
                       and urljoin(manifest_url, icon['src']).startswith(origin + '/')
                       for icon in data['icons'])

            touch_icon = page.locator('link[rel="apple-touch-icon"]').evaluate('(link) => link.href')
            assert touch_icon.startswith(origin + '/apps/theming/icon')
            assert page.locator('main img').evaluate('(image) => image.complete && image.naturalWidth >= 180')
            if artifacts:
                page.screenshot(path=artifacts / f'cloudey-install-{width}-{color}.png')

            for path in ('/apps/files/', '/apps/ee_cloud_transfers/'):
                gated = context.request.get(origin + path, max_redirects=0)
                assert gated.status in (401, 403) or (
                    gated.status in (301, 302, 303) and LOGIN.search(gated.headers['location'])
                ), 'File access must remain gated for anonymous sessions.'
            page.get_by_role('link', name='Open Cloudey', exact=True).click()
            page.wait_for_url(LOGIN, wait_until='domcontentloaded')
            assert page.url.startswith(origin + '/') and 'Cloudey' in page.title()
            assert not errors
            context.close()
            print(f'WebKit {browser.version}, {width}px {color} passed the signed-out Cloudey entry check.', flush=True)
        browser.close()


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--url', required=True)
    parser.add_argument('--webkit', help='Optional Playwright WebKit executable path.')
    parser.add_argument('--artifacts', type=Path, help='New directory for signed-out screenshots.')
    args = parser.parse_args()
    run(args.url, args.webkit, args.artifacts)

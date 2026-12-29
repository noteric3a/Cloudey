"""Check the default browser sign-in limit in the stopped transfer review stack.

Run from the repo with `python3 tests/sign_in_rate_limit_review.py`.
The test leaves two synthetic accounts and the ordinary throttle evidence in
place. Nextcloud expires the block automatically. Wait for the 12-hour attempt
window to clear before repeating the check on the same stopped review stack.
"""

from contextlib import contextmanager
import fcntl
from html import unescape
import http.client
from http.cookies import SimpleCookie
import io
import json
from pathlib import Path
import re
import secrets
import subprocess
import sys
import time
from urllib.parse import urlencode, urlsplit

from full_disk_review import HOST, NETWORK, PROJECT, STATE
from webdav_smoke import SmokeError, require


APP = PROJECT + '-app-1'
FRONTEND = PROJECT + '_frontend'
SERVICES = [PROJECT + '-db-1', PROJECT + '-cache-1', APP]
LOGIN = '/index.php/login'
LIMIT = 10


def run(*args, input=None, timeout=45):
    command = subprocess.run(args, input=input, capture_output=True, timeout=timeout)
    require(command.returncode == 0, f'{args[0]} failed in the isolated review.')
    return command.stdout


def occ(*args):
    return run('docker', 'exec', '--user', 'www-data', APP, 'php', 'occ', *args)


@contextmanager
def review():
    entries = json.loads(run('docker', 'inspect', *SERVICES))
    backend, frontend = json.loads(run('docker', 'network', 'inspect', NETWORK, FRONTEND))
    require(backend['Internal'] and all(
                n['Driver'] == 'bridge' and not n['Containers'] and n['Labels'].get('com.docker.compose.project') == PROJECT
                for n in (backend, frontend)),
            'The review networks are not empty and project-scoped.')
    gateway = frontend['IPAM']['Config'][0]['Gateway']
    for entry, name in zip(entries, SERVICES):
        config = entry['HostConfig']
        expected_ports = {'80/tcp': [{'HostIp': '127.0.0.1', 'HostPort': '18883'}]} if name == APP else {}
        expected_networks = {NETWORK, FRONTEND} if name == APP else {NETWORK}
        require(entry['Name'] == '/' + name and entry['Config']['Labels'].get('com.docker.compose.project') == PROJECT
                and config['NetworkMode'] == NETWORK and set(entry['NetworkSettings']['Networks']) == expected_networks
                and (config['PortBindings'] or {}) == expected_ports and not entry['State']['Running'],
                'The review stack is active or its isolation changed.')
        require(all(m['Name'].startswith(PROJECT + '_test-') for m in entry['Mounts'] if m['Type'] == 'volume'),
                'The review stack contains an unexpected data volume.')

    started = []
    try:
        for name in SERVICES:
            run('docker', 'start', name)
            started.append(name)
            for _ in range(40):
                try:
                    if name == APP:
                        status, _, body, _ = request('/status.php')
                        info = json.loads(body)
                        if status == 200 and info['installed'] and not info['maintenance'] and not info['needsDbUpgrade']:
                            break
                    elif run('docker', 'inspect', '--format', '{{.State.Health.Status}}', name).strip() == b'healthy':
                        break
                except (SmokeError, ValueError):
                    pass
                time.sleep(0.5)
            else:
                raise SmokeError('A review service did not become ready.')
        yield gateway
    finally:
        if started:
            run('docker', 'stop', '--time', '6', *reversed(started))


def request(path, *, internal=False, headers=None, data=None):
    prefix = ('docker', 'exec', '-i', APP) if internal else ()
    target = '127.0.0.1:80' if internal else HOST
    options = [f'url = "http://{target}{path}"', f'header = "Host: {HOST}"']
    for key, value in (headers or {}).items():
        options.append(f'header = {json.dumps(f"{key}: {value}")}')
    if data:
        options.append(f'data = "{urlencode(data)}"')
    start = time.monotonic()
    result = run(*prefix, 'curl', '-q', '--silent', '--show-error', '--include', '--noproxy', '*',
                 '--max-time', '65', '--max-filesize', '1048576', '--config', '-',
                 input=('\n'.join(options) + '\n').encode(), timeout=68)
    elapsed = round((time.monotonic() - start) * 1000)
    raw_headers, separator, body = result.partition(b'\r\n\r\n')
    require(separator and re.match(rb'HTTP/1\.[01] [1-5][0-9]{2} ', raw_headers), 'Malformed review HTTP response.')
    status_line, _, header_lines = raw_headers.partition(b'\r\n')
    return int(status_line.split()[1]), http.client.parse_headers(io.BytesIO(header_lines)), body, elapsed


def update_cookies(cookies, headers):
    for value in headers.get_all('Set-Cookie', []):
        cookies.load(value)


def cookie_header(cookies):
    return '; '.join(f'{name}={item.coded_value}' for name, item in cookies.items())


def sign_in(name, password, *, internal=False):
    status, headers, body, _ = request(LOGIN, internal=internal)
    token = re.search(rb'data-requesttoken="([^"]+)"', body)
    require(status == 200 and token, 'The review sign-in form did not provide a request token.')
    cookies = SimpleCookie()
    update_cookies(cookies, headers)
    require(cookies, 'The review sign-in form did not set a session cookie.')
    status, headers, _, elapsed = request(
        LOGIN, internal=internal, headers={'Origin': 'http://' + HOST, 'Cookie': cookie_header(cookies)},
        data={'requesttoken': unescape(token[1].decode()), 'user': name, 'password': password},
    )
    update_cookies(cookies, headers)
    return status, headers, elapsed, cookies


def require_account_session(result, name, *, internal=False):
    status, _, _, cookies = result
    require(status in (302, 303), 'The valid review sign-in did not redirect.')
    status, _, body, _ = request('/ocs/v2.php/cloud/user?format=json', internal=internal,
                                 headers={'Cookie': cookie_header(cookies), 'OCS-APIRequest': 'true'})
    require(status == 200 and json.loads(body)['ocs']['data']['id'] == name,
            'The valid review sign-in did not establish the expected account session.')


def new_account():
    name = 'qa-rate-limit-' + secrets.token_hex(6)
    password = secrets.token_urlsafe(32)
    run('docker', 'exec', '-i', '--user', 'www-data', APP, 'sh', '-ec',
        'IFS= read -r NC_PASS; export NC_PASS; exec php occ user:add --password-from-env --no-interaction "$1"',
        'qa-rate-limit', name, input=password.encode() + b'\n')
    return name, password


def attempts(ip, hours):
    return json.loads(occ('security:bruteforce:attempts', ip, 'login', f'--interval={hours}', '--output=json'))


def verify(gateway):
    settings = {
        'auth.bruteforce.protection.enabled': ('true', '1'),
        'auth.bruteforce.protection.testing': ('false', '0', ''),
        'auth.bruteforce.max-attempts': (str(LIMIT),),
    }
    for key, allowed in settings.items():
        actual = occ('config:system:get', key, '--default-value=' + allowed[0]).decode().strip()
        require(actual in allowed, 'The review stack does not use the expected brute force defaults.')
    for ip in (gateway, '127.0.0.1'):
        counters = attempts(ip, 12)
        require(counters['attempts'] == 0 and not counters['bypass-listed'],
                'A review source already has login failures or bypasses the throttle.')

    first = new_account()
    second = new_account()
    require_account_session(sign_in(*first), first[0])
    rejected = []
    advertised = []
    elapsed = []
    wrong = secrets.token_urlsafe(32)
    for index in range(LIMIT + 1):
        status, headers, elapsed_ms, _ = sign_in(second[0], wrong)
        rejected.append(status)
        elapsed.append(elapsed_ms)
        if index == LIMIT:
            require(status == 429, 'The bounded invalid sign-in sequence did not reach HTTP 429.')
            break
        location = urlsplit(headers.get('Location', ''))
        delay = headers.get('X-Nextcloud-Bruteforce-Throttled', '')
        require(status in (302, 303) and location.path.removeprefix('/index.php') == '/login'
                and re.fullmatch(r'[0-9]+ms', delay), 'An invalid sign-in did not record an increasing throttle.')
        advertised.append(int(delay[:-2]))
    require(all(a <= b for a, b in zip(advertised, advertised[1:])) and advertised[-1] > advertised[0],
            'The advertised throttle did not increase.')
    require(sign_in(*first)[0] == 429, 'A second account did not share the blocked source’s restriction.')
    require_account_session(sign_in(*second, internal=True), second[0], internal=True)
    require(attempts(gateway, 0.5)['attempts'] == LIMIT + 1 and attempts('127.0.0.1', 0.5)['attempts'] == 0,
            'The recorded attempts did not stay scoped to the blocked source.')
    return {
        'invalid_post_statuses': rejected,
        'advertised_throttle_ms': advertised,
        'measured_post_ms': elapsed,
        'valid_login_from_blocked_source_http': 429,
        'same_target_account_signed_in_from_separate_source': True,
    }


def main():
    lock_path = STATE / 'capacity-review.lock'
    require(lock_path.is_file() and not lock_path.is_symlink() and lock_path.stat().st_mode & 0o077 == 0,
            'Expected the existing private review lock.')
    with lock_path.open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with review() as gateway:
            result = verify(gateway)
    print(json.dumps(result, indent=2))


if __name__ == '__main__':
    try:
        main()
    except SmokeError as error:
        sys.exit(str(error))

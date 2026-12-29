"""Create fresh credentials outside the deployment repository."""
from pathlib import Path
from ipaddress import IPv4Address, IPv4Network
import os
import re
import secrets
import sys

def production_config():
    keys = ('CLOUD_TAILNET_HOST', 'CLOUD_FRONT_SUBNET', 'CLOUD_APP_IP', 'CLOUD_PROXY_IP',
            'CLOUD_TAILSCALE_PEER_IP', 'CLOUD_EDGE_IP', 'CLOUD_NAS_NETWORK')
    try:
        host, subnet, app, proxy, peer, edge, network = (os.environ[key] for key in keys)
        if not re.fullmatch(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+\.ts\.net', host):
            raise ValueError('Use the deployment’s Tailscale MagicDNS name.')
        if not re.fullmatch(r'[A-Za-z0-9][A-Za-z0-9_.-]*', network):
            raise ValueError('Use an existing Docker sidecar network name.')
        subnet = IPv4Network(subnet)
        app, proxy, peer, edge = map(IPv4Address, (app, proxy, peer, edge))
        if len({app, proxy, peer, edge}) != 4 or app not in subnet or proxy not in subnet:
            raise ValueError('Use distinct addresses with app and proxy on the frontend subnet.')
    except KeyError as error:
        raise SystemExit(f'Missing required production setting {error.args[0]}. See CONTRIBUTING.md.') from None
    except ValueError as error:
        raise SystemExit(str(error)) from None
    domain = f'{host}:9445'
    proxy_regex = '^' + str(proxy).replace('.', '[.]') + r'\z'
    settings = (f"CLOUD_NAS_NETWORK={network}\nCLOUD_EDGE_IP={edge}\nPROXY_REGEX='{proxy_regex}'\n")
    template = Path(__file__).with_name('nginx.conf').read_text()
    template = (template.replace('@CLOUD_TAILNET_HOST@', host)
                .replace('@CLOUD_TAILSCALE_PEER_IP@', str(peer)).replace('@APP_IP@', str(app)))
    return domain, subnet, app, proxy, settings, template

def init(profile):
    if profile == 'production':
        domain, subnet, app_ip, proxy_ip, settings, nginx = production_config()
        url = 'https://' + domain
    else:
        domain = '127.0.0.1:18880'
        subnet, app_ip, proxy_ip = '172.28.241.0/28', '172.28.241.3', '172.28.241.2'
        url, settings, nginx = 'http://' + domain, '', None
    state = Path.home() / ".local/share/ee-clouddrive" / profile
    state.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    parent = state.parent.lstat()
    if state.parent.is_symlink() or parent.st_uid != os.getuid() or parent.st_mode & 0o077:
        raise SystemExit("The CloudDrive state parent must be private.")
    state.mkdir(mode=0o700)
    dashboard = state / "dashboard"
    dashboard.mkdir(mode=0o755)
    os.chmod(dashboard, 0o755)

    def write(name, content, mode=0o644):
        with (state / name).open("x") as stream:
            stream.write(content + "\n")
            os.fchmod(stream.fileno(), mode)

    for name in ("database-password", "database-root", "admin-bootstrap", "owner-password"):
        write(name, secrets.token_urlsafe(36), 0o600 if name == "owner-password" else 0o644)
    cache_password = secrets.token_hex(36)
    write("cache-password", cache_password)
    write("cache.conf", "\n".join((
        "bind 0.0.0.0", "protected-mode yes", "save \"\"", "appendonly no",
        "maxmemory 384mb", "maxmemory-policy noeviction", "requirepass " + cache_password,
    )))
    write("runtime.env", f"CLOUD_STATE={state}\nCLOUD_HOST={domain}\nCLOUD_URL={url}\n"
                         f"FRONT_SUBNET={subnet}\nAPP_IP={app_ip}\nPROXY_IP={proxy_ip}\n" + settings, 0o600)
    if nginx is not None:
        write('nginx.conf', nginx)
    print("Initialized private state for", profile)

if __name__ == "__main__":
    os.umask(0o077)
    if len(sys.argv) != 2 or sys.argv[1] not in {"stage", "production"}:
        raise SystemExit("Usage: init_state.py stage|production")
    init(sys.argv[1])

#!/usr/bin/env python3
"""Check CloudDrive's private route using only the NAS and its existing containers."""

import argparse
import http.client
import ipaddress
import json
from pathlib import Path
import secrets
import socket
import ssl
import subprocess
import os
import sys
from urllib.parse import urljoin, urlsplit


HOST = os.environ.get("CLOUD_TAILNET_HOST", "cloud.example.invalid")
PORT = 9445
BASE = f"https://{HOST}:{PORT}/"
TAILSCALE = os.environ.get("CLOUD_TAILSCALE_CONTAINER", "cloud-tailscale")
WORKER = "ee-clouddrive-stage-app-1"
EDGE = "ee-clouddrive-production-edge-1"
APP = "ee-clouddrive-production-app-1"


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def command(*args):
    return subprocess.check_output(args, text=True, stderr=subprocess.DEVNULL, timeout=12).strip()


def inspect(*names):
    return json.loads(command("docker", "inspect", *names))


def stage_socket(address, port):
    return json.loads(command("docker", "exec", "-u", "33:33", WORKER, "php", "-r", """
        $address = str_contains($argv[1], ':') ? '[' . $argv[1] . ']' : $argv[1];
        $connection = @stream_socket_client('tcp://' . $address . ':' . $argv[2], $errno, $error, 2);
        echo json_encode(['connected' => is_resource($connection), 'errno' => $errno]);
    """, str(address), str(port)))


def host_socket(address):
    family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
    with socket.socket(family) as client:
        client.settimeout(2)
        client.bind((str(address), 0))
        try:
            client.connect((str(address), PORT))
            return {"connected": True}
        except OSError as error:
            return {"connected": False, "errno": error.errno, "exception": type(error).__name__}


def private_request(tail_ip, context, path):
    # The socket pair carries the existing Tailscale peer's stream without a TCP listener.
    local, peer = socket.socketpair()
    try:
        with subprocess.Popen(["docker", "exec", "-i", TAILSCALE, "tailscale", "nc", str(tail_ip), str(PORT)],
                              stdin=peer, stdout=peer, stderr=subprocess.DEVNULL) as relay:
            peer.close()
            connection = http.client.HTTPSConnection(HOST, PORT, context=context, timeout=5)
            try:
                local.settimeout(5)
                connection.sock = context.wrap_socket(local, server_hostname=HOST)
                protocol = connection.sock.version()
                connection.request("GET", path, headers={"Accept": "application/json,text/html", "Connection": "close"})
                response = connection.getresponse()
                location = response.getheader("Location")
                destination = urlsplit(urljoin(BASE, location)) if location else None
                result = {"status": response.status, "tls": protocol,
                          "hsts": bool(response.getheader("Strict-Transport-Security")),
                          "private_sign_in_redirect": bool(destination and destination.scheme == "https"
                                                           and destination.netloc == f"{HOST}:{PORT}"
                                                           and destination.path in ("/login", "/index.php/login"))}
                if path == "/status.php":
                    body = json.loads(response.read(4096))
                    result["installed"] = body.get("installed") is True
                    result["version"] = body.get("versionstring")
                    result["maintenance"] = body.get("maintenance")
                return result
            finally:
                connection.close()
                local.close()
                try:
                    relay.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    relay.terminate()
                    try:
                        relay.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        relay.kill()
    finally:
        local.close()
        peer.close()


def run(ca):
    worker, edge, app, sidecar = inspect(WORKER, EDGE, APP, TAILSCALE)
    networks = [item["NetworkSettings"]["Networks"] for item in (worker, edge, app, sidecar)]
    worker_net, edge_net, app_net, sidecar_net = networks
    require(all(item["State"]["Running"] for item in (worker, edge, app, sidecar)),
            "The existing review endpoints must already be running.")
    require(not (set(worker_net) & (set(edge_net) | set(app_net) | set(sidecar_net))),
            "The staging worker shares a production or Tailscale network.")
    frontend = set(edge_net) & set(app_net)
    relay_net = set(edge_net) & set(sidecar_net)
    require(len(frontend) == len(relay_net) == 1, "The production bridge layout differs from this check.")
    frontend, relay_net = next(iter(frontend)), next(iter(relay_net))
    relay_target = ipaddress.ip_address(edge_net[relay_net]["IPAddress"])
    serve = json.loads(command("docker", "exec", TAILSCALE, "tailscale", "serve", "status", "--json"))
    route = serve.get("TCP", {}).get(str(PORT), {})
    require(route.get("TCPForward") == f"{relay_target}:{PORT}" and route.get("ProxyProtocol") == 1,
            "The expected private Tailscale TCP forward is absent.")
    proxy_config = command("docker", "exec", EDGE, "cat", "/etc/nginx/nginx.conf")
    repository_config = Path(__file__).resolve().parents[1] / "deploy" / "nginx.conf"
    sidecar_address = ipaddress.ip_address(sidecar_net[relay_net]["IPAddress"])
    trusted_proxies = [line.strip() for line in proxy_config.splitlines()
                       if line.strip().startswith("set_real_ip_from ")]
    gateway = {
        "runtime_matches_repository": proxy_config == repository_config.read_text().strip(),
        "sidecar_is_only_declared_trusted_proxy": trusted_proxies == [f"set_real_ip_from {sidecar_address};"],
        "tls_listener_requires_proxy_protocol": f"listen {PORT} ssl proxy_protocol;" in proxy_config,
        "rejects_other_transport_peers": "if ($trusted_peer = 0) {\n            return 403;" in proxy_config,
    }
    funnel = any(enabled for listener, enabled in serve.get("AllowFunnel", {}).items()
                 if listener.endswith(f":{PORT}"))
    port_listeners = command("ss", "-H", "-ltn", f"( sport = :{PORT} )")
    production_publications = any(item["HostConfig"].get("PortBindings") for item in (edge, app, sidecar))
    local_ca = ssl.create_default_context(cafile=str(ca))
    tail_ip = ipaddress.IPv4Address(command("docker", "exec", TAILSCALE, "tailscale", "ip", "-4"))
    addresses = [ipaddress.ip_address(address["local"])
                 for family in ("-4", "-6")
                 for bridge in json.loads(command("ip", "-j", family, "address", "show", "dev", "br0", "scope", "global"))
                 for address in bridge.get("addr_info", []) if "local" in address]
    require(any(address.version == 4 for address in addresses), "The active LAN IPv4 address is absent.")
    return {
        "funnel_enabled": funnel,
        "host_tcp_listener": bool(port_listeners),
        "production_port_publications": production_publications,
        "nginx_transport": gateway,
        "staging_worker_networks_disjoint": True,
        "host_lan_addresses": [{"family": address.version, **host_socket(address)} for address in addresses],
        "worker_to_host_lan_addresses": [{"family": address.version, **stage_socket(address, PORT)} for address in addresses],
        "worker_to_production_bridges": {
            "edge_frontend": stage_socket(edge_net[frontend]["IPAddress"], PORT),
            "edge_nas": stage_socket(relay_target, PORT),
            "app_frontend": stage_socket(app_net[frontend]["IPAddress"], 80),
        },
        "tailnet_self_route": {name: private_request(tail_ip, local_ca, path) for name, path in (
            ("status", "/status.php"), ("sign_in", "/login"), ("anonymous_files", "/apps/files/"),
            ("anonymous_webdav", "/remote.php/dav/"),
        )},
    }


def check(result):
    require(not any(result[key] for key in ("funnel_enabled", "host_tcp_listener", "production_port_publications")),
            "A CloudDrive listener, publication or Funnel setting extended beyond the intended private route.")
    require(all(result["nginx_transport"].values()), "The running HTTPS proxy differs from the expected private configuration.")
    probes = (result["host_lan_addresses"] + result["worker_to_host_lan_addresses"]
              + list(result["worker_to_production_bridges"].values()))
    require(not any(probe["connected"] for probe in probes), "A non-tailnet socket reached a CloudDrive endpoint.")
    live = result["tailnet_self_route"]
    require(live["status"]["status"] == 200 and live["status"].get("installed") and not live["status"].get("maintenance")
            and live["sign_in"]["status"] == 200 and live["anonymous_files"]["status"] in (302, 303)
            and live["anonymous_files"]["private_sign_in_redirect"] and live["anonymous_webdav"]["status"] == 401
            and all(response["hsts"] for response in live.values()),
            "The private live route did not meet its service and anonymous access limits.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("ca", type=Path, help="The NAS's existing public CloudDrive CA certificate")
    parser.add_argument("--artifacts", type=Path, help="Optional directory for private evidence")
    args = parser.parse_args()
    try:
        result = run(args.ca)
        print(json.dumps(result, indent=2))
        if args.artifacts:
            directory = args.artifacts / ("private-network-" + secrets.token_hex(5))
            directory.mkdir(mode=0o700, parents=True)
            with (directory / "result.json").open("x") as output:
                json.dump(result, output, indent=2)
                output.write("\n")
            print("Retained evidence in", directory)
        check(result)
    except RuntimeError as error:
        print(f"Private route check stopped: {error}", file=sys.stderr)
        sys.exit(1)
    except (OSError, ValueError, http.client.HTTPException, subprocess.SubprocessError) as error:
        print(f"Private route check stopped: {type(error).__name__}", file=sys.stderr)
        sys.exit(1)

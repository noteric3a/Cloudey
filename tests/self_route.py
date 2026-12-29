"""Run a CloudDrive probe through tests/tailnet_bridge.py with full TLS verification."""
import runpy
import socket
import os
import sys

DOMAIN = os.environ.get("CLOUD_TAILNET_HOST", "cloud.example.invalid")
resolve = socket.getaddrinfo

def through_bridge(host, port, *args, **kwargs):
    if (host, port) == (DOMAIN, 9445):
        return resolve("127.0.0.1", 19445, *args, **kwargs)
    return resolve(host, port, *args, **kwargs)

if len(sys.argv) < 2:
    raise SystemExit("Usage: self_route.py path/to/probe.py [probe arguments]")
socket.getaddrinfo = through_bridge
sys.argv = sys.argv[1:]
runpy.run_path(sys.argv[0], run_name="__main__")

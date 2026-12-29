"""Find unused benchmark-range subnets for internal recovery test networks."""

import argparse
from ipaddress import ip_network
import json
import random
import subprocess


POOL = ip_network('198.19.224.0/20')


def existing_ipv4():
    route_json = subprocess.check_output(['ip', '-j', '-4', 'route', 'show', 'table', 'all'])
    routes = (route['dst'] for route in json.loads(route_json) if route['dst'] != 'default')
    networks = subprocess.check_output(['docker', 'network', 'ls', '-q'], text=True).split()
    config = subprocess.check_output(
        ['docker', 'network', 'inspect', '--format', '{{json .IPAM.Config}}', *networks], text=True,
    ).splitlines() if networks else ()
    configured = (entry['Subnet'] for line in config for entry in (json.loads(line) or ()) if entry.get('Subnet'))
    for entry in (*routes, *configured):
        subnet = ip_network(entry, strict=False)
        if subnet.version == 4 and POOL.overlaps(subnet):
            yield subnet


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('count', type=int, choices=(1, 2))
    count = parser.parse_args().count
    occupied = tuple(existing_ipv4())
    candidates = [subnet for subnet in POOL.subnets(new_prefix=28)
                  if not any(subnet.overlaps(active) for active in occupied)]
    if len(candidates) < count:
        raise SystemExit('No unused recovery subnet is available in the benchmark range.')
    # Docker also refuses an overlap if another process allocates the same subnet before us.
    print(*random.SystemRandom().sample(candidates, count))


if __name__ == '__main__':
    main()

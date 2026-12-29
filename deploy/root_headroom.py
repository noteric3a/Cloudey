"""Read current Cloudey root headroom and compare an owner-provided LVM report."""

import argparse
import json
import os
from pathlib import Path
import re
import stat
import sys

from host_snapshot import observe_root_storage


GIB = 1024**3
MAX_REPORT_BYTES = 64 * 1024


def root_device():
    device = os.stat('/').st_dev
    block = Path('/sys/dev/block') / f'{os.major(device)}:{os.minor(device)}'
    if not (block / 'dm/uuid').read_text().startswith('LVM-'):
        raise ValueError('The mounted root filesystem is not a device-mapper LVM volume.')
    members = list((block / 'slaves').iterdir())
    if len(members) != 1:
        raise ValueError('This root LV check requires exactly one backing physical volume.')
    size_bytes = int((members[0] / 'size').read_text()) * 512
    return '/dev/' + members[0].name, (block / 'dm/name').read_text().strip(), size_bytes


def load_report(path):
    flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
    with os.fdopen(os.open(path, flags), 'rb') as stream:
        info = os.fstat(stream.fileno())
        if (not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o077
                or not 0 < info.st_size <= MAX_REPORT_BYTES):
            raise ValueError('The LVM report must be a small owner-only regular file.')
        data = stream.read(MAX_REPORT_BYTES + 1)
    if len(data) > MAX_REPORT_BYTES:
        raise ValueError('The LVM report exceeds the size limit.')
    return json.loads(data)


def root_extent_report(report, root_pv, mapper_name, size_bytes):
    section, = report['report']
    volume, = section['pv']
    vg = volume['vg_name']
    if not re.fullmatch(r'[a-zA-Z0-9+_.-]{1,127}', vg) or vg.startswith('-'):
        raise ValueError('The LVM report contains an invalid volume group name.')
    mapper_prefix = vg.replace('-', '--') + '-'
    lv_suffix = mapper_name.removeprefix(mapper_prefix)
    if volume['pv_name'] != root_pv or lv_suffix == mapper_name or not lv_suffix or lv_suffix.startswith('-'):
        raise ValueError('The LVM report does not identify the mounted root volume group and physical volume.')

    def integer(field):
        value = str(volume[field]).strip()
        if not re.fullmatch(r'[0-9]{1,20}', value):
            raise ValueError('The LVM report requires exact byte and extent counts.')
        return int(value)

    extent_size, free_count = integer('vg_extent_size'), integer('vg_free_count')
    extent_count, pv_count, allocated = (integer(key) for key in
                                          ('vg_extent_count', 'pv_pe_count', 'pv_pe_alloc_count'))
    free_bytes = free_count * extent_size
    if (not 0 <= free_count <= extent_count or min(extent_size, extent_count) <= 0
            or extent_count * extent_size > size_bytes
            or pv_count != extent_count or allocated + free_count != pv_count
            or free_bytes != integer('vg_free') or free_bytes != integer('pv_free')):
        raise ValueError('The LVM report does not show consistent capacity for a one-PV volume group.')
    return extent_size, free_count


def headroom_plan(root_available, target, extent_size, free_count):
    shortfall = max(0, target - root_available)
    extents_needed = (shortfall + extent_size - 1) // extent_size
    return {'root_available_bytes_now': root_available, 'target_available_bytes': target,
            'reported_vg_free_extents': free_count, 'extent_size_bytes': extent_size,
            'reported_vg_free_bytes': free_count * extent_size,
            'minimum_extents_for_target_before_filesystem_overhead': extents_needed,
            'upper_bound_available_bytes_if_reported_extents_added': root_available + free_count * extent_size,
            'target_possible_before_filesystem_overhead': extents_needed <= free_count}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--lvm-report', type=Path, required=True, help='Owner-only JSON from a targeted, read-only pvs report')
    parser.add_argument('--target-gib', type=int, required=True, help='Desired available root space in GiB')
    args = parser.parse_args()
    if args.target_gib <= 0:
        parser.error('--target-gib must be positive')
    try:
        report = load_report(args.lvm_report)
        extent_size, free_count = root_extent_report(report, *root_device())
        available = observe_root_storage()['available_bytes']
        plan = headroom_plan(available, args.target_gib * GIB, extent_size, free_count)
    except (OSError, KeyError, TypeError, UnicodeError, json.JSONDecodeError):
        raise SystemExit('The root device or LVM report could not be read.') from None
    except ValueError as error:
        raise SystemExit(str(error)) from None
    print(json.dumps(plan, indent=2))


if __name__ == '__main__':
    main()

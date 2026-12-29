#!/usr/bin/env python3
"""Collect an allowlisted, private snapshot of NAS host health."""

import argparse
import datetime as dt
import json
import os
import re
import secrets
import stat
import subprocess
import sys
import time
from decimal import Decimal
from pathlib import Path


DRIVES = ("Seagate 12 TB", "Samsung 870 4 TB", "TEAM 4.10 TB", "Samsung 990 4 TB")
STORAGE = {"/": "Ubuntu", "NAS": "NAS", "SSD": "SSD", "NVMe": "NVMe"}
DRIVE_LINE = re.compile(r"(-?\d{1,3}) C \| (.+) \| sample (\d{1,12}) min ago")
ATA = re.compile(r"bad sectors (\d{1,20}), SMART failure (True|False)")
NVME = re.compile(r"media errors (\d{1,20}), wear (\d{1,3})%, critical warnings (\d{1,3})")
SPACE = re.compile(r"(\d{1,13}\.\d) GB available \| (\d{1,3}\.\d)% used")
MAX_REPORT_BYTES = 32_768
ROOT_CRITICAL_BYTES = 8 * 1024**3


def now():
    return dt.datetime.now(dt.timezone.utc).isoformat(timespec="seconds")


def cpu_ticks():
    fields = Path("/proc/stat").read_text().splitlines()[0].split()
    if fields[0] != "cpu" or len(fields) < 9:
        raise ValueError("invalid processor counters")
    user, nice, system, idle, wait, irq, softirq, steal = map(int, fields[1:9])
    # Linux includes guest time in user and nice. Summing the guest fields again
    # would overstate the total on a host that runs virtual machines.
    busy = user + nice + system + irq + softirq + steal
    return busy, busy + idle + wait


def network_bytes():
    counters = {}
    for line in Path("/proc/net/dev").read_text().splitlines()[2:]:
        name, data = line.split(":", 1)
        name = name.strip()
        if not re.fullmatch(r"[\w.-]{1,15}", name):
            raise ValueError("invalid interface name")
        if not (Path("/sys/class/net") / name / "device").exists():
            continue
        fields = data.split()
        if len(fields) != 16:
            raise ValueError("invalid interface counters")
        counters[name] = int(fields[0]), int(fields[8])
    return counters


def memory():
    counters = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, value = line.split(":", 1)
        if key in {"MemTotal", "MemAvailable"}:
            number, unit = value.split()
            if unit != "kB":
                raise ValueError("invalid memory unit")
            counters[key] = int(number) * 1024
    total, available = counters["MemTotal"], counters["MemAvailable"]
    if not 0 <= available <= total or total <= 0:
        raise ValueError("invalid memory availability")
    return {"total_bytes": total, "available_bytes": available, "used_bytes": total - available}


def tcp_sessions():
    lines = [line.split()[1:] for line in Path("/proc/net/snmp").read_text().splitlines()
             if line.startswith("Tcp: ")]
    keys, values = lines
    if len(keys) != len(values):
        raise ValueError("invalid TCP counters")
    return int(dict(zip(keys, values))["CurrEstab"])


def observe_system():
    began = time.monotonic()
    first_busy, first_total = cpu_ticks()
    first_net = network_bytes()
    time.sleep(1)
    last_busy, last_total = cpu_ticks()
    last_net = network_bytes()
    elapsed = time.monotonic() - began
    busy, total = last_busy - first_busy, last_total - first_total
    sessions = tcp_sessions()
    if not 0 <= busy <= total or total <= 0 or sessions < 0:
        raise ValueError("invalid counter change")

    network = {
        "scope": "host_physical_interfaces",
        "tcp_established_or_close_wait": sessions,
        "rate_status": "unavailable",
    }
    if first_net and first_net.keys() == last_net.keys():
        rx = [last_net[name][0] - before[0] for name, before in first_net.items()]
        tx = [last_net[name][1] - before[1] for name, before in first_net.items()]
        if min(rx + tx) >= 0:
            network.update(rate_status="observed", receive_bytes_per_second=round(sum(rx) / elapsed),
                           transmit_bytes_per_second=round(sum(tx) / elapsed))

    return {
        "status": "observed",
        "sampled_at": now(),
        "interval_ms": round(elapsed * 1_000),
        "cpu_busy_percent": round(100 * busy / total, 1),
        "ram": memory(),
        "network": network,
    }


def parse_drive(label, data, warnings):
    match = DRIVE_LINE.fullmatch(data)
    if not match:
        raise ValueError("invalid SMART record")
    degrees, details, minutes = match.groups()
    age, temperature = int(minutes), int(degrees)
    row = {
        "name": label,
        "temperature_c": temperature if -10 <= temperature <= 120 else None,
        "smart_age_minutes": age,
        "smart_fresh": age < 180,
        "smart_details": "partial",
    }
    if ata := ATA.fullmatch(details):
        bad_sectors, failing = ata.groups()
        row.update(bad_sectors=int(bad_sectors), smart_failure=failing == "True",
                   smart_details="reported")
    elif nvme := NVME.fullmatch(details):
        errors, wear, critical = map(int, nvme.groups())
        row.update(media_errors=errors, wear_percent=wear, critical_warnings=critical,
                   smart_details="reported")
    elif details != "partial SMART":
        raise ValueError("invalid SMART counters")
    row["attention"] = any(warning.startswith(label + " ") for warning in warnings)
    return row


def parse_health(raw, returncode=None):
    if not raw or len(raw) > MAX_REPORT_BYTES:
        raise ValueError("invalid report size")
    lines = raw.decode("utf-8").splitlines()
    stamp = dt.datetime.fromisoformat(lines[0])
    if stamp.utcoffset() != dt.timedelta(0):
        raise ValueError("invalid report timestamp")
    warnings = [line.removeprefix("WARNING ") for line in lines if line.startswith("WARNING ")]
    trailer = re.fullmatch(r"(\d{1,4}) warnings?", lines[-1])
    if not trailer or int(trailer[1]) != len(warnings):
        raise ValueError("invalid report summary")
    if returncode is not None and returncode != int(bool(warnings)):
        raise ValueError("report exit status disagrees with the summary")

    drives, storage = {}, {}
    for line in lines[1:-1]:
        label, separator, data = line.partition(" | ")
        if not separator:
            continue
        if label in DRIVES:
            if label in drives:
                raise ValueError("duplicate SMART record")
            drives[label] = parse_drive(label, data, warnings)
        elif label in STORAGE:
            match = SPACE.fullmatch(data)
            if label in storage or not match or Decimal(match[2]) > 100:
                raise ValueError("invalid storage record")
            storage[label] = {
                "name": STORAGE[label],
                # nas-health reports decimal GB rounded to one decimal place.
                "available_bytes_approx": int(Decimal(match[1]) * 10**9),
                "used_percent": float(match[2]),
            }

    return {
        "status": "observed" if len(drives) == len(DRIVES) and len(storage) == len(STORAGE) else "partial",
        "sampled_at": stamp.isoformat(timespec="seconds"),
        "checked_at": now(),
        "warnings": len(warnings),
        "drives": [drives.get(name, {"name": name, "smart_details": "unavailable"}) for name in DRIVES],
        "storage": [storage.get(key, {"name": name, "status": "unavailable"})
                    for key, name in STORAGE.items()],
    }


def observe_nas(fixture):
    if fixture is not None:
        with fixture.open("rb") as stream:
            return parse_health(stream.read(MAX_REPORT_BYTES + 1))

    command = Path.home() / "nas-admin" / "nas-health"
    info = command.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_uid != os.geteuid() or info.st_mode & 0o022:
        raise ValueError("invalid NAS health program")
    result = subprocess.run([str(command)], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                            env={"HOME": str(Path.home()), "PATH": "/usr/sbin:/usr/bin:/sbin:/bin",
                                 "LC_ALL": "C.UTF-8"}, check=False, timeout=12)
    report = parse_health(result.stdout, result.returncode)
    age = dt.datetime.now(dt.timezone.utc) - dt.datetime.fromisoformat(report["sampled_at"])
    if not -2 <= age.total_seconds() <= 120:
        raise ValueError("stale NAS health report")
    return report


def observe_root_storage():
    filesystem = os.statvfs('/')
    if (not 0 <= filesystem.f_bavail <= filesystem.f_bfree <= filesystem.f_blocks
            or filesystem.f_blocks <= 0 or filesystem.f_frsize <= 0):
        raise ValueError('invalid Ubuntu filesystem counters')
    used = filesystem.f_blocks - filesystem.f_bfree
    available = filesystem.f_bavail * filesystem.f_frsize
    return {'name': 'Ubuntu', 'available_bytes': available,
            # Older dashboard versions read the approximate field only.
            'available_bytes_approx': available,
            'used_percent': round(100 * used / max(1, used + filesystem.f_bavail), 1),
            'critical': available < ROOT_CRITICAL_BYTES}


def nas_snapshot(fixture):
    try:
        nas = observe_nas(fixture)
    except subprocess.TimeoutExpired:
        nas = unavailable('nas_health_timeout')
    except (OSError, ValueError, OverflowError):
        nas = unavailable('nas_health_unavailable')

    try:
        root = observe_root_storage()
    except (OSError, ValueError):
        return nas

    # Ubuntu capacity is available without SMART, Samba, or a Docker query.
    nas['storage'] = [root] + [row for row in nas.get('storage', []) if row['name'] != 'Ubuntu']
    if nas['status'] == 'unavailable':
        nas.update(status='partial', sampled_at=now())
    return nas


def atomic_write(data):
    root = Path.home() / ".local/share/ee-clouddrive"
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    top = os.open(root, flags)
    try:
        validate_directory(top)
        directory = os.open("production", flags, dir_fd=top)
        try:
            validate_directory(directory)
            temporary = ".host-snapshot-" + secrets.token_hex(12)
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.replace(temporary, "host-snapshot.json", src_dir_fd=directory, dst_dir_fd=directory)
                os.fsync(directory)
            finally:
                try:
                    os.unlink(temporary, dir_fd=directory)
                except FileNotFoundError:
                    pass
        finally:
            os.close(directory)
    finally:
        os.close(top)


def validate_directory(descriptor):
    info = os.fstat(descriptor)
    if info.st_uid != os.geteuid() or info.st_mode & 0o077:
        raise PermissionError("snapshot state directory must be private")


def unavailable(reason):
    return {"status": "unavailable", "checked_at": now(), "reason": reason}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--stdout", action="store_true", help="print the sanitized snapshot without saving it")
    parser.add_argument("--health-fixture", type=Path, help="replay a nas-health report with --stdout")
    args = parser.parse_args()
    if args.health_fixture is not None and not args.stdout:
        parser.error("--health-fixture requires --stdout")
    if os.geteuid() == 0:
        raise SystemExit("Run this snapshot as the NAS owner.")
    os.umask(0o077)

    try:
        system = observe_system()
        system_ok = system["network"]["rate_status"] == "observed"
    except (OSError, ValueError, KeyError, IndexError):
        system = unavailable("system_metrics_unavailable")
        system_ok = False

    nas = nas_snapshot(args.health_fixture)

    status = 0 if system_ok and nas["status"] == "observed" else 1
    snapshot = {"schema": 1, "generated_at": now(), "system": system, "nas": nas}
    data = json.dumps(snapshot, sort_keys=True, indent=2, allow_nan=False) + "\n"
    if args.stdout:
        print(data, end="")
    else:
        try:
            atomic_write(data)
        except OSError:
            print("Could not publish the host snapshot to private CloudDrive state.", file=sys.stderr)
            return 2
    return status


if __name__ == "__main__":
    sys.exit(main())

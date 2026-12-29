"""Publish a sanitized snapshot for the native Nextcloud admin section."""
from datetime import datetime, timezone
import fcntl
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import tempfile

ROOT = Path(__file__).resolve().parent
STATE = Path.home() / ".local/share/ee-clouddrive/production"
OUTPUT = STATE / "dashboard"
BACKUP_OUTCOMES = {"verified", "failed", "deferred"}
BACKUP_STATES = BACKUP_OUTCOMES | {"scheduled", "running"}
BACKUP_HISTORY_LIMIT = 8
BACKUP_HISTORY_FILE = "backup-history.json"
BACKUP_REFERENCE = re.compile(r"ee-[0-9]{8}T[0-9]{6}Z")
UPLOAD_COUNT = r"""
$count = 0;
foreach (new DirectoryIterator('/srv/clouddrive') as $user) {
    if ($user->isDot() || $user->isLink() || !$user->isDir()) { continue; }
    $path = $user->getPathname() . '/uploads';
    if (!is_dir($path) || is_link($path)) { continue; }
    foreach (new DirectoryIterator($path) as $upload) {
        if (!$upload->isDot() && !$upload->isLink() && $upload->isDir()) { $count++; }
    }
}
echo $count;
"""

def uploads(container="ee-clouddrive-production-app-1"):
    command = ["/usr/bin/docker", "exec", "--user", "33:33", container,
               "/usr/local/bin/php", "-r", UPLOAD_COUNT]
    try:
        result = subprocess.run(command, capture_output=True, text=True, check=True, timeout=4)
        count = int(result.stdout)
        if 0 <= count <= 1_000_000:
            return {"status": "observed", "pending_collections": count}
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return {"status": "unavailable"}

def private_json(path, maximum_bytes):
    try:
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
            metadata = os.fstat(stream.fileno())
            if (not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != os.getuid()
                    or metadata.st_mode & 0o077 or metadata.st_size > maximum_bytes):
                return None
            raw = stream.read(maximum_bytes + 1)
        return json.loads(raw) if len(raw) <= maximum_bytes else None
    except (OSError, ValueError, RecursionError):
        return None


def backup_record(report, statuses):
    if not isinstance(report, dict) or not isinstance(report.get("status"), str) or report["status"] not in statuses:
        return None
    try:
        when = datetime.fromisoformat(report["checked_at"])
        if when.tzinfo is None:
            return None
        event = {"status": report["status"],
                 "checked_at": when.astimezone(timezone.utc).isoformat(timespec="seconds")}
        reference = report.get("reference")
        if isinstance(reference, str) and len(reference) == 19 and BACKUP_REFERENCE.fullmatch(reference):
            event["reference"] = reference
        return event
    except (ValueError, TypeError, KeyError, OverflowError):
        return None


def backup():
    attempt = backup_record(private_json(STATE / "backup-status.json", 2048), BACKUP_STATES)
    if attempt is None:
        return {"status": "unavailable"}
    attempt.pop("reference", None)
    verified = backup_record(private_json(STATE / "last-verified-backup.json", 2048), {"verified"})
    if verified is not None:
        attempt['last_verified_at'] = verified['checked_at']
    return attempt


def recent_backup_outcomes(directory):
    stored = private_json(directory / BACKUP_HISTORY_FILE, 4096)
    entries = ([backup_record(entry, BACKUP_OUTCOMES) for entry in stored]
               if isinstance(stored, list) and len(stored) <= BACKUP_HISTORY_LIMIT else [])
    pinned = backup_record(private_json(directory / "last-verified-backup.json", 2048), {"verified"})
    latest = backup_record(private_json(directory / "backup-status.json", 2048), BACKUP_OUTCOMES)
    events = {}
    # Pre-existing installations have a pinned verification and the latest attempt only.
    # A recovered attempt may update its outcome while retaining the same reference.
    now = datetime.now(timezone.utc)
    for event in [pinned, *entries, latest]:
        if event is not None and (datetime.fromisoformat(event["checked_at"]) - now).total_seconds() <= 5:
            key = event.get("reference") or (event["status"], event["checked_at"])
            events[key] = event
    return sorted(events.values(), key=lambda event: event["checked_at"], reverse=True)[:BACKUP_HISTORY_LIMIT]


def record_backup_history(directory):
    # The backup and recovery commands already serialize writers with backup.lock.
    metadata = directory.lstat()
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_uid != os.getuid() or metadata.st_mode & 0o077:
        raise OSError("Backup state is not private")
    target = directory / BACKUP_HISTORY_FILE
    try:
        previous = target.lstat()
    except FileNotFoundError:
        pass
    else:
        if not stat.S_ISREG(previous.st_mode) or previous.st_uid != os.getuid() or previous.st_mode & 0o077:
            raise OSError("Backup timeline is not a private regular file")
    history = recent_backup_outcomes(directory)
    if not history:
        return
    with tempfile.NamedTemporaryFile(dir=directory, prefix=".backup-history-", delete=False, mode="w") as stream:
        json.dump(history, stream, separators=(",", ":"))
        stream.write("\n")
        stream.flush()
        os.fsync(stream.fileno())
        temporary = stream.name
    os.replace(temporary, target)
    descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def incident_states(report):
    """Return a message, False when cleared, or None when a check is unavailable."""
    nas = report.get('nas') or {}
    for drive in nas.get('drives', []):
        label = drive['name']
        attention = drive.get('attention')
        message = f'{label} requires a drive health check.'
        yield f'drive:{label}', message if attention else attention
    root_critical = None
    for volume in nas.get('storage', []):
        label = volume['name']
        percent = volume.get('used_percent')
        state = None if percent is None else percent >= 90
        message = f'{label} is at least 90% full.'
        yield f'storage:{label}', message if state else state
        if label == 'Ubuntu' and type(volume.get('critical')) is bool:
            root_critical = volume['critical']
    message = 'Ubuntu has less than 8 GiB free. Linux, Docker and CloudDrive staging share this volume.'
    yield 'storage:Ubuntu:critical', message if root_critical else root_critical
    backup_report = report['backup']
    last_verified = backup_report.get('last_verified_at')
    if backup_report['status'] == 'failed':
        backup_warning = 'The latest CloudDrive backup verification failed.'
    elif last_verified is None:
        backup_warning = None
    else:
        age = (datetime.now(timezone.utc) - datetime.fromisoformat(last_verified)).total_seconds()
        backup_warning = 'CloudDrive has gone over 36 hours without a verified backup.' if age > 36 * 3600 else False
    yield 'backup', backup_warning

def publish_alerts(report):
    ledger = STATE / 'nas-alerts.json'
    with (STATE / 'nas-alerts.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            active = set(json.loads(ledger.read_text()))
        except FileNotFoundError:
            active = set()
        messages = []
        pending = active.copy()
        for key, state in incident_states(report):
            if isinstance(state, str) and key not in active:
                pending.add(key)
                messages.append(state)
            elif state is False:
                pending.discard(key)
        if messages:
            subprocess.run([
                '/usr/bin/docker', 'exec', '--user', '33:33', 'ee-clouddrive-production-app-1',
                '/usr/local/bin/php', 'occ', 'notification:generate', 'clouddrive-admin', 'CloudDrive NAS needs attention',
                '--long-message', '\n'.join(messages),
            ], check=True, timeout=12, capture_output=True)
        if pending != active:
            with tempfile.NamedTemporaryFile(dir=STATE, prefix='.alerts-', delete=False, mode='w') as stream:
                json.dump(sorted(pending), stream)
                stream.flush()
                os.fsync(stream.fileno())
                temporary = stream.name
            os.replace(temporary, ledger)

def publish():
    source = subprocess.run([sys.executable, "-IB", str(ROOT / "host_snapshot.py"), "--stdout"],
                            capture_output=True, text=True, timeout=18)
    result = json.loads(source.stdout)
    if result.get("schema") != 1:
        raise ValueError("Unexpected host status schema")
    result["transfers"] = uploads()
    result["backup"] = backup()
    result["backup_history"] = [{"status": event["status"], "checked_at": event["checked_at"]}
                                for event in recent_backup_outcomes(STATE)]

    state = STATE.lstat()
    if STATE.is_symlink() or not stat.S_ISDIR(state.st_mode) or state.st_uid != os.getuid() or state.st_mode & 0o077:
        raise OSError("CloudDrive state is not private")
    OUTPUT.mkdir(mode=0o755, exist_ok=True)
    folder = OUTPUT.lstat()
    if OUTPUT.is_symlink() or not stat.S_ISDIR(folder.st_mode) or folder.st_uid != os.getuid():
        raise OSError("Unexpected dashboard directory")
    os.chmod(OUTPUT, 0o755)
    # The app receives only this sanitized directory. Its host parent is private.
    with tempfile.NamedTemporaryFile(dir=OUTPUT, prefix=".status-", delete=False, mode="w") as report:
        os.fchmod(report.fileno(), 0o644)
        json.dump(result, report, ensure_ascii=False)
        report.write("\n")
        report.flush()
        os.fsync(report.fileno())
        temp = report.name
    os.replace(temp, OUTPUT / "host-snapshot.json")
    try:
        publish_alerts(result)
    except (ValueError, OSError, subprocess.SubprocessError):
        print('NAS status is available. Delivery of its administrator alert will be retried.', file=sys.stderr)
    print(f"CloudDrive status refreshed at {result['generated_at']}")
    return source.returncode

if __name__ == "__main__":
    if len(sys.argv) == 3 and sys.argv[1] == "--record-backup-history":
        try:
            record_backup_history(Path(sys.argv[2]))
        except (OSError, ValueError):
            raise SystemExit("Backup timeline could not be recorded.")
        raise SystemExit(0)
    if sys.argv[1:] == ["--require-idle-uploads"]:
        if uploads() == {"status": "observed", "pending_collections": 0}:
            raise SystemExit(0)
        raise SystemExit("CloudDrive uploads are open or the live count is unavailable.")
    if len(sys.argv) != 1:
        raise SystemExit("Usage: publish_status.py [--require-idle-uploads | --record-backup-history directory]")
    try:
        sys.exit(publish())
    except (ValueError, OSError, subprocess.SubprocessError):
        raise SystemExit("No dashboard snapshot was published. Check the collector or dashboard directory.")

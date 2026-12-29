#!/usr/bin/env bash
# Caller supplies the private state directory, Compose command and container names.

ready() {
    docker exec "$app" curl -fsS --max-time 4 http://127.0.0.1/status.php 2>/dev/null |
        python3 -IB -c 'import json,sys; d=json.load(sys.stdin); assert d["installed"] and not d["maintenance"] and not d["needsDbUpgrade"]' 2>/dev/null
}

resume_web() {
    "${cloud[@]}" start app || return 1
    local deadline=$((SECONDS + 60))
    until ready; do
        if ((SECONDS >= deadline)); then
            printf '%s\n' 'CloudDrive app readiness timed out.' >&2
            return 1
        fi
        sleep 1
    done
    "${cloud[@]}" start --wait --wait-timeout 15 edge || return 1
    if [[ "$(docker inspect --format '{{.State.Running}}' "$cron")" == true ]]; then
        docker kill --signal CONT "$cron" >/dev/null || return 1
    fi
    "${cloud[@]}" start --wait --wait-timeout 15 cron
}

stop_idle_scheduler() {
    # Freeze only the scheduler so it cannot launch a new job while existing workers drain.
    docker kill --signal STOP "$cron" >/dev/null || return 1
    timeout 90 bash -euo pipefail -c '
        while :; do
            count=$(docker top "$1" -eo pid,comm | wc -l)
            [[ "$count" != 2 ]] || exit 0
            sleep 1
        done
    ' _ "$cron" || return 1
    # BusyBox crond is the only process left and does not handle TERM as PID 1.
    docker stop --signal KILL --timeout 1 "$cron" >/dev/null
}

write_record() {
    python3 -IB - "$state" "$1" "$2" "${3:-}" <<'PY'
from datetime import datetime, timezone
from pathlib import Path
import json, os, sys, tempfile

folder = Path(sys.argv[1])
record = {'status': sys.argv[3], 'checked_at': datetime.now(timezone.utc).isoformat(timespec='seconds')}
if sys.argv[4]:
    record['reference'] = sys.argv[4]
with tempfile.NamedTemporaryFile(mode='w', prefix='.backup-', dir=folder, delete=False) as out:
    json.dump(record, out)
    out.write('\n')
    out.flush()
    os.fsync(out.fileno())
    path = out.name
os.replace(path, folder / sys.argv[2])
descriptor = os.open(folder, os.O_RDONLY | os.O_DIRECTORY)
try:
    os.fsync(descriptor)
finally:
    os.close(descriptor)
PY
}

read_window() {
    python3 -IB - "$state/backup-window.json" <<'PY'
from pathlib import Path
import json, re, sys

try:
    record = json.loads(Path(sys.argv[1]).read_text())
except FileNotFoundError:
    record = {'status': 'idle'}
status, reference = record['status'], record.get('reference', '')
assert status in {'idle', 'running', 'active'}, 'Invalid backup window state'
assert reference == '' or re.fullmatch(r'ee-\d{8}T\d{6}Z', reference), 'Invalid backup reference'
print(status, reference)
PY
}

finish_attempt() {
    write_record backup-status.json "$1" "${2:-}" || return 1
    if ! timeout 5 python3 -IB "$(dirname -- "${BASH_SOURCE[0]}")/publish_status.py" --record-backup-history "$state"; then
        printf '%s\n' 'Backup status is available. Its timeline could not be updated.' >&2
    fi
    write_record backup-window.json idle
}

recover_window() {
    local window="$1" reference="${2:-}" result=failed
    [[ "$window" != idle ]] || return 0

    if [[ "$window" == active ]]; then
        # Reopen the site even if the SSD or its repository is unavailable.
        resume_web || return 1
    fi
    if [[ -n "$reference" ]] && python3 -IB - "$state/last-verified-backup.json" "$reference" <<'PY'
from pathlib import Path
import json, sys

try:
    last = json.loads(Path(sys.argv[1]).read_text())
except (OSError, ValueError):
    raise SystemExit(1)
raise SystemExit(0 if last.get('status') == 'verified' and last.get('reference') == sys.argv[2] else 1)
PY
    then
        result=verified
    fi
    finish_attempt "$result" "$reference"
}

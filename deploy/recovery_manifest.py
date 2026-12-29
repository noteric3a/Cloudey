"""Publish the identities of a recovery set after Restic has verified it."""
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent))
from recovery_guard import GUARD_DIGEST, valid_guard_digest


EXPECTED_PATHS = {
    'database': {'/database.sql'},
    'deployment': {'/deployment.tar'},
    'files': {'/source/files', '/source/html/config', '/source/html/custom_apps', '/source/html/themes', '/recovery'},
}


def recovery_manifest(snapshots, reference, image, verification, dav_guard_sha256=None):
    if not re.fullmatch(r'ee-\d{8}T\d{6}Z', reference) or not re.fullmatch(r'sha256:[a-f0-9]{64}', image):
        raise ValueError('Invalid backup reference or application image')
    if verification not in {'structure', 'all-data'} or len(snapshots) != len(EXPECTED_PATHS):
        raise ValueError('Unexpected backup check or snapshot count')

    members = {}
    for category, paths in EXPECTED_PATHS.items():
        snapshot, = [row for row in snapshots if set(row['tags']) == {reference, category}]
        if set(snapshot['paths']) != paths or not re.fullmatch(r'[a-f0-9]{64}', snapshot['id']):
            raise ValueError('Unexpected recovery snapshot paths or ID')
        members[category] = snapshot['id']
    if len(set(members.values())) != len(EXPECTED_PATHS):
        raise ValueError('Duplicate snapshot ID in recovery set')

    manifest = {
        'schema': 1,
        'reference': reference,
        'checked_at': datetime.now(timezone.utc).isoformat(timespec='seconds'),
        'verification': verification,
        'snapshots': members,
        'application_image': image,
    }
    if dav_guard_sha256 is not None:
        if not valid_guard_digest(dav_guard_sha256):
            raise ValueError('Invalid DAV guard digest')
        manifest[GUARD_DIGEST] = dav_guard_sha256
    return manifest


if __name__ == '__main__':
    try:
        manifest = recovery_manifest(json.load(sys.stdin), *sys.argv[1:])
    except (ValueError, KeyError, TypeError):
        raise SystemExit('Cloudey could not confirm the exact members of the recovery set.')
    print(json.dumps(manifest, sort_keys=True))

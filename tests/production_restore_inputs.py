"""Validate the repository metadata and derive a bounded restore scope."""

from datetime import datetime
import json
from pathlib import Path, PurePosixPath
import re
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'deploy'))
from recovery_guard import receipt_guard_digest


INITIAL_REFERENCE = 'ee-20261229T012859Z'
INITIAL_IMAGE = 'sha256:a67bfa4bfeca452cfe8897f5e4a5867bdfc6e3fc3443ecbfaa7a4d85abea86c7'
FILE_ROOTS = {'/source/files', '/source/html/config', '/source/html/custom_apps', '/recovery'}
SNAPSHOT_ID = r'[a-f0-9]{64}'


def latest_receipt():
    rows = json.load(sys.stdin)
    row = max(rows, key=lambda snapshot: datetime.fromisoformat(snapshot['time']))
    assert row['paths'] == ['/verified-recovery-set.json']
    assert re.fullmatch(SNAPSHOT_ID, row['id']) and 'verified' in row['tags']
    assert any(re.fullmatch(r'ee-\d{8}T\d{6}Z', tag) for tag in row['tags'])
    print(row['id'])


def selected_snapshots(directory, mode):
    rows = json.load(sys.stdin)
    paths = {'database': {'/database.sql'}, 'files': FILE_ROOTS}
    ids = {}
    guard = None
    if mode == '--latest':
        manifest = json.loads((directory / 'receipt.json').read_bytes())
        assert manifest['schema'] == 1 and manifest['verification'] in {'structure', 'all-data'}
        guard = receipt_guard_digest(manifest)
        paths = {**paths, 'files': FILE_ROOTS | {'/source/html/themes'}, 'deployment': {'/deployment.tar'}}
        receipt = (directory / 'receipt-id').read_text().strip()
        (receipt_row,) = [row for row in rows if row['id'] == receipt]
        assert set(receipt_row['tags']) == {manifest['reference'], 'verified'}
        rows.remove(receipt_row)
    else:
        manifest = {'reference': INITIAL_REFERENCE, 'application_image': INITIAL_IMAGE,
                    'verification': 'initial verified pair', 'snapshots': {}}
    reference = manifest['reference']
    assert re.fullmatch(r'ee-\d{8}T\d{6}Z', reference)
    assert re.fullmatch(r'sha256:' + SNAPSHOT_ID, manifest['application_image'])
    assert len(rows) == len(paths)
    for kind, roots in paths.items():
        (row,) = [item for item in rows if set(item['tags']) == {reference, kind}]
        assert set(row['paths']) == roots and re.fullmatch(SNAPSHOT_ID, row['id'])
        ids[kind] = row['id']
    assert len(set(ids.values())) == len(paths)
    if mode == '--initial':
        assert ids['database'].startswith('513446d8') and ids['files'].startswith('c22cf891')
        manifest['snapshots'] = ids
    else:
        assert ids == manifest['snapshots'], 'Verified receipt differs from the repository catalog.'
    with (directory / 'snapshot-selection.json').open('x') as output:
        json.dump(manifest, output, indent=2)
    print(manifest['application_image'], ids['database'], ids['files'], ids.get('deployment', '-'),
          guard or '-')


def archive_scope(directory, available, database_bytes):
    manifest = json.loads((directory / 'snapshot-selection.json').read_bytes())
    roots = {PurePosixPath(root) for root in FILE_ROOTS}
    if 'deployment' in manifest['snapshots']:
        roots.add(PurePosixPath('/source/html/themes'))
    count = size = archived_versions = qa_versions = 0
    qa_files = 0
    raw = []
    for line in sys.stdin:
        entry = json.loads(line)
        if entry.get('struct_type') == 'snapshot':
            assert entry['id'] == manifest['snapshots']['files']
            continue
        path = PurePosixPath(entry['path'])
        assert path.is_absolute() and '..' not in path.parts and str(path) == entry['path']
        assert any(path.is_relative_to(root) or path in root.parents for root in roots)
        assert entry['type'] in {'file', 'dir'}, 'Restore drill expects regular files and directories.'
        if entry['type'] == 'file':
            assert any(path.is_relative_to(root) for root in roots)
            assert isinstance(entry['size'], int) and entry['size'] >= 0
            count += 1
            size += entry['size']
            if path.is_relative_to('/source/files') and 'files_versions' in path.parts[4:5]:
                archived_versions += 1
            if any(path.is_relative_to('/source/files/' + user) for user in ('cloud-qa-a', 'cloud-qa-b')):
                qa_files += 1
                qa_versions += 'files_versions' in path.parts[4:5]
                if path.is_relative_to('/source/files/cloud-qa-b/files') and path.suffix.lower() == '.arw':
                    raw.append(path)
    reserve = 16 * 1024**3
    needed = size + database_bytes * 4 + reserve
    assert 0 < database_bytes and 0 < size and available >= needed, 'Insufficient space on the verified NVMe.'
    (path,) = raw
    with (directory / 'raw-path').open('x') as output:
        output.write(str(path) + '\n')
    with (directory / 'archive-scope.json').open('x') as output:
        json.dump({'files': count, 'files_bytes': size, 'database_dump_bytes': database_bytes,
                   'archived_version_files': archived_versions, 'qa_files': qa_files,
                   'qa_archived_version_files': qa_versions, 'nvme_available_bytes': available,
                   'budgeted_bytes': needed}, output, indent=2)
    print(f'Verified archive scope and NVMe budget for {count:,} files ({size:,} bytes).', flush=True)


if __name__ == '__main__':
    command, *args = sys.argv[1:]
    if command == 'receipt' and not args:
        latest_receipt()
    elif command == 'select' and len(args) == 2 and args[1] in ('--latest', '--initial'):
        selected_snapshots(Path(args[0]), args[1])
    elif command == 'scope' and len(args) == 3:
        archive_scope(Path(args[0]), int(args[1]), int(args[2]))
    else:
        raise SystemExit('Use production_restore_drill to select and validate the recovery set.')

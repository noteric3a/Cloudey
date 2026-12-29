"""Check recovery image selection with synthetic deployment and Docker metadata."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'deploy'))
from recovery_runtime import observed_backends, select_backends


DB_RUNNING = 'mariadb:11.4@sha256:' + 'a' * 64
CACHE_RUNNING = 'redis:7.4-alpine@sha256:' + 'b' * 64
DB_CANDIDATE = 'mariadb:12.1@sha256:' + 'c' * 64
CACHE_CANDIDATE = 'redis:8.0-alpine@sha256:' + 'd' * 64
CHECKOUT_PINS = [f'DB_IMAGE={DB_CANDIDATE}\n', f'CACHE_IMAGE={CACHE_CANDIDATE}\n']


def fixture(role, reference, digit):
    return {
        'Id': digit * 64,
        'Image': 'sha256:' + digit * 64,
        'Config': {'Image': reference, 'Labels': {'com.docker.compose.project': 'ee-clouddrive-production',
                                                 'com.docker.compose.service': role}},
        'State': {'Running': True, 'Paused': False},
    }


class RecoveryRuntimeTests(unittest.TestCase):
    def test_select_captured_runtime_despite_checkout_upgrade(self):
        deployment_info = [f'Database image {DB_RUNNING}\n', f'Cache image {CACHE_RUNNING}\n']
        self.assertEqual(select_backends(CHECKOUT_PINS + deployment_info), [DB_RUNNING, CACHE_RUNNING])

    def test_restore_legacy_archive(self):
        self.assertEqual(select_backends(CHECKOUT_PINS), [DB_CANDIDATE, CACHE_CANDIDATE])

    def test_refuse_partial_malformed_or_duplicate_runtime_metadata(self):
        for metadata in ([f'Database image {DB_RUNNING}'], ['Cache image'],
                         ['Cache image redis:latest', f'Database image {DB_RUNNING}'],
                         [f'Database image {DB_RUNNING}'] * 2 + [f'Cache image {CACHE_RUNNING}']):
            with self.subTest(metadata=metadata), self.assertRaises(ValueError):
                select_backends(CHECKOUT_PINS + metadata)

    def test_capture_exact_running_references_and_dump_target(self):
        rows = [fixture('db', DB_RUNNING, '1'), fixture('cache', CACHE_RUNNING, '2')]
        self.assertEqual(observed_backends(rows), ['1' * 64, DB_RUNNING, 'sha256:' + '1' * 64,
                                                   '2' * 64, CACHE_RUNNING, 'sha256:' + '2' * 64])

    def test_refuse_wrong_project_unpinned_backends_and_stopped_database(self):
        for change in ('project', 'image', 'state'):
            rows = [fixture('db', DB_RUNNING, '1'), fixture('cache', CACHE_RUNNING, '2')]
            if change == 'project':
                rows[0]['Config']['Labels']['com.docker.compose.project'] = 'ee-clouddrive-stage'
            elif change == 'image':
                rows[0]['Config']['Image'] = 'mariadb:11.4'
            else:
                rows[0]['State']['Running'] = False
            with self.subTest(change=change), self.assertRaises(ValueError):
                observed_backends(rows)


if __name__ == '__main__':
    unittest.main()

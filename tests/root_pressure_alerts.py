"""Check root-only fallback, threshold boundaries and notification state without touching NAS services."""

from datetime import datetime, timedelta, timezone
import importlib.util
import json
import os
from pathlib import Path
import stat
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch


REPO = Path(__file__).resolve().parents[1]
GIB = 2**30


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, REPO / 'deploy' / (name + '.py'))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


collector = load_script('host_snapshot')
publisher = load_script('publish_status')


def capacity(available):
    return SimpleNamespace(f_blocks=140 * GIB, f_bfree=available, f_bavail=available, f_frsize=1)


def health_sample(age, status='observed'):
    stamp = datetime.now(timezone.utc) - timedelta(seconds=age)
    names = collector.DRIVES if status == 'observed' else collector.DRIVES[:1]
    lines = [stamp.isoformat(timespec='seconds')]
    lines.extend(f'{name} | 30 C | partial SMART | sample 0 min ago' for name in names)
    lines.extend(['/ | 17.0 GB available | 85.0% used', 'NAS | 60.0 GB available | 89.9% used',
                  'SSD | 90.0 GB available | 40.0% used', 'NVMe | 30.0 GB available | 90.0% used', '0 warnings'])
    return SimpleNamespace(stdout=('\n'.join(lines) + '\n').encode(), returncode=0)


def collect(sample, available):
    # The SMART subprocess and its file metadata are simulated for every test.
    info = SimpleNamespace(st_mode=stat.S_IFREG | 0o700, st_uid=os.geteuid())
    with patch.object(collector.Path, 'lstat', return_value=info), \
            patch.object(collector.subprocess, 'run', return_value=sample), \
            patch.object(collector.os, 'statvfs', return_value=capacity(available)):
        return collector.nas_snapshot(None)


def alerts(nas):
    return {'nas': nas, 'backup': {'status': 'unavailable'}}


class RootPressureTest(unittest.TestCase):
    def test_fresh_health_retains_other_storage_and_samples_exact_root_capacity(self):
        report = collect(health_sample(0), int(24.25 * GIB))
        self.assertEqual(report['status'], 'observed')
        self.assertEqual([row['name'] for row in report['storage']], ['Ubuntu', 'NAS', 'SSD', 'NVMe'])
        self.assertEqual(report['storage'][0]['available_bytes'], int(24.25 * GIB))
        self.assertEqual(report['storage'][0]['available_bytes_approx'], int(24.25 * GIB))
        decisions = dict(publisher.incident_states(alerts(report)))
        self.assertFalse(decisions['storage:Ubuntu'])
        self.assertFalse(decisions['storage:Ubuntu:critical'])
        self.assertFalse(decisions['storage:NAS'])
        self.assertEqual(decisions['storage:NVMe'], 'NVMe is at least 90% full.')

    def test_stale_and_missing_health_keep_root_without_claiming_other_readings(self):
        stale = collect(health_sample(180), 7 * GIB)
        with patch.object(collector, 'observe_nas', side_effect=FileNotFoundError), \
                patch.object(collector.os, 'statvfs', return_value=capacity(7 * GIB)):
            missing = collector.nas_snapshot(None)
        for report in (stale, missing):
            self.assertEqual(report['status'], 'partial')
            self.assertEqual(report['reason'], 'nas_health_unavailable')
            self.assertIsNotNone(datetime.fromisoformat(report['sampled_at']))
            self.assertEqual([row['name'] for row in report['storage']], ['Ubuntu'])
            decisions = dict(publisher.incident_states(alerts(report)))
            self.assertIn('less than 8 GiB free', decisions['storage:Ubuntu:critical'])
            self.assertNotIn('storage:NVMe', decisions)

    def test_absolute_threshold_and_unavailable_exact_sample(self):
        for available, critical in ((8 * GIB + 1, False), (8 * GIB, False), (8 * GIB - 1, True), (0, True)):
            report = collect(health_sample(0, status='partial'), available)
            self.assertEqual(report['status'], 'partial')
            self.assertIs(report['storage'][0]['critical'], critical)
        with patch.object(collector, 'observe_nas', return_value={
              'status': 'observed', 'storage': [{'name': 'Ubuntu', 'used_percent': 91.0}]}), \
              patch.object(collector.os, 'statvfs', side_effect=OSError):
            old_report = collector.nas_snapshot(None)
        decisions = dict(publisher.incident_states(alerts(old_report)))
        self.assertEqual(decisions['storage:Ubuntu'], 'Ubuntu is at least 90% full.')
        self.assertIsNone(decisions['storage:Ubuntu:critical'])

    def test_critical_alert_escalates_once_and_unknown_reading_retains_active_state(self):
        state = Path(tempfile.mkdtemp(prefix='clouddrive-root-alert-'))
        ledger = state / 'nas-alerts.json'
        ledger.write_text(json.dumps(['storage:Ubuntu', 'storage:SSD']))

        def report(percent, critical):
            return alerts({'storage': [{'name': 'Ubuntu', 'used_percent': percent, 'critical': critical},
                                       {'name': 'SSD', 'used_percent': None}]})

        with patch.object(publisher, 'STATE', state), patch.object(publisher.subprocess, 'run') as notify:
            publisher.publish_alerts(report(93.0, True))
            notify.assert_called_once()
            self.assertIn('Cloudey NAS needs attention', notify.call_args.args[0])
            self.assertIn('less than 8 GiB free', notify.call_args.args[0][-1])
            self.assertIn('Cloudey staging', notify.call_args.args[0][-1])
            publisher.publish_alerts(report(94.0, True))
            publisher.publish_alerts(report(None, None))
            notify.assert_called_once()
            self.assertEqual(set(json.loads(ledger.read_text())),
                             {'storage:Ubuntu', 'storage:Ubuntu:critical', 'storage:SSD'})
            publisher.publish_alerts(report(90.0, False))
            self.assertEqual(set(json.loads(ledger.read_text())), {'storage:Ubuntu', 'storage:SSD'})
            publisher.publish_alerts(report(94.0, True))
            self.assertEqual(notify.call_count, 2)


if __name__ == '__main__':
    unittest.main()

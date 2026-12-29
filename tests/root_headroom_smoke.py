"""Verify root-storage planning without inspecting a disk or a container."""

from pathlib import Path
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / 'deploy'))
from root_headroom import GIB, headroom_plan, root_extent_report


EXTENT = 4 * 1024**2
ROOT_PV = '/dev/qa-root-pv'
ROOT_LV = 'qa--vg-root'
PV_BYTES = 100 * GIB


def fixture(**overrides):
    volume = {'pv_name': ROOT_PV, 'vg_name': 'qa-vg', 'vg_extent_size': str(EXTENT),
              'vg_extent_count': '25600', 'vg_free_count': '6144', 'pv_pe_count': '25600',
              'pv_pe_alloc_count': '19456', 'vg_free': str(24 * GIB), 'pv_free': str(24 * GIB)}
    return {'report': [{'pv': [volume | overrides]}]}


class RootHeadroomTests(unittest.TestCase):
    def test_matching_root_report(self):
        self.assertEqual(root_extent_report(fixture(), ROOT_PV, ROOT_LV, PV_BYTES), (EXTENT, 6144))

    def test_report_for_a_different_root_is_rejected(self):
        for changed in ({'pv_name': '/dev/other-pv'}, {'vg_name': 'qa'}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                root_extent_report(fixture(**changed), ROOT_PV, ROOT_LV, PV_BYTES)

    def test_inconsistent_or_multiple_pv_capacity_is_rejected(self):
        for changed in ({'pv_pe_count': '24576'}, {'vg_free': str(23 * GIB)},
                        {'vg_free_count': 'unknown'}, {'vg_extent_size': '0'}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                root_extent_report(fixture(**changed), ROOT_PV, ROOT_LV, PV_BYTES)
        with self.assertRaises(ValueError):
            root_extent_report(fixture(), ROOT_PV, ROOT_LV, PV_BYTES - EXTENT)

    def test_possible_target_rounds_up_before_filesystem_overhead(self):
        plan = headroom_plan(5 * GIB, 5 * GIB + EXTENT + 1, EXTENT, 6144)
        self.assertEqual(plan['minimum_extents_for_target_before_filesystem_overhead'], 2)
        self.assertEqual(plan['upper_bound_available_bytes_if_reported_extents_added'], 29 * GIB)
        self.assertTrue(plan['target_possible_before_filesystem_overhead'])

    def test_already_met_target_and_insufficient_extents(self):
        enough = headroom_plan(8 * GIB, 8 * GIB, EXTENT, 0)
        self.assertEqual(enough['minimum_extents_for_target_before_filesystem_overhead'], 0)
        self.assertTrue(enough['target_possible_before_filesystem_overhead'])
        impossible = headroom_plan(5 * GIB, 30 * GIB, EXTENT, 6144)
        self.assertFalse(impossible['target_possible_before_filesystem_overhead'])


if __name__ == '__main__':
    unittest.main()

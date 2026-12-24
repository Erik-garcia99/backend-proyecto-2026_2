import unittest
from types import SimpleNamespace
from uuid import UUID

from scripts.reconcile_roi_version import next_version, reconcile
from app.rois import _apply_error_status


ID = UUID('11111111-1111-4111-8111-111111111111')


class Connection:
    def __init__(self, version=8, applied=0, pending=False, rows=1, update_ok=True):
        self.calls = []
        self.shelf = dict(id=ID, roi_version=version, roi_applied_version=applied)
        self.pending, self.rows, self.update_ok = pending, rows, update_ok

    def execute(self, sql, params=()):
        self.calls.append((sql, params))
        if 'FROM shelf s' in sql:
            return SimpleNamespace(fetchall=lambda: [self.shelf] * self.rows)
        if 'FROM roi_calibration_session' in sql:
            return SimpleNamespace(fetchone=lambda: {'id': ID} if self.pending else None)
        if sql.startswith('UPDATE shelf SET roi_version'):
            return SimpleNamespace(fetchone=lambda: {'roi_version': params[0]}
                                   if self.update_ok else None)
        raise AssertionError(sql)


class ReconciliationTests(unittest.TestCase):
    def test_dry_run_preserves_all_data(self):
        conn = Connection()
        report = reconcile(conn, ID, ID, 105, 8)
        self.assertEqual(report['next_version'], 106)
        self.assertFalse(report['written'])
        self.assertFalse(any(sql.startswith('UPDATE') for sql, _ in conn.calls))

    def test_commit_only_bumps_desired_version(self):
        conn = Connection(applied=7)
        report = reconcile(conn, ID, ID, 105, 8, commit=True)
        self.assertEqual(report['applied_version'], 7)
        sql, params = conn.calls[-1]
        self.assertEqual(params, (106, ID, ID, 8))
        self.assertNotIn('roi_applied_version', sql)
        self.assertNotIn('DELETE', sql)
        self.assertIn('FOR UPDATE OF s, n', conn.calls[0][0])
        self.assertEqual(conn.calls[0][1], (ID, ID, ID))

    def test_wrong_camera_or_ambiguous_shelf_aborts(self):
        for count in (0, 2):
            with self.subTest(count=count), self.assertRaises(ValueError):
                reconcile(Connection(rows=count), ID, ID, 105, 8, commit=True)

    def test_concurrent_edit_or_open_calibration_aborts(self):
        for conn in (Connection(version=9), Connection(pending=True)):
            with self.assertRaises(ValueError):
                reconcile(conn, ID, ID, 105, 8, commit=True)
            self.assertFalse(any(sql.startswith('UPDATE') for sql, _ in conn.calls))

    def test_failed_update_aborts(self):
        with self.assertRaises(ValueError):
            reconcile(Connection(update_ok=False), ID, ID, 105, 8, commit=True)

    def test_never_regresses_and_checks_overflow(self):
        self.assertEqual(next_version(110, 109, 105), 111)
        self.assertEqual(next_version(8, 120, 105), 121)
        for invalid in (-1, True, 2**31 - 1, '105'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                next_version(8, 0, invalid)

    def test_version_conflict_is_not_a_storage_or_network_error(self):
        self.assertEqual(_apply_error_status('version_conflict'), 409)
        self.assertEqual(_apply_error_status('nvs_error'), 502)
        self.assertEqual(_apply_error_status('timeout'), 504)


if __name__ == '__main__':
    unittest.main()

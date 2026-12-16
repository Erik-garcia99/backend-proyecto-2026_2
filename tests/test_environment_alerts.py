"""F-05: alerta de ambiente por temperatura o humedad fuera de rango.

El monitor lee InfluxDB a través de un lector inyectado; estas pruebas usan un
lector falso y una conexión falsa, sin tocar PostgreSQL ni InfluxDB.
"""
import unittest
from datetime import datetime, timezone
from unittest.mock import Mock
from uuid import UUID

from app.alerts import (environment_exceeded, scan_environment,
                        ENVIRONMENT_HUMIDITY_MAX_PCT, ENVIRONMENT_TEMP_MAX_C)

B = UUID('11111111-1111-4111-8111-111111111111')
B2 = UUID('22222222-2222-4222-8222-222222222222')
N = UUID('55555555-5555-4555-8555-555555555555')
G = UUID('66666666-6666-4666-8666-666666666666')
NOW = datetime.now(timezone.utc)


class FakeConnection:
    def __init__(self, branches=(), existing=None):
        self.branches = list(branches or [{'branch_id': B, 'node_id': N, 'gateway_id': G}])
        self.existing = list(existing or [])
        self.inserts, self.resolved, self.logs = [], [], []

    def execute(self, sql, args=()):
        result = Mock()
        if 'pg_advisory_xact_lock' in sql:
            pass
        elif 'DISTINCT ON (b.id)' in sql:
            result.fetchall.return_value = self.branches
        elif 'FROM alert WHERE branch_id' in sql:
            matches = [a for a in self.existing
                       if a['alert_type'] == 'environment' and a['status'] in ('open', 'acknowledged')]
            result.fetchall.return_value = matches
            result.fetchone.return_value = matches[0] if matches else None
        elif 'UPDATE alert SET status' in sql:
            self.resolved.append(args)
            for alert in self.existing:
                alert['status'] = 'resolved'
        elif 'INSERT INTO alert' in sql:
            row = {'id': UUID(int=len(self.inserts) + 100)}
            self.inserts.append({'args': args, 'id': row['id']})
            self.existing.append({'id': row['id'], 'alert_type': args[1], 'status': 'open'})
            result.fetchone.return_value = row
        elif 'INSERT INTO system_log' in sql:
            self.logs.append(args)
        return result

    def commit(self):
        self.committed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def reading(temperature=25.0, humidity=50.0, status='ok'):
    return {'temperature_c': temperature, 'humidity_pct': humidity,
            'measured_at': NOW, 'status': status}


class ThresholdTests(unittest.TestCase):
    def test_thresholds_are_exclusive(self):
        self.assertEqual(environment_exceeded(40.0, 80.0), [])
        self.assertEqual(environment_exceeded(40.1, 50.0), ['temperature'])
        self.assertEqual(environment_exceeded(25.0, 80.1), ['humidity'])
        self.assertEqual(environment_exceeded(41.0, 85.0), ['temperature', 'humidity'])

    def test_missing_values_never_alarm(self):
        self.assertEqual(environment_exceeded(None, None), [])
        self.assertEqual(environment_exceeded(None, 90.0), ['humidity'])
        self.assertEqual(environment_exceeded(45.0, None), ['temperature'])

    def test_thresholds_come_from_environment(self):
        self.assertEqual(ENVIRONMENT_TEMP_MAX_C, 40.0)
        self.assertEqual(ENVIRONMENT_HUMIDITY_MAX_PCT, 80.0)
        self.assertEqual(environment_exceeded(30.0, 30.0, temp_max=29, humidity_max=29),
                         ['temperature', 'humidity'])


class ScanTests(unittest.TestCase):
    def test_high_temperature_opens_one_critical_episode(self):
        conn = FakeConnection()
        scan_environment(lambda: conn, lambda branch: reading(temperature=41.5))
        scan_environment(lambda: conn, lambda branch: reading(temperature=41.5))
        self.assertEqual(len(conn.inserts), 1)
        args = conn.inserts[0]['args']
        self.assertEqual(args[1], 'environment')
        self.assertEqual(args[2], 'critical')
        self.assertIn('41.5', args[5])
        self.assertEqual(args[7], f'environment:{B}')
        self.assertEqual(args[6].obj['source'], 'environment_monitor')
        self.assertEqual(args[6].obj['temperature_c'], 41.5)
        self.assertEqual(len(conn.logs), 1)

    def test_high_humidity_alone_is_a_warning(self):
        conn = FakeConnection()
        scan_environment(lambda: conn, lambda branch: reading(humidity=86.0))
        self.assertEqual(len(conn.inserts), 1)
        self.assertEqual(conn.inserts[0]['args'][2], 'warning')
        self.assertIn('86.0', conn.inserts[0]['args'][5])

    def test_normal_reading_closes_the_episode_once(self):
        conn = FakeConnection(existing=[{'id': UUID(int=7), 'alert_type': 'environment',
                                         'status': 'open'}])
        scan_environment(lambda: conn, lambda branch: reading())
        scan_environment(lambda: conn, lambda branch: reading())
        self.assertEqual(len(conn.resolved), 1)
        self.assertEqual(len(conn.inserts), 0)

    def test_stale_or_missing_reading_does_not_touch_the_episode(self):
        for state in ('stale', 'no_data'):
            with self.subTest(state=state):
                conn = FakeConnection(existing=[{'id': UUID(int=7), 'alert_type': 'environment',
                                                 'status': 'open'}])
                scan_environment(lambda: conn, lambda branch: reading(temperature=45.0, status=state))
                self.assertEqual(conn.inserts, [])
                self.assertEqual(conn.resolved, [])

    def test_reader_failure_does_not_stop_the_scan(self):
        conn = FakeConnection(branches=[{'branch_id': B, 'node_id': N, 'gateway_id': G},
                                        {'branch_id': B2, 'node_id': N, 'gateway_id': G}])

        def reader(branch_id):
            if branch_id == str(B):
                raise RuntimeError('InfluxDB caído')
            return reading(temperature=44.0)

        scan_environment(lambda: conn, reader)
        self.assertEqual(len(conn.inserts), 1)
        self.assertEqual(conn.inserts[0]['args'][0], B2)

    def test_branch_without_registered_nodes_is_ignored(self):
        conn = FakeConnection(branches=[])

        def reader(branch_id):
            raise AssertionError('no debería consultarse una sucursal sin nodos')

        scan_environment(lambda: conn, reader)
        self.assertEqual(conn.inserts, [])


if __name__ == '__main__':
    unittest.main()

import asyncio
import sqlite3
import unittest
from contextlib import closing, contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import occupancy_profile as profiles

BRANCH = UUID('11111111-1111-4111-8111-111111111111')
NODE = UUID('44444444-4444-4444-8444-444444444444')


class FakeConnection:
    def __init__(self, handler):
        self.handler = handler

    def execute(self, sql, params=()):
        return self.handler(sql, params)


def result(row=None, rows=None):
    return SimpleNamespace(fetchone=lambda: row, fetchall=lambda: rows or [])


def occupancy(value, status='ok', age=3):
    return SimpleNamespace(occupancy=value, status=status, age_seconds=age)


class OccupancyProfileTests(unittest.TestCase):
    def setUp(self):
        self.user = {'id': UUID('bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb'),
                     'role': 'manager', 'is_superuser': False,
                     'organization_id': UUID('33333333-3333-4333-8333-333333333333'),
                     'branch_id': BRANCH}
        self.branch_row = {'max_capacity_people': 100, 'occupancy_near_pct': 80}
        self.node_row = {'node_id': NODE, 'rpi_identifier': 'rpi-1'}
        self.hub = SimpleNamespace(send=AsyncMock(
            return_value={'ok': True, 'data': {'ok': True}}))
        self.require = patch.object(profiles, 'require_branch_actor',
                                    return_value={'id': BRANCH}).start()
        patch.object(profiles.InfluxSettings, 'from_env',
                     return_value=SimpleNamespace()).start()
        self.addCleanup(patch.stopall)

    def connection(self, nodes=None):
        def handler(sql, params=()):
            if 'SELECT id FROM branch WHERE is_active' in sql:
                return result(rows=[{'id': BRANCH}])
            if 'FROM shelf' in sql:
                return result(rows=nodes if nodes is not None else [self.node_row])
            return result(row=self.branch_row)
        return FakeConnection(handler)

    @contextmanager
    def connect(self):
        yield self.connection()

    def client(self, reader, get_connection=None):
        app = FastAPI()
        app.include_router(profiles.create_router(
            lambda: self.user, get_connection or self.connect, self.hub,
            reader=reader))
        client = TestClient(app)
        self.addCleanup(client.close)
        return client

    def test_classify_level(self):
        cases = ((95, 'ok', 'high'), (50, 'ok', 'normal'),
                 (10, 'ok', 'low'), (None, 'no_data', 'base'),
                 (95, 'stale', 'base'), (None, 'ok', 'base'))
        for value, status, expected in cases:
            with self.subTest(value=value, status=status):
                self.assertEqual(profiles.classify_level(value, 100, 80, status),
                                 expected)
        self.assertEqual(profiles.classify_level(10, 0, 80, 'ok'), 'base')

    def test_profile_for_maps_intervals(self):
        self.assertEqual(profiles.profile_for('high')['interval_s'], 15)
        self.assertEqual(profiles.profile_for('normal')['interval_s'], 120)
        self.assertEqual(profiles.profile_for('low')['interval_s'], 300)
        self.assertEqual(profiles.profile_for('base')['interval_s'], 5)
        for level in ('high', 'normal', 'low', 'base'):
            self.assertEqual(profiles.profile_for(level)['ttl_s'], 60)

    def test_get_level_classifies_from_influx(self):
        client = self.client(lambda settings, branch_id: occupancy(95))
        response = client.get(f'/branches/{BRANCH}/occupancy/level')
        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body['level'], 'high')
        self.assertEqual(body['interval_s'], 15)
        self.assertEqual(body['occupancy'], 95)
        self.assertEqual(body['capacity'], 100)
        self.assertEqual(body['near_pct'], 80.0)
        self.assertEqual(body['status'], 'ok')
        self.assertEqual(response.headers['cache-control'], 'no-store')

    def test_get_level_no_data_falls_back_to_base(self):
        client = self.client(lambda settings, branch_id: occupancy(None, 'no_data', None))
        body = client.get(f'/branches/{BRANCH}/occupancy/level').json()
        self.assertEqual(body['level'], 'base')
        self.assertEqual(body['interval_s'], 5)

    def test_post_profile_sends_cfg_set_to_each_camera(self):
        client = self.client(lambda settings, branch_id: occupancy(50))
        response = client.post(f'/branches/{BRANCH}/occupancy/profile',
                               json={'profile': 'low'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.hub.send.await_count, 1)
        args, kwargs = self.hub.send.await_args
        self.assertEqual(args, ('rpi-1', 'cfg.set'))
        payload = kwargs['payload']
        self.assertEqual(payload['node_id'], str(NODE))
        self.assertEqual(payload['branch_id'], str(BRANCH))
        self.assertEqual(payload['module'], 'shelf_cam')
        self.assertEqual(payload['profile'], 'low')
        self.assertEqual(payload['interval_s'], 300)
        self.assertEqual(payload['ttl_s'], 60)
        self.assertIn('req_id', payload)
        self.assertIn('seq', payload)
        self.assertTrue(response.json()['nodes'][0]['ok'])

    def test_node_query_does_not_require_nonexistent_esp_id_column(self):
        def handler(sql, params):
            self.assertNotIn('esp_id', sql)
            self.assertIn('n.id AS node_id', sql)
            self.assertIn('ORDER BY n.id', sql)
            self.assertEqual(params, (BRANCH,))
            return result(rows=[self.node_row])

        rows = profiles._node_rows(FakeConnection(handler), BRANCH)
        self.assertEqual(rows, [self.node_row])

    def test_node_query_executes_against_schema_columns_and_filters_registration(self):
        # Subconjunto del esquema vigente: esp32_node no tiene esp_id/is_active.
        # Ejecutar SQL real detecta columnas inválidas que los mocks no validan.
        with closing(sqlite3.connect(':memory:')) as connection:
            connection.row_factory = sqlite3.Row
            connection.executescript('''
                CREATE TABLE shelf (
                    branch_id TEXT, camera_node_id TEXT, is_active BOOLEAN);
                CREATE TABLE esp32_node (
                    id TEXT, gateway_id TEXT, node_code TEXT,
                    registration_status TEXT);
                CREATE TABLE gateway (
                    id TEXT, rpi_identifier TEXT, is_active BOOLEAN);
            ''')
            connection.execute('INSERT INTO gateway VALUES (?, ?, ?)',
                               ('gateway-1', 'rpi-1', True))
            connection.execute('INSERT INTO esp32_node VALUES (?, ?, ?, ?)',
                               (str(NODE), 'gateway-1', 'CAM-1', 'registered'))
            connection.execute('INSERT INTO shelf VALUES (?, ?, ?)',
                               (str(BRANCH), str(NODE), True))

            def execute(sql, params):
                return connection.execute(sql.replace('%s', '?'),
                                          tuple(str(value) for value in params))

            adapter = FakeConnection(execute)
            self.assertEqual(
                [dict(row) for row in profiles._node_rows(adapter, BRANCH)],
                [{'node_id': str(NODE), 'rpi_identifier': 'rpi-1'}])
            for code, status in ((None, 'registered'), ('CAM-1', 'pending'),
                                 ('CAM-1', 'unregistered')):
                with self.subTest(code=code, status=status):
                    connection.execute(
                        'UPDATE esp32_node SET node_code=?, registration_status=?',
                        (code, status))
                    self.assertEqual(profiles._node_rows(adapter, BRANCH), [])

    def test_post_profile_rejects_unknown(self):
        client = self.client(lambda settings, branch_id: occupancy(50))
        response = client.post(f'/branches/{BRANCH}/occupancy/profile',
                               json={'profile': 'racing'})
        self.assertEqual(response.status_code, 422)
        self.hub.send.assert_not_awaited()

    def test_monitor_applies_change_and_reasserts_before_ttl(self):
        stop = asyncio.Event()
        levels = []
        times = iter([0, 30, 60, 90, 120])
        values = iter([95, 95, 50, 50, 10])

        async def fake_send(get_connection, hub, branch_id, level, **kwargs):
            levels.append(level)
            if len(levels) == 5:
                stop.set()

        with patch.object(profiles, 'send_profile', fake_send), \
             patch.object(profiles, 'time', SimpleNamespace(
                 monotonic=lambda: next(times))):
            asyncio.run(profiles.monitor(
                self.connect, self.hub, stop,
                reader=lambda settings, branch_id: occupancy(next(values)),
                interval=0))
        # 0: sube a high; 30: re-afirma; 60: baja (dwell cumplido);
        # 90: re-afirma; 120: baja a low sin esperar otro ciclo de permanencia.
        self.assertEqual(levels, ['high', 'high', 'normal', 'normal', 'low'])

    def test_monitor_fail_safe_on_no_data(self):
        stop = asyncio.Event()
        levels = []
        times = iter([0])

        async def fake_send(get_connection, hub, branch_id, level, **kwargs):
            levels.append(level)
            stop.set()

        with patch.object(profiles, 'send_profile', fake_send), \
             patch.object(profiles, 'time', SimpleNamespace(
                 monotonic=lambda: next(times))):
            asyncio.run(profiles.monitor(
                self.connect, self.hub, stop,
                reader=lambda settings, branch_id: occupancy(None, 'no_data', None),
                interval=0))
        self.assertEqual(levels, ['base'])


if __name__ == '__main__':
    unittest.main()

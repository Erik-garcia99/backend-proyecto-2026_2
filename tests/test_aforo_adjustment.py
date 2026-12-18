import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import UUID

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from app import devices, telemetry

BRANCH = UUID('11111111-1111-4111-8111-111111111111')
NODE = UUID('22222222-2222-4222-8222-222222222222')
ORG = UUID('33333333-3333-4333-8333-333333333333')


class DeviceLiveReadingsTests(unittest.TestCase):
    def test_values_are_filtered_to_exact_node_and_branch(self):
        settings = telemetry.InfluxSettings('2', 'https://example.test', 'test',
                                            'temperature', 'value', 'branch_id')
        stamp = datetime.now(timezone.utc)
        readers = {
            'read_occupancy': SimpleNamespace(occupancy=0, measured_at=stamp, status='ok'),
            'read_temperature': SimpleNamespace(temperature_c=23, measured_at=stamp, status='ok'),
            'read_humidity': SimpleNamespace(humidity_pct=42, measured_at=stamp, status='stale'),
        }
        with patch.object(telemetry.InfluxSettings, 'from_env', return_value=settings):
            with patch.multiple(telemetry, **{key: Mock(return_value=value) for key, value in readers.items()}):
                result = telemetry.read_device_readings(BRANCH, NODE)
                for key in readers:
                    args = getattr(telemetry, key).call_args.args
                    self.assertEqual(args[0].node_ids, (str(NODE),))
                    self.assertEqual(args[1], BRANCH)
        self.assertEqual(result['occupancy'], 0)
        self.assertEqual(result['temperature'], 23)
        self.assertEqual(result['humidity'], 42)
        self.assertEqual(result['statuses']['humidity'], 'stale')

    def test_independent_errors_and_missing_configuration_never_invent_values(self):
        settings = telemetry.InfluxSettings('2', 'https://example.test', 'test',
                                            'temperature', 'value', 'branch_id')
        with patch.object(telemetry.InfluxSettings, 'from_env', return_value=settings), \
             patch.object(telemetry, 'read_occupancy', side_effect=HTTPException(503, 'private')), \
             patch.object(telemetry, 'read_temperature', return_value=SimpleNamespace(
                 temperature_c=22, measured_at=None, status='ok')), \
             patch.object(telemetry, 'read_humidity', return_value=SimpleNamespace(
                 humidity_pct=None, measured_at=None, status='no_data')):
            result = telemetry.read_device_readings(BRANCH, NODE)
        self.assertIsNone(result['occupancy'])
        self.assertEqual(result['temperature'], 22)
        self.assertIn('occupancy', result['errors'])
        self.assertNotIn('private', str(result))
        with patch.object(telemetry.InfluxSettings, 'from_env', side_effect=HTTPException(503)):
            self.assertIn('telemetry', telemetry.read_device_readings(BRANCH, NODE)['errors'])


class AdjustmentEndpointTests(unittest.TestCase):
    def setUp(self):
        self.user = {'id': ORG, 'role': 'manager', 'is_superuser': False,
                     'organization_id': ORG, 'branch_id': BRANCH}
        self.node = {'id': NODE, 'node_type': 'access_counter', 'rpi_identifier': 'rpi',
                     'gateway_id': ORG, 'node_code': 'AF-1', 'name': 'Radar'}
        self.connection = Mock()
        self.connection.execute.return_value.fetchone.return_value = {
            'id': BRANCH, 'organization_id': ORG}

        @contextmanager
        def connect():
            yield self.connection

        async def send(_gateway, _command, *, payload, timeout):
            return {'ok': True, 'data': {**payload, 'applied': True}}
        self.hub = SimpleNamespace(send=AsyncMock(side_effect=send), sessions={})
        app = FastAPI()
        app.include_router(devices.create_router(lambda: self.user, connect, self.hub))
        self.client = TestClient(app)
        self.path = f'/branches/{BRANCH}/devices/{NODE}/occupancy/adjust'
        self.load = patch.object(devices, 'load_node', return_value=self.node)
        self.audit = patch.object(devices, 'record_change')
        self.load.start()
        self.record = self.audit.start()
        self.addCleanup(self.client.close)
        self.addCleanup(self.load.stop)
        self.addCleanup(self.audit.stop)

    def test_only_confirmed_node_receipt_is_success_and_audited(self):
        response = self.client.post(self.path, json={'occupancy': 1})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()['applied'])
        self.assertEqual(response.json()['occupancy'], 1)
        self.assertEqual(self.hub.send.call_args.args, ('rpi', 'aforo.adjust'))
        self.record.assert_called_once()
        self.connection.commit.assert_called_once()

    def test_missing_wrong_or_failed_ack_is_not_success(self):
        self.hub.send.side_effect = None
        for result in ({'ok': True}, {'ok': False}, {'ok': True, 'data': {
            'applied': True, 'req_id': 'other', 'node_id': str(NODE), 'occupancy': 1}}):
            self.hub.send.return_value = result
            self.assertEqual(self.client.post(self.path, json={'occupancy': 1}).status_code, 409)
        self.record.assert_not_called()

    def test_validation_and_permissions_block_commands(self):
        for value in (-1, 101, 1.2, True, '1', None):
            self.assertEqual(self.client.post(self.path, json={'occupancy': value}).status_code, 422)
        self.user['role'] = 'employee'
        self.assertEqual(self.client.post(self.path, json={'occupancy': 1}).status_code, 403)
        self.user['role'] = 'customer'
        self.assertEqual(self.client.post(self.path, json={'occupancy': 1}).status_code, 403)
        self.hub.send.assert_not_called()

    def test_detail_reads_live_telemetry_not_legacy_postgres_tables(self):
        with patch.object(devices, 'read_device_readings', return_value={
            'occupancy': 1, 'temperature': 23, 'humidity': 40, 'measuredAt': None}) as reader:
            response = self.client.get(f'/branches/{BRANCH}/devices/{NODE}')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['readings']['occupancy'], 1)
        reader.assert_called_once_with(BRANCH, NODE, include_occupancy=True)
        for call in self.connection.execute.call_args_list:
            self.assertNotIn('occupancy_snapshot', call.args[0])
            self.assertNotIn('environment_reading', call.args[0])

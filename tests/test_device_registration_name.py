"""Contratos sin BD real: el estante no es una descripción de ubicación."""
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import Mock, patch
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app import devices


BRANCH = UUID('11111111-1111-4111-8111-111111111111')
NODE = UUID('22222222-2222-4222-8222-222222222222')


class DeviceNameTests(unittest.TestCase):
    def test_name_required_location_optional_and_old_payload_supported(self):
        for schema in (devices.DeviceRegister, devices.DeviceUpdate):
            with self.subTest(schema=schema):
                self.assertIsNone(schema(name=' Cámara ').location)
                self.assertEqual(schema(name=' Cámara ').name, 'Cámara')
                self.assertEqual(schema(name='Cámara', location=' Acceso ').location, 'Acceso')
                self.assertIsNone(schema(name='Cámara', location=None).location)
                for payload in ({'name': ' '}, {'name': 'x' * 121},
                                {'name': 'Cámara', 'location': ' '}):
                    with self.assertRaises(ValidationError):
                        schema(**payload)

    def request(self, method, payload, old_location='Acceso'):
        connection = Mock()
        updated = {'id': NODE, 'name': 'Cámara', 'location': old_location}
        connection.execute.return_value.fetchone.return_value = updated

        @contextmanager
        def connect():
            yield connection

        app = FastAPI()
        app.include_router(devices.create_router(lambda: {}, connect, SimpleNamespace()))
        node = {'id': NODE, 'location': old_location, 'name': 'Anterior', 'rpi_identifier': 'rpi'}
        with patch.object(devices, 'require_branch'), \
                patch.object(devices, 'load_node', return_value=node), \
                patch.object(devices, 'record_change'), \
                patch.object(devices, 'serialize_device', return_value={'id': str(NODE)}), \
                TestClient(app) as client:
            response = client.request(method, f'/branches/{BRANCH}/devices/{NODE}'
                                      + ('/register' if method == 'POST' else ''),
                                      json=payload)
        self.assertEqual(response.status_code, 200, response.text)
        connection.commit.assert_called_once()
        return connection.execute.call_args.args[1]

    def test_register_name_only_stores_null_not_a_fake_location(self):
        params = self.request('POST', {'name': 'Cámara'}, old_location=None)
        self.assertEqual(params[0], 'Cámara')
        self.assertIsNone(params[1])

    def test_register_retry_preserves_historical_location_when_omitted(self):
        self.assertEqual(self.request('POST', {'name': 'Cámara'})[:2], ('Cámara', 'Acceso'))

    def test_rename_preserves_old_location_when_omitted(self):
        self.assertEqual(self.request('PATCH', {'name': 'Cámara'})[:2], ('Cámara', 'Acceso'))

    def test_rename_without_historical_location_remains_valid(self):
        self.assertEqual(self.request('PATCH', {'name': 'Cámara'}, old_location=None)[:2],
                         ('Cámara', None))

    def test_explicit_location_updates_remain_supported(self):
        self.assertEqual(self.request('PATCH', {'name': 'Cámara', 'location': 'Puerta'})[:2],
                         ('Cámara', 'Puerta'))

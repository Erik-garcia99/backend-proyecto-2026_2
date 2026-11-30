import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient
from app.gateways import create_router


class WifiUpdateCommandTests(unittest.TestCase):
    def setUp(self):
        self.branch = UUID('11111111-1111-4111-8111-111111111111')
        self.organization = UUID('22222222-2222-4222-8222-222222222222')
        self.user = dict(role='manager', is_superuser=False,
                         organization_id=self.organization, branch_id=self.branch)
        gateway = dict(branch_id=self.branch, organization_id=self.organization)

        @contextmanager
        def connect():
            yield SimpleNamespace(execute=lambda *args: SimpleNamespace(fetchone=lambda: gateway))

        self.hub = SimpleNamespace(send=AsyncMock(return_value={
            'ok': True, 'data': {'wifi_update_active': True, 'tcp_activo': True}}))
        app = FastAPI()
        app.include_router(create_router(self.hub, lambda: self.user, connect))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def test_authorized_command_does_not_start_discovery_or_send_credentials(self):
        response = self.client.post('/gateways/rpi-test/commands', json={'command': 'wifi.update'})
        self.assertEqual(response.status_code, 200)
        self.hub.send.assert_awaited_once_with('rpi-test', 'wifi.update')

    def test_other_branch_cannot_request_wifi_update(self):
        self.user['branch_id'] = UUID('33333333-3333-4333-8333-333333333333')
        response = self.client.post('/gateways/rpi-test/commands', json={'command': 'wifi.update'})
        self.assertEqual(response.status_code, 403)
        self.hub.send.assert_not_awaited()

    def test_employee_cannot_request_wifi_update(self):
        self.user['role'] = 'employee'
        response = self.client.post('/gateways/rpi-test/commands', json={'command': 'wifi.update'})
        self.assertEqual(response.status_code, 403)
        self.hub.send.assert_not_awaited()

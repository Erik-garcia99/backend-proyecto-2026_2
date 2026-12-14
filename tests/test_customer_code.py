import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from fastapi.testclient import TestClient

from app import main

ORG = UUID('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa')
OTHER_ORG = UUID('bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb')


class FakeCursor:
    def __init__(self, result):
        self.result = result

    def fetchone(self):
        if isinstance(self.result, list):
            return self.result[0] if self.result else None
        return self.result


class FakeConnection:
    def __init__(self, results=None):
        self.results = list(results or [])
        self.executed = []
        self.commits = 0

    def execute(self, query, params=None):
        self.executed.append((query, params))
        result = self.results.pop(0) if self.results else None
        return FakeCursor(result)

    def commit(self):
        self.commits += 1


class CustomerCodeTests(unittest.TestCase):
    def setUp(self):
        self.user = {
            'id': UUID('cccccccc-cccc-4ccc-8ccc-cccccccccccc'),
            'organization_id': ORG,
            'role': 'owner',
            'is_superuser': False,
        }
        main.app.dependency_overrides[main.current_user] = lambda: self.user
        self.client = TestClient(main.app)

    def tearDown(self):
        main.app.dependency_overrides.clear()

    def use_connection(self, connection):
        @contextmanager
        def get_connection():
            yield connection
        return patch.object(main.db, 'get_connection', get_connection)

    def test_get_returns_the_saved_code_without_generating_a_new_one(self):
        connection = FakeConnection(results=[{'customer_code': 'ORG-ABC123'}])
        with self.use_connection(connection):
            response = self.client.get(f'/organizations/{ORG}/customer-code')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {'customer_code': 'ORG-ABC123', 'message': None})
        self.assertEqual(len(connection.executed), 1)
        self.assertIn('SELECT customer_code', connection.executed[0][0])
        self.assertEqual(connection.commits, 0)

    def test_get_reports_no_code_honestly(self):
        connection = FakeConnection(results=[{'customer_code': None}])
        with self.use_connection(connection):
            response = self.client.get(f'/organizations/{ORG}/customer-code')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {'customer_code': None, 'message': None})

    def test_get_rejects_an_inactive_or_missing_organization(self):
        connection = FakeConnection(results=[None])
        with self.use_connection(connection):
            response = self.client.get(f'/organizations/{ORG}/customer-code')
        self.assertEqual(response.status_code, 404, response.text)

    def test_post_generates_and_persists_a_code(self):
        connection = FakeConnection(results=[{'id': ORG}, None, None])
        with self.use_connection(connection), \
                patch.object(main, 'uuid4', return_value=SimpleNamespace(hex='abcdef123456')):
            response = self.client.post(f'/organizations/{ORG}/customer-code')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {'customer_code': 'ORG-ABCDEF',
                                           'message': 'Código de organización generado: ORG-ABCDEF'})
        update, params = connection.executed[-1]
        self.assertIn('UPDATE organization SET customer_code=%s', update)
        self.assertEqual(params, ('ORG-ABCDEF', ORG))
        self.assertEqual(connection.commits, 1)

    def test_post_retries_when_the_generated_code_already_exists(self):
        connection = FakeConnection(results=[{'id': ORG}, {'exists': 1}, None, None])
        codes = iter(['abcdef123456', '123456abcdef'])
        with self.use_connection(connection), \
                patch.object(main, 'uuid4', side_effect=lambda: SimpleNamespace(hex=next(codes))):
            response = self.client.post(f'/organizations/{ORG}/customer-code')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['customer_code'], 'ORG-123456')

    def test_owner_cannot_use_another_organization(self):
        connection = FakeConnection(results=[{'customer_code': 'ORG-ABC123'}])
        with self.use_connection(connection):
            response = self.client.get(f'/organizations/{OTHER_ORG}/customer-code')
        self.assertEqual(response.status_code, 403, response.text)
        self.assertEqual(connection.executed, [])

    def test_superuser_can_use_another_organization(self):
        self.user = {**self.user, 'is_superuser': True}
        connection = FakeConnection(results=[{'customer_code': 'ORG-ABC123'}])
        with self.use_connection(connection):
            response = self.client.get(f'/organizations/{OTHER_ORG}/customer-code')
        self.assertEqual(response.status_code, 200, response.text)


if __name__ == '__main__':
    unittest.main()

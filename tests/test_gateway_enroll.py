import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from uuid import UUID

from app.gateway_registry import enroll

BRANCH = UUID('11111111-1111-4111-8111-111111111111')
ORG = UUID('22222222-2222-4222-8222-222222222222')
TOKEN = UUID('33333333-3333-4333-8333-333333333333')


class FakeCursor:
    def __init__(self, result):
        self.result = result

    def fetchone(self):
        return self.result


class FakeConnection:
    def __init__(self, inserted):
        self.inserted = inserted
        self.executed = []
        self.committed = False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        if sql.startswith('SELECT * FROM gateway'):
            return FakeCursor(None)
        if 'SELECT t.id' in sql:
            return FakeCursor({'id': TOKEN, 'branch_id': BRANCH, 'organization_id': ORG})
        if sql.startswith('SELECT max_uses'):
            return FakeCursor({'max_uses': None, 'use_count': 0})
        if sql.startswith('UPDATE organization_token'):
            return FakeCursor(None)
        if sql.startswith('INSERT INTO gateway'):
            return FakeCursor(self.inserted)
        raise AssertionError(f'SQL inesperado: {sql}')

    def commit(self):
        self.committed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class GatewayEnrollTests(unittest.TestCase):
    def test_second_gateway_in_same_branch_can_enroll(self):
        inserted = {'id': UUID('44444444-4444-4444-8444-444444444444'),
                    'branch_id': BRANCH, 'rpi_identifier': 'rpi-2'}
        connection = FakeConnection(inserted)
        result = enroll(lambda: connection, 'rpi-2', 'public-key', 'T' * 32)
        self.assertEqual(result['branch_id'], BRANCH)
        self.assertTrue(result['token_valid'])
        self.assertTrue(connection.committed)
        self.assertFalse(any('WHERE branch_id' in sql for sql, _ in connection.executed))


if __name__ == '__main__':
    unittest.main()

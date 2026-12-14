import unittest
from uuid import UUID

from fastapi import HTTPException

from app.gateway_registry import enroll
from app.security_tokens import token_hash

BRANCH = UUID('11111111-1111-4111-8111-111111111111')
ORG = UUID('22222222-2222-4222-8222-222222222222')
TOKEN = UUID('33333333-3333-4333-8333-333333333333')
GATEWAY = UUID('44444444-4444-4444-8444-444444444444')


class FakeCursor:
    def __init__(self, result):
        self.result = result

    def fetchone(self):
        return self.result


class FakeConnection:
    def __init__(self, inserted, existing=None, branch=True, branch_token='T' * 32):
        self.inserted, self.existing, self.branch = inserted, existing, branch
        self.branch_token = token_hash(branch_token)
        self.executed = []
        self.committed = False

    def execute(self, sql, params=None):
        self.executed.append((sql, params))
        if sql.startswith('SELECT * FROM gateway'):
            return FakeCursor(self.existing)
        if 'SELECT t.id' in sql:
            valid = params[0] == self.branch_token
            return FakeCursor({'id': TOKEN, 'branch_id': BRANCH, 'organization_id': ORG} if valid else None)
        if sql.startswith('SELECT max_uses'):
            return FakeCursor({'max_uses': None, 'use_count': 0})
        if sql.startswith('UPDATE organization_token'):
            return FakeCursor(None)
        if sql.startswith('UPDATE gateway'):
            row = {**self.existing, 'token_hash': params[2]}
            return FakeCursor(row)
        if sql.startswith('INSERT INTO gateway'):
            return FakeCursor(self.inserted)
        if sql.startswith('SELECT b.id FROM branch'):
            return FakeCursor({'id': BRANCH} if self.branch else None)
        raise AssertionError(f'SQL inesperado: {sql}')

    def commit(self):
        self.committed = True

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


class GatewayEnrollTests(unittest.TestCase):
    def test_second_gateway_in_same_branch_can_enroll(self):
        inserted = {'id': GATEWAY, 'branch_id': BRANCH, 'rpi_identifier': 'rpi-2'}
        connection = FakeConnection(inserted)
        result = enroll(lambda: connection, 'rpi-2', 'public-key', 'T' * 32)
        self.assertEqual(result['branch_id'], BRANCH)
        self.assertTrue(result['token_valid'])
        self.assertIsNotNone(result['issued_token'])
        self.assertTrue(connection.committed)
        self.assertFalse(any('WHERE branch_id' in sql for sql, _ in connection.executed))

    def test_reconnect_with_own_token_does_not_issue_another(self):
        existing = {'id': GATEWAY, 'branch_id': BRANCH, 'rpi_identifier': 'rpi-1',
                    'is_active': True, 'device_public_key': 'key',
                    'token_hash': token_hash('T' * 32), 'token_revoked_at': None}
        connection = FakeConnection(existing, existing=existing)
        result = enroll(lambda: connection, 'rpi-1', 'key', 'T' * 32)
        self.assertTrue(result['token_valid'])
        self.assertIsNone(result['issued_token'])
        self.assertFalse(any('UPDATE organization_token' in sql for sql, _ in connection.executed))

    def test_valid_branch_token_reissues_after_losing_gateway_token(self):
        existing = {'id': GATEWAY, 'branch_id': BRANCH, 'rpi_identifier': 'rpi-1',
                    'is_active': True, 'device_public_key': 'key',
                    'token_hash': token_hash('T' * 32), 'token_revoked_at': None}
        connection = FakeConnection(existing, existing=existing, branch_token='B' * 32)
        result = enroll(lambda: connection, 'rpi-1', 'key', 'B' * 32)
        self.assertTrue(result['token_valid'])
        self.assertIsNotNone(result['issued_token'])
        self.assertEqual(result['token_hash'], token_hash(result['issued_token']))

    def test_revoked_token_keeps_recovery_session_without_authorization(self):
        existing = {'id': GATEWAY, 'branch_id': BRANCH, 'rpi_identifier': 'rpi-1',
                    'is_active': True, 'device_public_key': 'key',
                    'token_hash': token_hash('T' * 32), 'token_revoked_at': None}
        connection = FakeConnection(existing, existing=existing)
        result = enroll(lambda: connection, 'rpi-1', 'key', 'OLD-TOKEN')
        self.assertFalse(result['token_valid'])
        self.assertIsNone(result['issued_token'])

    def test_inactive_branch_blocks_recovery(self):
        existing = {'id': GATEWAY, 'branch_id': BRANCH, 'rpi_identifier': 'rpi-1',
                    'is_active': True, 'device_public_key': 'key',
                    'token_hash': token_hash('T' * 32), 'token_revoked_at': None}
        connection = FakeConnection(existing, existing=existing, branch=False)
        with self.assertRaises(HTTPException) as error:
            enroll(lambda: connection, 'rpi-1', 'key', 'OLD-TOKEN')
        self.assertEqual(error.exception.status_code, 403)


if __name__ == '__main__':
    unittest.main()

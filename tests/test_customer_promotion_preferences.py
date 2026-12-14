import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import customer_promotion_preferences as preferences, main

ORG, OTHER_ORG, USER, OTHER_USER, BRANCH, OTHER_BRANCH = [UUID(int=n) for n in range(1, 7)]
STAMP = datetime(2026, 12, 7, 15, tzinfo=timezone.utc)


def result(row=None):
    return SimpleNamespace(fetchone=lambda: row)


class PromotionPreferenceTests(unittest.TestCase):
    def setUp(self):
        self.user = {'id': USER, 'organization_id': ORG, 'role': 'customer'}
        self.rows = {}
        self.queries = []
        self.branch_org = ORG
        self.branch_exists = True
        self.account_active = True
        self.commits = 0
        self.tick = 0

        @contextmanager
        def connect():
            yield self

        app = FastAPI()
        app.include_router(preferences.create_router(lambda: self.user, connect))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def commit(self):
        self.commits += 1

    def execute(self, sql, params=()):
        self.queries.append((sql, params))
        if 'SELECT b.id' in sql:
            return result({'id': params[0], 'organization_id': self.branch_org} if self.branch_exists else None)
        if 'SELECT id FROM "user"' in sql:
            return result({'id': self.user['id']} if self.account_active else None)
        if 'SELECT promotions_opt_in' in sql:
            return result(self.rows.get(tuple(params)))
        if 'INSERT INTO customer_promotion_preference' in sql:
            self.tick += 1
            row = {'promotions_opt_in': params[2], 'updated_at': STAMP + timedelta(microseconds=self.tick)}
            self.rows[tuple(params[:2])] = row
            return result(row)
        self.fail(sql)

    def get(self, branch=BRANCH):
        return self.client.get(f'/me/notification-preferences?branch_id={branch}')

    def save(self, enabled=True, expected=None, branch=BRANCH, **extra):
        return self.client.patch('/me/notification-preferences', json={
            'branch_id': str(branch), 'promotions_opt_in': enabled,
            'expected_updated_at': expected, **extra,
        })

    def test_default_is_false_without_creating_rows(self):
        response = self.get()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json(), {'branch_id': str(BRANCH), 'promotions_opt_in': False, 'updated_at': None})
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(self.rows, {})
        self.assertEqual(self.commits, 0)

    def test_explicit_opt_in_persists_and_is_idempotent_on_retry(self):
        first = self.save()
        self.assertEqual(first.status_code, 200, first.text)
        self.assertTrue(first.json()['promotions_opt_in'])
        self.assertEqual(first.headers['Cache-Control'], 'no-store')
        self.assertEqual(self.save().json(), first.json())
        self.assertEqual(self.get().json(), first.json())
        self.assertEqual(self.tick, 1)
        self.assertTrue(any('FOR UPDATE' in sql and 'FROM "user"' in sql for sql, _ in self.queries))
        self.assertTrue(any('ON CONFLICT(user_id,branch_id)' in sql for sql, _ in self.queries))

    def test_revoke_and_old_retry_cannot_reactivate_consent(self):
        first = self.save().json()
        revoked = self.save(False, first['updated_at'])
        self.assertEqual(revoked.status_code, 200, revoked.text)
        self.assertFalse(revoked.json()['promotions_opt_in'])
        self.assertEqual(self.save(True, first['updated_at']).status_code, 409)
        self.assertEqual(self.save(True, None).status_code, 409)
        self.assertFalse(self.get().json()['promotions_opt_in'])
        self.assertEqual(self.tick, 2)

    def test_only_own_preferences_and_each_branch_is_independent(self):
        self.save()
        self.assertFalse(self.get(OTHER_BRANCH).json()['promotions_opt_in'])
        self.user = {**self.user, 'id': OTHER_USER}
        self.assertFalse(self.get().json()['promotions_opt_in'])
        self.save()
        current = self.get().json()
        self.save(False, current['updated_at'])
        self.user = {**self.user, 'id': USER}
        self.assertTrue(self.get().json()['promotions_opt_in'])
        self.assertEqual(len(self.rows), 2)

    def test_all_staff_including_sudo_are_denied_before_any_query(self):
        for role in ('sudo', 'owner', 'manager', 'gerencia', 'rh', 'employee', 'staff'):
            self.user = {**self.user, 'role': role, 'is_superuser': role == 'sudo'}
            self.assertEqual(self.get().status_code, 403)
            self.assertEqual(self.save().status_code, 403)
        self.assertEqual(self.queries, [])

    def test_foreign_inactive_branch_and_inactive_account_are_rejected(self):
        self.branch_org = OTHER_ORG
        self.assertEqual(self.get().status_code, 403)
        self.assertEqual(self.save().status_code, 403)
        self.branch_exists = False
        self.assertEqual(self.get().status_code, 404)
        self.assertEqual(self.save().status_code, 404)
        self.branch_exists = True
        self.branch_org = ORG
        self.account_active = False
        self.assertEqual(self.save().status_code, 403)
        self.assertEqual(self.rows, {})

    def test_strict_body_rejects_implicit_consent_and_client_identity(self):
        for enabled in ('true', 'false', 1, 0, None):
            self.assertEqual(self.save(enabled).status_code, 422)
        self.assertEqual(self.save(user_id=str(OTHER_USER)).status_code, 422)
        self.assertEqual(self.save(expected='2026-12-07T15:00:00').status_code, 422)
        self.assertEqual(self.client.patch('/me/notification-preferences', json={
            'branch_id': str(BRANCH), 'promotions_opt_in': True,
        }).status_code, 422)
        self.assertEqual(self.client.get('/me/notification-preferences').status_code, 422)
        self.assertEqual(self.client.get('/me/notification-preferences?branch_id=invalid').status_code, 422)
        self.assertEqual(self.rows, {})

    def test_false_without_previous_row_does_not_store_or_enable_anything(self):
        self.assertEqual(self.save(False).json()['updated_at'], None)
        self.assertEqual(self.rows, {})

    def test_never_touches_favorites_operational_settings_or_notification_delivery(self):
        self.save()
        self.assertFalse(any(term in sql for sql, _ in self.queries
                             for term in ('customer_favorite', 'user_preference', 'customer_notification', 'system_log')))

    def test_routes_registered_and_unauthenticated_requests_rejected(self):
        self.assertIn('/me/notification-preferences', main.app.openapi()['paths'])
        self.assertIn('/auth/me/preferences', main.app.openapi()['paths'])
        client = TestClient(main.app)
        self.addCleanup(client.close)
        self.assertEqual(client.get(f'/me/notification-preferences?branch_id={BRANCH}').status_code, 401)
        self.assertEqual(client.patch('/me/notification-preferences', json={
            'branch_id': str(BRANCH), 'promotions_opt_in': True, 'expected_updated_at': None,
        }).status_code, 401)


if __name__ == '__main__':
    unittest.main()

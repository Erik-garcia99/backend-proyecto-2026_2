import copy
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import customer_notifications as notifications, main

ORG, OTHER_ORG, USER, OTHER_USER, BRANCH, OTHER_BRANCH, PRODUCT, PROMO = [UUID(int=n) for n in range(1, 9)]
NOW = datetime(2026, 12, 7, 18, tzinfo=timezone.utc)


def result(row=None, rows=None):
    return SimpleNamespace(fetchone=lambda: row, fetchall=lambda: rows or [])


class CustomerNotificationsTests(unittest.TestCase):
    def setUp(self):
        self.user = {'id': USER, 'role': 'customer', 'organization_id': ORG}
        self.account_active = True
        self.favorites = {(USER, PRODUCT)}
        self.preferences = {(USER, BRANCH)}
        self.promotions = {PROMO: self.promotion()}
        self.notes = {}
        self.queries = []
        self.commits = 0
        self.tick = 0

        @contextmanager
        def connect():
            yield self

        app = FastAPI()
        app.include_router(notifications.create_router(lambda: self.user, connect))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def promotion(self, **extra):
        return {
            'id': PROMO, 'organization_id': ORG, 'branch_id': BRANCH, 'product_id': PRODUCT,
            'product_name': 'Café', 'branch_name': 'Centro', 'timezone': 'America/Tijuana',
            'kind': 'descuento', 'message': 'Precio especial', 'conditions': {'promotion_price': 12.5},
            'starts_at': NOW - timedelta(hours=1), 'ends_at': NOW + timedelta(hours=1),
            'version': 1, 'status': 'published', 'branch_active': True, 'product_active': True,
            'organization_active': True, **extra,
        }

    def commit(self):
        self.commits += 1

    def execute(self, sql, params=()):
        self.queries.append((sql, params))
        if 'SELECT id FROM "user"' in sql:
            return result(row={'id': params[0]} if self.account_active else None)
        if sql == notifications.DELIVER_SQL:
            user_id = params['user_id']
            for promotion in self.promotions.values():
                if (promotion['organization_id'] != params['organization_id']
                    or promotion['status'] != 'published'
                    or not promotion['starts_at'] <= NOW <= promotion['ends_at']
                    or not all(promotion[key] for key in ('branch_active', 'product_active', 'organization_active'))
                    or (user_id, promotion['product_id']) not in self.favorites
                    or (user_id, promotion['branch_id']) not in self.preferences):
                    continue
                key = (user_id, promotion['id'])
                if key in self.notes:
                    continue
                self.tick += 1
                snapshot = {key: copy.deepcopy(promotion[key]) for key in
                            ('product_name', 'branch_name', 'timezone', 'kind', 'message', 'conditions', 'version')}
                snapshot.update(product_id=str(promotion['product_id']),
                                starts_at=promotion['starts_at'].isoformat(), ends_at=promotion['ends_at'].isoformat())
                self.notes[key] = {
                    'id': UUID(int=100 + self.tick), 'user_id': user_id, 'organization_id': params['organization_id'],
                    'promotion_id': promotion['id'], 'branch_id': promotion['branch_id'],
                    'snapshot': snapshot, 'delivered_at': NOW + timedelta(microseconds=self.tick), 'read_at': None,
                }
            return result()
        if 'COUNT(*)' in sql:
            rows = [row for row in self.notes.values() if (row['user_id'], row['organization_id']) == tuple(params)]
            return result(row={'total': len(rows), 'unread_count': sum(row['read_at'] is None for row in rows)})
        if sql == notifications.INBOX_SQL:
            rows = [dict(row) for row in self.notes.values()
                    if (row['user_id'], row['organization_id']) == tuple(params[:2])]
            for row in rows:
                promotion = self.promotions[row['promotion_id']]
                row['promotion_state'] = ('cancelled' if promotion['status'] == 'cancelled' else
                                          'changed' if promotion['version'] != row['snapshot']['version'] else
                                          'expired' if datetime.fromisoformat(row['snapshot']['ends_at']) < NOW else 'current')
            rows.sort(key=lambda row: (row['delivered_at'], row['id']), reverse=True)
            return result(rows=rows[params[3]:params[3] + params[2]])
        if 'UPDATE customer_notification' in sql:
            for row in self.notes.values():
                if (row['id'], row['user_id'], row['organization_id']) == tuple(params):
                    row['read_at'] = row['read_at'] or NOW + timedelta(minutes=1)
                    return result(row=row)
            return result()
        self.fail(sql)

    def get(self, query=''):
        return self.client.get('/me/notifications' + query)

    def read(self, id):
        return self.client.post(f'/me/notifications/{id}/read')

    def test_eligible_customer_receives_once_and_no_store(self):
        response = self.get()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(response.json()['unread_count'], 1)
        self.assertEqual(response.json()['items'][0]['product_name'], 'Café')
        self.get()
        self.assertEqual(len(self.notes), 1)
        self.assertIn('ON CONFLICT(user_id,promotion_id) DO NOTHING', notifications.DELIVER_SQL)

    def test_without_favorite_or_consent_no_delivery(self):
        self.favorites.clear()
        self.assertEqual(self.get().json()['total'], 0)
        self.favorites.add((USER, PRODUCT))
        self.preferences.clear()
        self.assertEqual(self.get().json()['total'], 0)

    def test_draft_cancelled_future_expired_and_inactive_entities_never_deliver(self):
        for change in ({'status': 'draft'}, {'status': 'cancelled'}, {'starts_at': NOW + timedelta(hours=1)},
                       {'ends_at': NOW - timedelta(seconds=1)}, {'branch_active': False},
                       {'product_active': False}, {'organization_active': False}, {'organization_id': OTHER_ORG}):
            self.promotions[PROMO] = self.promotion(**change)
            self.assertEqual(self.get().json()['total'], 0, change)

    def test_branch_opt_in_is_not_global_and_identity_never_selected_by_staff(self):
        self.preferences = {(USER, OTHER_BRANCH)}
        self.assertEqual(self.get().json()['total'], 0)
        self.preferences.add((USER, BRANCH))
        self.get()
        for role in ('owner', 'manager', 'gerencia', 'rh', 'employee', 'staff', 'sudo'):
            self.user.update(role=role, is_superuser=role == 'sudo')
            self.assertEqual(self.get().status_code, 403)
            self.assertEqual(self.read(UUID(int=101)).status_code, 403)

    def test_second_customer_cannot_see_or_mark_someone_elses_notice(self):
        id = self.get().json()['items'][0]['id']
        self.user = {**self.user, 'id': OTHER_USER}
        self.assertEqual(self.get().json()['items'], [])
        self.assertEqual(self.read(id).status_code, 404)
        self.user = {**self.user, 'id': USER, 'organization_id': OTHER_ORG}
        self.assertEqual(self.get().json()['items'], [])
        self.assertEqual(self.read(id).status_code, 404)

    def test_read_is_persistent_idempotent_and_never_reverted_by_retries(self):
        id = self.get().json()['items'][0]['id']
        first = self.read(id)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(first.headers['Cache-Control'], 'no-store')
        self.assertEqual(self.read(id).json(), first.json())
        response = self.get().json()
        self.assertEqual(response['unread_count'], 0)
        self.assertEqual(response['items'][0]['status'], 'read')
        self.assertEqual(len(self.notes), 1)
        self.assertTrue(any('COALESCE(read_at,clock_timestamp())' in sql for sql, _ in self.queries))

    def test_revoke_remove_favorite_cancel_and_expire_preserve_delivered_notice(self):
        received = self.get().json()['items'][0]
        self.preferences.clear(); self.favorites.clear()
        self.promotions[PROMO]['status'] = 'cancelled'
        cancelled = self.get().json()['items'][0]
        self.assertEqual(cancelled['id'], received['id'])
        self.assertEqual(cancelled['promotion_state'], 'cancelled')
        self.assertEqual(cancelled['message'], received['message'])

    def test_edit_published_promotion_keeps_received_conditions_and_no_second_notice(self):
        received = self.get().json()['items'][0]
        self.promotions[PROMO].update(version=2, message='Otras condiciones', conditions={'promotion_price': 99})
        updated = self.get().json()['items'][0]
        self.assertEqual(updated['promotion_state'], 'changed')
        self.assertEqual(updated['conditions'], received['conditions'])
        self.assertEqual(updated['message'], received['message'])
        self.assertEqual(len(self.notes), 1)

    def test_page_count_and_stable_order(self):
        for n in range(20, 27):
            id = UUID(int=n)
            self.promotions[id] = self.promotion(id=id)
        response = self.get('?page=2&page_size=5')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['total'], 8)
        self.assertEqual(response.json()['total_pages'], 2)
        self.assertEqual(response.json()['unread_count'], 8)
        self.assertEqual(len(response.json()['items']), 3)
        self.assertIn('ORDER BY n.delivered_at DESC,n.id DESC', notifications.INBOX_SQL)

    def test_no_private_configuration_costs_or_recipient_data_in_response(self):
        self.promotions[PROMO]['conditions'].update(unit_cost=3, related_product_id=str(PRODUCT), gpio=4)
        item = self.get().json()['items'][0]
        for key in ('user_id', 'organization_id', 'created_by', 'sku', 'unit_cost', 'gpio', 'related_product_id'):
            self.assertNotIn(key, item)
            self.assertNotIn(key, item['conditions'])

    def test_sql_uses_database_time_locks_consent_and_filters_organization(self):
        self.get()
        sql = notifications.DELIVER_SQL
        for term in ('pref.promotions_opt_in', 'f.user_id=%(user_id)s', "p.status='published'",
                     'p.organization_id=%(organization_id)s', 'clock_timestamp()', 'NOT EXISTS',
                     'FOR SHARE OF p, f, pref, b, o, pr'):
            self.assertIn(term, sql)
        self.assertTrue(any('FOR UPDATE' in sql and 'FROM "user"' in sql for sql, _ in self.queries))

    def test_invalid_paging_missing_read_and_inactive_account(self):
        for query in ('?page=0', '?page_size=51', '?page_size=0'):
            self.assertEqual(self.get(query).status_code, 422)
        self.assertEqual(self.read('invalid').status_code, 422)
        self.assertEqual(self.read(UUID(int=999)).status_code, 404)
        self.account_active = False
        self.assertEqual(self.get().status_code, 403)

    def test_registered_routes_require_auth(self):
        paths = main.app.openapi()['paths']
        self.assertIn('/me/notifications', paths)
        self.assertIn('/me/notifications/{notification_id}/read', paths)
        client = TestClient(main.app)
        self.addCleanup(client.close)
        self.assertEqual(client.get('/me/notifications').status_code, 401)
        self.assertEqual(client.post(f'/me/notifications/{UUID(int=101)}/read').status_code, 401)


if __name__ == '__main__':
    unittest.main()

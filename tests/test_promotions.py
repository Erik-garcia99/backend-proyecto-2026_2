"""Fase A de promociones: contrato del personal, sin endpoints de cliente."""
import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import promotions

BRANCH = UUID('11111111-1111-4111-8111-111111111111')
PRODUCT = UUID('33333333-3333-4333-8333-333333333333')
RELATED = UUID('55555555-5555-4555-8555-555555555555')
PROMO = UUID('77777777-7777-4777-8777-777777777777')
USER = UUID('99999999-9999-4999-8999-999999999999')
ORG = UUID(int=9)
START = datetime(2026, 12, 8, 10, tzinfo=timezone.utc)
END = START + timedelta(days=3)


def result(row=None, rows=None):
    return SimpleNamespace(fetchone=lambda: row, fetchall=lambda: rows or [])


class FakeConnection:
    def __init__(self, handler):
        self.handler = handler
        self.commits = 0

    def execute(self, sql, params=()):
        return self.handler(sql, params)

    def commit(self):
        self.commits += 1

    def rollback(self):
        pass


class PromotionTests(unittest.TestCase):
    def setUp(self):
        self.role = 'owner'
        self.superuser = False
        self.user = {'id': USER, 'role': self.role, 'is_superuser': self.superuser}
        patcher = patch.object(promotions, 'require_branch_actor',
                               return_value={'id': BRANCH, 'organization_id': ORG,
                                             'timezone': 'America/Tijuana'})
        patcher.start()
        self.addCleanup(patcher.stop)
        self.audit = patch.object(promotions, 'record_change').start()
        self.addCleanup(self.audit.stop)
        self.row = self._row()

    def _row(self, **changes):
        row = {'id': PROMO, 'branch_id': BRANCH, 'product_id': PRODUCT,
               'product_name': 'Leche entera', 'sku': 'SKU-1', 'kind': 'descuento',
               'starts_at': START, 'ends_at': END, 'message': 'Precio especial de temporada',
               'conditions': {'promotion_price': 10.0}, 'status': 'draft', 'version': 0,
               'created_by': USER, 'created_at': START, 'published_at': None,
               'cancelled_at': None, 'first_name': 'Ana', 'last_name': 'Pérez'}
        row.update(changes)
        return row

    def product(self, sql, params):
        if 'FROM product' in sql:
            if str(params[0]) == str(RELATED):
                return result(row={'id': RELATED, 'name': 'Café', 'sku': 'SKU-2',
                                   'sale_price': 30.0})
            return result(row={'id': PRODUCT, 'name': 'Leche entera', 'sku': 'SKU-1',
                               'sale_price': 20.0})
        return None

    def client(self, connection):
        @contextmanager
        def connect():
            yield connection

        self.user = {'id': USER, 'role': self.role, 'is_superuser': self.superuser}
        app = FastAPI()
        app.include_router(promotions.create_router(lambda: self.user, connect))
        client = TestClient(app)
        self.addCleanup(client.close)
        return client

    def payload(self, **changes):
        data = {'product_id': str(PRODUCT), 'kind': 'descuento',
                'starts_at': START.isoformat(), 'ends_at': END.isoformat(),
                'message': 'Precio especial de temporada',
                'conditions': {'promotion_price': 10.0}}
        data.update(changes)
        return data

    def handler(self, sql, params=()):
        if 'COUNT(*)' in sql:
            return result(row={'total': 1})
        if 'INSERT INTO promotion' in sql:
            self.row = self._row(kind=params[3], message=params[6])
            return result(row={'id': PROMO})
        if 'UPDATE promotion SET' in sql:
            status = 'published' if "status='published'" in sql else (
                'cancelled' if "status='cancelled'" in sql else self.row['status'])
            self.row = {**self.row, 'status': status,
                        'kind': params[1] if len(params) > 1 else self.row['kind'],
                        'message': params[4] if len(params) > 4 else self.row['message'],
                        'version': self.row['version'] + 1}
            return result()
        if 'FROM promotion p' in sql:
            return result(row=self.row)
        found = self.product(sql, params)
        if found is not None:
            return found
        return result()

    def test_only_owner_manager_gerencia_and_sudo_can_manage(self):
        for role in ('owner', 'manager', 'gerencia'):
            with self.subTest(role=role):
                self.role = role
                response = self.client(FakeConnection(self.handler)).get(f'/branches/{BRANCH}/promotions')
                self.assertEqual(response.status_code, 200, response.text)
        self.role, self.superuser = 'sudo', True
        response = self.client(FakeConnection(self.handler)).get(f'/branches/{BRANCH}/promotions')
        self.assertEqual(response.status_code, 200, response.text)
        for role in ('rh', 'employee', 'staff', 'customer'):
            with self.subTest(role=role):
                self.role, self.superuser = role, False
                response = self.client(FakeConnection(self.handler)).get(f'/branches/{BRANCH}/promotions')
                self.assertEqual(response.status_code, 403, response.text)

    def test_default_list_shows_current_published_and_branch_timezone(self):
        queries = []
        def handler(sql, params=()):
            queries.append((sql, params))
            if 'COUNT(*)' in sql:
                return result(row={'total': 1})
            if 'FROM promotion p' in sql:
                return result(rows=[self.row])
            return result()

        response = self.client(FakeConnection(handler)).get(f'/branches/{BRANCH}/promotions')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(any('p.starts_at<=NOW() AND p.ends_at>=NOW()' in sql for sql, _ in queries))
        body = response.json()
        self.assertEqual(body['timezone'], 'America/Tijuana')
        self.assertEqual(body['total'], 1)
        self.assertEqual(body['page'], 1)
        self.assertEqual(body['total_pages'], 1)
        item = body['items'][0]
        self.assertEqual(item['kind_label'], 'Descuento')
        self.assertEqual(item['created_by_name'], 'Ana Pérez')
        self.assertEqual(item['conditions'], {'promotion_price': 10.0})
        self.assertEqual(response.headers['cache-control'], 'no-store')

    def test_status_search_and_pagination_reach_the_query(self):
        queries = []
        def handler(sql, params=()):
            queries.append((sql, params))
            if 'COUNT(*)' in sql:
                return result(row={'total': 12})
            if 'FROM promotion p' in sql:
                return result(rows=[])
            return result()

        response = self.client(FakeConnection(handler)).get(
            f'/branches/{BRANCH}/promotions?status=draft&q=cafe&page=2&page_size=5')
        self.assertEqual(response.status_code, 200, response.text)
        list_sql, list_params = next((sql, params) for sql, params in queries
                                     if 'FROM promotion p' in sql and 'COUNT(*)' not in sql)
        self.assertIn('p.status=%s', list_sql)
        self.assertIn('ILIKE', list_sql)
        self.assertIn('draft', list_params)
        self.assertIn('%cafe%', list_params)
        self.assertEqual(list_params[-2:], (5, 5))
        self.assertEqual(response.json()['total_pages'], 3)

    def test_create_is_draft_audited_and_rejects_invalid_types_and_conditions(self):
        connection = FakeConnection(self.handler)
        response = self.client(connection).post(f'/branches/{BRANCH}/promotions', json=self.payload())
        self.assertEqual(response.status_code, 201, response.text)
        body = response.json()
        self.assertEqual(body['status'], 'draft')
        self.assertEqual(body['version'], 0)
        self.assertEqual(connection.commits, 1)
        self.assertEqual(self.audit.call_args.args[3], 'promotion.created')

        for changes in (
            {'kind': 'inventada'},
            {'conditions': {'promotion_price': 25.0}},
            {'conditions': {'promotion_price': 10.0, 'related_product_id': str(RELATED)}},
            {'ends_at': START.isoformat()},
            {'starts_at': START.replace(tzinfo=None).isoformat()},
        ):
            with self.subTest(changes=changes):
                before = self.audit.call_count
                response = self.client(FakeConnection(self.handler)).post(
                    f'/branches/{BRANCH}/promotions', json=self.payload(**changes))
                self.assertEqual(response.status_code, 422, response.text)
                self.assertEqual(self.audit.call_count, before)

    def test_two_by_one_and_complementary_products_use_their_own_fields(self):
        response = self.client(FakeConnection(self.handler)).post(
            f'/branches/{BRANCH}/promotions', json=self.payload(
                kind='dos_por_uno', conditions={}))
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['kind_label'], '2 × 1')
        response = self.client(FakeConnection(self.handler)).post(
            f'/branches/{BRANCH}/promotions', json=self.payload(
                kind='complementario',
                conditions={'related_product_id': str(RELATED)}))
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['kind'], 'complementario')

    def test_publish_and_cancel_are_idempotent_and_audited_once(self):
        connection = FakeConnection(self.handler)
        client = self.client(connection)
        published = client.post(f'/branches/{BRANCH}/promotions/{PROMO}/publish')
        self.assertEqual(published.status_code, 200, published.text)
        self.assertEqual(published.json()['status'], 'published')
        self.assertEqual(published.json()['version'], 1)
        audits = self.audit.call_count
        again = client.post(f'/branches/{BRANCH}/promotions/{PROMO}/publish')
        self.assertEqual(again.json()['version'], 1)
        self.assertEqual(self.audit.call_count, audits)

        cancelled = client.post(f'/branches/{BRANCH}/promotions/{PROMO}/cancel')
        self.assertEqual(cancelled.json()['status'], 'cancelled')
        self.assertEqual(self.audit.call_args.args[3], 'promotion.cancelled')
        self.assertEqual(client.post(f'/branches/{BRANCH}/promotions/{PROMO}/cancel').status_code, 200)
        conflict = client.post(f'/branches/{BRANCH}/promotions/{PROMO}/publish')
        self.assertEqual(conflict.status_code, 409, conflict.text)

    def test_edit_requires_current_version_and_kind_change_only_in_draft(self):
        client = self.client(FakeConnection(self.handler))
        stale = client.patch(f'/branches/{BRANCH}/promotions/{PROMO}',
                             json={'version': 3, 'message': 'Otro mensaje'})
        self.assertEqual(stale.status_code, 409, stale.text)
        self.row = self._row(status='published', version=1)
        changed = client.patch(f'/branches/{BRANCH}/promotions/{PROMO}',
                               json={'version': 1, 'kind': 'dos_por_uno'})
        self.assertEqual(changed.status_code, 409, changed.text)
        self.row = self._row()
        edited = client.patch(f'/branches/{BRANCH}/promotions/{PROMO}',
                              json={'version': 0, 'message': 'Mensaje nuevo'})
        self.assertEqual(edited.status_code, 200, edited.text)
        self.assertEqual(edited.json()['version'], 1)
        self.assertEqual(edited.json()['message'], 'Mensaje nuevo')

    def test_lock_queries_only_the_promotion_table(self):
        queries = []
        def handler(sql, params=()):
            queries.append(sql)
            if 'FROM promotion p' in sql:
                return result(row=self.row)
            return result()

        response = self.client(FakeConnection(handler)).post(
            f'/branches/{BRANCH}/promotions/{PROMO}/publish')
        self.assertEqual(response.status_code, 200, response.text)
        locked = [sql for sql in queries if 'FOR UPDATE' in sql]
        self.assertTrue(locked)
        for sql in locked:
            self.assertIn('FOR UPDATE OF p', sql)

    def test_missing_promotion_is_404_and_phase_a_has_no_client_routes(self):
        client = self.client(FakeConnection(lambda sql, params=(): result()))
        self.assertEqual(client.get(f'/branches/{BRANCH}/promotions/{PROMO}').status_code, 404)
        with open(promotions.__file__, encoding='utf-8') as handle:
            source = handle.read()
        self.assertNotIn('/me/favorites', source)
        self.assertNotIn('/me/notifications', source)


if __name__ == '__main__':
    unittest.main()

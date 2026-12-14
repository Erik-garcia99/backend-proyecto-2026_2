import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import favorites, main

ORG, OTHER_ORG, USER, OTHER_USER, PRODUCT, FOREIGN_PRODUCT, BRANCH = [UUID(int=n) for n in range(1, 8)]


def result(row=None, rows=None):
    return SimpleNamespace(fetchone=lambda: row, fetchall=lambda: rows or [])


class FavoritesTests(unittest.TestCase):
    def setUp(self):
        self.user = {'id': USER, 'role': 'customer', 'organization_id': ORG}
        self.saved = set()
        self.queries = []
        self.active = True
        self.branch_org = ORG
        self.branch_exists = True
        self.commits = 0

        @contextmanager
        def connect():
            yield self

        self.addCleanup(patch.stopall)
        patch.object(main.db, 'get_connection', connect).start()
        app = FastAPI()
        app.include_router(favorites.create_router(lambda: self.user, connect, main._customer_products))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def commit(self):
        self.commits += 1

    def execute(self, sql, params=()):
        self.queries.append((sql, params))
        if 'SELECT b.id' in sql:
            return result(row={'id': BRANCH, 'organization_id': self.branch_org} if self.branch_exists else None)
        if 'SELECT id FROM product' in sql:
            return result(row={'id': PRODUCT} if params == (PRODUCT, ORG) and self.active else None)
        if 'FROM "user"' in sql:
            return result(row={'id': params[0]} if params[0] == USER else None)
        if 'INSERT INTO customer_favorite' in sql:
            self.saved.add((params[0], params[1]))
            return result()
        if 'DELETE FROM customer_favorite' in sql:
            self.saved.discard(tuple(params))
            return result()
        if 'SELECT f.product_id' in sql:
            return result(rows=[{'product_id': PRODUCT}] if (params[0], PRODUCT) in self.saved else [])
        if 'COUNT(*)' in sql or 'SELECT p.id, p.name' in sql:
            filtered = 'EXISTS (SELECT 1 FROM customer_favorite' in sql
            if 'COUNT(*)' in sql:
                # Parámetros: organization_id, favorites_user_id.
                favorite_user = params[1] if filtered else None
                visible = self.active and (not filtered or (favorite_user, PRODUCT) in self.saved)
                return result(row={'total': int(visible)})
            # La consulta de página lleva cinco branch_id antes de organization_id.
            favorite_user = params[6] if filtered else None
            visible = self.active and (not filtered or (favorite_user, PRODUCT) in self.saved)
            return result(rows=[{
                'id': PRODUCT, 'name': 'Producto real de prueba', 'sku': 'P',
                'sale_price': 12, 'shelf_id': None, 'roi_status': None,
            }] if visible else [])
        self.fail(f'Consulta no prevista: {sql}')

    def add(self, **extra):
        return self.client.post('/me/favorites', json={'product_id': str(PRODUCT), **extra})

    def listing(self, query=''):
        return self.client.get(f'/me/favorites?branch_id={BRANCH}{query}')

    def test_add_is_idempotent_and_does_not_create_preferences(self):
        for _ in range(2):
            response = self.add()
            self.assertEqual(response.status_code, 200, response.text)
            self.assertTrue(response.json()['is_favorite'])
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(self.saved, {(USER, PRODUCT)})
        self.assertTrue(any('ON CONFLICT (user_id, product_id) DO NOTHING' in sql for sql, _ in self.queries))
        self.assertFalse(any('preference' in sql or 'notification' in sql for sql, _ in self.queries))

    def test_own_list_and_other_customer_isolation(self):
        self.add()
        response = self.listing()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()['items'][0]['is_favorite'])
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.user = {**self.user, 'id': OTHER_USER}
        self.assertEqual(self.listing().json()['items'], [])
        self.client.delete(f'/me/favorites/{PRODUCT}')
        self.assertEqual(self.saved, {(USER, PRODUCT)})
        self.user = {**self.user, 'id': USER}
        self.assertEqual(self.listing().json()['total'], 1)

    def test_staff_reads_another_customers_favorites_read_only(self):
        self.add()
        self.user = {'id': UUID(int=99), 'role': 'owner', 'organization_id': ORG,
                     'branch_id': BRANCH, 'is_superuser': False}
        response = self.client.get(f'/branches/{BRANCH}/customers/{USER}/favorites')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()['items'][0]['is_favorite'])
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(self.client.get(f'/branches/{BRANCH}/customers/{OTHER_USER}/favorites').status_code, 404)
        self.user = {'id': USER, 'role': 'customer', 'organization_id': ORG}
        self.assertEqual(self.client.get(f'/branches/{BRANCH}/customers/{USER}/favorites').status_code, 403)

    def test_remove_is_idempotent_and_accepts_deactivated_product(self):
        self.add()
        self.active = False
        for _ in range(2):
            response = self.client.delete(f'/me/favorites/{PRODUCT}')
            self.assertEqual(response.status_code, 204, response.text)
            self.assertEqual(response.content, b'')
        self.assertFalse(self.saved)

    def test_foreign_missing_and_inactive_products_are_rejected(self):
        response = self.client.post('/me/favorites', json={'product_id': str(FOREIGN_PRODUCT)})
        self.assertEqual(response.status_code, 404)
        self.active = False
        self.assertEqual(self.add().status_code, 404)
        self.assertEqual(self.commits, 0)

    def test_all_staff_roles_including_sudo_are_denied(self):
        for role in ('owner', 'manager', 'gerencia', 'rh', 'employee', 'staff', 'sudo'):
            self.user = {**self.user, 'role': role, 'is_superuser': role == 'sudo'}
            for response in (self.add(), self.listing(), self.client.delete(f'/me/favorites/{PRODUCT}')):
                self.assertEqual(response.status_code, 403, (role, response.text))
        self.assertEqual(self.queries, [])

    def test_foreign_branch_and_inactive_branch_are_denied(self):
        self.branch_org = OTHER_ORG
        self.assertEqual(self.listing().status_code, 403)
        self.branch_exists = False
        self.assertEqual(self.listing().status_code, 404)

    def test_invalid_payload_and_paging(self):
        for payload in ({'product_id': 'invalid'}, {'product_id': str(PRODUCT), 'user_id': str(OTHER_USER)}):
            self.assertEqual(self.client.post('/me/favorites', json=payload).status_code, 422)
        for query in ('&page=0', '&page_size=51', '&q=' + 'x' * 101):
            self.assertEqual(self.listing(query).status_code, 422)
        self.assertEqual(self.client.get('/me/favorites').status_code, 422)

    def test_sql_scopes_count_and_page_without_filtering_by_local_presence(self):
        self.add()
        response = self.listing('&q=arroz&category=Despensa&page=2&page_size=5')
        self.assertEqual(response.status_code, 200, response.text)
        count = next((sql, args) for sql, args in self.queries if 'COUNT(*)' in sql)
        self.assertIn('p.organization_id = %s', count[0])
        self.assertIn('f.user_id=%s', count[0])
        self.assertEqual(count[1][:2], (ORG, USER))
        listing = next((sql, args) for sql, args in self.queries if 'SELECT p.id, p.name' in sql)
        self.assertEqual(listing[1][-2:], (5, 5))
        self.assertIn('LEFT JOIN LATERAL', listing[0])
        self.assertIsNone(response.json()['items'][0]['shelf_id'])
        self.assertEqual(response.json()['items'][0]['availability'], 'no_data')

    def test_main_registers_routes_and_search_reports_favorite(self):
        paths = main.app.openapi()['paths']
        self.assertIn('/me/favorites', paths)
        self.assertIn('/me/favorites/{product_id}', paths)
        self.add()
        response = main._customer_products(BRANCH, None, None, 1, 5, self.user)
        self.assertTrue(response.items[0].is_favorite)

    def test_main_routes_require_auth_and_search_is_not_cached(self):
        client = TestClient(main.app)
        self.addCleanup(client.close)
        self.assertEqual(client.get(f'/me/favorites?branch_id={BRANCH}').status_code, 401)
        self.assertEqual(client.post('/me/favorites', json={'product_id': str(PRODUCT)}).status_code, 401)
        self.assertEqual(client.delete(f'/me/favorites/{PRODUCT}').status_code, 401)
        main.app.dependency_overrides[main.current_user] = lambda: self.user
        try:
            self.add()
            response = client.get(f'/customer/branches/{BRANCH}/products')
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
            self.assertTrue(response.json()['items'][0]['is_favorite'])
        finally:
            main.app.dependency_overrides.pop(main.current_user, None)


if __name__ == '__main__':
    unittest.main()

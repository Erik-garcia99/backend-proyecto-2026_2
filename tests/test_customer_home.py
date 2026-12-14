import unittest
from contextlib import contextmanager
from unittest.mock import patch
from uuid import UUID

from fastapi.testclient import TestClient

from app import main
from app.telemetry import OccupancyResponse
from datetime import datetime, timezone

ORG = UUID('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa')
BRANCH = UUID('dddddddd-dddd-4ddd-8ddd-dddddddddddd')
USER = UUID('cccccccc-cccc-4ccc-8ccc-cccccccccccc')


class FakeCursor:
    def __init__(self, result):
        self.result = result

    def fetchone(self):
        if isinstance(self.result, list):
            return self.result[0] if self.result else None
        return self.result

    def fetchall(self):
        if isinstance(self.result, list):
            return self.result
        return [self.result] if self.result is not None else []


class FakeConnection:
    def __init__(self, results=None):
        self.results = list(results or [])
        self.executed = []

    def execute(self, query, params=None):
        self.executed.append((query, params))
        result = self.results.pop(0) if self.results else None
        return FakeCursor(result)

    def commit(self):
        pass

    def rollback(self):
        pass


class CustomerHomeTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(main.app)
        self.token = None

    def use_connection(self, connection):
        @contextmanager
        def get_connection():
            yield connection
        return patch.object(main.db, 'get_connection', get_connection)

    def auth_header(self):
        # bypass current_user by dependency override
        def current_user():
            return {'id': USER, 'role': 'customer', 'organization_id': ORG,
                    'branch_id': None, 'is_superuser': False}
        main.app.dependency_overrides[main.current_user] = current_user
        return {'Authorization': 'Bearer fake'}

    def tearDown(self):
        main.app.dependency_overrides.clear()

    def test_rejects_staff_role(self):
        def current_user():
            return {'id': USER, 'role': 'employee', 'organization_id': ORG,
                    'branch_id': BRANCH, 'is_superuser': False}
        main.app.dependency_overrides[main.current_user] = current_user
        connection = FakeConnection(results=[[{'id': BRANCH, 'name': 'Sucursal', 'organization_id': ORG}]])
        with self.use_connection(connection):
            response = self.client.get(f'/customer/home?branch_id={BRANCH}', headers={'Authorization': 'Bearer fake'})
        self.assertEqual(response.status_code, 403, response.text)

    def test_returns_404_for_inactive_branch(self):
        self.auth_header()
        connection = FakeConnection(results=[None])
        with self.use_connection(connection):
            response = self.client.get(f'/customer/home?branch_id={BRANCH}', headers={'Authorization': 'Bearer fake'})
        self.assertEqual(response.status_code, 404, response.text)

    def test_returns_403_for_other_organization(self):
        self.auth_header()
        other_org = UUID('bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb')
        connection = FakeConnection(results=[[{'id': BRANCH, 'name': 'Sucursal', 'organization_id': other_org}]])
        with self.use_connection(connection):
            response = self.client.get(f'/customer/home?branch_id={BRANCH}', headers={'Authorization': 'Bearer fake'})
        self.assertEqual(response.status_code, 403, response.text)

    def test_returns_occupancy_for_customer_branch(self):
        self.auth_header()
        connection = FakeConnection(results=[
            [{'id': BRANCH, 'name': 'Sucursal Centro', 'organization_id': ORG}],
            [],
        ])
        occ = OccupancyResponse(branch_id=BRANCH, occupancy=7, measured_at=datetime(2026, 11, 12, tzinfo=timezone.utc),
                                age_seconds=5, stale_after_seconds=20, status='ok')
        with self.use_connection(connection):
            with patch.object(main, 'InfluxSettings') as mock_settings:
                mock_settings.from_env.return_value = object()
                with patch.object(main, 'replace', side_effect=lambda s, **kw: s):
                    with patch.object(main, 'read_occupancy', return_value=occ):
                        response = self.client.get(f'/customer/home?branch_id={BRANCH}', headers={'Authorization': 'Bearer fake'})
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['branch_name'], 'Sucursal Centro')
        self.assertEqual(body['occupancy'], 7)
        self.assertEqual(body['status'], 'ok')
        self.assertEqual(body['occupancy_level'], 'available')

    def test_customer_home_classifies_near_and_full(self):
        self.auth_header()
        connection = FakeConnection(results=[
            [{'id': BRANCH, 'name': 'Sucursal Centro', 'organization_id': ORG, 'max_capacity_people': 10, 'occupancy_near_pct': 80}],
            [],
        ])
        occ = OccupancyResponse(branch_id=BRANCH, occupancy=8, measured_at=datetime(2026, 11, 12, tzinfo=timezone.utc),
                                age_seconds=2, stale_after_seconds=20, status='ok')
        with self.use_connection(connection):
            with patch.object(main, 'InfluxSettings') as mock_settings:
                mock_settings.from_env.return_value = object()
                with patch.object(main, 'replace', side_effect=lambda s, **kw: s):
                    with patch.object(main, 'read_occupancy', return_value=occ):
                        response = self.client.get(f'/customer/home?branch_id={BRANCH}', headers={'Authorization': 'Bearer fake'})
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['occupancy_level'], 'near')

    def test_customer_branches_lists_branches_of_organization(self):
        self.auth_header()
        b1 = {'id': BRANCH, 'name': 'Sucursal Norte', 'address': 'Av. Principal 123',
              'business_category': 'Supermercado', 'max_capacity_people': 50}
        connection = FakeConnection(results=[
            {'id': ORG, 'is_active': True},  # check org
            {'total': 1},                    # count
            [b1],                            # rows
        ])
        with self.use_connection(connection):
            response = self.client.get('/customer/branches?page=1&page_size=5', headers={'Authorization': 'Bearer fake'})
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data['total'], 1)
        self.assertEqual(data['page'], 1)
        self.assertEqual(data['page_size'], 5)
        self.assertEqual(len(data['items']), 1)
        self.assertEqual(data['items'][0]['name'], 'Sucursal Norte')

    def test_customer_branches_rejects_staff_role(self):
        def current_user():
            return {'id': USER, 'role': 'employee', 'organization_id': ORG,
                    'branch_id': BRANCH, 'is_superuser': False}
        main.app.dependency_overrides[main.current_user] = current_user
        response = self.client.get('/customer/branches', headers={'Authorization': 'Bearer fake'})
        self.assertEqual(response.status_code, 403)

    def test_notice_product_filter_uses_id_not_a_name_search(self):
        self.auth_header()
        product_id = UUID(int=99)
        connection = FakeConnection(results=[
            [{'id': BRANCH, 'organization_id': ORG}], {'total': 0}, []])
        with self.use_connection(connection):
            response = self.client.get(f'/customer/branches/{BRANCH}/products?product_id={product_id}')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['items'], [])
        count_sql, args = next((sql, args) for sql, args in connection.executed if 'COUNT(*)' in sql)
        self.assertIn('p.id=%s', count_sql)
        self.assertEqual(args, (ORG, product_id))

    def test_customer_branches_rejects_inactive_organization(self):
        self.auth_header()
        connection = FakeConnection(results=[None])  # org not found or inactive
        with self.use_connection(connection):
            response = self.client.get('/customer/branches', headers={'Authorization': 'Bearer fake'})
        self.assertEqual(response.status_code, 403)

    def test_customer_categories_returns_list(self):
        self.auth_header()
        connection = FakeConnection(results=[
            [{'id': BRANCH, 'organization_id': ORG}],  # require_branch_actor
            [{'name': 'Bebidas'}, {'name': 'Lácteos'}],  # categories
        ])
        with self.use_connection(connection):
            response = self.client.get(f'/customer/branches/{BRANCH}/categories', headers={'Authorization': 'Bearer fake'})
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['categories'], ['Bebidas', 'Lácteos'])

    def test_customer_products_returns_catalog_with_availability(self):
        self.auth_header()
        p1 = {
            'id': UUID('11111111-1111-4111-8111-111111111111'),
            'name': 'Leche Entera 1L',
            'sku': 'LEC-001',
            'barcode': '7501234567890',
            'description': 'Leche pasteurizada',
            'sale_price': 28.50,
            'category_name': 'Lácteos',
            'shelf_id': UUID('22222222-2222-4222-8222-222222222222'),
            'shelf_name': 'Estante A1',
            'location_label': 'Pasillo 2',
            'has_guide': True,
            'roi_status': 'adequate',
        }
        connection = FakeConnection(results=[
            [{'id': BRANCH, 'organization_id': ORG}],  # require_branch_actor
            {'total': 1},                              # count
            [p1],                                      # rows
        ])
        with self.use_connection(connection):
            response = self.client.get(f'/customer/branches/{BRANCH}/products?q=Leche', headers={'Authorization': 'Bearer fake'})
        self.assertEqual(response.status_code, 200, response.text)
        data = response.json()
        self.assertEqual(data['total'], 1)
        item = data['items'][0]
        self.assertEqual(item['name'], 'Leche Entera 1L')
        self.assertEqual(item['sale_price'], 28.50)
        self.assertEqual(item['has_guide'], True)
        self.assertEqual(item['availability'], 'available')
        self.assertEqual(item['availability_label'], 'Disponible en repisa')


    def test_customer_products_uses_shelf_association_as_location(self):
        detergente = UUID('55555555-5555-4555-8555-555555555555')
        row = {
            'id': UUID('11111111-1111-4111-8111-111111111111'),
            'name': 'Detergente 1L', 'sku': 'DET-001', 'barcode': None, 'description': '',
            'sale_price': 20.0, 'category_name': 'Limpieza',
            'shelf_id': detergente, 'shelf_name': 'Detergente', 'location_label': 'Pasillo 3',
            'has_guide': False, 'roi_status': None,
        }
        self.auth_header()
        connection = FakeConnection(results=[
            [{'id': BRANCH, 'organization_id': ORG}], {'total': 1}, [row]])
        with self.use_connection(connection):
            response = self.client.get(f'/customer/branches/{BRANCH}/products',
                                       headers={'Authorization': 'Bearer fake'})
        self.assertEqual(response.status_code, 200, response.text)
        item = response.json()['items'][0]
        self.assertEqual(item['shelf_id'], str(detergente))
        self.assertEqual(item['shelf_name'], 'Detergente')
        self.assertTrue(any('sh_assoc' in query for query, _ in connection.executed),
                        'La ubicación debe considerar shelf_product, no solo guía/ROI')

    def test_customer_shelves_counts_associated_products_without_hardware(self):
        detergente = UUID('55555555-5555-4555-8555-555555555555')
        self.auth_header()
        connection = FakeConnection(results=[
            [{'id': BRANCH, 'organization_id': ORG}], {'total': 1},
            [{'id': detergente, 'name': 'Detergente', 'location_label': 'Pasillo 3'}],
            [{'shelf_id': detergente, 'c': 3}], [],
        ])
        with self.use_connection(connection):
            response = self.client.get(f'/customer/branches/{BRANCH}/shelves',
                                       headers={'Authorization': 'Bearer fake'})
        self.assertEqual(response.status_code, 200, response.text)
        item = response.json()['items'][0]
        self.assertEqual(item['product_count'], 3,
                         'Los productos asociados sin cámara/LED también cuentan')
        self.assertTrue(any('shelf_product sp' in query for query, _ in connection.executed))


if __name__ == '__main__':
    unittest.main()

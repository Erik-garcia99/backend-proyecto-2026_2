import unittest
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import devices

ORG, BRANCH, PRODUCT, SUPPLIER, OTHER_SUPPLIER, FOREIGN_PRODUCT, OTHER_PRODUCT = [UUID(int=n) for n in range(1, 8)]
STAMP = datetime(2026, 12, 7, 12, tzinfo=timezone.utc)


def result(row=None, rows=None):
    return SimpleNamespace(fetchone=lambda: row, fetchall=lambda: rows or [])


class ProductEditingTests(unittest.TestCase):
    def setUp(self):
        self.user = {'id': UUID(int=8), 'role': 'manager', 'organization_id': ORG, 'branch_id': BRANCH, 'is_superuser': False}
        self.row = {'id': PRODUCT, 'name': 'Leche', 'sku': 'SKU-1', 'sale_price': Decimal('12.3400'),
                    'is_active': True, 'updated_at': STAMP}
        self.suppliers = {SUPPLIER: True}
        self.links = {(SUPPLIER, PRODUCT): {'unit_cost': Decimal('5.25'), 'supplier_sku': 'PROV-1', 'is_preferred': True},
                      (SUPPLIER, OTHER_PRODUCT): {'unit_cost': Decimal('9')}}
        self.queries = []
        self.commits = 0
        self.rollbacks = 0
        self.duplicate = False

        @contextmanager
        def connect():
            yield self

        audit = patch.object(devices, 'record_change')
        self.audit = audit.start()
        self.addCleanup(audit.stop)
        app = FastAPI()
        app.include_router(devices.create_router(lambda: self.user, connect, SimpleNamespace()))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)
        self.url = f'/branches/{BRANCH}/products'

    def commit(self):
        self.commits += 1

    def rollback(self):
        self.rollbacks += 1

    def execute(self, sql, params=()):
        self.queries.append((sql, params))
        if 'SELECT b.id, b.organization_id' in sql:
            return result(row={'id': BRANCH, 'organization_id': ORG})
        if 'SELECT 1 FROM product' in sql:
            return result(row={'exists': True} if self.duplicate else None)
        if 'SELECT id, is_active FROM supplier' in sql:
            return result(row={'id': params[0], 'is_active': self.suppliers[params[0]]}
                          if params[0] in self.suppliers and params[1] == ORG else None)
        if 'SELECT s.id, s.name' in sql:
            return result(rows=[{'id': id, 'name': f'Proveedor {id.int}', 'is_active': self.suppliers[id]}
                                for id in self.suppliers if (id, params[0]) in self.links])
        if 'SELECT id, sku, name, sale_price' in sql:
            return result(row=dict(self.row) if params == (PRODUCT, ORG) else None)
        if 'INSERT INTO product' in sql:
            self.row = {**self.row, 'sku': params[1], 'name': params[2], 'sale_price': params[3]}
            return result(row=dict(self.row))
        if 'UPDATE product SET' in sql:
            fields = [item.strip().split('=')[0] for item in sql.split(' SET ')[1].split('updated_at=')[0].split(',') if item.strip()]
            self.row.update(dict(zip(fields, params)))
            self.row['updated_at'] += timedelta(microseconds=1)
            return result(row=dict(self.row))
        if 'DELETE FROM supplier_product' in sql:
            for key in list(self.links):
                if key[1] == params[0] and key[0] not in params[1]:
                    del self.links[key]
            return result()
        if 'INSERT INTO supplier_product' in sql:
            self.links.setdefault(tuple(params), {'unit_cost': None, 'supplier_sku': None, 'is_preferred': False})
            return result()
        self.fail(sql)

    def update(self, **changes):
        return self.client.patch(f'{self.url}/{PRODUCT}', json={'expected_updated_at': STAMP.isoformat(), **changes})

    def test_detail_has_price_and_providers_not_private_costs(self):
        response = self.client.get(f'{self.url}/{PRODUCT}')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        self.assertEqual(response.json()['sale_price'], 12.34)
        self.assertEqual(response.json()['suppliers'][0]['id'], str(SUPPLIER))
        self.assertNotIn('unit_cost', response.text)
        self.assertNotIn('cost_price', response.text)

    def test_create_requires_price_and_rejects_invalid_precision(self):
        for extra in ({}, {'sale_price': None}, {'sale_price': -1}, {'sale_price': 'NaN'},
                      {'sale_price': 'Infinity'}, {'sale_price': '1.12345'}, {'sale_price': '100000000'}):
            response = self.client.post(self.url, json={'name': 'Pan', 'sku': 'P', **extra})
            self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self.commits, 0)
        self.assertEqual(self.queries, [])

    def test_create_saves_price_and_optional_suppliers_atomically(self):
        response = self.client.post(self.url, json={
            'name': ' Pan ', 'sku': ' P ', 'sale_price': '19.9500', 'supplier_ids': [str(SUPPLIER)]})
        self.assertEqual(response.status_code, 201, response.text)
        self.assertEqual(response.json()['sale_price'], 19.95)
        self.assertEqual(self.row['sale_price'], Decimal('19.9500'))
        self.assertEqual(self.row['name'], 'Pan')
        self.assertEqual(self.commits, 1)
        self.assertEqual(self.audit.call_args.args[3], 'product.created')

    def test_edit_price_name_sku_and_keep_supplier_metadata(self):
        metadata = dict(self.links[(SUPPLIER, PRODUCT)])
        response = self.update(name='Leche entera', sku='SKU-2', sale_price='0', supplier_ids=[str(SUPPLIER)])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['sale_price'], 0)
        self.assertEqual(response.json()['name'], 'Leche entera')
        self.assertEqual(self.links[(SUPPLIER, PRODUCT)], metadata)
        self.assertEqual(self.audit.call_args.args[3], 'product.updated')
        self.assertEqual(self.commits, 1)

    def test_partial_edit_preserves_suppliers_and_unrelated_product_fields(self):
        response = self.update(sale_price='23.4567')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['sale_price'], 23.4567)
        self.assertTrue((SUPPLIER, PRODUCT) in self.links)
        update_sql = next(sql for sql, _ in self.queries if 'UPDATE product SET' in sql)
        for field in ('cost_price', 'tax_rate', 'category_id', 'description'):
            self.assertNotIn(field, update_sql)

    def test_replacing_links_changes_only_this_product(self):
        self.suppliers[OTHER_SUPPLIER] = True
        response = self.update(supplier_ids=[str(OTHER_SUPPLIER)])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertNotIn((SUPPLIER, PRODUCT), self.links)
        self.assertIn((SUPPLIER, OTHER_PRODUCT), self.links)
        self.assertIn((OTHER_SUPPLIER, PRODUCT), self.links)

    def test_empty_list_explicitly_removes_associations(self):
        response = self.update(supplier_ids=[])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['suppliers'], [])
        self.assertIn((SUPPLIER, OTHER_PRODUCT), self.links)

    def test_foreign_inactive_duplicate_supplier_cannot_be_assigned(self):
        self.suppliers[OTHER_SUPPLIER] = False
        for ids, status in (([str(UUID(int=99))], 404), ([str(OTHER_SUPPLIER)], 404),
                            ([str(SUPPLIER), str(SUPPLIER)], 422)):
            response = self.update(supplier_ids=ids)
            self.assertEqual(response.status_code, status, response.text)
        self.assertEqual(self.commits, 0)
        self.audit.assert_not_called()

    def test_product_cannot_have_two_suppliers(self):
        self.suppliers[OTHER_SUPPLIER] = True
        response = self.update(supplier_ids=[str(SUPPLIER), str(OTHER_SUPPLIER)])
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(self.commits, 0)
        self.audit.assert_not_called()

    def test_retained_inactive_supplier_is_not_silently_removed_or_blocking(self):
        self.suppliers[SUPPLIER] = False
        response = self.update(sale_price='20', supplier_ids=[str(SUPPLIER)])
        self.assertEqual(response.status_code, 200, response.text)
        self.assertFalse(response.json()['suppliers'][0]['active'])

    def test_conflicts_missing_product_and_null_fields(self):
        self.duplicate = True
        self.assertEqual(self.update(sku='other').status_code, 409)
        self.assertEqual(self.update(name=None).status_code, 422)
        self.assertEqual(self.update(supplier_ids=None).status_code, 422)
        self.assertEqual(self.update().status_code, 422)
        self.assertEqual(self.update(expected_updated_at=(STAMP - timedelta(seconds=1)).isoformat(), name='Otra').status_code, 409)
        self.assertEqual(self.client.get(f'{self.url}/{FOREIGN_PRODUCT}').status_code, 404)
        self.assertEqual(self.commits, 0)

    def test_edit_twice_with_old_timestamp_conflicts(self):
        self.assertEqual(self.update(name='Primero').status_code, 200)
        self.assertEqual(self.update(name='Segundo').status_code, 409)
        self.assertEqual(self.row['name'], 'Primero')

    def test_permissions_and_organization_isolation(self):
        for role in ('employee', 'staff', 'customer'):
            self.user['role'] = role
            self.assertEqual(self.client.get(f'{self.url}/{PRODUCT}').status_code, 403)
            self.assertEqual(self.update(name='Otra').status_code, 403)
        self.user.update(role='manager', organization_id=UUID(int=99))
        self.assertEqual(self.client.get(f'{self.url}/{PRODUCT}').status_code, 403)
        self.assertEqual(self.commits, 0)


if __name__ == '__main__':
    unittest.main()

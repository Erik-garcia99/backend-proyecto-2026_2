"""E5 — ficha agregada del mapa publicado, con BD falsa (no certifica SQL real)."""
import copy
import unittest
from datetime import datetime, timedelta, timezone
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.map_sheets import create_router

ORG = UUID('11111111-1111-4111-8111-111111111111')
BRANCH = UUID('22222222-2222-4222-8222-222222222222')
USER = UUID('44444444-4444-4444-8444-444444444444')
ELEMENT = UUID('55555555-5555-4555-8555-555555555555')
SHELF = UUID('66666666-6666-4666-8666-666666666666')
PRODUCT = UUID('77777777-7777-4777-8777-777777777777')
PRODUCT_B = UUID('88888888-8888-4888-8888-888888888888')
ROI = UUID('99999999-9999-4999-8999-999999999999')
LIGHT = UUID('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa')
NODE = UUID('bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb')
PATH = f'/branches/{BRANCH}/map/sheets'


class Result:
    def __init__(self, rows):
        self.rows = rows

    def fetchone(self):
        return copy.deepcopy(self.rows[0]) if self.rows else None

    def fetchall(self):
        return copy.deepcopy(self.rows)


class Database:
    def __init__(self):
        self.links = []
        self.products = []
        self.rois = []
        self.lights = []

    def connect(self):
        return self

    def __enter__(self):
        return self

    def __exit__(self, *_):
        return False

    def commit(self):
        pass

    def execute(self, sql, args=()):
        query = ' '.join(sql.lower().split())
        if 'from branch b' in query:
            return Result([{'id': BRANCH, 'organization_id': ORG}])
        if query.startswith('select l.element_id, l.shelf_id'):
            return Result(self.links)
        if query.startswith('select sp.shelf_id, p.id as product_id'):
            return Result(self.products)
        if query.startswith('select r.shelf_id, r.product_id, r.id as roi_id'):
            return Result(self.rois)
        if query.startswith('select gp.shelf_id, gp.id as light_id'):
            return Result(self.lights)
        raise AssertionError(f'Consulta inesperada: {query}')


def link(**changes):
    return {'element_id': ELEMENT, 'shelf_id': SHELF, 'shelf_name': 'Estante A',
            'location_label': 'Pasillo 1', 'camera_node_id': None, 'camera_name': None, **changes}


def roi_now(**changes):
    return {'shelf_id': SHELF, 'product_id': PRODUCT, 'roi_id': ROI,
            'roi_name': 'Zona alta', 'status': 'adequate', 'occupancy_pct': 72,
            'last_reading_at': datetime.now(timezone.utc),
            'calibration_status': 'calibrated', 'camera_node_id': NODE,
            'config_version': 3, 'calibration_version': 2, **changes}


class MapSheetTests(unittest.TestCase):
    def setUp(self):
        self.db = Database()
        self.db.links = [link()]
        self.db.products = [
            {'shelf_id': SHELF, 'product_id': PRODUCT, 'name': 'Leche', 'sku': 'L1', 'source': 'associated'},
            {'shelf_id': SHELF, 'product_id': PRODUCT, 'name': 'Leche', 'sku': 'L1', 'source': 'camera'},
            {'shelf_id': SHELF, 'product_id': PRODUCT, 'name': 'Leche', 'sku': 'L1', 'source': 'guide'},
            {'shelf_id': SHELF, 'product_id': PRODUCT_B, 'name': 'Pan', 'sku': 'P1', 'source': 'associated'},
        ]
        self.db.rois = [roi_now()]
        self.db.lights = [{'shelf_id': SHELF, 'light_id': LIGHT, 'name': 'Canal 1',
                           'led_index': 0, 'node_id': NODE, 'node_name': 'Nodo guía',
                           'product_id': PRODUCT}]
        self.user = {'id': USER, 'organization_id': ORG, 'branch_id': BRANCH,
                     'role': 'manager', 'is_superuser': False}
        app = FastAPI()
        app.include_router(create_router(lambda: self.user, self.db.connect))
        self.client = TestClient(app)

    def get(self, user=None, **params):
        return self.client.get(PATH, params=params)

    def test_staff_gets_deduplicated_products_with_provenance_and_diagnostics(self):
        result = self.get()
        self.assertEqual(result.status_code, 200)
        data = result.json()
        self.assertEqual(data['total'], 1)
        item = data['items'][0]
        self.assertEqual(item['shelf_name'], 'Estante A')
        leche = next(product for product in item['products'] if product['name'] == 'Leche')
        self.assertEqual(leche['sources'], ['associated', 'camera', 'guide'])
        self.assertEqual(leche['occupancy_pct'], 72)
        self.assertEqual(leche['availability'], 'available')
        self.assertTrue(leche['has_guide'])
        pan = next(product for product in item['products'] if product['name'] == 'Pan')
        self.assertIsNone(pan['occupancy_pct'])
        self.assertFalse(pan['has_guide'])
        self.assertEqual(item['camera_note'], 'Con monitoreo por cámara')
        self.assertEqual(item['guide_note'], 'Con guía LED')
        self.assertEqual(item['camera']['name'], None)
        self.assertEqual(len(item['guide_channels']), 1)
        self.assertEqual(item['guide_channels'][0]['channel'], 0)
        self.assertEqual(result.headers['cache-control'], 'no-store')

    def test_customer_never_receives_camera_or_channel_diagnostics(self):
        self.user = {**self.user, 'role': 'customer'}
        item = self.get().json()['items'][0]
        self.assertIsNone(item['camera'])
        self.assertEqual(item['guide_channels'], [])
        self.assertEqual(item['camera_note'], 'Con monitoreo por cámara')
        self.assertEqual(item['products'][0]['availability_label'], 'Disponible en repisa')

    def test_missing_camera_and_led_use_explicit_notes_and_never_zero_pct(self):
        self.db.links = [link(camera_node_id=None)]
        self.db.rois = []
        self.db.lights = []
        item = self.get().json()['items'][0]
        self.assertEqual(item['camera_note'], 'Sin monitoreo por cámara')
        self.assertEqual(item['guide_note'], 'Sin guía LED')
        self.assertTrue(all(product['occupancy_pct'] is None for product in item['products']))
        self.assertTrue(all(product['availability'] == 'no_data' for product in item['products']))
        self.assertEqual(item['products'][0]['quality'], 'no_camera')

    def test_stale_and_uncalibrated_readings_are_not_agotado(self):
        self.db.rois = [roi_now(last_reading_at=datetime.now(timezone.utc) - timedelta(seconds=90))]
        item = self.get().json()['items'][0]
        leche = next(product for product in item['products'] if product['name'] == 'Leche')
        self.assertEqual(leche['quality'], 'stale')
        self.assertIsNone(leche['occupancy_pct'])
        self.assertEqual(leche['availability'], 'no_data')
        self.db.rois = [roi_now(calibration_status='uncalibrated')]
        leche = self.get().json()['items'][0]['products'][0]
        self.assertEqual(leche['quality'], 'not_calibrated')
        self.assertIsNone(leche['occupancy_pct'])

    def test_multiple_zones_are_shown_separately_without_averaging(self):
        self.db.rois = [roi_now(), roi_now(roi_id=UUID('cccccccc-cccc-4ccc-8ccc-cccccccccccc'),
                                          roi_name='Zona baja', occupancy_pct=10, status='low')]
        zones = [product['zone'] for product in self.get().json()['items'][0]['products']
                 if product['name'] == 'Leche']
        self.assertEqual(zones, ['Zona alta', 'Zona baja'])

    def test_empty_published_map_and_search_pagination(self):
        self.db.links = []
        self.assertEqual(self.get().json()['total'], 0)
        self.db.links = [link(), link(element_id=UUID('dddddddd-dddd-4ddd-8ddd-dddddddddddd'),
                                      shelf_id=UUID('eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee'),
                                      shelf_name='Estante B', camera_node_id=None)]
        self.assertEqual(self.get().json()['total'], 2)
        self.assertEqual(self.get(shelf_id=str(SHELF)).json()['total'], 1)
        found = self.get(q='estante b').json()
        self.assertEqual(found['total'], 1)
        self.assertEqual(found['items'][0]['shelf_name'], 'Estante B')
        first = self.get(page_size=1).json()
        self.assertEqual(first['total_pages'], 2)
        self.assertEqual(len(first['items']), 1)

    def test_roles_and_scope(self):
        self.user = {**self.user, 'role': 'rh'}
        self.assertEqual(self.get().status_code, 200)  # RRHH consulta, aunque no edita
        self.user = {**self.user, 'role': 'employee', 'branch_id': UUID('ffffffff-ffff-4fff-8fff-ffffffffffff')}
        self.assertEqual(self.get().status_code, 403)
        self.user = {**self.user, 'role': 'outsider'}
        self.assertEqual(self.get().status_code, 403)


if __name__ == '__main__':
    unittest.main()

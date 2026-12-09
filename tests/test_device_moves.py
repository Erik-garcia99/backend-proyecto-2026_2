"""Pruebas transaccionales simuladas; no requieren PostgreSQL ni Docker."""
import copy
import unittest
from contextlib import contextmanager
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient
from psycopg.errors import UniqueViolation

from app import device_moves, devices

BRANCH, OTHER, NODE, SOURCE, TARGET, LIGHT, PRODUCT = [
    UUID(f'{number:08d}-1111-4111-8111-111111111111') for number in range(1, 8)]


class Connection:
    def __init__(self, kind='shelf_cam'):
        self.node_type = kind
        self.shelves = {
            SOURCE: {'id': SOURCE, 'name': 'Origen', 'branch_id': BRANCH,
                     'camera_node_id': NODE if kind == 'shelf_cam' else None,
                     'roi_version': 5, 'roi_applied_version': 5},
            TARGET: {'id': TARGET, 'name': 'Destino', 'branch_id': BRANCH,
                     'camera_node_id': None, 'roi_version': 3, 'roi_applied_version': 3},
        }
        self.light = {'id': LIGHT, 'node_id': NODE, 'shelf_id': SOURCE, 'led_index': 4}
        self.products = [PRODUCT]
        self.has_products = True
        self.open_session = self.pending_operation = self.active_guide = False
        self.fail_target = False
        self.fail_light = False
        self.commands = []
        self.commits = self.rollbacks = 0
        self.before = self.snapshot()

    def snapshot(self):
        return copy.deepcopy((self.shelves, self.light, self.products))

    def rollback(self):
        self.shelves, self.light, self.products = copy.deepcopy(self.before)
        self.rollbacks += 1

    def commit(self):
        self.before = self.snapshot()
        self.commits += 1

    def execute(self, query, params=()):
        sql = ' '.join(query.split())
        self.commands.append((sql, params))
        row, rows = None, []
        if 'FROM branch b' in sql:
            row = {'id': BRANCH, 'organization_id': OTHER} if params[0] == BRANCH else None
        elif 'FROM esp32_node n' in sql:
            if params[:2] == (NODE, BRANCH) and (len(params) < 3 or params[2] == self.node_type):
                row = {'id': NODE, 'node_type': self.node_type}
        elif sql.startswith('SELECT * FROM shelf'):
            rows = [copy.deepcopy(self.shelves[value]) for value in sorted(params[1])
                    if value in self.shelves and self.shelves[value]['branch_id'] == params[0]]
        elif 'FROM shelf_product sp' in sql:
            rows = [{'name': 'Producto', 'sku': 'P'}] if self.has_products else []
        elif 'FROM roi_calibration_session' in sql:
            row = {'id': 'session'} if self.open_session else None
        elif 'FROM calibration_operation op' in sql:
            row = {'id': 'operation'} if self.pending_operation else None
        elif sql.startswith('SELECT * FROM led_guide_point'):
            row = copy.deepcopy(self.light) if params == (LIGHT, NODE) else None
        elif 'FROM led_guide_request' in sql:
            row = {'active': True} if self.active_guide else None
        elif sql.startswith('SELECT product_id FROM guide_product_light'):
            rows = [{'product_id': value} for value in self.products]
        elif sql.startswith('DELETE FROM guide_product_light'):
            self.products.clear()
        elif sql.startswith('DELETE FROM led_guide_point'):
            self.light = None
        elif sql.startswith('UPDATE led_guide_point'):
            if self.fail_light:
                raise UniqueViolation('simulated legacy uniqueness')
            self.light['shelf_id'] = params[0]
        elif sql.startswith('UPDATE shelf SET camera_node_id=NULL'):
            self.shelves[params[0]]['camera_node_id'] = None
            self.shelves[params[0]]['roi_version'] += 1
            self.shelves[params[0]]['roi_applied_version'] = 0
        elif sql.startswith('UPDATE shelf SET camera_node_id=%s'):
            if self.fail_target:
                raise RuntimeError('simulated SQL failure')
            self.shelves[params[2]]['camera_node_id'] = params[0]
            self.shelves[params[2]]['roi_version'] = max(self.shelves[params[2]]['roi_version'], params[1]) + 1
            self.shelves[params[2]]['roi_applied_version'] = 0
            row = copy.deepcopy(self.shelves[params[2]])
        elif not sql.startswith('UPDATE roi SET'):
            raise AssertionError(f'SQL inesperado: {sql}')
        return SimpleNamespace(fetchone=lambda: row, fetchall=lambda: rows)


class MoveTests(unittest.TestCase):
    def setUp(self):
        self.connection = Connection()
        self.user = {'id': OTHER, 'role': 'owner', 'organization_id': OTHER, 'branch_id': BRANCH,
                     'is_superuser': False}

        @contextmanager
        def connect():
            # Guardar aquí permite que cada prueba configure su estado inicial.
            self.connection.before = self.connection.snapshot()
            try:
                yield self.connection
            except BaseException:
                self.connection.rollback()
                raise

        app = FastAPI()
        app.include_router(device_moves.create_router(lambda: self.user, connect))
        self.client = TestClient(app, raise_server_exceptions=False)
        self.audit_patch = patch.object(device_moves, 'record_change')
        self.audit = self.audit_patch.start()
        self.addCleanup(self.audit_patch.stop)
        self.addCleanup(self.client.close)

    def move(self, kind='camera', **changes):
        payload = {'source_shelf_id': str(SOURCE), 'shelf_id': str(TARGET)}
        if kind == 'light':
            payload['expected_product_ids'] = [str(PRODUCT)]
        payload.update(changes)
        path = 'shelf/move' if kind == 'camera' else f'lights/{LIGHT}/move'
        return self.client.post(f'/branches/{BRANCH}/devices/{NODE}/{path}', json=payload)

    def assert_no_writes(self):
        self.assertFalse(any(sql.startswith(('UPDATE', 'DELETE', 'INSERT'))
                             for sql, _ in self.connection.commands))
        self.assertEqual(self.connection.commits, 0)

    def test_camera_moves_atomically_and_invalidates_both_shelves(self):
        response = self.move()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()['moved'])
        self.assertIsNone(self.connection.shelves[SOURCE]['camera_node_id'])
        self.assertEqual(self.connection.shelves[TARGET]['camera_node_id'], NODE)
        self.assertEqual(self.connection.shelves[SOURCE]['roi_version'], 6)
        self.assertEqual(self.connection.shelves[TARGET]['roi_version'], 6)
        self.assertEqual(self.connection.shelves[TARGET]['roi_applied_version'], 0)
        self.assertEqual(self.connection.products, [PRODUCT])
        self.assertTrue(any("calibration_status='needs_recalibration'" in sql
                            for sql, _ in self.connection.commands))
        self.assertFalse(any(sql.startswith('DELETE') for sql, _ in self.connection.commands))
        self.assertEqual(self.connection.commits, 1)
        self.assertEqual(self.audit.call_args.args[3], 'camera.moved')

    def test_same_request_reconciles_camera_without_bumping_versions_again(self):
        self.assertEqual(self.move().status_code, 200)
        versions = [shelf['roi_version'] for shelf in self.connection.shelves.values()]
        self.assertFalse(self.move().json()['moved'])
        self.assertEqual(versions, [shelf['roi_version'] for shelf in self.connection.shelves.values()])
        self.assertEqual(self.connection.commits, 1)

    def test_other_camera_at_destination_is_never_replaced(self):
        self.connection.shelves[TARGET]['camera_node_id'] = OTHER
        self.assertEqual(self.move().status_code, 409)
        self.assert_no_writes()

    def test_stale_source_and_wrong_branch_are_rejected(self):
        self.connection.shelves[SOURCE]['camera_node_id'] = OTHER
        self.assertEqual(self.move().status_code, 409)
        self.assert_no_writes()
        self.connection.shelves[TARGET]['branch_id'] = OTHER
        self.assertEqual(self.move().status_code, 404)
        self.assert_no_writes()

    def test_camera_requires_products_and_closed_preparations(self):
        for flag in ('has_products', 'open_session', 'pending_operation'):
            with self.subTest(flag=flag):
                self.connection = Connection()
                setattr(self.connection, flag, flag != 'has_products')
                self.assertEqual(self.move().status_code, 409)
                self.assert_no_writes()

    def test_camera_failure_after_detach_rolls_back_source(self):
        self.connection.fail_target = True
        self.assertEqual(self.move().status_code, 500)
        self.assertEqual(self.connection.shelves[SOURCE]['camera_node_id'], NODE)
        self.assertIsNone(self.connection.shelves[TARGET]['camera_node_id'])
        self.assertEqual(self.connection.commits, 0)
        self.assertEqual(self.connection.rollbacks, 1)

    def test_missing_target_same_target_invalid_payload_and_wrong_type(self):
        for payload, expected in [
            ({'shelf_id': str(SOURCE)}, 422),
            ({'shelf_id': str(PRODUCT)}, 404),
            ({'shelf_id': 'not-a-uuid'}, 422),
            ({'unexpected': True}, 422),
        ]:
            with self.subTest(payload=payload):
                self.connection = Connection()
                self.assertEqual(self.move(**payload).status_code, expected)
                self.assert_no_writes()
        self.connection = Connection('guide')
        self.assertEqual(self.move().status_code, 404)

    def test_permissions_do_not_expand_to_staff_or_customers(self):
        for role in ('employee', 'customer'):
            with self.subTest(role=role):
                self.user['role'] = role
                self.assertEqual(self.move().status_code, 403)
                self.assert_no_writes()

    def test_light_preserves_node_channel_name_and_products_in_their_shelves(self):
        self.connection = Connection('guide')
        response = self.move('light')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(self.connection.light['node_id'], NODE)
        self.assertEqual(self.connection.light['led_index'], 4)
        self.assertEqual(self.connection.light['shelf_id'], TARGET)
        self.assertEqual(self.connection.products, [])
        self.assertFalse(any('DELETE FROM product ' in sql or 'DELETE FROM shelf_product' in sql
                             for sql, _ in self.connection.commands))
        self.assertEqual(self.audit.call_args.kwargs['before']['productIds'], [str(PRODUCT)])

    def test_light_empty_association_requires_empty_confirmation(self):
        self.connection = Connection('guide')
        self.connection.products = []
        self.assertEqual(self.move('light', expected_product_ids=[]).status_code, 200)

    def test_light_active_pending_or_closing_is_not_moved(self):
        self.connection = Connection('guide')
        self.connection.active_guide = True
        self.assertEqual(self.move('light').status_code, 409)
        self.assert_no_writes()
        self.assertTrue(any("status IN ('pending','active') OR closing" in sql
                            for sql, _ in self.connection.commands))

    def test_light_confirmation_must_match_all_current_associations(self):
        self.connection = Connection('guide')
        self.connection.products.append(OTHER)
        self.assertEqual(self.move('light').status_code, 409)
        self.assert_no_writes()
        response = self.move('light', expected_product_ids=[str(PRODUCT), str(OTHER)])
        self.assertEqual(response.status_code, 200)

    def test_light_replay_does_not_remove_products_assigned_after_the_move(self):
        self.connection = Connection('guide')
        self.assertEqual(self.move('light').status_code, 200)
        self.connection.products = [OTHER]
        self.assertFalse(self.move('light').json()['moved'])
        self.assertEqual(self.connection.products, [OTHER])
        self.assertEqual(self.connection.commits, 1)

    def test_light_stale_source_and_unauthorized_branch(self):
        self.connection = Connection('guide')
        self.connection.light['shelf_id'] = OTHER
        self.assertEqual(self.move('light').status_code, 409)
        self.assert_no_writes()
        self.user['role'] = 'manager'
        self.user['branch_id'] = OTHER
        self.assertEqual(self.move('light').status_code, 403)

    def test_light_failure_restores_product_links_and_source(self):
        self.connection = Connection('guide')
        self.connection.fail_light = True
        self.assertEqual(self.move('light').status_code, 409)
        self.assertEqual(self.connection.products, [PRODUCT])
        self.assertEqual(self.connection.light['shelf_id'], SOURCE)
        self.assertEqual(self.connection.commits, 0)

    def test_unlink_light_frees_channel_and_keeps_the_shelf(self):
        self.connection = Connection('guide')
        response = self.client.delete(f'/branches/{BRANCH}/devices/{NODE}/lights/{LIGHT}')
        self.assertEqual(response.status_code, 200, response.text)
        self.assertTrue(response.json()['deleted'])
        self.assertIsNone(self.connection.light)
        self.assertEqual(self.connection.products, [])
        self.assertEqual(self.connection.commits, 1)
        self.assertEqual(self.audit.call_args.args[3], 'light.unlinked')
        self.assertFalse(any('DELETE FROM shelf ' in sql or 'DELETE FROM product ' in sql
                             for sql, _ in self.connection.commands))

    def test_unlink_light_is_blocked_while_its_guide_is_active(self):
        self.connection = Connection('guide')
        self.connection.active_guide = True
        response = self.client.delete(f'/branches/{BRANCH}/devices/{NODE}/lights/{LIGHT}')
        self.assertEqual(response.status_code, 409)
        self.assertIsNotNone(self.connection.light)
        self.assert_no_writes()

    def test_unlink_light_requires_admin(self):
        self.connection = Connection('guide')
        self.user['role'] = 'employee'
        response = self.client.delete(f'/branches/{BRANCH}/devices/{NODE}/lights/{LIGHT}')
        self.assertEqual(response.status_code, 403)
        self.assert_no_writes()

    def test_old_edit_endpoint_cannot_bypass_move_confirmation(self):
        self.connection = Connection('guide')
        @contextmanager
        def connect():
            yield self.connection
        app = FastAPI()
        app.include_router(devices.create_router(lambda: self.user, connect, None))
        with TestClient(app) as client:
            response = client.patch(f'/branches/{BRANCH}/devices/{NODE}/lights/{LIGHT}',
                                    json={'name': 'Luz nueva', 'shelf_id': str(TARGET), 'channel': 4})
        self.assertEqual(response.status_code, 409)
        self.assert_no_writes()

    def test_both_shelves_are_locked_in_deterministic_order(self):
        self.move()
        self.assertTrue(any('ORDER BY id FOR UPDATE' in sql
                            for sql, _ in self.connection.commands))

    def test_existing_devices_router_includes_the_move_endpoints(self):
        app = FastAPI()
        app.include_router(devices.create_router(lambda: {}, lambda: None, None))
        paths = app.openapi()['paths']
        self.assertIn('/branches/{branch_id}/devices/{device_id}/shelf/move', paths)
        self.assertIn('/branches/{branch_id}/devices/{device_id}/lights/{light_id}/move', paths)
        self.assertIn('/branches/{branch_id}/devices/{device_id}/lights/{light_id}', paths)

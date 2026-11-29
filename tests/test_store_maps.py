"""Contrato del borrador con BD falsa; no sustituye pruebas SQL en PostgreSQL."""
import copy
import math
import unittest
from datetime import datetime, timezone
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.store_maps import MapDocument, create_router

ORG = UUID('11111111-1111-4111-8111-111111111111')
BRANCH = UUID('22222222-2222-4222-8222-222222222222')
OTHER = UUID('33333333-3333-4333-8333-333333333333')
USER = UUID('44444444-4444-4444-8444-444444444444')
ELEMENT = '55555555-5555-4555-8555-555555555555'
SHELF = '66666666-6666-4666-8666-666666666666'
PATH = f'/branches/{BRANCH}/map/draft'
PUBLIC_PATH = f'/branches/{BRANCH}/map'


def document(**changes):
    return {'schema_version': 1, 'width': 100, 'height': 100, 'elements': [], **changes}


class Result:
    def __init__(self, row=None):
        self.row = row

    def fetchone(self):
        return copy.deepcopy(self.row)

    def fetchall(self):
        return copy.deepcopy(self.row or [])


class Database:
    def __init__(self):
        self.row = None
        self.branch_active = True
        self.queries = []
        self.logs = []
        self.commits = 0
        self.opens = 0
        self.links = {'draft': [], 'published': []}
        self.shelves = {SHELF: {'id': SHELF, 'branch_id': BRANCH, 'is_active': True, 'name': 'Estante A'}}

    def connect(self):
        self.opens += 1
        return self

    def __enter__(self):
        self.snapshot = copy.deepcopy((self.row, self.logs, self.links))
        return self

    def __exit__(self, typ, value, traceback):
        if typ:
            self.row, self.logs, self.links = self.snapshot

    def commit(self):
        self.commits += 1

    def execute(self, sql, args=()):
        query = ' '.join(sql.lower().split())
        self.queries.append(query)
        if 'from branch b' in query:
            return Result({'id': BRANCH, 'organization_id': ORG}) if self.branch_active else Result()
        if query.startswith('insert into store_map('):
            if self.row is None:
                self.row = {'draft_document': None, 'draft_version': 0,
                            'draft_updated_by': None, 'draft_updated_at': None,
                            'published_document': None, 'published_version': 0,
                            'published_draft_version': None, 'published_by': None, 'published_at': None}
            return Result()
        if query.startswith('select draft_document'):
            return Result(self.row)
        if 'from store_map_link l join shelf s' in query:
            return Result([{**link, 'shelf_name': self.shelves[str(link['shelf_id'])]['name'],
                            'shelf_active': self.shelves[str(link['shelf_id'])]['is_active'],
                            'shelf_branch_id': self.shelves[str(link['shelf_id'])]['branch_id']}
                           for link in self.links[args[1]]])
        if query.startswith('select id,branch_id,is_active from shelf'):
            return Result([self.shelves[str(shelf_id)] for shelf_id in args[0] if str(shelf_id) in self.shelves])
        if query.startswith('delete from store_map_link'):
            self.links[args[1]] = []
            return Result()
        if query.startswith('insert into store_map_link'):
            self.links[args[1]].extend({'element_id': str(element_id), 'shelf_id': str(shelf_id)}
                                       for element_id, shelf_id in zip(args[2], args[3]))
            return Result()
        if query.startswith('update store_map set published_document'):
            self.row.update(published_document=copy.deepcopy(self.row['draft_document']),
                            published_version=self.row['published_version'] + 1,
                            published_draft_version=self.row['draft_version'],
                            published_by=args[0], published_at=datetime.now(timezone.utc))
            return Result(self.row)
        if query.startswith('update store_map'):
            self.row.update(draft_document=args[0].obj,
                            draft_version=self.row['draft_version'] + 1,
                            draft_updated_by=args[1],
                            draft_updated_at=datetime.now(timezone.utc))
            return Result(self.row)
        if query.startswith('insert into system_log'):
            self.logs.append(args)
            return Result()
        raise AssertionError(f'Consulta inesperada: {query}')


class MapDraftTests(unittest.TestCase):
    def setUp(self):
        self.db = Database()
        self.user = {'id': USER, 'organization_id': ORG, 'branch_id': BRANCH,
                     'role': 'manager', 'is_superuser': False}
        app = FastAPI()
        app.include_router(create_router(lambda: self.user, self.db.connect))
        self.client = TestClient(app)

    def save(self, base=0, value=None):
        return self.client.put(PATH, json={'base_version': base, 'document': value or document()})

    def linked_save(self, base=0, links=None, value=None):
        element = {'id': ELEMENT, 'kind': 'rectangle', 'x': 20, 'y': 20, 'width': 20, 'height': 10}
        return self.client.put(PATH, json={'base_version': base, 'document': value or document(elements=[element]),
                                          'links': links if links is not None else [{'element_id': ELEMENT, 'shelf_id': SHELF}]})

    def publish(self, draft=1, published=0):
        return self.client.post(PUBLIC_PATH + '/publish', json={
            'base_version': draft, 'base_published_version': published})

    def test_no_map_returns_empty_revision_without_creating_row(self):
        response = self.client.get(PATH)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['version'], 0)
        self.assertIsNone(response.json()['document'])
        self.assertIsNone(self.db.row)
        self.assertEqual(response.headers['cache-control'], 'no-store')
        self.assertEqual(self.db.commits, 0)

    def test_save_then_reopen_and_audit_without_touching_legacy_or_hardware(self):
        response = self.save()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.json()['version'], 1)
        self.assertEqual(response.json()['document'], document())
        self.assertEqual(self.client.get(PATH).json(), response.json())
        self.assertEqual(self.db.logs[0][3], 'map.draft_saved')
        self.assertEqual(self.db.commits, 1)
        self.assertTrue(any('for update' in sql for sql in self.db.queries))
        self.assertFalse(any('width_cm=' in sql or 'update shelf' in sql
                             or 'esp32' in sql for sql in self.db.queries))

    def test_editor_roles_and_superuser(self):
        for role in ('owner', 'manager', 'gerencia', 'sudo'):
            with self.subTest(role=role):
                self.user['role'] = role
                self.assertEqual(self.client.get(PATH).status_code, 200)
                current = self.db.row['draft_version'] if self.db.row else 0
                self.assertEqual(self.save(current).status_code, 200)
        self.user.update(role='employee', is_superuser=True, organization_id=OTHER, branch_id=None)
        self.assertEqual(self.client.get(PATH).status_code, 200)

    def test_rh_staff_customer_and_unknown_cannot_read_or_write_private_draft(self):
        for role in ('rh', 'employee', 'staff', 'customer', 'unknown'):
            with self.subTest(role=role):
                self.user['role'] = role
                self.assertEqual(self.client.get(PATH).status_code, 403)
                self.assertEqual(self.save().status_code, 403)
        self.assertEqual(self.db.opens, 0)

    def test_cross_branch_or_organization_forbidden(self):
        for updates in ({'branch_id': OTHER}, {'organization_id': OTHER},
                        {'role': 'owner', 'organization_id': OTHER}):
            with self.subTest(updates=updates):
                original = self.user.copy()
                self.user.update(updates)
                self.assertEqual(self.client.get(PATH).status_code, 403)
                self.assertEqual(self.save().status_code, 403)
                self.user = original
        self.assertIsNone(self.db.row)

    def test_owner_and_gerencia_keep_organization_wide_access(self):
        for role in ('owner', 'gerencia'):
            self.user.update(role=role, branch_id=OTHER)
            self.assertEqual(self.client.get(PATH).status_code, 200)

    def test_inactive_branch_returns_404(self):
        self.db.branch_active = False
        self.assertEqual(self.client.get(PATH).status_code, 404)
        self.assertEqual(self.save().status_code, 404)
        self.assertIsNone(self.db.row)

    def test_two_sessions_cannot_overwrite_and_identical_current_save_is_noop(self):
        self.assertEqual(self.save().status_code, 200)
        self.assertEqual(self.save(0, document(width=120)).status_code, 409)
        self.assertEqual(self.db.row['draft_document']['width'], 100)
        self.assertEqual(self.save(1).json()['version'], 1)
        self.assertEqual(len(self.db.logs), 1)
        self.assertEqual(self.save(1, document(width=120)).json()['version'], 2)
        self.assertEqual(len(self.db.logs), 2)

    def test_invalid_requests_have_no_writes(self):
        element = {'id': ELEMENT, 'kind': 'rectangle', 'x': 0, 'y': 0,
                   'width': 10, 'height': 10}
        cases = [
            {'base_version': -1, 'document': document()},
            {'base_version': True, 'document': document()},
            {'base_version': 0, 'document': document(width='100')},
            {'base_version': 0, 'document': document(width=True)},
            {'base_version': 0, 'document': document(height=0)},
            {'base_version': 0, 'document': document(width=10001)},
            {'base_version': 0, 'document': document(elements=[element, element])},
            {'base_version': 0, 'document': document(elements=[{**element, 'x': 95}])},
            {'base_version': 0, 'document': document(elements=[{**element, 'rotation': 45}])},
            {'base_version': 0, 'document': document(elements=[{**element, 'shelf_id': str(OTHER)}])},
            {'base_version': 0, 'document': document(elements=[{**element, 'label': 'x' * 81}])},
            {'base_version': 0, 'document': document(elements=[element] * 201)},
        ]
        for body in cases:
            with self.subTest(body=str(body)[:150]):
                self.assertEqual(self.client.put(PATH, json=body).status_code, 422)
        self.assertEqual(self.db.opens, 0)

    def test_valid_rotated_geometry_and_all_kinds(self):
        for kind in ('rectangle', 'ellipse', 'hexagon', 'wall', 'door', 'double_door', 'window'):
            value = document(elements=[{'id': ELEMENT, 'kind': kind, 'x': 25,
                                       'y': 25, 'width': 10, 'height': 20, 'rotation': 45}])
            base = self.db.row['draft_version'] if self.db.row else 0
            self.assertEqual(self.save(base, value).status_code, 200)
        for value in (float('inf'), float('nan'), float('-inf')):
            with self.assertRaises(ValidationError):
                MapDocument.model_validate(document(width=value))

    def test_rotated_contour_can_touch_each_edge_and_reopen(self):
        for width, height in ((30, 8), (8, 30)):
            for rotation in (45, 90, 270):
                angle = math.radians(rotation)
                hw = (abs(math.cos(angle)) * width + abs(math.sin(angle)) * height) / 2
                hh = (abs(math.sin(angle)) * width + abs(math.cos(angle)) * height) / 2
                for cx, cy in ((hw, 50), (100 - hw, 50), (50, hh), (50, 100 - hh)):
                    with self.subTest(size=(width, height), rotation=rotation, center=(cx, cy)):
                        element = {'id': ELEMENT, 'kind': 'rectangle', 'width': width,
                                   'height': height, 'x': cx - width / 2, 'y': cy - height / 2,
                                   'rotation': rotation}
                        value = document(elements=[element])
                        base = self.db.row['draft_version'] if self.db.row else 0
                        response = self.save(base, value)
                        self.assertEqual(response.status_code, 200, response.text)
                        reopened = self.client.get(PATH).json()['document']['elements'][0]
                        for key, expected in element.items():
                            self.assertEqual(reopened[key], expected)

    def test_signed_coordinates_do_not_allow_visible_geometry_outside_the_map(self):
        element = {'id': ELEMENT, 'kind': 'rectangle', 'width': 30, 'height': 8,
                   'x': -11, 'y': 30, 'rotation': 90}
        self.assertEqual(self.save(value=document(elements=[element])).status_code, 200)
        for patch in ({'x': -11.1}, {'rotation': 0}, {'x': -10001}, {'y': -20}):
            with self.subTest(patch=patch):
                self.assertEqual(self.save(1, document(elements=[{**element, **patch}])).status_code, 422)
        self.assertEqual(self.db.row['draft_document']['elements'][0]['x'], -11)
        self.assertEqual(self.db.commits, 1)

    def test_audit_failure_rolls_back_the_draft(self):
        from unittest.mock import patch
        with patch('app.store_maps.record_change', side_effect=RuntimeError('audit failed')):
            with self.assertRaises(RuntimeError):
                self.save()
        self.assertIsNone(self.db.row)
        self.assertEqual(self.db.commits, 0)

    def test_router_registered_in_main(self):
        from app.main import app
        paths = app.openapi()['paths']
        self.assertIn('/branches/{branch_id}/map/draft', paths)
        self.assertEqual(set(paths['/branches/{branch_id}/map/draft']), {'get', 'put'})
        self.assertIn('/branches/{branch_id}/map/publish', paths)
        self.assertIn('/branches/{branch_id}/map', paths)

    def test_published_read_never_exposes_a_private_draft(self):
        self.assertEqual(self.linked_save().status_code, 200)
        for role in ('customer', 'employee', 'staff', 'rh', 'owner', 'manager', 'gerencia', 'sudo'):
            self.user['role'] = role
            response = self.client.get(PUBLIC_PATH)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json()['status'], 'missing')
            self.assertIsNone(response.json()['document'])
            self.assertEqual(response.json()['links'], [])
            self.assertEqual(response.headers['cache-control'], 'no-store')
            self.assertNotIn('updated_by', response.json())
            self.assertNotIn('draft_document', response.json())

    def test_link_and_publish_snapshot_noop_and_edit_isolation(self):
        shelves_before = copy.deepcopy(self.db.shelves)
        draft = self.linked_save()
        self.assertEqual(draft.status_code, 200, draft.text)
        self.assertEqual(draft.json()['links'], [{'element_id': ELEMENT, 'shelf_id': SHELF}])
        result = self.publish()
        self.assertEqual(result.status_code, 200, result.text)
        published = result.json()
        self.assertEqual(published['version'], 1)
        self.assertEqual(published['links'], [{'element_id': ELEMENT, 'shelf_id': SHELF, 'shelf_name': 'Estante A'}])
        self.assertEqual(self.client.get(PUBLIC_PATH).json(), published)
        count = len(self.db.logs)
        self.assertEqual(self.publish(published=1).json()['version'], 1)
        self.assertEqual(len(self.db.logs), count)
        edited = copy.deepcopy(draft.json()['document'])
        edited['elements'][0]['label'] = 'Cambio privado'
        self.assertEqual(self.save(1, edited).status_code, 200)
        self.assertEqual(self.client.get(PATH).json()['links'], draft.json()['links'], 'consumidor sin links conserva asociaciones')
        self.assertEqual(self.client.get(PUBLIC_PATH).json(), published, 'editar borrador no altera instantánea')
        self.assertEqual(self.db.shelves, shelves_before)
        self.assertFalse(any('update shelf' in sql or 'update esp32' in sql for sql in self.db.queries))
        self.assertTrue(any('order by id for share' in sql for sql in self.db.queries))

    def test_unlink_and_remove_figure_do_not_delete_shelf_or_change_published(self):
        self.linked_save()
        published = self.publish().json()
        self.assertEqual(self.linked_save(1, links=[]).json()['version'], 2)
        self.assertEqual(self.db.links['draft'], [])
        self.assertEqual(self.client.get(PUBLIC_PATH).json(), published)
        self.assertIn(SHELF, self.db.shelves)
        self.linked_save(2)
        self.assertEqual(self.save(3, document()).status_code, 200)
        self.assertEqual(self.client.get(PATH).json()['links'], [])
        self.assertEqual(self.client.get(PUBLIC_PATH).json(), published)

    def test_rejects_foreign_inactive_missing_or_duplicate_links_atomically(self):
        for update in ({'branch_id': OTHER}, {'is_active': False}):
            original = self.db.shelves[SHELF].copy()
            self.db.shelves[SHELF].update(update)
            self.assertEqual(self.linked_save().status_code, 422)
            self.assertIsNone(self.db.row)
            self.db.shelves[SHELF] = original
        for links in (
            [{'element_id': ELEMENT, 'shelf_id': str(OTHER)}],
            [{'element_id': str(OTHER), 'shelf_id': SHELF}],
            [{'element_id': ELEMENT, 'shelf_id': SHELF}] * 2,
        ):
            self.assertEqual(self.linked_save(links=links).status_code, 422)
            self.assertIsNone(self.db.row)
        element = {'id': ELEMENT, 'kind': 'rectangle', 'x': 20, 'y': 20, 'width': 10, 'height': 10}
        self.assertEqual(self.linked_save(
            links=[{'element_id': ELEMENT, 'shelf_id': SHELF}, {'element_id': str(OTHER), 'shelf_id': SHELF}],
            value=document(elements=[element, {**element, 'id': str(OTHER)}])).status_code, 422)
        self.assertEqual(self.db.commits, 0)

    def test_cannot_publish_empty_or_unassociated_map(self):
        self.save()
        self.assertEqual(self.publish().status_code, 422)
        self.assertIsNone(self.db.row['published_document'])
        self.assertEqual(self.db.row['published_version'], 0)

    def test_inactive_shelf_flags_snapshot_and_blocks_republication_without_destroying_geometry(self):
        self.linked_save()
        self.publish()
        original = self.client.get(PUBLIC_PATH).json()['document']
        self.db.shelves[SHELF]['is_active'] = False
        result = self.client.get(PUBLIC_PATH).json()
        self.assertEqual(result['document'], original)
        self.assertEqual(result['status'], 'needs_update')
        self.assertEqual(result['links'], [])
        self.assertEqual(result['unavailable_element_ids'], [ELEMENT])
        self.assertEqual(self.client.get(PATH).json()['invalid_element_ids'], [ELEMENT])
        # Un borrador puede conservar su vínculo inactivo para corregirlo.
        edited = copy.deepcopy(original)
        edited['elements'][0]['label'] = 'Por revisar'
        self.assertEqual(self.save(1, edited).status_code, 200)
        self.assertEqual(self.publish(draft=2, published=1).status_code, 422)
        self.assertEqual(self.db.row['published_document'], original)
        self.assertEqual(self.db.row['published_version'], 1)

    def test_two_publishers_and_a_stale_draft_cannot_overwrite(self):
        self.linked_save()
        self.assertEqual(self.publish().status_code, 200)
        self.assertEqual(self.publish().status_code, 409)
        self.assertEqual(self.publish(draft=0, published=1).status_code, 409)
        self.assertEqual(self.db.row['published_version'], 1)

    def test_publishing_requires_editor_and_scoped_read_allows_only_authorized_roles(self):
        self.linked_save()
        for role in ('rh', 'employee', 'staff', 'customer', 'unknown'):
            self.user['role'] = role
            self.assertEqual(self.publish().status_code, 403)
            self.assertEqual(self.client.get(PATH).status_code, 403)
        self.user.update(role='customer', organization_id=OTHER)
        self.assertEqual(self.client.get(PUBLIC_PATH).status_code, 403)
        self.user.update(role='employee', organization_id=ORG, branch_id=OTHER)
        self.assertEqual(self.client.get(PUBLIC_PATH).status_code, 403)
        self.user.update(role='customer', organization_id=ORG, branch_id=None)
        self.assertEqual(self.client.get(PUBLIC_PATH).status_code, 200)
        self.db.branch_active = False
        self.assertEqual(self.client.get(PUBLIC_PATH).status_code, 404)

    def test_publish_audit_failure_rolls_back_snapshot_and_relational_links(self):
        from unittest.mock import patch
        self.linked_save()
        previous = copy.deepcopy((self.db.row, self.db.links))
        log_payload = copy.deepcopy(self.db.logs[0][-1].obj)
        with patch('app.store_maps.record_change', side_effect=RuntimeError('audit failed')):
            with self.assertRaises(RuntimeError):
                self.publish()
        self.assertEqual((self.db.row, self.db.links), previous)
        self.assertEqual(len(self.db.logs), 1)
        self.assertEqual(self.db.logs[0][-1].obj, log_payload)

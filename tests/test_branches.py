import unittest
from contextlib import contextmanager
from datetime import datetime, time, timezone
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import main
from app.branches import create_router, evaluate_branch_schedule

ORG = UUID('aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa')
OTHER_ORG = UUID('bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb')
BRANCH = UUID('dddddddd-dddd-4ddd-8ddd-dddddddddddd')
OTHER_BRANCH = UUID('eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee')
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
        self.committed = False

    def execute(self, query, params=None):
        self.executed.append((query, params))
        result = self.results.pop(0) if self.results else None
        return FakeCursor(result)

    def commit(self):
        self.committed = True

    def rollback(self):
        pass


def make_branch_row(**overrides):
    row = {
        'id': BRANCH,
        'organization_id': ORG,
        'name': 'Sucursal Centro',
        'branch_code': 'SUC-ABC12345',
        'address': 'Av. Reforma 100',
        'timezone': 'America/Tijuana',
        'business_category': 'Abarrotes',
        'opening_time': time(9, 0),
        'closing_time': time(21, 0),
        'operating_days': [1, 2, 3, 4, 5, 6, 7],
        'max_capacity_people': 40,
        'occupancy_near_pct': 80.0,
        'phone': '6641234567',
        'description': 'Tienda principal',
        'is_temporarily_closed': False,
        'gateway_online': True,
        'updated_at': datetime(2026, 11, 30, 12, 0, tzinfo=timezone.utc),
    }
    row.update(overrides)
    return row


class ScheduleEvaluationTests(unittest.TestCase):
    def test_unconfigured_schedule(self):
        sched = evaluate_branch_schedule({'timezone': 'America/Tijuana'})
        self.assertIsNone(sched['is_open'])
        self.assertEqual(sched['schedule_status'], 'unconfigured')

    def test_open_and_closed_in_branch_timezone(self):
        branch = make_branch_row(timezone='America/Tijuana', opening_time=time(9, 0), closing_time=time(21, 0))
        # 2026-11-30 18:00 UTC == 10:00 America/Tijuana (open)
        self.assertTrue(evaluate_branch_schedule(branch, datetime(2026, 11, 30, 18, 0, tzinfo=timezone.utc))['is_open'])
        # 2026-12-01 06:00 UTC == 22:00 America/Tijuana (closed)
        closed = evaluate_branch_schedule(branch, datetime(2026, 12, 1, 6, 0, tzinfo=timezone.utc))
        self.assertFalse(closed['is_open'])
        self.assertEqual(closed['schedule_status'], 'closed')

    def test_timezone_difference_same_utc_instant(self):
        # 2026-11-30 15:30 UTC: 07:30 in Tijuana (closed), 10:30 in Cancun (open)
        instant = datetime(2026, 11, 30, 15, 30, tzinfo=timezone.utc)
        tijuana = make_branch_row(timezone='America/Tijuana')
        cancun = make_branch_row(timezone='America/Cancun')
        self.assertFalse(evaluate_branch_schedule(tijuana, instant)['is_open'])
        self.assertTrue(evaluate_branch_schedule(cancun, instant)['is_open'])

    def test_closed_on_non_operating_day(self):
        # 2026-11-29 is Sunday (weekday 7)
        branch = make_branch_row(operating_days=[1, 2, 3, 4, 5, 6])
        sunday_noon_tj = datetime(2026, 11, 29, 20, 0, tzinfo=timezone.utc)
        self.assertFalse(evaluate_branch_schedule(branch, sunday_noon_tj)['is_open'])

    def test_overnight_schedule(self):
        # Open Friday 18:00 - 02:00 (only Friday=5 in operating_days)
        branch = make_branch_row(timezone='UTC', opening_time=time(18, 0), closing_time=time(2, 0), operating_days=[5])
        # Friday 2026-11-27 22:00 UTC -> open
        self.assertTrue(evaluate_branch_schedule(branch, datetime(2026, 11, 27, 22, 0, tzinfo=timezone.utc))['is_open'])
        # Saturday 2026-11-28 01:30 UTC -> still open from Friday shift
        self.assertTrue(evaluate_branch_schedule(branch, datetime(2026, 11, 28, 1, 30, tzinfo=timezone.utc))['is_open'])
        # Saturday 2026-11-28 02:00 UTC -> closed
        self.assertFalse(evaluate_branch_schedule(branch, datetime(2026, 11, 28, 2, 0, tzinfo=timezone.utc))['is_open'])

    def test_temporarily_closed_overrides_open_hours(self):
        branch = make_branch_row(is_temporarily_closed=True)
        sched = evaluate_branch_schedule(branch, datetime(2026, 11, 30, 18, 0, tzinfo=timezone.utc))
        self.assertFalse(sched['is_open'])
        self.assertEqual(sched['schedule_status'], 'temporarily_closed')


class BranchEndpointsTests(unittest.TestCase):
    def setUp(self):
        self.user = {
            'id': USER,
            'role': 'owner',
            'organization_id': ORG,
            'branch_id': None,
            'is_superuser': False,
        }
        self.connection = FakeConnection()
        app = FastAPI()

        @contextmanager
        def get_connection():
            yield self.connection

        app.include_router(create_router(lambda: self.user, get_connection))
        self.client = TestClient(app)

    def test_main_app_registers_branch_routes(self):
        paths = main.app.openapi()['paths']
        self.assertIn('/branches/{branch_id}', paths)
        self.assertEqual(set(paths['/branches/{branch_id}']), {'get', 'patch'})

    def set_user(self, *, role='owner', branch_id=None, org_id=ORG, is_superuser=False):
        self.user = {
            'id': USER,
            'role': role,
            'organization_id': org_id,
            'branch_id': branch_id,
            'is_superuser': is_superuser,
        }

    def test_read_branch_returns_info_and_schedule(self):
        self.set_user(role='employee', branch_id=BRANCH)
        row = make_branch_row()
        self.connection = FakeConnection(results=[row, row])
        response = self.client.get(f'/branches/{BRANCH}')
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['name'], 'Sucursal Centro')
        self.assertEqual(body['category'], 'Abarrotes')
        self.assertEqual(body['opening_time'], '09:00')
        self.assertEqual(body['closing_time'], '21:00')
        self.assertEqual(body['operating_days'], [1, 2, 3, 4, 5, 6, 7])
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        # Varias Raspberry por sucursal: una fila por sucursal, no una por gateway.
        detail = next(sql for sql, _ in self.connection.executed if 'b.updated_at' in sql)
        self.assertIn('bool_or(g.is_online)', detail)
        self.assertNotIn('LEFT JOIN gateway', detail)

    def test_patch_branch_updates_fields_and_logs(self):
        self.set_user(role='manager', branch_id=BRANCH)
        before = make_branch_row()
        after = make_branch_row(
            name='Sucursal Norte',
            business_category='Farmacia',
            timezone='America/Mexico_City',
            opening_time=time(8, 0),
            closing_time=time(22, 0),
            operating_days=[1, 2, 3, 4, 5],
            max_capacity_people=60,
            is_temporarily_closed=True,
        )
        self.connection = FakeConnection(results=[
            before,   # require_branch_actor
            before,   # SELECT ... FOR UPDATE
            None,     # UPDATE
            after,    # SELECT updated detail
            None,     # record_change INSERT
        ])
        response = self.client.patch(f'/branches/{BRANCH}', json={
            'name': 'Sucursal Norte',
            'category': 'Farmacia',
            'timezone': 'America/Mexico_City',
            'opening_time': '08:00',
            'closing_time': '22:00',
            'operating_days': [5, 1, 2, 3, 4, 1],
            'max_capacity_people': 60,
            'is_temporarily_closed': True,
        })
        self.assertEqual(response.status_code, 200, response.text)
        body = response.json()
        self.assertEqual(body['name'], 'Sucursal Norte')
        self.assertEqual(body['category'], 'Farmacia')
        self.assertEqual(body['operating_days'], [1, 2, 3, 4, 5])
        self.assertFalse(body['is_open'])
        self.assertFalse(body['is_online'])
        self.assertEqual(body['schedule_status'], 'temporarily_closed')
        self.assertTrue(self.connection.committed)
        self.assertTrue(any('system_log' in sql for sql, _ in self.connection.executed))

    def test_patch_branch_rejects_rh_and_employee_and_customer(self):
        for role in ('rh', 'employee', 'customer'):
            self.set_user(role=role, branch_id=BRANCH)
            response = self.client.patch(f'/branches/{BRANCH}', json={'name': 'Nueva'})
            self.assertEqual(response.status_code, 403, f'Expected 403 for {role}')

    def test_patch_branch_rejects_other_branch_manager(self):
        self.set_user(role='manager', branch_id=OTHER_BRANCH)
        self.connection = FakeConnection(results=[make_branch_row()])
        response = self.client.patch(f'/branches/{BRANCH}', json={'name': 'Nueva'})
        self.assertEqual(response.status_code, 403)

    def test_patch_branch_validates_schedule_and_timezone(self):
        self.set_user(role='owner')
        res_tz = self.client.patch(f'/branches/{BRANCH}', json={'timezone': 'Mars/Olympus'})
        self.assertEqual(res_tz.status_code, 422)

        res_time = self.client.patch(f'/branches/{BRANCH}', json={'opening_time': '25:99'})
        self.assertEqual(res_time.status_code, 422)

        before = make_branch_row(opening_time=time(9, 0), closing_time=time(21, 0))
        self.connection = FakeConnection(results=[before, before])
        res_eq = self.client.patch(f'/branches/{BRANCH}', json={'closing_time': '09:00'})
        self.assertEqual(res_eq.status_code, 422)

        self.connection = FakeConnection(results=[before, before])
        res_half = self.client.patch(f'/branches/{BRANCH}', json={'opening_time': None})
        self.assertEqual(res_half.status_code, 422)


if __name__ == '__main__':
    unittest.main()

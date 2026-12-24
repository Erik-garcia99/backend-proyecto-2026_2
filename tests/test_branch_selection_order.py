"""Los valores por defecto deben salir del orden de creación, no del nombre."""
from contextlib import contextmanager
from unittest import TestCase
from unittest.mock import MagicMock, patch
from uuid import UUID

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app import main, telemetry


class BranchSelectionOrderTests(TestCase):
    def test_customer_pagination_orders_oldest_first_with_stable_tiebreaker(self):
        connection = MagicMock()
        connection.execute.return_value.fetchone.side_effect = [
            {'id': UUID(int=1)}, {'total': 0},
        ]
        connection.execute.return_value.fetchall.return_value = []

        @contextmanager
        def connect():
            yield connection

        with patch.object(main.db, 'get_connection', connect):
            main.customer_branches(page=1, page_size=5, q=None,
                                   user={'role': 'customer', 'organization_id': UUID(int=1)})
        sql = connection.execute.call_args_list[-1].args[0]
        self.assertIn('ORDER BY b.created_at ASC, b.id ASC', sql)

    def test_staff_selector_orders_oldest_first_without_changing_access_filter(self):
        connection = MagicMock()
        connection.execute.return_value.fetchall.return_value = []
        user = {'role': 'employee', 'is_superuser': False,
                'organization_id': UUID(int=1), 'branch_id': UUID(int=2)}

        @contextmanager
        def connect():
            yield connection

        app = FastAPI()
        app.include_router(telemetry.create_router(lambda: user, connect))
        with TestClient(app) as client:
            self.assertEqual(client.get('/telemetry/branches').status_code, 200)
        sql, params = connection.execute.call_args.args
        self.assertIn('ORDER BY b.created_at ASC,b.id ASC', sql)
        self.assertEqual(params, (False, user['organization_id'], False, user['branch_id']))

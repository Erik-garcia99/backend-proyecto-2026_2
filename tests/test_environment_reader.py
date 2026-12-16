"""Lector de ambiente del backend: frescura y ausencia de datos (F-05).

Se aíslan PostgreSQL e InfluxDB: la conexión y los lectores se sustituyen por
dobles. Comprueba que una magnitud vieja no se use para abrir o cerrar alertas.
"""
import unittest
from contextlib import contextmanager
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch
from uuid import UUID

from app import main
from app.telemetry import HumidityResponse, InfluxSettings, TemperatureResponse

BRANCH = UUID('11111111-1111-4111-8111-111111111111')
NODE = UUID('55555555-5555-4555-8555-555555555555')
NOW = datetime.now(timezone.utc)
SETTINGS = InfluxSettings(version='2', url='http://influx', token='t',
                          measurement='temperature', temperature_field='value',
                          branch_tag='branch_id')


class FakeConnection:
    def __init__(self, nodes):
        self.nodes = nodes

    def execute(self, sql, args=()):
        return SimpleNamespace(fetchall=lambda: self.nodes)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def temperature(value, status='ok'):
    return TemperatureResponse(branch_id=BRANCH, temperature_c=value,
                               measured_at=NOW, age_seconds=1,
                               stale_after_seconds=90, status=status)


def humidity(value, status='ok'):
    return HumidityResponse(branch_id=BRANCH, humidity_pct=value,
                            measured_at=NOW, age_seconds=1,
                            stale_after_seconds=90, status=status)


class EnvironmentReaderTests(unittest.TestCase):
    def read(self, nodes, temp, hum):
        connection = FakeConnection(nodes)
        with patch.object(main.db, 'get_connection', return_value=connection), \
                patch.object(main.InfluxSettings, 'from_env', return_value=SETTINGS), \
                patch.object(main, 'read_temperature', return_value=temp), \
                patch.object(main, 'read_humidity', return_value=hum):
            return main.read_node_environment(BRANCH)

    def test_branch_without_nodes_returns_none(self):
        self.assertIsNone(self.read([], temperature(25), humidity(50)))

    def test_both_fresh_values_are_returned(self):
        data = self.read([{'id': NODE}], temperature(41.5), humidity(50))
        self.assertEqual(data['temperature_c'], 41.5)
        self.assertEqual(data['humidity_pct'], 50)
        self.assertEqual(data['status'], 'ok')

    def test_stale_humidity_is_not_used(self):
        data = self.read([{'id': NODE}], temperature(41.5), humidity(90, 'stale'))
        self.assertEqual(data['temperature_c'], 41.5)
        self.assertIsNone(data['humidity_pct'])
        self.assertEqual(data['status'], 'ok')

    def test_stale_temperature_is_not_used(self):
        data = self.read([{'id': NODE}], temperature(45, 'stale'), humidity(85))
        self.assertIsNone(data['temperature_c'])
        self.assertEqual(data['humidity_pct'], 85)
        self.assertEqual(data['status'], 'ok')

    def test_two_stale_readings_are_reported_as_stale(self):
        data = self.read([{'id': NODE}], temperature(45, 'stale'), humidity(90, 'stale'))
        self.assertIsNone(data['temperature_c'])
        self.assertIsNone(data['humidity_pct'])
        self.assertEqual(data['status'], 'stale')

    def test_no_measurements_is_no_data(self):
        temp = TemperatureResponse(branch_id=BRANCH, temperature_c=None,
                                   measured_at=None, age_seconds=None,
                                   stale_after_seconds=90, status='no_data')
        hum = HumidityResponse(branch_id=BRANCH, humidity_pct=None,
                               measured_at=None, age_seconds=None,
                               stale_after_seconds=90, status='no_data')
        data = self.read([{'id': NODE}], temp, hum)
        self.assertEqual(data['status'], 'no_data')
        self.assertIsNone(data['measured_at'])


if __name__ == '__main__':
    unittest.main()

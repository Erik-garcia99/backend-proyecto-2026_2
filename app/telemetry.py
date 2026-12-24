"""Lectura de temperatura en InfluxDB; los secretos nunca salen del backend."""
import csv
import io
import json
import logging
import math
import os
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from typing import Literal
from urllib.parse import urlsplit
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel

from .branches import evaluate_branch_schedule

log = logging.getLogger(__name__)


def provider_error(result):
    message = ''
    try:
        payload = result.json()
    except (ValueError, TypeError):
        payload = None
    if isinstance(payload, dict):
        message = payload.get('error') or ''
        results = payload.get('results')
        if not message and isinstance(results, list) and results and isinstance(results[0], dict):
            message = results[0].get('error') or ''
    if not message:
        message = result.text or ''
    return ' '.join(str(message).split())[:300]


def provider_error_redacted(settings, result):
    """Error del proveedor sin el token de lectura (SEC-T13)."""
    message = provider_error(result)
    if settings.token:
        message = message.replace(settings.token, '***')
    return message


@dataclass(frozen=True)
class InfluxSettings:
    version: str
    url: str
    token: str = field(repr=False)
    measurement: str
    temperature_field: str
    branch_tag: str
    org: str = ''
    bucket: str = ''
    database: str = ''
    retention_policy: str = ''
    lookback_hours: int = 24
    stale_seconds: int = 90
    timeout_seconds: int = 10
    occupancy_measurement: str = 'occupancy'
    occupancy_field: str = 'value'
    occupancy_stale_seconds: int = 90
    humidity_measurement: str = 'humidity'
    humidity_field: str = 'value'
    node_ids: tuple | None = None
    roi_id: str | None = None
    roi_config_version: int | None = None
    roi_calibration_version: int | None = None

    @classmethod
    def from_env(cls):
        names = ['VERSION', 'URL', 'TOKEN', 'MEASUREMENT', 'TEMPERATURE_FIELD', 'BRANCH_TAG']
        values = {name: os.getenv('INFLUXDB_' + name, '').strip() for name in names}
        required = names + (['ORG', 'BUCKET'] if values['VERSION'] == '2' else ['DATABASE'])
        missing = [name for name in required if not os.getenv('INFLUXDB_' + name, '').strip()]
        if missing:
            raise HTTPException(503, 'Falta configurar en el backend: ' + ', '.join('INFLUXDB_' + n for n in missing))
        try:
            url = urlsplit(values['URL'])
        except ValueError:
            raise HTTPException(503, 'Revisa INFLUXDB_URL: debe ser una URL base HTTPS válida') from None
        if (values['VERSION'] not in {'2', '3'} or url.scheme != 'https' or not url.hostname
                or url.username or url.password or url.query or url.fragment or url.path not in {'', '/'}):
            raise HTTPException(503, 'Revisa INFLUXDB_VERSION (2 o 3) e INFLUXDB_URL (URL base HTTPS)')
        try:
            lookback = int(os.getenv('INFLUXDB_LOOKBACK_HOURS', '24'))
            stale = int(os.getenv('INFLUXDB_STALE_SECONDS', '90'))
            timeout = int(os.getenv('INFLUXDB_TIMEOUT_SECONDS', '10'))
            occupancy_stale = int(os.getenv('INFLUXDB_OCCUPANCY_STALE_SECONDS', '90'))
            if not (1 <= lookback <= 168 and 30 <= stale <= 86400 and 1 <= timeout <= 12):
                raise ValueError
            if not 5 <= occupancy_stale <= 86400:
                raise ValueError
        except ValueError:
            raise HTTPException(503, 'Revisa los límites de tiempo de INFLUXDB en el backend') from None
        occupancy_measurement = os.getenv('INFLUXDB_OCCUPANCY_MEASUREMENT', 'occupancy').strip()
        occupancy_field = os.getenv('INFLUXDB_OCCUPANCY_FIELD', 'value').strip()
        humidity_measurement = os.getenv('INFLUXDB_HUMIDITY_MEASUREMENT', 'humidity').strip()
        humidity_field = os.getenv('INFLUXDB_HUMIDITY_FIELD', 'value').strip()
        if (not occupancy_measurement or not occupancy_field
                or any(c in occupancy_measurement + occupancy_field for c in '\r\n')):
            raise HTTPException(503, 'Revisa INFLUXDB_OCCUPANCY_MEASUREMENT e INFLUXDB_OCCUPANCY_FIELD')
        if (not humidity_measurement or not humidity_field
                or any(c in humidity_measurement + humidity_field for c in '\r\n')):
            raise HTTPException(503, 'Revisa INFLUXDB_HUMIDITY_MEASUREMENT e INFLUXDB_HUMIDITY_FIELD')
        return cls(version=values['VERSION'], url=values['URL'].rstrip('/'), token=values['TOKEN'],
                   measurement=values['MEASUREMENT'], temperature_field=values['TEMPERATURE_FIELD'],
                   branch_tag=values['BRANCH_TAG'], org=os.getenv('INFLUXDB_ORG', '').strip(),
                   bucket=os.getenv('INFLUXDB_BUCKET', '').strip(),
                   database=os.getenv('INFLUXDB_DATABASE', '').strip(),
                   retention_policy=os.getenv('INFLUXDB_RETENTION_POLICY', '').strip(),
                   lookback_hours=lookback, stale_seconds=stale, timeout_seconds=timeout,
                   occupancy_measurement=occupancy_measurement,
                   occupancy_field=occupancy_field,
                   occupancy_stale_seconds=occupancy_stale,
                   humidity_measurement=humidity_measurement,
                   humidity_field=humidity_field)


class TemperatureResponse(BaseModel):
    branch_id: UUID
    temperature_c: float | None
    measured_at: datetime | None
    age_seconds: int | None
    stale_after_seconds: int
    status: Literal['ok', 'stale', 'no_data']


class HumidityResponse(BaseModel):
    branch_id: UUID
    humidity_pct: float | None
    measured_at: datetime | None
    age_seconds: int | None
    stale_after_seconds: int
    status: Literal['ok', 'stale', 'no_data']


class OccupancyResponse(BaseModel):
    branch_id: UUID
    occupancy: int | None
    measured_at: datetime | None
    age_seconds: int | None
    stale_after_seconds: int
    status: Literal['ok', 'stale', 'no_data']


class OccupancyBucket(BaseModel):
    time: datetime
    occupancy: float


class OccupancyHistoryResponse(BaseModel):
    branch_id: UUID
    start: datetime
    end: datetime
    window_seconds: int
    points: list[OccupancyBucket]


# Contrato de batería del nodo de aforo (F-29), medido por el firmware y
# almacenado por la RPi en InfluxDB como event_type de telemetría.
BATTERY_PCT_MEASUREMENT = 'battery_pct'
BATTERY_MV_MEASUREMENT = 'voltage_mv'
BATTERY_LOW_PCT = 20
BATTERY_STALE_SECONDS = 180


class BatteryResponse(BaseModel):
    branch_id: UUID
    device_id: UUID
    battery_pct: float | None
    voltage_mv: float | None
    measured_at: datetime | None
    age_seconds: int | None
    stale_after_seconds: int
    status: Literal['ok', 'stale', 'no_data']
    low: bool


class BatteryBucket(BaseModel):
    time: datetime
    battery_pct: float


class BatteryHistoryResponse(BaseModel):
    branch_id: UUID
    device_id: UUID
    start: datetime
    end: datetime
    window_seconds: int
    points: list[BatteryBucket]


class HealthResponse(BaseModel):
    esp_id: UUID
    fps: float | None
    heap: int | None
    fails: int | None
    uptime_s: int | None
    profile: int | None
    measured_at: datetime | None
    age_seconds: int | None
    stale_after_seconds: int
    status: Literal['ok', 'stale', 'no_data']


class RoiOccupancyResponse(BaseModel):
    branch_id: UUID
    roi_id: UUID
    occupancy_pct: int | None
    config_version: int | None
    calibration_version: int | None
    received_at: datetime | None
    age_seconds: int | None
    stale_after_seconds: int
    status: Literal['ok', 'stale', 'no_data']
    clock_quality: Literal['gateway_received'] = 'gateway_received'
    cam_moved: bool = False
    cam_moved_at: datetime | None = None


def roi_filters(settings):
    if settings.roi_id is None:
        return {}
    return {'roi_id': str(UUID(settings.roi_id)),
            'config_version': str(int(settings.roi_config_version)),
            'calibration_version': str(int(settings.roi_calibration_version))}


def flux_string(value):
    # JSON quoting plus escaping Flux string interpolation.
    return json.dumps(str(value), ensure_ascii=False).replace('${', r'\${')


def influx_identifier(value):
    return '"' + value.replace('\\', '\\\\').replace('"', '\\"') + '"'


def flux_query(settings, branch_id, measurement=None, field=None):
    measurement = settings.measurement if measurement is None else measurement
    field = settings.temperature_field if field is None else field
    q = flux_string
    nodes = ('' if settings.node_ids is None else
             '  |> filter(fn: (r) => contains(value: r["esp_id"], set: ['
              + ','.join(q(str(UUID(str(n)))) for n in settings.node_ids) + ']))\n')
    nodes += ''.join(f'  |> filter(fn: (r) => r[{q(tag)}] == {q(value)})\n'
                     for tag, value in roi_filters(settings).items())
    return (f'from(bucket: {q(settings.bucket)})\n'
            f'  |> range(start: -{settings.lookback_hours}h)\n'
            f'  |> filter(fn: (r) => r._measurement == {q(measurement)}'
            f' and r._field == {q(field)}'
            f' and r[{q(settings.branch_tag)}] == {q(branch_id)})\n'
            + nodes + '  |> last()\n  |> group()\n  |> sort(columns: ["_time"], desc: true)\n'
            '  |> limit(n: 1)\n  |> keep(columns: ["_time", "_value"])')


def influxql_query(settings, branch_id, measurement=None, field=None, column='temperature_c'):
    # branch_id is a server-validated UUID, never free-form query input.
    measurement = settings.measurement if measurement is None else measurement
    field = settings.temperature_field if field is None else field
    nodes = ''
    if settings.node_ids is not None:
        nodes = 'AND (' + ' OR '.join(
            f'"esp_id" = \'{UUID(str(n))}\'' for n in settings.node_ids) + ') '
    nodes += ''.join(f'AND {influx_identifier(tag)} = \'{value}\' '
                     for tag, value in roi_filters(settings).items())
    return (f'SELECT {influx_identifier(field)} AS {influx_identifier(column)} '
            f'FROM {influx_identifier(measurement)} '
            f'WHERE {influx_identifier(settings.branch_tag)} = \'{UUID(str(branch_id))}\' '
            + nodes +
            f'AND time >= now() - {settings.lookback_hours}h AND time <= now() '
            f'AND {influx_identifier(field)} >= -273.15 '
            'ORDER BY time DESC LIMIT 1')


def parse_flux(text):
    header = None
    point = None
    for row in csv.reader(io.StringIO(text)):
        if not row or row[0].startswith('#'):
            continue
        if '_time' in row and '_value' in row:
            header = row
            continue
        if 'error' in row:
            raise ValueError('Influx query error')
        if header:
            record = dict(zip(header, row))
            if record.get('_time') and record.get('_value') and point is None:
                point = record['_time'], record['_value']
    if text.strip() and header is None:
        raise ValueError('Unexpected Influx CSV')
    return point


def parse_influxql(data, column='temperature_c'):
    if not isinstance(data, dict) or data.get('error') or not isinstance(data.get('results'), list):
        raise ValueError('Unexpected Influx response')
    points = []
    for result in data['results']:
        if result.get('error'):
            raise ValueError('Influx query error')
        for series in result.get('series', []):
            for row in series.get('values', []):
                record = dict(zip(series['columns'], row))
                if record.get(column) is not None:
                    points.append((record['time'], record[column]))
    return max(points, key=lambda p: datetime.fromisoformat(p[0].replace('Z', '+00:00'))) if points else None


def parse_iso_time(value):
    """RFC3339 tolerante a nanosegundos (Python <3.11 acepta máximo 6 decimales)."""
    text = str(value).strip().replace('Z', '+00:00')
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        if '.' not in text:
            raise
        base, rest = text.split('.', 1)
        digits = ''
        for char in rest:
            if not char.isdigit():
                break
            digits += char
        if not digits:
            raise
        return datetime.fromisoformat(base + '.' + digits[:6].ljust(6, '0') + rest[len(digits):])


def history_flux(settings, branch_id, start, stop, window_seconds,
                 measurement=None, field=None):
    measurement = settings.occupancy_measurement if measurement is None else measurement
    field = settings.occupancy_field if field is None else field
    q = flux_string
    nodes = ('' if settings.node_ids is None else
             '  |> filter(fn: (r) => contains(value: r["esp_id"], set: ['
             + ','.join(q(str(UUID(str(n)))) for n in settings.node_ids) + ']))\n')
    return (f'from(bucket: {q(settings.bucket)})\n'
            f'  |> range(start: {q(start.isoformat())}, stop: {q(stop.isoformat())})\n'
            f'  |> filter(fn: (r) => r._measurement == {q(measurement)}'
            f' and r._field == {q(field)}'
            f' and r[{q(settings.branch_tag)}] == {q(branch_id)})\n'
            + nodes +
            f'  |> aggregateWindow(every: {int(window_seconds)}s, fn: mean, createEmpty: false)\n'
            '  |> group()\n  |> sort(columns: ["_time"])\n'
            '  |> keep(columns: ["_time", "_value"])')


def history_influxql(settings, branch_id, start, stop, window_seconds,
                     measurement=None, field=None, column='occupancy'):
    measurement = settings.occupancy_measurement if measurement is None else measurement
    field = settings.occupancy_field if field is None else field
    # branch_id is a server-validated UUID, never free-form query input.
    nodes = ''
    if settings.node_ids is not None:
        nodes = 'AND (' + ' OR '.join(
            f'"esp_id" = \'{UUID(str(n))}\'' for n in settings.node_ids) + ') '
    return (f'SELECT mean({influx_identifier(field)}) '
            f'AS {influx_identifier(column)} '
            f'FROM {influx_identifier(measurement)} '
            f'WHERE {influx_identifier(settings.branch_tag)} = \'{UUID(str(branch_id))}\' '
            + nodes +
            f"AND time >= '{start.isoformat()}' AND time <= '{stop.isoformat()}' "
            f'GROUP BY time({int(window_seconds)}s) fill(none) ORDER BY time ASC')


def parse_flux_history(text):
    header = None
    points = []
    for row in csv.reader(io.StringIO(text)):
        if not row or row[0].startswith('#'):
            continue
        if '_time' in row and '_value' in row:
            header = row
            continue
        if 'error' in row:
            raise ValueError('Influx query error')
        if header:
            record = dict(zip(header, row))
            if record.get('_time') and record.get('_value') not in (None, ''):
                points.append((parse_iso_time(record['_time']), float(record['_value'])))
    if text.strip() and header is None:
        raise ValueError('Unexpected Influx CSV')
    return sorted(points)


def parse_influxql_history(data, column='occupancy'):
    if not isinstance(data, dict) or data.get('error') or not isinstance(data.get('results'), list):
        raise ValueError('Unexpected Influx response')
    points = []
    for result in data['results']:
        if result.get('error'):
            raise ValueError('Influx query error')
        for series in result.get('series', []):
            for row in series.get('values', []):
                record = dict(zip(series['columns'], row))
                if record.get('time') and record.get(column) is not None:
                    points.append((parse_iso_time(record['time']), float(record[column])))
    return sorted(points)


def _fetch_point(settings, branch_id, measurement, field, column):
    """Consulta el último punto (measured_at, value) o None; errores -> HTTPException."""
    if settings.node_ids == ():
        return None
    headers = {'Authorization': 'Token ' + settings.token}
    result = None
    try:
        with httpx.Client(timeout=settings.timeout_seconds, follow_redirects=False) as client:
            if settings.version == '2':
                result = client.post(settings.url + '/api/v2/query', params={'org': settings.org},
                                     headers={**headers, 'Accept': 'application/csv',
                                              'Content-Type': 'application/vnd.flux'},
                                     content=flux_query(settings, branch_id, measurement, field).encode())
            else:
                params = {'db': settings.database,
                          'q': influxql_query(settings, branch_id, measurement, field, column)}
                if settings.retention_policy:
                    params['rp'] = settings.retention_policy
                result = client.get(settings.url + '/query', params=params,
                                    headers={**headers, 'Accept': 'application/json'})
            if result.status_code in {401, 403}:
                log.warning('InfluxDB rechazó el token de lectura (HTTP %s): %s',
                            result.status_code, provider_error_redacted(settings, result))
                raise HTTPException(503, 'Revisa el token de lectura y sus permisos en InfluxDB')
            if result.status_code == 429:
                log.warning('InfluxDB limitó las consultas (HTTP 429): %s', provider_error_redacted(settings, result))
                raise HTTPException(503, 'InfluxDB alcanzó su límite de consultas; intenta más tarde')
            result.raise_for_status()
            point = parse_flux(result.text) if settings.version == '2' else parse_influxql(result.json(), column)
        if point is None:
            return None
        now = datetime.now(timezone.utc)
        measured_at = datetime.fromisoformat(point[0].replace('Z', '+00:00'))
        value = float(point[1])
        if not math.isfinite(value) or measured_at.tzinfo is None or measured_at > now:
            raise ValueError('Invalid value or timestamp')
        return measured_at, value
    except httpx.TimeoutException:
        log.warning('InfluxDB no respondió en %s s', settings.timeout_seconds)
        raise HTTPException(504, 'InfluxDB tardó demasiado en responder') from None
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, OverflowError, csv.Error) as exc:
        if result is not None:
            log.warning('InfluxDB respondió HTTP %s (db=%r rp=%r measurement=%r field=%r): %s',
                        result.status_code, settings.database, settings.retention_policy,
                        measurement, field, provider_error_redacted(settings, result))
        else:
            log.warning('No se pudo conectar a InfluxDB (%s)', type(exc).__name__)
        raise HTTPException(502, 'No se pudo consultar InfluxDB; revisa versión, esquema y configuración') from None


def _fetch_point_by_esp(settings, esp_id, measurement, field='value'):
    headers = {'Authorization': 'Token ' + settings.token}
    result = None
    try:
        with httpx.Client(timeout=settings.timeout_seconds, follow_redirects=False) as client:
            if settings.version == '2':
                q = flux_string
                query = (f'from(bucket: {q(settings.bucket)})\n'
                         f'  |> range(start: -{settings.lookback_hours}h)\n'
                         f'  |> filter(fn: (r) => r._measurement == {q(measurement)}'
                         f' and r._field == {q(field)}'
                         f' and r["esp_id"] == {q(esp_id)})\n'
                         '  |> last()\n  |> group()\n  |> sort(columns: ["_time"], desc: true)\n'
                         '  |> limit(n: 1)\n  |> keep(columns: ["_time", "_value"])')
                result = client.post(settings.url + '/api/v2/query', params={'org': settings.org},
                                     headers={**headers, 'Accept': 'application/csv',
                                              'Content-Type': 'application/vnd.flux'},
                                     content=query.encode())
            else:
                query = (f'SELECT {influx_identifier(field)} AS {influx_identifier("value")} '
                         f'FROM {influx_identifier(measurement)} '
                         f'WHERE "esp_id" = \'{esp_id}\' '
                         f'AND time >= now() - {settings.lookback_hours}h AND time <= now() '
                         'ORDER BY time DESC LIMIT 1')
                params = {'db': settings.database, 'q': query}
                if settings.retention_policy:
                    params['rp'] = settings.retention_policy
                result = client.get(settings.url + '/query', params=params,
                                    headers={**headers, 'Accept': 'application/json'})
            if result.status_code in {401, 403}:
                raise HTTPException(503, 'Revisa el token de lectura y sus permisos en InfluxDB')
            if result.status_code == 429:
                raise HTTPException(503, 'InfluxDB alcanzó su límite de consultas; intenta más tarde')
            result.raise_for_status()
            point = parse_flux(result.text) if settings.version == '2' else parse_influxql(result.json(), 'value')
        if point is None:
            return None
        now = datetime.now(timezone.utc)
        measured_at = datetime.fromisoformat(point[0].replace('Z', '+00:00'))
        value = float(point[1])
        if not math.isfinite(value) or measured_at.tzinfo is None or measured_at > now:
            raise ValueError('Invalid value or timestamp')
        return measured_at, value
    except httpx.TimeoutException:
        raise HTTPException(504, 'InfluxDB tardó demasiado en responder') from None
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, OverflowError, csv.Error) as exc:
        if result is not None:
            log.warning('InfluxDB respondió HTTP %s: %s', result.status_code,
                        provider_error_redacted(settings, result))
        else:
            log.warning('No se pudo conectar a InfluxDB (%s)', type(exc).__name__)
        raise HTTPException(502, 'No se pudo consultar InfluxDB; revisa versión, esquema y configuración') from None


def read_device_readings(branch_id, device_id, *, include_occupancy=True):
    """Live values for one authorized device, never another node's readings."""
    result = {'occupancy': None, 'temperature': None, 'humidity': None,
              'measuredAt': None, 'statuses': {}, 'errors': {}}
    try:
        settings = replace(InfluxSettings.from_env(), node_ids=(str(device_id),))
    except HTTPException:
        result['errors']['telemetry'] = 'No se pudo consultar la telemetría del equipo.'
        return result
    readers = [('temperature', read_temperature, 'temperature_c'),
               ('humidity', read_humidity, 'humidity_pct')]
    if include_occupancy:
        readers.insert(0, ('occupancy', read_occupancy, 'occupancy'))
    stamps = []
    for key, reader, attribute in readers:
        try:
            reading = reader(settings, branch_id)
            result[key] = getattr(reading, attribute)
            result['statuses'][key] = reading.status
            if reading.measured_at:
                stamps.append(reading.measured_at)
        except HTTPException:
            result['errors'][key] = 'No se pudo actualizar esta lectura.'
    result['measuredAt'] = max(stamps).isoformat() if stamps else None
    return result


def read_health(settings, esp_id):
    measurements = {'fps': 'cam_fps', 'heap': 'cam_heap', 'fails': 'cam_fails',
                    'uptime_s': 'cam_uptime', 'profile': 'cam_profile'}
    values = {}
    latest_time = None
    for key, measurement in measurements.items():
        point = _fetch_point_by_esp(settings, esp_id, measurement)
        if point is not None:
            values[key] = point[1]
            if latest_time is None or point[0] > latest_time:
                latest_time = point[0]
        else:
            values[key] = None
    age, status = _age_and_status(latest_time, 120)
    return HealthResponse(
        esp_id=UUID(str(esp_id)),
        fps=values.get('fps'),
        heap=int(values['heap']) if values.get('heap') is not None else None,
        fails=int(values['fails']) if values.get('fails') is not None else None,
        uptime_s=int(values['uptime_s']) if values.get('uptime_s') is not None else None,
        profile=int(values['profile']) if values.get('profile') is not None else None,
        measured_at=latest_time,
        age_seconds=age,
        stale_after_seconds=120,
        status=status,
    )


def _age_and_status(measured_at, stale_seconds):
    if measured_at is None:
        return None, 'no_data'
    age = max(0, int((datetime.now(timezone.utc) - measured_at).total_seconds()))
    return age, 'stale' if age >= stale_seconds else 'ok'


def read_temperature(settings, branch_id):
    point = _fetch_point(settings, branch_id, settings.measurement,
                         settings.temperature_field, 'temperature_c')
    measured_at = point[0] if point else None
    age, status = _age_and_status(measured_at, settings.stale_seconds)
    return TemperatureResponse(branch_id=branch_id,
                               temperature_c=float(point[1]) if point else None,
                               measured_at=measured_at, age_seconds=age,
                               stale_after_seconds=settings.stale_seconds, status=status)


def read_humidity(settings, branch_id):
    point = _fetch_point(settings, branch_id, settings.humidity_measurement,
                         settings.humidity_field, 'humidity_pct')
    if point is not None and not 0 <= point[1] <= 100:
        raise HTTPException(502, 'InfluxDB devolvió una humedad inválida')
    measured_at = point[0] if point else None
    age, status = _age_and_status(measured_at, settings.stale_seconds)
    return HumidityResponse(branch_id=branch_id,
                            humidity_pct=float(point[1]) if point else None,
                            measured_at=measured_at, age_seconds=age,
                            stale_after_seconds=settings.stale_seconds, status=status)


def read_occupancy(settings, branch_id):
    point = _fetch_point(settings, branch_id, settings.occupancy_measurement,
                         settings.occupancy_field, 'occupancy')
    if point is not None and (not point[1].is_integer() or not 0 <= point[1] <= 100):
        raise HTTPException(502, 'InfluxDB devolvió un aforo inválido')
    measured_at = point[0] if point else None
    age, status = _age_and_status(measured_at, settings.occupancy_stale_seconds)
    return OccupancyResponse(branch_id=branch_id,
                             occupancy=int(point[1]) if point else None,
                             measured_at=measured_at, age_seconds=age,
                             stale_after_seconds=settings.occupancy_stale_seconds,
                              status=status)


def _read_history(settings, branch_id, start, stop, window_seconds, measurement, field):
    """Serie agregada por franja; errores del proveedor -> HTTPException."""
    if settings.node_ids == ():
        return []
    headers = {'Authorization': 'Token ' + settings.token}
    result = None
    try:
        with httpx.Client(timeout=settings.timeout_seconds, follow_redirects=False) as client:
            if settings.version == '2':
                result = client.post(
                    settings.url + '/api/v2/query', params={'org': settings.org},
                    headers={**headers, 'Accept': 'application/csv',
                             'Content-Type': 'application/vnd.flux'},
                    content=history_flux(settings, branch_id, start, stop,
                                         window_seconds, measurement, field).encode())
            else:
                params = {'db': settings.database,
                          'q': history_influxql(settings, branch_id, start, stop,
                                                window_seconds, measurement, field)}
                if settings.retention_policy:
                    params['rp'] = settings.retention_policy
                result = client.get(settings.url + '/query', params=params,
                                    headers={**headers, 'Accept': 'application/json'})
            if result.status_code in {401, 403}:
                log.warning('InfluxDB rechazó el token de lectura (HTTP %s): %s',
                            result.status_code, provider_error_redacted(settings, result))
                raise HTTPException(503, 'Revisa el token de lectura y sus permisos en InfluxDB')
            if result.status_code == 429:
                log.warning('InfluxDB limitó las consultas (HTTP 429): %s',
                            provider_error_redacted(settings, result))
                raise HTTPException(503, 'InfluxDB alcanzó su límite de consultas; intenta más tarde')
            result.raise_for_status()
            return (parse_flux_history(result.text) if settings.version == '2'
                    else parse_influxql_history(result.json()))
    except httpx.TimeoutException:
        log.warning('InfluxDB no respondió en %s s', settings.timeout_seconds)
        raise HTTPException(504, 'InfluxDB tardó demasiado en responder') from None
    except (httpx.HTTPError, ValueError, KeyError, TypeError, AttributeError, OverflowError, csv.Error):
        if result is not None:
            log.warning('InfluxDB respondió HTTP %s al consultar historial: %s',
                        result.status_code, provider_error_redacted(settings, result))
        else:
            log.warning('No se pudo conectar a InfluxDB para el historial')
        raise HTTPException(502, 'No se pudo consultar InfluxDB; revisa versión, esquema y configuración') from None


def read_occupancy_history(settings, branch_id, start, stop, window_seconds):
    points = _read_history(settings, branch_id, start, stop, window_seconds,
                           settings.occupancy_measurement, settings.occupancy_field)
    buckets = []
    for measured_at, value in points:
        if not math.isfinite(value) or not 0 <= value <= 100:
            raise HTTPException(502, 'InfluxDB devolvió un aforo inválido')
        buckets.append(OccupancyBucket(time=measured_at, occupancy=round(value, 1)))
    return buckets


def read_battery(settings, branch_id, esp_id):
    """Último nivel y voltaje de batería del nodo (F-29)."""
    pct = _fetch_point_by_esp(settings, esp_id, BATTERY_PCT_MEASUREMENT)
    mv = _fetch_point_by_esp(settings, esp_id, BATTERY_MV_MEASUREMENT)
    if pct is not None and not 0 <= pct[1] <= 100:
        raise HTTPException(502, 'InfluxDB devolvió un nivel de batería inválido')
    if mv is not None and mv[1] < 0:
        raise HTTPException(502, 'InfluxDB devolvió un voltaje de batería inválido')
    measured_at = pct[0] if pct else (mv[0] if mv else None)
    age, status = _age_and_status(measured_at, BATTERY_STALE_SECONDS)
    return BatteryResponse(
        branch_id=branch_id, device_id=UUID(str(esp_id)),
        battery_pct=round(pct[1], 1) if pct else None,
        voltage_mv=round(mv[1], 1) if mv else None,
        measured_at=measured_at, age_seconds=age,
        stale_after_seconds=BATTERY_STALE_SECONDS, status=status,
        low=bool(pct and pct[1] < BATTERY_LOW_PCT))


def read_battery_history(settings, branch_id, esp_id, start, stop, window_seconds):
    filtered = replace(settings, node_ids=(str(esp_id),))
    points = _read_history(filtered, branch_id, start, stop, window_seconds,
                           BATTERY_PCT_MEASUREMENT, 'value')
    buckets = []
    for measured_at, value in points:
        if not math.isfinite(value) or not 0 <= value <= 100:
            raise HTTPException(502, 'InfluxDB devolvió un nivel de batería inválido')
        buckets.append(BatteryBucket(time=measured_at, battery_pct=round(value, 1)))
    return buckets


def read_roi_occupancy(settings, branch_id, roi_id, context):
    config = context.get('config_version')
    calibration = context.get('calibration_version')
    valid = (context.get('calibration_status') == 'calibrated'
             and config is not None and calibration is not None
             and context.get('camera_node_id') is not None)
    point = None
    moved = None
    if valid:
        filtered = replace(settings, node_ids=(str(context['camera_node_id']),),
                           roi_id=str(roi_id), roi_config_version=config,
                           roi_calibration_version=calibration)
        point = _fetch_point(filtered, branch_id, 'roi_occ', 'value', 'occupancy')
        try:
            # Serie opcional: nodos sin Fase 6 no la publican. Un fallo aquí no
            # debe romper la lectura de ocupación que ya se obtuvo.
            moved = _fetch_point(filtered, branch_id, 'cam_moved', 'value', 'cam_moved_at')
        except HTTPException as exc:
            log.warning('No se pudo consultar cam_moved del ROI %s: %s', roi_id, exc.detail)
    if point is not None and (not point[1].is_integer() or not 0 <= point[1] <= 100):
        raise HTTPException(502, 'InfluxDB devolvió una ocupación de zona inválida')
    received_at = point[0] if point else None
    age, status = _age_and_status(received_at, 60)
    cam_moved = False
    cam_moved_at = None
    if moved is not None and moved[1].is_integer() and moved[1] == 1:
        # El aviso solo sigue vigente si no llegó una medición después: el nodo
        # reanuda roi_occ tras la recuperación, sin un evento de "fin".
        if received_at is None or moved[0] > received_at:
            cam_moved = True
            cam_moved_at = moved[0]
    return RoiOccupancyResponse(
        branch_id=branch_id, roi_id=roi_id, occupancy_pct=int(point[1]) if point else None,
        config_version=config, calibration_version=calibration,
        received_at=received_at, age_seconds=age, stale_after_seconds=60, status=status,
        cam_moved=cam_moved, cam_moved_at=cam_moved_at)


def can_read_branch(user, branch):
    role = user['role'].lower()
    return (user['is_superuser'] or (user['organization_id'] == branch['organization_id']
            and (role in {'owner', 'gerencia'} or user['branch_id'] == branch['id'])))


def create_router(current_user, get_connection):
    router = APIRouter(tags=['Telemetry'])

    @router.get('/telemetry/branches')
    def branches(response: Response, user=Depends(current_user)):
        with get_connection() as connection:
            rows = connection.execute('''SELECT b.id,b.name,b.organization_id,
                    b.timezone,b.business_category,b.opening_time,b.closing_time,
                    b.operating_days,b.is_temporarily_closed,
                    COALESCE((SELECT bool_or(g.is_online) FROM gateway g
                              WHERE g.branch_id=b.id AND g.is_active),FALSE) AS is_online
                FROM branch b
                JOIN organization o ON o.id=b.organization_id
                WHERE b.is_active AND o.is_active AND (%s OR (b.organization_id=%s
                    AND (%s OR b.id=%s))) ORDER BY b.created_at ASC,b.id ASC''',
                (user['is_superuser'], user['organization_id'], user['role'].lower() in {'owner', 'gerencia'},
                 user['branch_id'])).fetchall()
        response.headers['Cache-Control'] = 'no-store'
        items = []
        for row in rows:
            sched = evaluate_branch_schedule(row)
            gateway_online = bool(row['is_online'])
            items.append({
                'id': str(row['id']),
                'name': row['name'],
                'is_online': gateway_online and (sched['is_open'] is not False),
                'gateway_online': gateway_online,
                'is_open': sched['is_open'],
                'schedule_status': sched['schedule_status'],
                'schedule_label': sched['schedule_label'],
                'opening_time': sched['opening_time'],
                'closing_time': sched['closing_time'],
                'timezone': row.get('timezone'),
                'business_category': row.get('business_category'),
            })
        return items

    def authorized_branch(branch_id, user):
        with get_connection() as connection:
            branch = connection.execute('''SELECT b.id,b.organization_id FROM branch b
                JOIN organization o ON o.id=b.organization_id
                WHERE b.id=%s AND b.is_active AND o.is_active''', (branch_id,)).fetchone()
        if not branch:
            raise HTTPException(404, 'Sucursal no encontrada o inactiva')
        if not can_read_branch(user, branch):
            raise HTTPException(403, 'No tienes acceso a la telemetría de esta sucursal')

    def registered_settings(branch_id):
        with get_connection() as connection:
            nodes = connection.execute('''SELECT n.id FROM esp32_node n
                JOIN gateway g ON g.id=n.gateway_id
                WHERE g.branch_id=%s AND g.is_active AND n.node_code IS NOT NULL
                  AND n.registration_status='registered' ''', (branch_id,)).fetchall()
        return replace(InfluxSettings.from_env(), node_ids=tuple(str(n['id']) for n in nodes))

    def registered_device(branch_id, device_id):
        with get_connection() as connection:
            node = connection.execute(
                '''SELECT n.id FROM esp32_node n JOIN gateway g ON g.id=n.gateway_id
                   WHERE n.id=%s AND g.branch_id=%s AND g.is_active
                     AND n.node_code IS NOT NULL AND n.registration_status='registered' ''',
                (device_id, branch_id)).fetchone()
        if not node:
            raise HTTPException(404, 'Dispositivo no encontrado en esta sucursal')
        return str(node['id'])

    def history_range(start, end, window):
        def utc(value):
            return (value.replace(tzinfo=timezone.utc) if value.tzinfo is None
                    else value.astimezone(timezone.utc))

        stop = utc(end or datetime.now(timezone.utc))
        begin = utc(start or stop - timedelta(hours=24))
        if begin >= stop:
            raise HTTPException(422, 'El rango debe tener inicio anterior al fin')
        if stop - begin > timedelta(days=31):
            raise HTTPException(422, 'El rango máximo es de 31 días')
        return begin, stop, {'15m': 900, '1h': 3600, '6h': 21600, '1d': 86400}[window]

    @router.get('/branches/{branch_id}/telemetry/temperature/latest', response_model=TemperatureResponse)
    def latest(branch_id: UUID, response: Response, user=Depends(current_user)):
        authorized_branch(branch_id, user)
        response.headers['Cache-Control'] = 'no-store'
        return read_temperature(registered_settings(branch_id), branch_id)

    @router.get('/branches/{branch_id}/telemetry/humidity/latest', response_model=HumidityResponse)
    def latest_humidity(branch_id: UUID, response: Response, user=Depends(current_user)):
        authorized_branch(branch_id, user)
        response.headers['Cache-Control'] = 'no-store'
        return read_humidity(registered_settings(branch_id), branch_id)

    @router.get('/branches/{branch_id}/telemetry/occupancy/latest', response_model=OccupancyResponse)
    def latest_occupancy(branch_id: UUID, response: Response, user=Depends(current_user)):
        authorized_branch(branch_id, user)
        response.headers['Cache-Control'] = 'no-store'
        return read_occupancy(registered_settings(branch_id), branch_id)

    @router.get('/branches/{branch_id}/telemetry/occupancy/history',
                response_model=OccupancyHistoryResponse)
    def occupancy_history(branch_id: UUID, response: Response,
                          start: datetime | None = None, end: datetime | None = None,
                          window: str = Query('1h', pattern='^(15m|1h|6h|1d)$'),
                          user=Depends(current_user)):
        """Histórico de aforo por franja (F-24). Fechas ISO 8601; sin zona se asume UTC."""
        authorized_branch(branch_id, user)
        response.headers['Cache-Control'] = 'no-store'
        begin, stop, seconds = history_range(start, end, window)
        return OccupancyHistoryResponse(
            branch_id=branch_id, start=begin, end=stop, window_seconds=seconds,
            points=read_occupancy_history(registered_settings(branch_id), branch_id,
                                          begin, stop, seconds))

    @router.get('/branches/{branch_id}/devices/{device_id}/battery/latest',
                response_model=BatteryResponse)
    def battery_latest(branch_id: UUID, device_id: UUID, response: Response,
                       user=Depends(current_user)):
        """Último nivel de batería del nodo de aforo (F-29)."""
        authorized_branch(branch_id, user)
        esp_id = registered_device(branch_id, device_id)
        response.headers['Cache-Control'] = 'no-store'
        return read_battery(registered_settings(branch_id), branch_id, esp_id)

    @router.get('/branches/{branch_id}/devices/{device_id}/battery/history',
                response_model=BatteryHistoryResponse)
    def battery_history(branch_id: UUID, device_id: UUID, response: Response,
                        start: datetime | None = None, end: datetime | None = None,
                        window: str = Query('1h', pattern='^(15m|1h|6h|1d)$'),
                        user=Depends(current_user)):
        """Histórico de batería por franja. Fechas ISO 8601; sin zona se asume UTC."""
        authorized_branch(branch_id, user)
        esp_id = registered_device(branch_id, device_id)
        response.headers['Cache-Control'] = 'no-store'
        begin, stop, seconds = history_range(start, end, window)
        return BatteryHistoryResponse(
            branch_id=branch_id, device_id=device_id, start=begin, end=stop,
            window_seconds=seconds,
            points=read_battery_history(registered_settings(branch_id), branch_id,
                                        esp_id, begin, stop, seconds))

    @router.get('/branches/{branch_id}/devices/{device_id}/health', response_model=HealthResponse)
    def device_health(branch_id: UUID, device_id: UUID, response: Response, user=Depends(current_user)):
        with get_connection() as connection:
            node = connection.execute(
                '''SELECT n.id FROM esp32_node n JOIN gateway g ON g.id=n.gateway_id
                   WHERE n.id=%s AND g.branch_id=%s AND g.is_active
                     AND n.node_code IS NOT NULL AND n.registration_status='registered' ''',
                (device_id, branch_id)).fetchone()
        if not node:
            raise HTTPException(404, 'Dispositivo no encontrado en esta sucursal')
        authorized_branch(branch_id, user)
        response.headers['Cache-Control'] = 'no-store'
        return read_health(InfluxSettings.from_env(), str(device_id))

    @router.get('/branches/{branch_id}/rois/{roi_id}/occupancy/latest',
                response_model=RoiOccupancyResponse)
    def roi_occupancy(branch_id: UUID, roi_id: UUID, response: Response,
                      user=Depends(current_user)):
        authorized_branch(branch_id, user)
        with get_connection() as connection:
            context = connection.execute(
                '''SELECT s.camera_node_id, s.roi_applied_version AS config_version,
                          c.calibration_version, r.calibration_status
                   FROM roi r JOIN shelf s ON s.id=r.shelf_id
                   LEFT JOIN roi_calibration_session c
                     ON c.id=r.active_calibration_id AND c.state='active'
                       AND c.config_version=s.roi_applied_version
                   JOIN esp32_node n ON n.id=s.camera_node_id
                   JOIN gateway g ON g.id=n.gateway_id AND g.is_active
                   WHERE r.id=%s AND s.branch_id=%s AND r.is_active
                     AND n.node_code IS NOT NULL AND n.registration_status='registered' ''',
                (roi_id, branch_id)).fetchone()
        if not context:
            raise HTTPException(404, 'Zona no disponible en esta sucursal')
        response.headers['Cache-Control'] = 'no-store'
        return read_roi_occupancy(InfluxSettings.from_env(), branch_id, roi_id, context)

    return router

"""Fase 7B — muestreo adaptativo de la ESP32-CAM según el aforo.

El nodo de aforo mide y publica telemetría; el backend decide el perfil y lo
envía a cada ``shelf_cam`` de la sucursal con ``cfg.set`` (WSS → RPi → MQTT).
El perfil solo cambia **cuándo se publica** ``roi_occ``: la captura/análisis
local queda en 5 s y el cálculo sigue siendo el de Fase 6 (mediana, histéresis
y latido). Un dato ausente o vencido nunca se convierte en "agotado" ni en un
perfil rápido supuesto: cae al perfil base de 5 s por fail-safe (TTL).
"""
import asyncio
import logging
import time
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field

from .devices import require_branch
from .permissions import require_branch_actor
from .telemetry import InfluxSettings, read_occupancy

log = logging.getLogger(__name__)

# publicación hacia la RPi/InfluxDB; el análisis local del nodo es fijo a 5 s.
PROFILES = {
    'high': {'interval_s': 15, 'ttl_s': 60},
    'normal': {'interval_s': 120, 'ttl_s': 60},
    'low': {'interval_s': 300, 'ttl_s': 60},
    'base': {'interval_s': 5, 'ttl_s': 60},
}
LOW_RATIO_PCT = 20          # por debajo de este % de capacidad = aforo bajo
MIN_DWELL_SECONDS = 60      # bajar de perfil exige que la condición se mantenga
SCAN_INTERVAL_SECONDS = 30
# Re-enviar el perfil vigente antes del TTL de 60 s: si la cámara reinicia
# vuelve a base (5 s) y el backend no debe esperar a que cambie el aforo.
REASSERT_SECONDS = SCAN_INTERVAL_SECONDS
Profile = Literal['high', 'normal', 'low', 'base']


class ProfileBody(BaseModel):
    model_config = ConfigDict(extra='forbid')
    profile: Profile


def classify_level(occupancy, capacity, near_pct, status):
    """Aforo → perfil. ``status`` distinto de ``ok`` cae a base (fail-safe)."""
    if status != 'ok' or occupancy is None:
        return 'base'
    try:
        capacity = float(capacity)
        near_pct = float(near_pct)
    except (TypeError, ValueError):
        return 'base'
    if not (capacity > 0 and 0 < near_pct <= 100):
        return 'base'
    ratio = max(0.0, float(occupancy)) / capacity * 100.0
    if ratio >= near_pct:
        return 'high'
    if ratio <= LOW_RATIO_PCT:
        return 'low'
    return 'normal'


def profile_for(level):
    """Devuelve el perfil con intervalo y TTL; nunca expone estado inventado."""
    if level not in PROFILES:
        raise ValueError('Perfil desconocido')
    return {'level': level, **PROFILES[level]}


def _node_rows(connection, branch_id):
    return connection.execute(
        '''SELECT n.id AS node_id, g.rpi_identifier
             FROM shelf s
             JOIN esp32_node n ON n.id=s.camera_node_id
             LEFT JOIN gateway g ON g.id=n.gateway_id AND g.is_active
            WHERE s.branch_id=%s AND s.is_active
              AND n.node_code IS NOT NULL AND n.registration_status='registered'
            ORDER BY n.id''', (branch_id,)).fetchall()


async def send_profile(get_connection, hub, branch_id, level, *, reader=None,
                       settings=None, node_id=None):
    """Envía ``cfg.set`` a las cámaras de la sucursal; devuelve un resultado por nodo."""
    config = profile_for(level)
    with get_connection() as connection:
        rows = _node_rows(connection, branch_id)
    results = []
    for row in rows:
        if node_id is not None and str(row['node_id']) != str(node_id):
            continue
        gateway = row['rpi_identifier']
        if not gateway:
            results.append({'node_id': str(row['node_id']), 'ok': False,
                            'error': 'Gateway no disponible'})
            continue
        payload = {
            'branch_id': str(branch_id), 'node_id': str(row['node_id']),
            'module': 'shelf_cam', 'req_id': str(uuid4()),
            'seq': int(time.time()), 'profile': config['level'],
            'interval_s': config['interval_s'], 'ttl_s': config['ttl_s'],
        }
        try:
            outcome = await hub.send(gateway, 'cfg.set', payload=payload)
            results.append({'node_id': str(row['node_id']),
                            'ok': bool(outcome and outcome.get('ok')),
                            'result': outcome, 'req_id': payload['req_id']})
        except HTTPException as exc:
            results.append({'node_id': str(row['node_id']), 'ok': False,
                            'error': exc.detail, 'req_id': payload['req_id']})
    return {'profile': config, 'nodes': results}


def create_router(current_user, get_connection, hub, reader=None, settings=None):
    router = APIRouter(tags=['Occupancy sampling profile'])
    read = reader or read_occupancy

    # Resolución perezosa: crear el router no debe exigir credenciales de
    # InfluxDB (main.py se importa en tests y en el arranque sin configurar).
    def influx_settings():
        return settings or InfluxSettings.from_env()

    @router.get('/branches/{branch_id}/occupancy/level')
    def read_level(branch_id: UUID, response: Response, user=Depends(current_user)):
        with get_connection() as connection:
            require_branch_actor(connection, branch_id, user, admin=True, staff=True)
            branch = connection.execute(
                'SELECT max_capacity_people, occupancy_near_pct FROM branch WHERE id=%s',
                (branch_id,)).fetchone()
        try:
            occupancy = read(influx_settings(), branch_id)
            status = occupancy.status
            measured = occupancy.occupancy
            age = occupancy.age_seconds
        except HTTPException as exc:
            if exc.status_code != 503:
                raise
            occupancy, status, measured, age = None, 'no_data', None, None
        level = classify_level(measured, branch['max_capacity_people'],
                               branch['occupancy_near_pct'], status)
        response.headers['Cache-Control'] = 'no-store'
        return {'branch_id': str(branch_id), **profile_for(level),
                'occupancy': measured, 'capacity': branch['max_capacity_people'],
                'near_pct': float(branch['occupancy_near_pct']),
                'age_seconds': age, 'status': status,
                'evaluated_at': datetime.now(timezone.utc).isoformat()}

    @router.post('/branches/{branch_id}/occupancy/profile')
    async def set_profile(branch_id: UUID, body: ProfileBody,
                          user=Depends(current_user)):
        with get_connection() as connection:
            require_branch_actor(connection, branch_id, user, admin=True)
        return await send_profile(get_connection, hub, branch_id,
                                  body.profile, reader=read,
                                  settings=influx_settings())

    return router


async def monitor(get_connection, hub, stop, reader=None, settings=None,
                  interval=SCAN_INTERVAL_SECONDS):
    """Evalúa el aforo periódicamente y aplica cambios de perfil.

    Sube rápido (high) y baja lento (los demás) para evitar parpadeo; un error
    de lectura cae a ``base`` solo mientras dure, sin borrar el último perfil.
    El perfil vigente se re-afirma cada ``REASSERT_SECONDS`` para recuperar una
    cámara que reinició y volvió a base. El timestamp de permanencia (bajada
    lenta) es independiente del último envío.
    """
    read = reader or read_occupancy
    # Igual que en el router: la resolución es perezosa para no romper la
    # importación de main.py cuando aún no hay credenciales de InfluxDB.
    influx = settings
    last = {}
    while not stop.is_set():
        try:
            with get_connection() as connection:
                branches = connection.execute(
                    'SELECT id FROM branch WHERE is_active').fetchall()
            for branch in branches:
                branch_id = branch['id']
                try:
                    with get_connection() as connection:
                        row = connection.execute(
                            'SELECT max_capacity_people, occupancy_near_pct '
                            'FROM branch WHERE id=%s', (branch_id,)).fetchone()
                        if not row:
                            continue
                    resolved = influx or InfluxSettings.from_env()
                    occupancy = await asyncio.to_thread(read, resolved, branch_id)
                    level = classify_level(occupancy.occupancy,
                                           row['max_capacity_people'],
                                           row['occupancy_near_pct'],
                                           occupancy.status)
                except Exception:
                    log.exception('No se pudo evaluar el aforo de la sucursal %s', branch_id)
                    continue
                now = time.monotonic()
                previous = last.get(branch_id)
                if previous:
                    prev_level, changed_at, sent_at = previous
                    if prev_level == level:
                        if now - sent_at < REASSERT_SECONDS:
                            continue
                    elif (level != 'high'
                          and now - changed_at < MIN_DWELL_SECONDS):
                        continue
                    changed_at = now if prev_level != level else changed_at
                else:
                    changed_at = now
                await send_profile(get_connection, hub, branch_id, level,
                                   reader=read, settings=influx)
                last[branch_id] = (level, changed_at, now)
                log.info('Perfil de muestreo aplicado: branch=%s level=%s interval_s=%s',
                         branch_id, level, PROFILES[level]['interval_s'])
        except Exception:
            log.exception('No se pudo actualizar el perfil de muestreo')
        try:
            await asyncio.wait_for(stop.wait(), interval)
        except asyncio.TimeoutError:
            pass

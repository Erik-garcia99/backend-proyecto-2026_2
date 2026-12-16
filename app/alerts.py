"""Bandeja Must. Nunca interpreta ausencia de lecturas como agotado.

Productores activos: heartbeat firmado de nodos (F-26), batería baja (F-27) y
ambiente fuera de rango (F-05). Los datos de ambiente se leen de InfluxDB; si no
hay lectura fresca no se abre ni se cierra ningún episodio.
"""
import asyncio
import logging
import math
import os
import time
from datetime import datetime, timezone
from typing import Literal, get_args
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from psycopg.types.json import Jsonb

log = logging.getLogger(__name__)
AlertType = Literal['stock_low', 'stock_empty', 'discrepancy', 'environment',
                    'battery_low', 'node_offline', 'gateway_offline']
TYPES = list(get_args(AlertType))
ACTIVE = ('open', 'acknowledged')
HEARTBEAT_TIMEOUT = 45
MONITOR_INTERVAL = 10
BATTERY_LOW_PCT = 20
BATTERY_SCAN_INTERVAL = 300
monitor_health = {'last_success_at': None, 'error': False}

# Ambiente (F-05): umbrales configurables por variable de entorno.
ENVIRONMENT_SCAN_INTERVAL = 60
environment_health = {'last_success_at': None, 'error': False}
environment_enabled = False


def _env_number(name, default):
    """Lee un umbral numérico sin tumbar el servicio por un valor inválido."""
    try:
        value = float(os.getenv(name, default))
    except (TypeError, ValueError):
        return float(default)
    return value if math.isfinite(value) else float(default)


ENVIRONMENT_TEMP_MAX_C = _env_number('ENVIRONMENT_TEMP_MAX_C', 40)
ENVIRONMENT_HUMIDITY_MAX_PCT = _env_number('ENVIRONMENT_HUMIDITY_MAX_PCT', 80)


def staff_branch(connection, branch_id, user):
    role = user.get('role', '').lower()
    if role not in {'sudo', 'owner', 'gerencia', 'manager', 'rh', 'employee', 'staff'}:
        raise HTTPException(403, 'Alertas es exclusivo para personal autorizado')
    branch = connection.execute(
        """SELECT b.id, b.organization_id FROM branch b
           JOIN organization o ON o.id=b.organization_id
           WHERE b.id=%s AND b.is_active AND o.is_active""", (branch_id,)).fetchone()
    if not branch:
        raise HTTPException(404, 'Sucursal no encontrada o inactiva')
    if user.get('is_superuser'):
        return branch
    if user.get('organization_id') == branch['organization_id'] and (
            role in {'owner', 'gerencia'} or user.get('branch_id') == branch_id):
        return branch
    raise HTTPException(403, 'No tienes permisos sobre esta sucursal')


def stock_alerts_enabled(connection, user):
    """Toggle 'Stock bajo' de Ajustes → Notificaciones; por defecto activo.

    Las preferencias son individuales: un empleado que las desactiva deja de
    ver `stock_low`/`stock_empty` en su bandeja; el productor sigue creando
    los episodios para los demás usuarios de la sucursal.
    """
    try:
        row = connection.execute(
            'SELECT low_stock FROM user_preference WHERE user_id=%s',
            (user['id'],)).fetchone()
    except Exception:
        # Si la migración de preferencias aún no está aplicada, la bandeja no
        # debe romperse: se muestran las alertas y se registra el aviso.
        rollback = getattr(connection, 'rollback', None)
        if rollback:
            rollback()
        log.warning('No se pudo leer la preferencia low_stock; se muestran alertas')
        return True
    return bool(row['low_stock']) if row else True


def heartbeat_condition(last_heartbeat, now):
    """None = fuente desconocida; no genera ni recupera un episodio."""
    if last_heartbeat is None or last_heartbeat > now:
        return None
    return (now - last_heartbeat).total_seconds() >= HEARTBEAT_TIMEOUT


def episode(connection, *, branch_id, node_id, gateway_id, condition, metadata,
            alert_type, severity, message, recovered_message, key):
    """Serializado por clave, durable y transaccional junto con su bitácora."""
    if condition is None:
        return
    connection.execute('SELECT pg_advisory_xact_lock(hashtextextended(%s, 0))', (key,))
    existing = connection.execute(
        """SELECT id FROM alert WHERE branch_id=%s AND dedupe_key=%s
           AND status IN ('open','acknowledged') FOR UPDATE""",
        (branch_id, key)).fetchone()
    if condition and not existing:
        row = connection.execute(
            """INSERT INTO alert(branch_id, alert_type, severity, node_id, gateway_id,
                 message, metadata, dedupe_key)
               VALUES(%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id""",
            (branch_id, alert_type, severity, node_id, gateway_id, message,
             Jsonb(metadata), key)).fetchone()
        event, text = 'alert.opened', message
    elif not condition and existing:
        # No se cierra por reconocimiento manual: solo cuando la causa desaparece.
        row = existing
        connection.execute(
            """UPDATE alert SET status='resolved', resolved_at=NOW()
               WHERE branch_id=%s AND dedupe_key=%s AND status IN ('open','acknowledged')""",
            (branch_id, key))
        event, text = 'alert.recovered', recovered_message
    else:
        return
    connection.execute(
        """INSERT INTO system_log(branch_id,node_id,gateway_id,category,severity,
             event_type,message,metadata) VALUES(%s,%s,%s,'alerts','info',%s,%s,%s)""",
        (branch_id, node_id, gateway_id, event, text,
         Jsonb({'alert_id': str(row['id']), **metadata})))


def scan_heartbeats(get_connection):
    with get_connection() as connection:
        # Bloquear presencia evita resolver usando una lectura previa a un heartbeat.
        rows = connection.execute(
            """SELECT n.id,n.gateway_id,n.name,n.last_heartbeat_at,g.branch_id
               FROM esp32_node n JOIN gateway g ON g.id=n.gateway_id
               JOIN branch b ON b.id=g.branch_id
               JOIN organization o ON o.id=b.organization_id
               WHERE n.node_code IS NOT NULL AND n.registration_status='registered'
                 AND g.is_active AND b.is_active AND o.is_active
               ORDER BY n.id FOR UPDATE OF n""").fetchall()
        now = datetime.now(timezone.utc)
        for row in rows:
            stamp = row['last_heartbeat_at']
            episode(connection, branch_id=row['branch_id'], node_id=row['id'],
                    gateway_id=row['gateway_id'],
                    condition=heartbeat_condition(stamp, now),
                    metadata={'source': 'signed_node_heartbeat', 'node_name': row['name'],
                              'last_heartbeat_at': stamp.isoformat() if stamp else None},
                    alert_type='node_offline', severity='warning',
                    message='No se recibió heartbeat del nodo durante al menos 45 segundos',
                    recovered_message='Se volvió a recibir heartbeat del nodo',
                    key=f'heartbeat:{row["id"]}')
        connection.commit()


def scan_batteries(get_connection, read_pct):
    """Lee la batería de los nodos de aforo y abre/cierra su alerta <20 %."""
    with get_connection() as connection:
        rows = connection.execute(
            """SELECT n.id,n.gateway_id,n.name,g.branch_id
               FROM esp32_node n JOIN gateway g ON g.id=n.gateway_id
               JOIN branch b ON b.id=g.branch_id
               JOIN organization o ON o.id=b.organization_id
               WHERE n.node_code IS NOT NULL AND n.registration_status='registered'
                 AND n.node_type='access_counter'
                 AND g.is_active AND b.is_active AND o.is_active
               ORDER BY n.id FOR UPDATE OF n""").fetchall()
        for row in rows:
            try:
                pct = read_pct(str(row['id']), row['branch_id'])
            except Exception:
                log.warning('No se pudo leer la batería del nodo %s', row['id'])
                continue
            if pct is None:
                continue
            connection.execute('UPDATE esp32_node SET battery_level_pct=%s WHERE id=%s',
                               (pct, row['id']))
            episode(connection, branch_id=row['branch_id'], node_id=row['id'],
                    gateway_id=row['gateway_id'], condition=pct < BATTERY_LOW_PCT,
                    metadata={'source': 'battery_telemetry', 'node_name': row['name'],
                              'battery_pct': pct},
                    alert_type='battery_low', severity='warning',
                    message=f'Batería del nodo baja ({pct:.0f} %)',
                    recovered_message='La batería del nodo volvió a un nivel normal',
                    key=f'battery:{row["id"]}')
        connection.commit()


def environment_exceeded(temperature_c, humidity_pct,
                         temp_max=ENVIRONMENT_TEMP_MAX_C,
                         humidity_max=ENVIRONMENT_HUMIDITY_MAX_PCT):
    """Variables fuera de rango. Los umbrales son estrictos (>), no inclusivos."""
    exceeded = []
    if temperature_c is not None and temperature_c > temp_max:
        exceeded.append('temperature')
    if humidity_pct is not None and humidity_pct > humidity_max:
        exceeded.append('humidity')
    return exceeded


def scan_environment(get_connection, read_environment):
    """Abre o cierra el episodio de ambiente de cada sucursal con lectura fresca."""
    with get_connection() as connection:
        rows = connection.execute(
            """SELECT DISTINCT ON (b.id) b.id AS branch_id, n.id AS node_id, n.gateway_id
               FROM branch b
               JOIN organization o ON o.id=b.organization_id
               JOIN gateway g ON g.branch_id=b.id AND g.is_active
               JOIN esp32_node n ON n.gateway_id=g.id
               WHERE b.is_active AND o.is_active
                 AND n.node_code IS NOT NULL AND n.registration_status='registered'
                 AND n.node_type IN ('access_counter','environment')
               ORDER BY b.id, n.created_at""").fetchall()
        for row in rows:
            try:
                reading = read_environment(str(row['branch_id']))
            except Exception:
                log.warning('No se pudo leer el ambiente de la sucursal %s', row['branch_id'])
                continue
            if not reading or reading.get('status') != 'ok':
                # Sin lectura fresca no se abre ni se cierra nada.
                continue
            temperature = reading.get('temperature_c')
            humidity = reading.get('humidity_pct')
            exceeded = environment_exceeded(temperature, humidity)
            measured_at = reading.get('measured_at')
            metadata = {
                'source': 'environment_monitor',
                'temperature_c': temperature,
                'humidity_pct': humidity,
                'measured_at': measured_at.isoformat() if measured_at else None,
                'thresholds': {'temperature_c': ENVIRONMENT_TEMP_MAX_C,
                               'humidity_pct': ENVIRONMENT_HUMIDITY_MAX_PCT},
            }
            details = []
            if 'temperature' in exceeded:
                details.append(f'{temperature:.1f} °C')
            if 'humidity' in exceeded:
                details.append(f'{humidity:.1f} % de humedad')
            episode(connection, branch_id=row['branch_id'], node_id=row['node_id'],
                    gateway_id=row['gateway_id'], condition=bool(details),
                    metadata=metadata, alert_type='environment',
                    severity='critical' if 'temperature' in exceeded else 'warning',
                    message='Ambiente fuera de rango: ' + ' y '.join(details),
                    recovered_message='Temperatura y humedad volvieron a un rango normal',
                    key=f'environment:{row["branch_id"]}')
        connection.commit()


async def monitor(get_connection, stop, battery_reader=None, environment_reader=None):
    global environment_enabled
    monitor_health.update(last_success_at=None, error=False)
    environment_enabled = environment_reader is not None
    environment_health.update(last_success_at=None, error=False)
    last_battery = 0.0
    last_environment = 0.0
    while not stop.is_set():
        try:
            await asyncio.to_thread(scan_heartbeats, get_connection)
            monitor_health.update(last_success_at=datetime.now(timezone.utc), error=False)
        except Exception:
            monitor_health['error'] = True
            log.exception('No se pudo evaluar la presencia de nodos para Alertas')
        now = time.monotonic()
        if battery_reader is not None and now - last_battery >= BATTERY_SCAN_INTERVAL:
            last_battery = now
            try:
                await asyncio.to_thread(scan_batteries, get_connection, battery_reader)
            except Exception:
                log.exception('No se pudo evaluar la batería de los nodos para Alertas')
        if environment_reader is not None and now - last_environment >= ENVIRONMENT_SCAN_INTERVAL:
            last_environment = now
            try:
                await asyncio.to_thread(scan_environment, get_connection, environment_reader)
                environment_health.update(last_success_at=datetime.now(timezone.utc), error=False)
            except Exception:
                environment_health['error'] = True
                log.exception('No se pudo evaluar el ambiente para Alertas')
        try:
            await asyncio.wait_for(stop.wait(), MONITOR_INTERVAL)
        except asyncio.TimeoutError:
            pass


def create_router(current_user, get_connection):
    router = APIRouter(tags=['Alerts'])

    @router.get('/branches/{branch_id}/alert-locations')
    def locations(branch_id: UUID, response: Response, user=Depends(current_user)):
        with get_connection() as connection:
            staff_branch(connection, branch_id, user)
            rows = connection.execute(
                """SELECT s.id,s.name,s.location_label,l.node_id,l.led_index,
                     l.name AS light_name,n.name AS node_name,n.id AS confirmed_node_id
                   FROM shelf s LEFT JOIN led_guide_point l ON l.shelf_id=s.id
                   LEFT JOIN esp32_node n ON n.id=l.node_id AND n.node_type='guide'
                     AND n.node_code IS NOT NULL AND n.registration_status='registered'
                     AND EXISTS (SELECT 1 FROM gateway g WHERE g.id=n.gateway_id
                       AND g.branch_id=s.branch_id AND g.is_active)
                   WHERE s.branch_id=%s AND s.is_active
                   ORDER BY s.name,s.id,l.node_id,l.led_index""", (branch_id,)).fetchall()
        shelves = {}
        for row in rows:
            shelf = shelves.setdefault(str(row['id']), {
                'id': row['id'], 'name': row['name'],
                'location': row['location_label'], 'lights': []})
            if row['confirmed_node_id']:
                shelf['lights'].append({'node_id': row['node_id'], 'node_name': row['node_name'] or 'Nodo guía',
                                        'channel': row['led_index'], 'name': row['light_name']})
        response.headers['Cache-Control'] = 'no-store'
        return list(shelves.values())

    @router.get('/branches/{branch_id}/alerts')
    def list_alerts(branch_id: UUID, response: Response,
                    status: Literal['active', 'all', 'resolved'] = 'active',
                    alert_type: AlertType | None = None,
                    severity: Literal['info', 'warning', 'critical'] | None = None,
                    node_id: UUID | None = None, product_id: UUID | None = None,
                    since: datetime | None = None, until: datetime | None = None,
                    offset: int = Query(0, ge=0, le=100000),
                    limit: int = Query(50, ge=1, le=100), user=Depends(current_user)):
        if any(value and value.tzinfo is None for value in (since, until)):
            raise HTTPException(422, 'Las fechas deben incluir zona horaria')
        if since and until and since > until:
            raise HTTPException(422, 'El inicio debe ser anterior al final')
        clauses, args = ['branch_id=%s', 'alert_type=ANY(%s)'], [branch_id, TYPES]
        if status == 'active':
            clauses.append("status IN ('open','acknowledged')")
        elif status == 'resolved':
            clauses.append("status='resolved'")
        for column, value in [('alert_type', alert_type), ('severity', severity), ('node_id', node_id)]:
            if value is not None:
                clauses.append(f'{column}=%s')
                args.append(value)
        if product_id:
            clauses.append("metadata->>'product_id'=%s")
            args.append(str(product_id))
        for op, value in [('>=', since), ('<=', until)]:
            if value:
                clauses.append(f'triggered_at {op} %s')
                args.append(value)
        with get_connection() as connection:
            staff_branch(connection, branch_id, user)
            if not stock_alerts_enabled(connection, user):
                clauses.append("alert_type NOT IN ('stock_low','stock_empty')")
            rows = connection.execute(
                f"""SELECT * FROM alert WHERE {' AND '.join(clauses)}
                    ORDER BY triggered_at DESC,id DESC LIMIT %s OFFSET %s""",
                tuple(args + [limit + 1, offset])).fetchall()
        response.headers['Cache-Control'] = 'no-store'
        # Salud de los productores: heartbeat, visual de F-18 y ambiente de F-05.
        from . import visual_alerts
        sources = {
            'node_offline': 'signed_heartbeat_monitor',
            'stock_low': 'roi_state_monitor',
            'stock_empty': 'roi_state_monitor',
            'environment': 'environment_monitor' if environment_enabled else 'not_connected',
        }
        sources.update({name: 'not_connected' for name in TYPES if name not in sources})
        return {'items': rows[:limit], 'has_more': len(rows) > limit,
                'monitor': dict(monitor_health),
                'visual_monitor': dict(visual_alerts.monitor_health),
                'environment_monitor': dict(environment_health),
                'sources': sources}

    @router.get('/branches/{branch_id}/alerts/{alert_id}')
    def detail(branch_id: UUID, alert_id: UUID, response: Response, user=Depends(current_user)):
        with get_connection() as connection:
            staff_branch(connection, branch_id, user)
            row = connection.execute(
                'SELECT * FROM alert WHERE branch_id=%s AND id=%s AND alert_type=ANY(%s)',
                (branch_id, alert_id, TYPES)).fetchone()
        if not row:
            raise HTTPException(404, 'Alerta no encontrada')
        response.headers['Cache-Control'] = 'no-store'
        return row

    @router.post('/branches/{branch_id}/alerts/{alert_id}/acknowledge')
    def acknowledge(branch_id: UUID, alert_id: UUID, response: Response, user=Depends(current_user)):
        with get_connection() as connection:
            staff_branch(connection, branch_id, user)
            row = connection.execute(
                'SELECT * FROM alert WHERE branch_id=%s AND id=%s AND alert_type=ANY(%s) FOR UPDATE',
                (branch_id, alert_id, TYPES)).fetchone()
            if not row:
                raise HTTPException(404, 'Alerta no encontrada')
            if row['status'] == 'resolved':
                raise HTTPException(409, 'La condición ya se recuperó; recarga el historial')
            if row['status'] not in ACTIVE:
                raise HTTPException(409, 'La alerta no tiene un estado de atención válido')
            if row['status'] == 'open':
                row = connection.execute(
                    """UPDATE alert SET status='acknowledged',acknowledged_by=%s,
                         acknowledged_at=NOW() WHERE branch_id=%s AND id=%s RETURNING *""",
                    (user['id'], branch_id, alert_id)).fetchone()
                connection.execute(
                    """INSERT INTO system_log(branch_id,user_id,category,event_type,message,metadata)
                       VALUES(%s,%s,'alerts','alert.acknowledged','Alerta reconocida por personal',%s)""",
                    (branch_id, user['id'], Jsonb({'alert_id': str(alert_id)})))
            connection.commit()
        response.headers['Cache-Control'] = 'no-store'
        return row

    return router

"""Administración de información de la sucursal y evaluación de horarios."""
import re
from datetime import datetime, time, timezone
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .logs import record_change
from .permissions import can_edit_branch, require_branch_actor

DEFAULT_TIMEZONE = 'America/Tijuana'
DEFAULT_OPERATING_DAYS = [1, 2, 3, 4, 5, 6, 7]
TIME_PATTERN = re.compile(r'^([01]\d|2[0-3]):([0-5]\d)$')

BRANCH_FIELDS = (
    'name',
    'address',
    'timezone',
    'category',
    'opening_time',
    'closing_time',
    'operating_days',
    'max_capacity_people',
    'occupancy_near_pct',
    'phone',
    'description',
    'is_temporarily_closed',
)


def parse_time_value(value) -> time | None:
    """Convierte time o cadena HH:MM[:SS] a datetime.time."""
    if value is None:
        return None
    if isinstance(value, time):
        return value.replace(second=0, microsecond=0)
    if isinstance(value, str):
        text = value.strip()
        if len(text) == 8 and text[2] == ':' and text[5] == ':':
            text = text[:5]
        match = TIME_PATTERN.match(text)
        if not match:
            raise ValueError('La hora debe tener formato HH:MM de 24 horas')
        return time(int(match.group(1)), int(match.group(2)))
    raise ValueError('Formato de hora inválido')


def format_time_value(value) -> str | None:
    parsed = parse_time_value(value) if isinstance(value, str) else value
    if parsed is None:
        return None
    if isinstance(parsed, time):
        return f'{parsed.hour:02d}:{parsed.minute:02d}'
    return str(parsed)[:5]


def normalize_operating_days(value) -> list[int]:
    if value is None:
        return list(DEFAULT_OPERATING_DAYS)
    days = sorted({int(day) for day in value})
    if not days or any(day < 1 or day > 7 for day in days):
        raise ValueError('Los días de operación deben estar entre 1 (Lunes) y 7 (Domingo)')
    return days


def resolve_timezone(tz_name: str | None) -> ZoneInfo:
    candidate = (tz_name or DEFAULT_TIMEZONE).strip() or DEFAULT_TIMEZONE
    try:
        return ZoneInfo(candidate)
    except ZoneInfoNotFoundError:
        return ZoneInfo(DEFAULT_TIMEZONE)


def evaluate_branch_schedule(branch: dict, now: datetime | None = None) -> dict:
    """Calcula si la sucursal está abierta o cerrada según horario y zona horaria."""
    open_t = parse_time_value(branch.get('opening_time'))
    close_t = parse_time_value(branch.get('closing_time'))
    days = normalize_operating_days(branch.get('operating_days'))
    temp_closed = bool(branch.get('is_temporarily_closed'))
    open_str = format_time_value(open_t)
    close_str = format_time_value(close_t)

    if temp_closed:
        return {
            'is_open': False,
            'schedule_status': 'temporarily_closed',
            'schedule_label': 'Cerrado temporalmente',
            'opening_time': open_str,
            'closing_time': close_str,
            'operating_days': days,
            'is_temporarily_closed': True,
        }

    if open_t is None or close_t is None:
        return {
            'is_open': None,
            'schedule_status': 'unconfigured',
            'schedule_label': 'Sin horario configurado',
            'opening_time': open_str,
            'closing_time': close_str,
            'operating_days': days,
            'is_temporarily_closed': False,
        }

    tz = resolve_timezone(branch.get('timezone'))
    current_utc = now if now is not None else datetime.now(timezone.utc)
    if current_utc.tzinfo is None:
        current_utc = current_utc.replace(tzinfo=timezone.utc)
    local_now = current_utc.astimezone(tz)
    local_t = local_now.time().replace(second=0, microsecond=0)
    today_weekday = local_now.isoweekday()

    if open_t < close_t:
        is_open = today_weekday in days and (open_t <= local_t < close_t)
    elif close_t < open_t:
        yesterday_weekday = 7 if today_weekday == 1 else today_weekday - 1
        is_open = (
            (today_weekday in days and local_t >= open_t)
            or (yesterday_weekday in days and local_t < close_t)
        )
    else:
        is_open = today_weekday in days

    return {
        'is_open': is_open,
        'schedule_status': 'open' if is_open else 'closed',
        'schedule_label': 'Abierto' if is_open else 'Fuera de horario',
        'opening_time': open_str,
        'closing_time': close_str,
        'operating_days': days,
        'is_temporarily_closed': False,
    }


def _validate_timezone_name(value: str) -> str:
    try:
        ZoneInfo(value)
    except ZoneInfoNotFoundError as exc:
        raise ValueError('La zona horaria indicada no es válida') from exc
    return value


def _validate_time_str(value: str | None) -> str | None:
    if value is None or value == '':
        return None
    parsed = parse_time_value(value)
    return format_time_value(parsed)


class BranchUpdateRequest(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra='forbid')

    name: str | None = Field(default=None, min_length=2, max_length=150)
    address: str | None = Field(default=None, min_length=5, max_length=255)
    timezone: str | None = Field(default=None, min_length=1, max_length=64)
    category: str | None = Field(default=None, min_length=1, max_length=100)
    opening_time: str | None = Field(default=None, max_length=8)
    closing_time: str | None = Field(default=None, max_length=8)
    operating_days: list[int] | None = None
    max_capacity_people: int | None = Field(default=None, ge=1, le=100000)
    occupancy_near_pct: float | None = Field(default=None, ge=10, le=99)
    phone: str | None = Field(default=None, max_length=30)
    description: str | None = Field(default=None, max_length=400)
    is_temporarily_closed: bool | None = None

    @field_validator('timezone')
    @classmethod
    def valid_timezone(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return _validate_timezone_name(value)

    @field_validator('opening_time', 'closing_time')
    @classmethod
    def valid_time(cls, value: str | None) -> str | None:
        return _validate_time_str(value)

    @field_validator('operating_days')
    @classmethod
    def valid_days(cls, value: list[int] | None) -> list[int] | None:
        if value is None:
            return None
        return normalize_operating_days(value)


def _branch_snapshot(row: dict) -> dict:
    sched = evaluate_branch_schedule(row)
    return {
        'name': row.get('name'),
        'address': row.get('address'),
        'timezone': row.get('timezone') or DEFAULT_TIMEZONE,
        'category': row.get('business_category') or 'General',
        'opening_time': sched['opening_time'],
        'closing_time': sched['closing_time'],
        'operating_days': sched['operating_days'],
        'max_capacity_people': row.get('max_capacity_people'),
        'occupancy_near_pct': float(row['occupancy_near_pct']) if row.get('occupancy_near_pct') is not None else 80.0,
        'phone': row.get('phone'),
        'description': row.get('description'),
        'is_temporarily_closed': sched['is_temporarily_closed'],
    }


def serialize_branch_detail(row: dict) -> dict:
    sched = evaluate_branch_schedule(row)
    gateway_online = bool(row.get('gateway_online'))
    effective_online = gateway_online and (sched['is_open'] is not False)
    updated_at = row.get('updated_at')
    return {
        'id': str(row['id']),
        'organization_id': str(row['organization_id']),
        'name': row.get('name') or 'Sucursal',
        'code': row.get('branch_code') or '',
        'address': row.get('address') or '',
        'timezone': row.get('timezone') or DEFAULT_TIMEZONE,
        'category': row.get('business_category') or 'General',
        'opening_time': sched['opening_time'],
        'closing_time': sched['closing_time'],
        'operating_days': sched['operating_days'],
        'max_capacity_people': row.get('max_capacity_people'),
        'occupancy_near_pct': float(row['occupancy_near_pct']) if row.get('occupancy_near_pct') is not None else 80.0,
        'phone': row.get('phone'),
        'description': row.get('description'),
        'is_temporarily_closed': sched['is_temporarily_closed'],
        'is_open': sched['is_open'],
        'schedule_status': sched['schedule_status'],
        'schedule_label': sched['schedule_label'],
        'gateway_online': gateway_online,
        'is_online': effective_online,
        'updated_at': updated_at.isoformat() if isinstance(updated_at, datetime) else updated_at,
    }


BRANCH_DETAIL_SQL = '''
    SELECT b.id, b.organization_id, b.name, b.branch_code, b.address,
           b.timezone, b.business_category, b.opening_time, b.closing_time,
           b.operating_days, b.max_capacity_people, b.occupancy_near_pct,
           b.phone, b.description, b.is_temporarily_closed, b.updated_at,
           COALESCE((SELECT bool_or(g.is_online) FROM gateway g
                     WHERE g.branch_id = b.id AND g.is_active), FALSE) AS gateway_online
    FROM branch b
    WHERE b.id = %s AND b.is_active
'''


def create_router(current_user, get_connection):
    router = APIRouter(tags=['Branches'])

    @router.get('/branches/{branch_id}')
    def read_branch(branch_id: UUID, response: Response, user=Depends(current_user)):
        with get_connection() as connection:
            require_branch_actor(connection, branch_id, user, admin=True, staff=True)
            row = connection.execute(BRANCH_DETAIL_SQL, (branch_id,)).fetchone()
            if not row:
                raise HTTPException(404, 'Sucursal no encontrada o inactiva')
        response.headers['Cache-Control'] = 'no-store'
        return serialize_branch_detail(row)

    @router.patch('/branches/{branch_id}')
    def update_branch(branch_id: UUID, body: BranchUpdateRequest, response: Response, user=Depends(current_user)):
        if not can_edit_branch(user):
            raise HTTPException(403, 'No tienes permisos para editar la información de la tienda')

        fields_sent = body.model_fields_set
        if not fields_sent:
            raise HTTPException(422, 'Envía al menos un campo para actualizar')

        non_nullable = {'name', 'address', 'timezone', 'category', 'operating_days',
                        'occupancy_near_pct', 'is_temporarily_closed'}
        for key in non_nullable & fields_sent:
            if getattr(body, key) is None:
                raise HTTPException(422, f'El campo {key} no puede quedar vacío')

        with get_connection() as connection:
            require_branch_actor(connection, branch_id, user, admin=True)
            current = connection.execute(
                'SELECT * FROM branch WHERE id=%s AND is_active FOR UPDATE',
                (branch_id,),
            ).fetchone()
            if not current:
                raise HTTPException(404, 'Sucursal no encontrada o inactiva')

            before = _branch_snapshot(current)

            merged_open = body.opening_time if 'opening_time' in fields_sent else before['opening_time']
            merged_close = body.closing_time if 'closing_time' in fields_sent else before['closing_time']
            if (merged_open is None) != (merged_close is None):
                raise HTTPException(422, 'Debes indicar tanto la hora de apertura como la hora de cierre')
            if merged_open is not None and merged_open == merged_close:
                raise HTTPException(422, 'La hora de apertura y cierre no pueden ser iguales')

            column_map = {
                'name': ('name', body.name),
                'address': ('address', body.address),
                'timezone': ('timezone', body.timezone),
                'category': ('business_category', body.category),
                'opening_time': ('opening_time', body.opening_time),
                'closing_time': ('closing_time', body.closing_time),
                'operating_days': ('operating_days', body.operating_days),
                'max_capacity_people': ('max_capacity_people', body.max_capacity_people),
                'occupancy_near_pct': ('occupancy_near_pct', body.occupancy_near_pct),
                'phone': ('phone', body.phone or None if 'phone' in fields_sent else None),
                'description': ('description', body.description or None if 'description' in fields_sent else None),
                'is_temporarily_closed': ('is_temporarily_closed', body.is_temporarily_closed),
            }

            assignments = []
            params = []
            for field_name in fields_sent:
                col_name, val = column_map[field_name]
                assignments.append(f'{col_name}=%s')
                params.append(val)
            assignments.append('updated_at=NOW()')
            params.append(branch_id)

            connection.execute(
                f"UPDATE branch SET {', '.join(assignments)} WHERE id=%s",
                tuple(params),
            )
            updated = connection.execute(BRANCH_DETAIL_SQL, (branch_id,)).fetchone()
            after = _branch_snapshot(updated)
            record_change(
                connection,
                branch_id,
                user,
                'branch.updated',
                before=before,
                after=after,
                message='Información de la sucursal actualizada',
            )
            connection.commit()

        response.headers['Cache-Control'] = 'no-store'
        return serialize_branch_detail(updated)

    return router

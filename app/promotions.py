"""Fase A de R14 — promociones publicadas por la sucursal.

Solo personal autorizado (owner, manager/gerencia, sudo). Los favoritos, la
preferencia de avisos y la bandeja del cliente son la Fase B y no existen aquí.
Los tipos de promoción son un catálogo cerrado: el backend valida qué campos
corresponden a cada uno y rechaza los demás, sin prometer cobro ni puntos.
"""
from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field

from .logs import record_change
from .permissions import can_manage_promotions, require_branch_actor

# Catálogo simple acordado con el operador (07/12). La etiqueta es la que ve el
# personal; no se inventan tipos nuevos en la pantalla.
KIND_LABELS = {
    'descuento': 'Descuento',
    'dos_por_uno': '2 × 1',
    'complementario': 'Producto complementario',
    'lealtad': 'Puntos / lealtad',
    'regla_compra': 'Regla por compra',
    'del_dia': 'Del día',
    'otro': 'Otra',
}
KIND_FIELDS = {
    'descuento': frozenset({'promotion_price'}),
    'dos_por_uno': frozenset(),
    'complementario': frozenset({'related_product_id'}),
    'lealtad': frozenset(),
    'regla_compra': frozenset({'min_quantity'}),
    'del_dia': frozenset({'promotion_price'}),
    'otro': frozenset(),
}
PRICE_KINDS = frozenset({'descuento', 'del_dia'})
STATUSES = ('draft', 'published', 'cancelled')

PROMOTION_COLUMNS = '''
    SELECT p.id, p.branch_id, p.product_id, pr.name AS product_name, pr.sku,
           p.kind, p.starts_at, p.ends_at, p.message, p.conditions, p.status,
           p.version, p.created_by, p.created_at, p.published_at, p.cancelled_at,
           u.first_name, u.last_name
      FROM promotion p
      JOIN product pr ON pr.id=p.product_id
      LEFT JOIN "user" u ON u.id=p.created_by
'''


def require_promotion_editor(user):
    """RRHH, empleados, personal y clientes no publican promociones."""
    if not can_manage_promotions(user):
        raise HTTPException(403, 'Solo propietario, gerente/gerencia o superusuario pueden administrar promociones')


def _no_store(response):
    response.headers['Cache-Control'] = 'no-store'


def _stamp(value):
    return value.isoformat() if hasattr(value, 'isoformat') else value


def _serialize(row):
    name = ' '.join(filter(None, (row.get('first_name'), row.get('last_name'))))
    return {
        'id': str(row['id']),
        'product_id': str(row['product_id']),
        'product_name': row['product_name'],
        'product_sku': row.get('sku'),
        'kind': row['kind'],
        'kind_label': KIND_LABELS.get(row['kind'], row['kind']),
        'starts_at': _stamp(row['starts_at']),
        'ends_at': _stamp(row['ends_at']),
        'message': row['message'],
        'conditions': row.get('conditions') or {},
        'status': row['status'],
        'version': row['version'],
        'created_by': str(row['created_by']) if row.get('created_by') else None,
        'created_by_name': name or None,
        'created_at': _stamp(row.get('created_at')),
        'published_at': _stamp(row.get('published_at')),
        'cancelled_at': _stamp(row.get('cancelled_at')),
    }


class PromotionCreate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra='forbid')
    product_id: UUID
    kind: str
    starts_at: datetime
    ends_at: datetime
    message: str = Field(min_length=1, max_length=280)
    conditions: dict = Field(default_factory=dict)


class PromotionUpdate(BaseModel):
    model_config = ConfigDict(str_strip_whitespace=True, extra='forbid')
    product_id: UUID | None = None
    kind: str | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    message: str | None = Field(default=None, min_length=1, max_length=280)
    conditions: dict | None = None
    version: int = Field(ge=0)


def _load(connection, branch_id, promotion_id, lock=False):
    # El bloqueo debe limitarse a promotion (p): PostgreSQL rechaza FOR UPDATE
    # cuando la consulta tiene un LEFT JOIN y se intenta bloquear el lado
    # anulable. FOR UPDATE OF p conserva la fila bloqueada sin tocar "user".
    row = connection.execute(
        PROMOTION_COLUMNS + ' WHERE p.id=%s AND p.branch_id=%s'
        + (' FOR UPDATE OF p' if lock else ''),
        (promotion_id, branch_id)).fetchone()
    if not row:
        raise HTTPException(404, 'Promoción no encontrada en esta sucursal')
    return row


def _product_row(connection, product_id, organization_id):
    row = connection.execute(
        '''SELECT id, name, sku, sale_price FROM product
            WHERE id=%s AND organization_id=%s AND is_active''',
        (product_id, organization_id)).fetchone()
    if not row:
        raise HTTPException(422, 'El producto no está disponible en esta organización')
    return row


def _as_datetime(value):
    if isinstance(value, str):
        return datetime.fromisoformat(value.replace('Z', '+00:00'))
    return value


def _dates(starts_at, ends_at):
    starts_at, ends_at = _as_datetime(starts_at), _as_datetime(ends_at)
    if starts_at.tzinfo is None or ends_at.tzinfo is None:
        raise HTTPException(422, 'Las fechas deben incluir zona horaria')
    if ends_at <= starts_at:
        raise HTTPException(422, 'La fecha de fin debe ser posterior a la de inicio')
    return starts_at, ends_at


def _conditions(connection, kind, conditions, product, organization_id):
    if kind not in KIND_FIELDS:
        raise HTTPException(422, 'Tipo de promoción no reconocido')
    extra = sorted(set(conditions) - KIND_FIELDS[kind])
    if extra:
        raise HTTPException(422, f'Este tipo de promoción no admite {extra[0]}')
    price = conditions.get('promotion_price')
    if price is not None:
        if isinstance(price, bool) or not isinstance(price, (int, float)) or price <= 0:
            raise HTTPException(422, 'El precio promocional debe ser mayor a cero')
        sale_price = float(product.get('sale_price') or 0)
        if kind in PRICE_KINDS and sale_price and price >= sale_price:
            raise HTTPException(422, 'El precio promocional debe ser menor al precio de venta')
    related = conditions.get('related_product_id')
    if related is not None:
        try:
            related_id = UUID(str(related))
        except (ValueError, AttributeError, TypeError):
            raise HTTPException(422, 'El producto complementario no es válido')
        exists = connection.execute(
            '''SELECT id FROM product
                WHERE id=%s AND organization_id=%s AND is_active''',
            (related_id, organization_id)).fetchone()
        if not exists:
            raise HTTPException(422, 'El producto complementario no está disponible')
        conditions = {**conditions, 'related_product_id': str(related_id)}
    quantity = conditions.get('min_quantity')
    if quantity is not None:
        if isinstance(quantity, bool) or not isinstance(quantity, int) or quantity < 1:
            raise HTTPException(422, 'La cantidad mínima debe ser un número entero positivo')
    return conditions


def create_router(current_user, get_connection):
    router = APIRouter(tags=['Promotions'])

    @router.get('/branches/{branch_id}/promotions')
    def list_promotions(branch_id: UUID, response: Response,
                        q: str | None = None, status: str | None = None,
                        page: int = Query(1, ge=1), page_size: int = Query(10, ge=1, le=50),
                        user=Depends(current_user)):
        require_promotion_editor(user)
        with get_connection() as connection:
            branch = require_branch_actor(connection, branch_id, user, admin=True)
            clauses, args = ['p.branch_id=%s'], [branch_id]
            if status is not None:
                if status not in STATUSES:
                    raise HTTPException(422, 'Estado de promoción no reconocido')
                clauses.append('p.status=%s')
                args.append(status)
            else:
                # Vista por defecto: publicadas y vigentes, sin relleno ficticio.
                clauses.append("p.status='published' AND p.starts_at<=NOW() AND p.ends_at>=NOW()")
            if q and q.strip():
                term = f'%{q.strip()}%'
                clauses.append('(pr.name ILIKE %s OR pr.sku ILIKE %s OR p.message ILIKE %s OR p.kind ILIKE %s)')
                args.extend([term, term, term, term])
            where = ' AND '.join(clauses)
            total = int(connection.execute(
                'SELECT COUNT(*) AS total FROM promotion p JOIN product pr ON pr.id=p.product_id WHERE ' + where,
                tuple(args)).fetchone()['total'])
            total_pages = max(1, (total + page_size - 1) // page_size)
            rows = connection.execute(
                PROMOTION_COLUMNS + ' WHERE ' + where +
                ' ORDER BY p.starts_at DESC, p.id DESC LIMIT %s OFFSET %s',
                tuple(args) + (page_size, (page - 1) * page_size)).fetchall()
        _no_store(response)
        return {'items': [_serialize(row) for row in rows], 'total': total,
                'page': page, 'page_size': page_size, 'total_pages': total_pages,
                'timezone': branch.get('timezone')}

    @router.post('/branches/{branch_id}/promotions', status_code=201)
    def create_promotion(branch_id: UUID, body: PromotionCreate, response: Response,
                         user=Depends(current_user)):
        require_promotion_editor(user)
        with get_connection() as connection:
            branch = require_branch_actor(connection, branch_id, user, admin=True)
            product = _product_row(connection, body.product_id, branch['organization_id'])
            starts_at, ends_at = _dates(body.starts_at, body.ends_at)
            conditions = _conditions(connection, body.kind, body.conditions,
                                     product, branch['organization_id'])
            inserted = connection.execute(
                '''INSERT INTO promotion(branch_id,organization_id,product_id,kind,
                                         starts_at,ends_at,message,conditions,status,created_by)
                   VALUES(%s,%s,%s,%s,%s,%s,%s,%s,'draft',%s)
                   RETURNING id''',
                (branch_id, branch['organization_id'], body.product_id, body.kind,
                 starts_at, ends_at, body.message, Jsonb(conditions), user['id'])).fetchone()
            row = _load(connection, branch_id, inserted['id'])
            record_change(connection, branch_id, user, 'promotion.created',
                          after=_serialize(row), message='Promoción creada como borrador')
            connection.commit()
        _no_store(response)
        return _serialize(row)

    @router.get('/branches/{branch_id}/promotions/{promotion_id}')
    def read_promotion(branch_id: UUID, promotion_id: UUID, response: Response,
                       user=Depends(current_user)):
        require_promotion_editor(user)
        with get_connection() as connection:
            require_branch_actor(connection, branch_id, user, admin=True)
            row = _load(connection, branch_id, promotion_id)
        _no_store(response)
        return _serialize(row)

    @router.patch('/branches/{branch_id}/promotions/{promotion_id}')
    def update_promotion(branch_id: UUID, promotion_id: UUID, body: PromotionUpdate,
                         response: Response, user=Depends(current_user)):
        require_promotion_editor(user)
        with get_connection() as connection:
            branch = require_branch_actor(connection, branch_id, user, admin=True)
            row = _load(connection, branch_id, promotion_id, lock=True)
            if row['status'] == 'cancelled':
                raise HTTPException(409, 'Una promoción cancelada no se edita; crea otra')
            if row['version'] != body.version:
                raise HTTPException(409, 'La promoción cambió; vuelve a consultarla antes de editar')
            kind = body.kind if body.kind is not None else row['kind']
            if body.kind is not None and row['status'] != 'draft':
                raise HTTPException(409, 'El tipo solo se cambia en un borrador')
            product_id = body.product_id or row['product_id']
            product = _product_row(connection, product_id, branch['organization_id'])
            starts_at, ends_at = _dates(body.starts_at or row['starts_at'],
                                        body.ends_at or row['ends_at'])
            conditions = _conditions(connection, kind,
                                     body.conditions if body.conditions is not None else (row.get('conditions') or {}),
                                     product, branch['organization_id'])
            before = _serialize(row)
            connection.execute(
                '''UPDATE promotion SET product_id=%s,kind=%s,starts_at=%s,ends_at=%s,
                                        message=%s,conditions=%s,version=version+1,updated_at=NOW()
                    WHERE id=%s AND branch_id=%s''',
                (product_id, kind, starts_at, ends_at,
                 body.message if body.message is not None else row['message'],
                 Jsonb(conditions), promotion_id, branch_id))
            updated = _load(connection, branch_id, promotion_id)
            record_change(connection, branch_id, user, 'promotion.updated',
                          before=before, after=_serialize(updated), message='Promoción editada')
            connection.commit()
        _no_store(response)
        return _serialize(updated)

    @router.post('/branches/{branch_id}/promotions/{promotion_id}/publish')
    def publish_promotion(branch_id: UUID, promotion_id: UUID, response: Response,
                          user=Depends(current_user)):
        require_promotion_editor(user)
        with get_connection() as connection:
            require_branch_actor(connection, branch_id, user, admin=True)
            row = _load(connection, branch_id, promotion_id, lock=True)
            if row['status'] == 'cancelled':
                raise HTTPException(409, 'Una promoción cancelada no se publica; crea otra')
            if row['status'] == 'published':
                # Reintento: no duplica entregas ni vuelve a auditar.
                _no_store(response)
                return _serialize(row)
            before = _serialize(row)
            connection.execute(
                '''UPDATE promotion SET status='published',published_at=NOW(),
                                        version=version+1,updated_at=NOW()
                    WHERE id=%s AND branch_id=%s''', (promotion_id, branch_id))
            updated = _load(connection, branch_id, promotion_id)
            record_change(connection, branch_id, user, 'promotion.published',
                          before=before, after=_serialize(updated), message='Promoción publicada')
            connection.commit()
        _no_store(response)
        return _serialize(updated)

    @router.post('/branches/{branch_id}/promotions/{promotion_id}/cancel')
    def cancel_promotion(branch_id: UUID, promotion_id: UUID, response: Response,
                         user=Depends(current_user)):
        require_promotion_editor(user)
        with get_connection() as connection:
            require_branch_actor(connection, branch_id, user, admin=True)
            row = _load(connection, branch_id, promotion_id, lock=True)
            if row['status'] == 'cancelled':
                _no_store(response)
                return _serialize(row)
            before = _serialize(row)
            connection.execute(
                '''UPDATE promotion SET status='cancelled',cancelled_at=NOW(),
                                        version=version+1,updated_at=NOW()
                    WHERE id=%s AND branch_id=%s''', (promotion_id, branch_id))
            updated = _load(connection, branch_id, promotion_id)
            record_change(connection, branch_id, user, 'promotion.cancelled',
                          before=before, after=_serialize(updated), message='Promoción cancelada')
            connection.commit()
        _no_store(response)
        return _serialize(updated)

    return router

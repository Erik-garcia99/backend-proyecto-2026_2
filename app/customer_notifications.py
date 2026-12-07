"""B3: bandeja HTTP propia. Materializa entregas al consultar en primer plano."""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response

from .favorites import require_customer
from .promotions import KIND_LABELS


DELIVER_SQL = '''
    WITH eligible AS MATERIALIZED (
        SELECT p.id, p.branch_id, p.product_id, p.kind, p.message, p.conditions,
               p.starts_at, p.ends_at, p.version, pr.name AS product_name,
               b.name AS branch_name, b.timezone,
               related.name AS related_product_name
          FROM promotion p
          JOIN customer_favorite f ON f.product_id=p.product_id AND f.user_id=%(user_id)s
          JOIN customer_promotion_preference pref
            ON pref.branch_id=p.branch_id AND pref.user_id=%(user_id)s AND pref.promotions_opt_in
          JOIN branch b ON b.id=p.branch_id AND b.organization_id=%(organization_id)s AND b.is_active
          JOIN organization o ON o.id=b.organization_id AND o.is_active
          JOIN product pr ON pr.id=p.product_id AND pr.organization_id=o.id AND pr.is_active
          LEFT JOIN product related ON related.id::text=p.conditions->>'related_product_id'
            AND related.organization_id=o.id AND related.is_active
         WHERE p.organization_id=%(organization_id)s AND p.status='published'
           AND p.starts_at<=clock_timestamp() AND p.ends_at>=clock_timestamp()
           AND NOT EXISTS (SELECT 1 FROM customer_notification n
                           WHERE n.user_id=%(user_id)s AND n.promotion_id=p.id)
         ORDER BY p.id
         FOR SHARE OF p, f, pref, b, o, pr
    )
    INSERT INTO customer_notification(user_id,organization_id,branch_id,promotion_id,snapshot)
    SELECT %(user_id)s,%(organization_id)s,e.branch_id,e.id,
           jsonb_build_object(
               'product_id',e.product_id,'product_name',e.product_name,
               'branch_name',e.branch_name,'timezone',e.timezone,
               'kind',e.kind,'message',e.message,
               'starts_at',e.starts_at,'ends_at',e.ends_at,'version',e.version,
               'conditions',jsonb_strip_nulls(jsonb_build_object(
                   'promotion_price',e.conditions->'promotion_price',
                   'min_quantity',e.conditions->'min_quantity',
                   'related_product_name',e.related_product_name)))
      FROM eligible e
     WHERE e.starts_at<=clock_timestamp() AND e.ends_at>=clock_timestamp()
    ON CONFLICT(user_id,promotion_id) DO NOTHING
'''

INBOX_SQL = '''
    SELECT n.id,n.branch_id,n.snapshot,n.delivered_at,n.read_at,
           CASE WHEN p.status='cancelled' THEN 'cancelled'
                WHEN p.version<>(n.snapshot->>'version')::integer THEN 'changed'
                WHEN (n.snapshot->>'ends_at')::timestamptz<clock_timestamp() THEN 'expired'
                ELSE 'current' END AS promotion_state
      FROM customer_notification n JOIN promotion p ON p.id=n.promotion_id
     WHERE n.user_id=%s AND n.organization_id=%s
     ORDER BY n.delivered_at DESC,n.id DESC LIMIT %s OFFSET %s
'''


def _lock_customer(connection, user):
    # Mismo bloqueo que B2: revocar y entregar no se intercalan a medias.
    row = connection.execute(
        '''SELECT id FROM "user" WHERE id=%s AND organization_id=%s
           AND lower(role)='customer' AND account_status='active'
           AND deactivated_at IS NULL FOR UPDATE''',
        (user['id'], user['organization_id'])).fetchone()
    if not row:
        raise HTTPException(403, 'Tu cuenta no está disponible para consultar avisos')


def _stamp(value):
    return value.isoformat() if hasattr(value, 'isoformat') else value


def _serialize(row):
    data = row['snapshot']
    conditions = data.get('conditions') or {}
    return {
        'id': str(row['id']), 'branch_id': str(row['branch_id']),
        'branch_name': data['branch_name'], 'timezone': data.get('timezone'),
        'product_id': data['product_id'], 'product_name': data['product_name'],
        'kind': data['kind'], 'kind_label': KIND_LABELS.get(data['kind'], 'Promoción'),
        'message': data['message'],
        'conditions': {key: conditions[key] for key in
                       ('promotion_price', 'min_quantity', 'related_product_name') if key in conditions},
        'starts_at': data['starts_at'], 'ends_at': data['ends_at'],
        'delivered_at': _stamp(row['delivered_at']), 'read_at': _stamp(row.get('read_at')),
        'status': 'read' if row.get('read_at') else 'unread',
        'promotion_state': row['promotion_state'],
    }


def create_router(current_user, get_connection):
    router = APIRouter(tags=['Customer notifications'])

    @router.get('/me/notifications')
    def list_notifications(response: Response, page: int = Query(1, ge=1),
                           page_size: int = Query(5, ge=1, le=50),
                           user=Depends(current_user)):
        require_customer(user)
        with get_connection() as connection:
            _lock_customer(connection, user)
            connection.execute(DELIVER_SQL, {'user_id': user['id'], 'organization_id': user['organization_id']})
            counts = connection.execute(
                '''SELECT COUNT(*) AS total, COUNT(*) FILTER (WHERE read_at IS NULL) AS unread_count
                   FROM customer_notification WHERE user_id=%s AND organization_id=%s''',
                (user['id'], user['organization_id'])).fetchone()
            total = int(counts['total'])
            rows = connection.execute(INBOX_SQL, (user['id'], user['organization_id'],
                                                  page_size, (page - 1) * page_size)).fetchall()
            connection.commit()
        response.headers['Cache-Control'] = 'no-store'
        return {'items': [_serialize(row) for row in rows], 'total': total,
                'unread_count': int(counts['unread_count']), 'page': page,
                'page_size': page_size, 'total_pages': max(1, (total + page_size - 1) // page_size)}

    @router.post('/me/notifications/{notification_id}/read')
    def mark_read(notification_id: UUID, response: Response, user=Depends(current_user)):
        require_customer(user)
        with get_connection() as connection:
            _lock_customer(connection, user)
            row = connection.execute(
                '''UPDATE customer_notification SET read_at=COALESCE(read_at,clock_timestamp())
                   WHERE id=%s AND user_id=%s AND organization_id=%s RETURNING id,read_at''',
                (notification_id, user['id'], user['organization_id'])).fetchone()
            if not row:
                raise HTTPException(404, 'Aviso no encontrado')
            connection.commit()
        response.headers['Cache-Control'] = 'no-store'
        return {'id': str(row['id']), 'status': 'read', 'read_at': _stamp(row['read_at'])}

    return router

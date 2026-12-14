"""B2: consentimiento comercial propio por sucursal, sin entrega de avisos."""
from datetime import datetime
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, StrictBool

from .favorites import require_customer
from .permissions import require_branch_actor


class PromotionPreference(BaseModel):
    branch_id: UUID
    promotions_opt_in: bool
    updated_at: datetime | None


class PromotionPreferenceUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    branch_id: UUID
    promotions_opt_in: StrictBool
    # null significa que la lectura anterior no tenía una preferencia guardada.
    expected_updated_at: datetime | None


def _read(connection, user_id, branch_id):
    return connection.execute(
        '''SELECT promotions_opt_in, updated_at FROM customer_promotion_preference
           WHERE user_id=%s AND branch_id=%s''',
        (user_id, branch_id)).fetchone()


def _response(branch_id, row):
    return PromotionPreference(branch_id=branch_id,
                               promotions_opt_in=bool(row['promotions_opt_in']) if row else False,
                               updated_at=row['updated_at'] if row else None)


def create_router(current_user, get_connection):
    router = APIRouter(tags=['Customer promotion preferences'])

    @router.get('/me/notification-preferences', response_model=PromotionPreference)
    def read_preferences(branch_id: UUID, response: Response, user=Depends(current_user)):
        require_customer(user)
        with get_connection() as connection:
            require_branch_actor(connection, branch_id, user, customer=True)
            row = _read(connection, user['id'], branch_id)
        response.headers['Cache-Control'] = 'no-store'
        return _response(branch_id, row)

    @router.patch('/me/notification-preferences', response_model=PromotionPreference)
    def update_preferences(body: PromotionPreferenceUpdate, response: Response, user=Depends(current_user)):
        require_customer(user)
        if body.expected_updated_at is not None and body.expected_updated_at.tzinfo is None:
            raise HTTPException(422, 'La fecha de actualización debe incluir zona horaria')
        with get_connection() as connection:
            require_branch_actor(connection, body.branch_id, user, customer=True)
            # Serializa también el primer guardado, cuando aún no existe fila.
            # Impide que un reintento viejo reactive el consentimiento revocado.
            account = connection.execute(
                '''SELECT id FROM "user" WHERE id=%s AND organization_id=%s
                   AND lower(role)='customer' AND account_status='active'
                   AND deactivated_at IS NULL FOR UPDATE''',
                (user['id'], user['organization_id'])).fetchone()
            if not account:
                raise HTTPException(403, 'Tu cuenta no está disponible para cambiar preferencias')
            current = _read(connection, user['id'], body.branch_id)
            previous = _response(body.branch_id, current)
            if previous.promotions_opt_in == body.promotions_opt_in:
                # Repetir una respuesta perdida no cambia la fecha ni activa nada.
                updated = previous
            else:
                if previous.updated_at != body.expected_updated_at:
                    raise HTTPException(409, 'La preferencia cambió. Vuelve a consultarla antes de guardar')
                row = connection.execute(
                    '''INSERT INTO customer_promotion_preference(user_id,branch_id,promotions_opt_in)
                       VALUES(%s,%s,%s)
                       ON CONFLICT(user_id,branch_id) DO UPDATE SET
                         promotions_opt_in=EXCLUDED.promotions_opt_in,updated_at=clock_timestamp()
                       RETURNING promotions_opt_in,updated_at''',
                    (user['id'], body.branch_id, body.promotions_opt_in)).fetchone()
                updated = _response(body.branch_id, row)
            connection.commit()
        response.headers['Cache-Control'] = 'no-store'
        return updated

    return router

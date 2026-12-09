"""Reasignaciones explícitas: conservar identidad, estantes e historial."""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from psycopg.errors import UniqueViolation
from pydantic import BaseModel, ConfigDict, Field

from .devices import load_node, require_shelf_products, serialize_shelf
from .logs import record_change
from .permissions import require_branch_actor


class ShelfMove(BaseModel):
    model_config = ConfigDict(extra='forbid')
    source_shelf_id: UUID
    shelf_id: UUID


class LightMove(ShelfMove):
    # Confirmación optimista de TODOS los productos que se van a desvincular.
    expected_product_ids: list[UUID] = Field(default_factory=list, max_length=100)


def locked_shelves(connection, branch_id, source_id, target_id):
    if source_id == target_id:
        raise HTTPException(422, 'Elige un estante diferente')
    rows = connection.execute(
        '''SELECT * FROM shelf
            WHERE branch_id=%s AND id=ANY(%s::uuid[]) AND is_active
            ORDER BY id FOR UPDATE''',
        (branch_id, [source_id, target_id])).fetchall()
    by_id = {row['id']: row for row in rows}
    if source_id not in by_id or target_id not in by_id:
        raise HTTPException(404, 'No encontramos ambos estantes en esta tienda')
    return by_id[source_id], by_id[target_id]


def no_open_preparation(connection, camera_id, shelf_ids):
    session = connection.execute(
        '''SELECT 1 FROM roi_calibration_session
            WHERE (camera_node_id=%s OR shelf_id=ANY(%s::uuid[]))
              AND state IN ('draft','empty_ready','pair_ready','committing','cancel_pending')
            LIMIT 1''', (camera_id, shelf_ids)).fetchone()
    operation = connection.execute(
        '''SELECT 1 FROM calibration_operation op
            JOIN roi_calibration_session cs ON cs.id=op.session_id
            WHERE (cs.camera_node_id=%s OR cs.shelf_id=ANY(%s::uuid[]))
              AND op.status IN ('pending','sent','unknown')
            LIMIT 1''', (camera_id, shelf_ids)).fetchone()
    if session or operation:
        raise HTTPException(409, 'Termina o cancela la preparación pendiente antes de mover la cámara')


def create_router(current_user, get_connection):
    router = APIRouter(tags=['Device reassignment'])

    @router.post('/branches/{branch_id}/devices/{device_id}/shelf/move')
    def move_camera(branch_id: UUID, device_id: UUID, body: ShelfMove,
                    response: Response, user=Depends(current_user)):
        with get_connection() as connection:
            require_branch_actor(connection, branch_id, user, admin=True)
            load_node(connection, branch_id, device_id, node_type='shelf_cam', lock=True)
            source, target = locked_shelves(
                connection, branch_id, body.source_shelf_id, body.shelf_id)
            moved = False
            # Reconciliar una respuesta perdida sin invalidar/preparar otra vez.
            if target.get('camera_node_id') != device_id:
                if source.get('camera_node_id') != device_id:
                    raise HTTPException(409, 'La cámara ya no está en el estante de origen; actualiza la lista')
                if target.get('camera_node_id'):
                    raise HTTPException(409, 'El estante de destino ya tiene otra cámara')
                require_shelf_products(connection, branch_id, body.shelf_id)
                shelf_ids = [source['id'], target['id']]
                no_open_preparation(connection, device_id, shelf_ids)
                # La geometría y los productos siguen siendo del estante.
                connection.execute(
                    '''UPDATE roi SET calibration_status='needs_recalibration',
                              calibration_invalidated_reason='camera_changed', updated_at=NOW()
                        WHERE shelf_id=ANY(%s::uuid[]) AND calibration_status='calibrated' ''',
                    (shelf_ids,))
                connection.execute(
                    '''UPDATE shelf SET camera_node_id=NULL, camera_node_type=NULL,
                              roi_version=roi_version+1, roi_applied_version=0,
                              roi_applied_at=NULL, updated_at=NOW()
                        WHERE id=%s''', (source['id'],))
                target = connection.execute(
                    '''UPDATE shelf SET camera_node_id=%s, camera_node_type='shelf_cam',
                              roi_version=GREATEST(roi_version, %s)+1, roi_applied_version=0,
                              roi_applied_at=NULL, updated_at=NOW()
                        WHERE id=%s RETURNING *''',
                    (device_id, source['roi_version'], target['id'])).fetchone()
                # Subir la versión de ambos estantes impide aceptar un ACK de
                # roi.set que ya estaba en vuelo con la asociación anterior.
                record_change(connection, branch_id, user, 'camera.moved', node_id=device_id,
                              before={'shelfId': str(source['id'])},
                              after={'shelfId': str(target['id']), 'requiresPreparation': True})
                connection.commit()
                moved = True
        response.headers['Cache-Control'] = 'no-store'
        return {'deviceId': str(device_id), 'fromShelfId': str(body.source_shelf_id),
                'shelfId': str(body.shelf_id), 'moved': moved, 'shelf': serialize_shelf(target)}

    @router.post('/branches/{branch_id}/devices/{device_id}/lights/{light_id}/move')
    def move_light(branch_id: UUID, device_id: UUID, light_id: UUID, body: LightMove,
                   response: Response, user=Depends(current_user)):
        with get_connection() as connection:
            require_branch_actor(connection, branch_id, user, admin=True)
            load_node(connection, branch_id, device_id, node_type='guide', lock=True)
            light = connection.execute(
                'SELECT * FROM led_guide_point WHERE id=%s AND node_id=%s FOR UPDATE',
                (light_id, device_id)).fetchone()
            if not light:
                raise HTTPException(404, 'No encontramos esta luz en la guía')
            source, target = locked_shelves(
                connection, branch_id, body.source_shelf_id, body.shelf_id)
            moved = False
            if light['shelf_id'] != target['id']:
                if light['shelf_id'] != source['id']:
                    raise HTTPException(409, 'La luz ya no está en el estante de origen; actualiza la lista')
                active = connection.execute(
                    '''SELECT 1 FROM led_guide_request WHERE guide_point_id=%s
                        AND (status IN ('pending','active') OR closing) LIMIT 1''',
                    (light_id,)).fetchone()
                if active:
                    raise HTTPException(409, 'Apaga y cierra la guía activa antes de mover esta luz')
                products = connection.execute(
                    '''SELECT product_id FROM guide_product_light
                        WHERE guide_point_id=%s FOR UPDATE''', (light_id,)).fetchall()
                actual = {row['product_id'] for row in products}
                if actual != set(body.expected_product_ids):
                    raise HTTPException(409, 'Los productos de esta luz cambiaron; actualiza antes de confirmar')
                # Nunca arrastrar la asociación de un producto al estante nuevo.
                # Borrado de vínculos y cambio de estante son una transacción.
                connection.execute('DELETE FROM guide_product_light WHERE guide_point_id=%s',
                                   (light_id,))
                try:
                    connection.execute(
                        'UPDATE led_guide_point SET shelf_id=%s WHERE id=%s',
                        (target['id'], light_id))
                except UniqueViolation:
                    connection.rollback()
                    raise HTTPException(409, 'El destino no admite esta luz con la configuración actual') from None
                record_change(connection, branch_id, user, 'light.moved', node_id=device_id,
                              before={'shelfId': str(source['id']), 'lightId': str(light_id),
                                      'productIds': sorted(str(value) for value in actual)},
                              after={'shelfId': str(target['id']), 'lightId': str(light_id),
                                     'productIds': []})
                connection.commit()
                moved = True
        response.headers['Cache-Control'] = 'no-store'
        return {'deviceId': str(device_id), 'lightId': str(light_id),
                'channel': int(light['led_index']), 'fromShelfId': str(body.source_shelf_id),
                'shelfId': str(body.shelf_id), 'moved': moved}

    @router.delete('/branches/{branch_id}/devices/{device_id}/lights/{light_id}')
    def unlink_light(branch_id: UUID, device_id: UUID, light_id: UUID,
                     response: Response, user=Depends(current_user)):
        """Saca el LED del estante: libera su canal y conserva el producto."""
        with get_connection() as connection:
            require_branch_actor(connection, branch_id, user, admin=True)
            load_node(connection, branch_id, device_id, node_type='guide', lock=True)
            light = connection.execute(
                'SELECT * FROM led_guide_point WHERE id=%s AND node_id=%s FOR UPDATE',
                (light_id, device_id)).fetchone()
            if not light:
                raise HTTPException(404, 'No encontramos esta luz en la guía')
            active = connection.execute(
                '''SELECT 1 FROM led_guide_request WHERE guide_point_id=%s
                    AND (status IN ('pending','active') OR closing) LIMIT 1''',
                (light_id,)).fetchone()
            if active:
                raise HTTPException(409, 'Apaga y cierra la guía activa antes de desvincular esta luz')
            products = connection.execute(
                'SELECT product_id FROM guide_product_light WHERE guide_point_id=%s FOR UPDATE',
                (light_id,)).fetchall()
            connection.execute('DELETE FROM guide_product_light WHERE guide_point_id=%s', (light_id,))
            connection.execute('DELETE FROM led_guide_point WHERE id=%s', (light_id,))
            record_change(connection, branch_id, user, 'light.unlinked', node_id=device_id,
                          before={'shelfId': str(light['shelf_id']), 'lightId': str(light_id),
                                  'channel': int(light['led_index']),
                                  'productIds': sorted(str(row['product_id']) for row in products)},
                          after={'shelfId': str(light['shelf_id']), 'lightId': None, 'productIds': []})
            connection.commit()
        response.headers['Cache-Control'] = 'no-store'
        return {'id': str(light_id), 'channel': int(light['led_index']),
                'shelfId': str(light['shelf_id']), 'deleted': True}

    return router

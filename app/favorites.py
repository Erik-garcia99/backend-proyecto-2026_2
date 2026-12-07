"""Favoritos propios del cliente. Guardar no concede consentimiento comercial."""
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict

from .permissions import require_branch_actor
from .schemas import CustomerProductsResponse


class FavoriteCreate(BaseModel):
    model_config = ConfigDict(extra='forbid')
    product_id: UUID


def require_customer(user):
    # No hay excepción de administración: tampoco SUDO consulta listas ajenas.
    if (user.get('role') or '').lower() != 'customer':
        raise HTTPException(403, 'Esta opción es solo para clientes')
    if not user.get('organization_id'):
        raise HTTPException(403, 'Tu cuenta no tiene una organización disponible')


def create_router(current_user, get_connection, list_products):
    router = APIRouter(tags=['Customer favorites'])

    @router.get('/me/favorites', response_model=CustomerProductsResponse)
    def list_favorites(branch_id: UUID, response: Response,
                       q: str | None = Query(None, max_length=100),
                       category: str | None = Query(None, max_length=100),
                       page: int = Query(1, ge=1),
                       page_size: int = Query(5, ge=1, le=50),
                       user=Depends(current_user)):
        require_customer(user)
        response.headers['Cache-Control'] = 'no-store'
        return list_products(branch_id, q, category, page, page_size, user,
                             favorites_user_id=user['id'])

    @router.get('/branches/{branch_id}/customers/{user_id}/favorites', response_model=CustomerProductsResponse)
    def customer_favorites(branch_id: UUID, user_id: UUID, response: Response,
                           q: str | None = Query(None, max_length=100),
                           category: str | None = Query(None, max_length=100),
                           page: int = Query(1, ge=1),
                           page_size: int = Query(5, ge=1, le=50),
                           user=Depends(current_user)):
        """Consulta de favoritos de un cliente por personal autorizado de la sucursal."""
        with get_connection() as connection:
            branch = require_branch_actor(connection, branch_id, user, admin=True)
            target = connection.execute(
                '''SELECT id FROM "user"
                    WHERE id=%s AND organization_id=%s AND lower(role)='customer' ''',
                (user_id, branch['organization_id'])).fetchone()
            if not target:
                raise HTTPException(404, 'Cliente no encontrado en esta empresa')
        response.headers['Cache-Control'] = 'no-store'
        return list_products(branch_id, q, category, page, page_size, user,
                             favorites_user_id=user_id)

    @router.post('/me/favorites')
    def add_favorite(body: FavoriteCreate, response: Response, user=Depends(current_user)):
        require_customer(user)
        with get_connection() as connection:
            # INSERT…SELECT evita guardar un producto ajeno o inactivo. El índice
            # único resuelve también dos solicitudes concurrentes del mismo cliente.
            product = connection.execute(
                '''SELECT id FROM product
                   WHERE id=%s AND organization_id=%s AND is_active FOR SHARE''',
                (body.product_id, user['organization_id'])).fetchone()
            if not product:
                raise HTTPException(404, 'Producto no disponible')
            connection.execute(
                '''INSERT INTO customer_favorite(user_id, product_id)
                   SELECT %s, id FROM product
                   WHERE id=%s AND organization_id=%s AND is_active
                   ON CONFLICT (user_id, product_id) DO NOTHING''',
                (user['id'], body.product_id, user['organization_id']))
            connection.commit()
        response.headers['Cache-Control'] = 'no-store'
        return {'product_id': str(body.product_id), 'is_favorite': True}

    @router.delete('/me/favorites/{product_id}', status_code=204)
    def remove_favorite(product_id: UUID, user=Depends(current_user)):
        require_customer(user)
        with get_connection() as connection:
            # Borrar funciona también si el producto se desactivó desde el alta.
            connection.execute(
                'DELETE FROM customer_favorite WHERE user_id=%s AND product_id=%s',
                (user['id'], product_id))
            connection.commit()
        return Response(status_code=204, headers={'Cache-Control': 'no-store'})

    return router

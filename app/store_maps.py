"""Croquis: borrador privado, vínculos relacionales y publicación atómica.

No modifica estantes, productos, posiciones legacy ni asociaciones de hardware.
"""
import math
from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Response
from psycopg.types.json import Jsonb
from pydantic import BaseModel, ConfigDict, Field, model_validator

from .logs import record_change
from .permissions import can_edit_map, require_branch_actor

# Esquina previa al giro: puede ser negativa con el contorno girado dentro
# del mapa. MapDocument valida el límite real, no el de los controles del editor.
Coordinate = Annotated[float, Field(strict=True, ge=-10000, le=10000, allow_inf_nan=False)]
Size = Annotated[float, Field(strict=True, ge=1, le=10000, allow_inf_nan=False)]


class MapElement(BaseModel):
    model_config = ConfigDict(extra='forbid', str_strip_whitespace=True)

    id: UUID
    kind: Literal['rectangle', 'ellipse', 'hexagon', 'wall', 'door', 'double_door', 'window']
    label: str = Field(default='', max_length=80)
    x: Coordinate
    y: Coordinate
    width: Size
    height: Size
    rotation: float = Field(default=0, strict=True, ge=0, lt=360, allow_inf_nan=False)


class MapDocument(BaseModel):
    model_config = ConfigDict(extra='forbid')

    schema_version: Literal[1] = 1
    width: Size
    height: Size
    elements: list[MapElement] = Field(max_length=200)

    @model_validator(mode='after')
    def validate_elements(self):
        ids = [item.id for item in self.elements]
        if len(ids) != len(set(ids)):
            raise ValueError('Cada figura debe tener un identificador distinto')
        for item in self.elements:
            # Bounding box conservadora de la figura girada sobre su centro.
            angle = math.radians(item.rotation)
            half_w = (abs(math.cos(angle)) * item.width + abs(math.sin(angle)) * item.height) / 2
            half_h = (abs(math.sin(angle)) * item.width + abs(math.cos(angle)) * item.height) / 2
            cx, cy = item.x + item.width / 2, item.y + item.height / 2
            if (cx - half_w < -1e-7 or cy - half_h < -1e-7
                    or cx + half_w > self.width + 1e-7
                    or cy + half_h > self.height + 1e-7):
                raise ValueError('Las figuras deben quedar dentro del área, incluso al girarlas')
        return self


class MapLink(BaseModel):
    model_config = ConfigDict(extra='forbid')
    element_id: UUID
    shelf_id: UUID


class DraftSave(BaseModel):
    model_config = ConfigDict(extra='forbid')

    base_version: int = Field(strict=True, ge=0, le=2147483646)
    document: MapDocument
    # Omitir conserva los vínculos existentes de las figuras que sobreviven.
    # [] los quita expresamente; permite compatibilidad con consumidores E3.
    links: list[MapLink] | None = Field(default=None, max_length=200)


class DraftResponse(BaseModel):
    branch_id: UUID
    version: int
    document: MapDocument | None
    updated_by: UUID | None = None
    updated_at: datetime | None = None
    links: list[MapLink] = Field(default_factory=list)
    invalid_element_ids: list[UUID] = Field(default_factory=list)
    published_version: int = 0


class PublishRequest(BaseModel):
    model_config = ConfigDict(extra='forbid')
    base_version: int = Field(strict=True, ge=0, le=2147483646)
    base_published_version: int = Field(strict=True, ge=0, le=2147483646)


class PublishedLink(MapLink):
    shelf_name: str


class PublishedResponse(BaseModel):
    branch_id: UUID
    version: int = 0
    document: MapDocument | None = None
    published_at: datetime | None = None
    links: list[PublishedLink] = Field(default_factory=list)
    unavailable_element_ids: list[UUID] = Field(default_factory=list)
    status: Literal['missing', 'published', 'needs_update'] = 'missing'


def require_editor(user):
    if not can_edit_map(user):
        raise HTTPException(403, 'Solo el propietario, gerente o gerencia pueden editar el mapa')


MAP_COLUMNS = '''draft_document,draft_version,draft_updated_by,draft_updated_at,
                 published_document,published_version,published_draft_version,published_by,published_at'''


def _read_links(connection, branch_id, stage):
    return connection.execute(
        '''SELECT l.element_id,l.shelf_id,s.name AS shelf_name,
                  s.is_active AS shelf_active,s.branch_id AS shelf_branch_id
           FROM store_map_link l JOIN shelf s ON s.id=l.shelf_id
           WHERE l.branch_id=%s AND l.stage=%s ORDER BY l.element_id''',
        (branch_id, stage)).fetchall()


def _link_values(rows):
    return [MapLink(element_id=row['element_id'], shelf_id=row['shelf_id']) for row in rows]


def _link_json(links):
    return sorted([link.model_dump(mode='json') for link in links], key=lambda link: link['element_id'])


def _invalid_links(branch_id, rows):
    return [row['element_id'] for row in rows
            if not row['shelf_active'] or str(row['shelf_branch_id']) != str(branch_id)]


def _response(branch_id, row, links=()):
    return DraftResponse(
        branch_id=branch_id, version=row['draft_version'] if row else 0,
        document=row['draft_document'] if row else None,
        updated_by=row.get('draft_updated_by') if row else None,
        updated_at=row.get('draft_updated_at') if row else None,
        links=_link_values(links), invalid_element_ids=_invalid_links(branch_id, links),
        published_version=row.get('published_version', 0) if row else 0)


def _published_response(branch_id, row, links):
    if not row or row.get('published_document') is None:
        return PublishedResponse(branch_id=branch_id)
    invalid = _invalid_links(branch_id, links)
    return PublishedResponse(
        branch_id=branch_id, version=row['published_version'],
        document=row['published_document'], published_at=row['published_at'],
        links=[PublishedLink(element_id=item['element_id'], shelf_id=item['shelf_id'],
                             shelf_name=item['shelf_name'])
               for item in links if item['element_id'] not in invalid],
        unavailable_element_ids=invalid, status='needs_update' if invalid else 'published')


def _validate_links(connection, branch_id, document, links, previous=()):
    elements = {str(element.id) for element in document.elements}
    if any(str(link.element_id) not in elements for link in links):
        raise HTTPException(422, 'Solo puedes asociar figuras que existan en el borrador')
    if len({link.element_id for link in links}) != len(links):
        raise HTTPException(422, 'Una figura solo puede representar un estante')
    if len({link.shelf_id for link in links}) != len(links):
        raise HTTPException(422, 'Un estante no puede colocarse dos veces en el mapa')
    if not links:
        return
    # Bloqueo compartido: una baja/traslado concurrente espera hasta terminar
    # el guardado/publicación. Orden estable para evitar bloqueos cruzados.
    shelves = connection.execute(
        '''SELECT id,branch_id,is_active FROM shelf WHERE id=ANY(%s)
           ORDER BY id FOR SHARE''', ([link.shelf_id for link in links],)).fetchall()
    by_id = {str(row['id']): row for row in shelves}
    old_pairs = {(str(link.element_id), str(link.shelf_id)) for link in previous}
    for link in links:
        shelf = by_id.get(str(link.shelf_id))
        if not shelf or str(shelf['branch_id']) != str(branch_id):
            raise HTTPException(422, 'El estante no pertenece a esta sucursal o ya no existe')
        if not shelf['is_active'] and (str(link.element_id), str(link.shelf_id)) not in old_pairs:
            raise HTTPException(422, 'El estante está dado de baja. Quita o cambia su asociación antes de publicar')


def _write_links(connection, branch_id, stage, links):
    connection.execute('DELETE FROM store_map_link WHERE branch_id=%s AND stage=%s', (branch_id, stage))
    if links:
        # Una inserción por lote, no un viaje a PostgreSQL por cada figura.
        connection.execute(
            '''INSERT INTO store_map_link(branch_id,stage,element_id,shelf_id)
               SELECT %s,%s,element_id,shelf_id
               FROM unnest(%s::uuid[],%s::uuid[]) AS links(element_id,shelf_id)''',
            (branch_id, stage, [link.element_id for link in links], [link.shelf_id for link in links]))


def create_router(current_user, get_connection):
    router = APIRouter(tags=['Store map'])

    @router.get('/branches/{branch_id}/map/draft', response_model=DraftResponse)
    def read_draft(branch_id: UUID, response: Response, user=Depends(current_user)):
        require_editor(user)
        with get_connection() as connection:
            require_branch_actor(connection, branch_id, user, admin=True)
            row = connection.execute(
                f'SELECT {MAP_COLUMNS} FROM store_map WHERE branch_id=%s FOR SHARE', (branch_id,)).fetchone()
            links = _read_links(connection, branch_id, 'draft') if row else []
        response.headers['Cache-Control'] = 'no-store'
        return _response(branch_id, row, links)

    @router.put('/branches/{branch_id}/map/draft', response_model=DraftResponse)
    def save_draft(branch_id: UUID, body: DraftSave, response: Response,
                   user=Depends(current_user)):
        require_editor(user)
        document = body.document.model_dump(mode='json')
        with get_connection() as connection:
            require_branch_actor(connection, branch_id, user, admin=True)
            # Serializa también dos primeras escrituras concurrentes. La fila
            # nueva solo contiene borrador; no inventa dimensiones publicadas.
            connection.execute(
                'INSERT INTO store_map(branch_id) VALUES(%s) ON CONFLICT(branch_id) DO NOTHING',
                (branch_id,))
            before = connection.execute(
                f'SELECT {MAP_COLUMNS} FROM store_map WHERE branch_id=%s FOR UPDATE', (branch_id,)).fetchone()
            if before['draft_version'] != body.base_version:
                raise HTTPException(409, 'El borrador cambió en otra sesión. Recárgalo antes de guardar')
            # Un reintento con el contenido ya guardado y su versión vigente
            # no crea una revisión ni otra entrada en la bitácora.
            old_links = _link_values(_read_links(connection, branch_id, 'draft'))
            element_ids = {element.id for element in body.document.elements}
            links = body.links if body.links is not None else [
                link for link in old_links if link.element_id in element_ids]
            _validate_links(connection, branch_id, body.document, links, previous=old_links)
            if before['draft_document'] == document and _link_json(old_links) == _link_json(links):
                row = before
            else:
                row = connection.execute(
                    '''UPDATE store_map SET draft_document=%s,draft_version=draft_version+1,
                           draft_updated_by=%s,draft_updated_at=NOW()
                       WHERE branch_id=%s
                        RETURNING *''',
                     (Jsonb(document), user['id'], branch_id)).fetchone()
                if _link_json(old_links) != _link_json(links):
                    _write_links(connection, branch_id, 'draft', links)
                record_change(connection, branch_id, user, 'map.draft_saved',
                               before={'version': before['draft_version'],
                                       'document': before['draft_document'], 'links': _link_json(old_links)},
                               after={'version': row['draft_version'], 'document': document, 'links': _link_json(links)},
                               message='Borrador del mapa guardado; todavía no está publicado')
            link_rows = _read_links(connection, branch_id, 'draft')
            connection.commit()
        response.headers['Cache-Control'] = 'no-store'
        return _response(branch_id, row, link_rows)

    @router.get('/branches/{branch_id}/map', response_model=PublishedResponse)
    def read_published(branch_id: UUID, response: Response, user=Depends(current_user)):
        with get_connection() as connection:
            require_branch_actor(connection, branch_id, user, admin=True, staff=True, customer=True)
            # El bloqueo evita mezclar documento y vínculos de publicaciones distintas.
            row = connection.execute(
                f'SELECT {MAP_COLUMNS} FROM store_map WHERE branch_id=%s FOR SHARE', (branch_id,)).fetchone()
            links = _read_links(connection, branch_id, 'published') if row and row.get('published_document') else []
            result = _published_response(branch_id, row, links)
        response.headers['Cache-Control'] = 'no-store'
        return result

    @router.post('/branches/{branch_id}/map/publish', response_model=PublishedResponse)
    def publish(branch_id: UUID, body: PublishRequest, response: Response, user=Depends(current_user)):
        require_editor(user)
        with get_connection() as connection:
            require_branch_actor(connection, branch_id, user, admin=True)
            before = connection.execute(
                f'SELECT {MAP_COLUMNS} FROM store_map WHERE branch_id=%s FOR UPDATE', (branch_id,)).fetchone()
            if (not before or before['draft_version'] != body.base_version
                    or before.get('published_version', 0) != body.base_published_version):
                raise HTTPException(409, 'El borrador o el publicado cambió. Recarga antes de publicar')
            if before['draft_document'] is None:
                raise HTTPException(422, 'Guarda primero un borrador con al menos un estante asociado')
            document = MapDocument.model_validate(before['draft_document'])
            links = _link_values(_read_links(connection, branch_id, 'draft'))
            if not links:
                raise HTTPException(422, 'Asocia al menos una figura a un estante activo antes de publicar')
            _validate_links(connection, branch_id, document, links)
            previous_links = _link_values(_read_links(connection, branch_id, 'published'))
            if (before.get('published_document') == before['draft_document']
                    and _link_json(previous_links) == _link_json(links)):
                row = before
            else:
                row = connection.execute(
                    '''UPDATE store_map SET published_document=draft_document,
                              published_version=published_version+1,published_draft_version=draft_version,
                              published_by=%s,published_at=NOW()
                       WHERE branch_id=%s RETURNING *''', (user['id'], branch_id)).fetchone()
                if _link_json(previous_links) != _link_json(links):
                    _write_links(connection, branch_id, 'published', links)
                record_change(connection, branch_id, user, 'map.published',
                              before={'version': before.get('published_version', 0),
                                      'document': before.get('published_document'), 'links': _link_json(previous_links)},
                              after={'version': row['published_version'], 'document': row['published_document'],
                                     'links': _link_json(links)},
                              message='Mapa publicado; el borrador sigue separado')
            result = _published_response(branch_id, row, _read_links(connection, branch_id, 'published'))
            connection.commit()
        response.headers['Cache-Control'] = 'no-store'
        return result

    return router

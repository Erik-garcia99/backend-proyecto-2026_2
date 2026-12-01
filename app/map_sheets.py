"""E5 — ficha operativa de los estantes colocados en el mapa publicado.

Lee asociaciones y estados ya persistidos; no consulta InfluxDB por figura.
La clasificación y los umbrales viven en ``roi_classification``: aquí solo se
traducen a una lectura agregada, sin escribir asociaciones nuevas.
"""
from datetime import datetime, timezone
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel

from .permissions import is_admin, is_staff, require_branch_actor
from .roi_classification import STALE_SECONDS, customer_availability

Source = Literal['associated', 'camera', 'guide']
Quality = Literal['ok', 'stale', 'no_data', 'camera_moved', 'not_calibrated', 'no_camera']


class SheetProduct(BaseModel):
    id: UUID
    name: str
    sku: str | None = None
    zone: str | None = None
    sources: list[Source]
    availability: str
    availability_label: str
    occupancy_pct: int | None = None
    quality: Quality
    has_guide: bool = False


class SheetCamera(BaseModel):
    node_id: UUID | None = None
    name: str | None = None
    calibrated: bool = False
    last_reading_at: datetime | None = None


class SheetLight(BaseModel):
    id: UUID
    name: str
    channel: int
    node_id: UUID | None = None
    node_name: str | None = None
    product_ids: list[UUID] = []


class MapSheetItem(BaseModel):
    element_id: UUID
    shelf_id: UUID
    shelf_name: str
    location: str | None = None
    products: list[SheetProduct] = []
    camera_note: str
    guide_note: str
    # Diagnóstico interno: solo personal autorizado. El cliente recibe None/[].
    camera: SheetCamera | None = None
    guide_channels: list[SheetLight] = []


class MapSheetResponse(BaseModel):
    branch_id: UUID
    items: list[MapSheetItem] = []
    total: int = 0
    page: int = 1
    page_size: int = 5
    total_pages: int = 1


LINKS_SQL = '''
    SELECT l.element_id, l.shelf_id, s.name AS shelf_name, s.location_label,
           s.camera_node_id, cam.name AS camera_name
      FROM store_map_link l
      JOIN shelf s ON s.id=l.shelf_id
      LEFT JOIN esp32_node cam ON cam.id=s.camera_node_id
     WHERE l.branch_id=%s AND l.stage='published' AND s.is_active
     ORDER BY s.name, l.element_id
'''

PRODUCTS_SQL = '''
    SELECT sp.shelf_id, p.id AS product_id, p.name, p.sku, 'associated' AS source
      FROM shelf_product sp
      JOIN product p ON p.id=sp.product_id AND p.is_active
     WHERE sp.branch_id=%s AND sp.shelf_id=ANY(%s)
    UNION
    SELECT r.shelf_id, p.id, p.name, p.sku, 'camera' AS source
      FROM roi r
      JOIN product p ON p.id=r.product_id AND p.is_active
     WHERE r.is_active AND r.shelf_id=ANY(%s) AND p.organization_id=%s
    UNION
    SELECT gp.shelf_id, p.id, p.name, p.sku, 'guide' AS source
      FROM guide_product_light gpl
      JOIN led_guide_point gp ON gp.id=gpl.guide_point_id
      JOIN product p ON p.id=gpl.product_id AND p.is_active
     WHERE gpl.branch_id=%s AND gp.shelf_id=ANY(%s) AND p.organization_id=%s
'''

ROI_SQL = '''
    SELECT r.shelf_id, r.product_id, r.id AS roi_id, r.name AS roi_name,
           st.status, st.occupancy_pct, st.last_reading_at,
           r.calibration_status, s.camera_node_id,
           s.roi_applied_version AS config_version, c.calibration_version
      FROM roi r
      JOIN shelf s ON s.id=r.shelf_id
      LEFT JOIN roi_state st ON st.roi_id=r.id
      LEFT JOIN roi_calibration_session c ON c.id=r.active_calibration_id
           AND c.state='active' AND c.config_version=s.roi_applied_version
     WHERE r.shelf_id=ANY(%s) AND r.is_active AND s.is_active
'''

LIGHTS_SQL = '''
    SELECT gp.shelf_id, gp.id AS light_id, gp.name, gp.led_index, gp.node_id,
           nd.name AS node_name, gpl.product_id
      FROM led_guide_point gp
      LEFT JOIN esp32_node nd ON nd.id=gp.node_id
      LEFT JOIN guide_product_light gpl ON gpl.guide_point_id=gp.id AND gpl.branch_id=%s
     WHERE gp.shelf_id=ANY(%s)
     ORDER BY gp.led_index, gp.id
'''


def _fresh(last: datetime | None, now: datetime) -> tuple[Quality, int | None]:
    if last is None:
        return 'no_data', None
    if last.tzinfo is None:
        last = last.replace(tzinfo=timezone.utc)
    age = max(0, int((now - last).total_seconds()))
    if age >= STALE_SECONDS:
        return 'stale', None
    return 'ok', age


def _product_quality(row: dict, now: datetime) -> Quality:
    if row.get('calibration_status') != 'calibrated' or row.get('config_version') is None:
        return 'not_calibrated'
    quality, _ = _fresh(row.get('last_reading_at'), now)
    if quality == 'ok' and row.get('status') not in ('empty', 'low', 'medium', 'adequate'):
        return 'no_data'
    return quality


def _build_item(link: dict, products: dict, roi_rows: list, lights: list,
                is_staff: bool, now: datetime) -> MapSheetItem:
    shelf_id = str(link['shelf_id'])
    rows = [row for row in roi_rows if str(row['shelf_id']) == shelf_id]
    shelf_lights = [row for row in lights if str(row['shelf_id']) == shelf_id]
    light_products = {str(row['product_id']) for row in shelf_lights if row.get('product_id')}
    calibrated = any(row.get('calibration_status') == 'calibrated'
                     and row.get('config_version') is not None for row in rows)
    last_reading = max((row['last_reading_at'] for row in rows if row.get('last_reading_at')),
                       default=None)

    items = []
    for (row_shelf_id, product_id), info in sorted(products.items(), key=lambda pair: pair[1]['name']):
        if row_shelf_id != shelf_id:
            continue
        linked = [row for row in rows if str(row['product_id']) == product_id]
        zones = linked or [None]
        for roi in zones:
            if roi is None:
                quality: Quality = 'no_camera' if not link.get('camera_node_id') else 'no_data'
                availability, label = customer_availability(None)
                pct = None
                zone = None
            else:
                quality = _product_quality(roi, now)
                if quality == 'ok':
                    availability, label = customer_availability(roi.get('status'))
                    pct = int(roi['occupancy_pct']) if roi.get('occupancy_pct') is not None else None
                    if pct is None:
                        availability, label = customer_availability(None)
                else:
                    availability, label = customer_availability(None)
                    pct = None
                zone = roi.get('roi_name')
            items.append(SheetProduct(
                id=UUID(product_id), name=info['name'], sku=info.get('sku'), zone=zone,
                sources=sorted(info['sources']), availability=availability,
                availability_label=label, occupancy_pct=pct, quality=quality,
                has_guide=product_id in light_products))

    channels = []
    if is_staff:
        by_light = {}
        for row in shelf_lights:
            by_light.setdefault(str(row['light_id']), []).append(UUID(str(row['product_id'])))
        for row in shelf_lights:
            light_id = str(row['light_id'])
            channels.append(SheetLight(id=UUID(light_id), name=row['name'],
                                       channel=int(row['led_index']),
                                       node_id=UUID(str(row['node_id'])) if row.get('node_id') else None,
                                       node_name=row.get('node_name'),
                                       product_ids=sorted(set(by_light[light_id]))))

    return MapSheetItem(
        element_id=UUID(str(link['element_id'])), shelf_id=UUID(shelf_id),
        shelf_name=link['shelf_name'], location=link.get('location_label'),
        products=items,
        camera_note=('Con monitoreo por cámara' if calibrated else 'Sin monitoreo por cámara'),
        guide_note=('Con guía LED' if shelf_lights else 'Sin guía LED'),
        camera=(SheetCamera(node_id=UUID(str(link['camera_node_id'])) if link.get('camera_node_id') else None,
                            name=link.get('camera_name'), calibrated=calibrated,
                            last_reading_at=last_reading) if is_staff else None),
        guide_channels=channels if is_staff else [],
    )


def create_router(current_user, get_connection):
    router = APIRouter(tags=['Store map sheets'])

    @router.get('/branches/{branch_id}/map/sheets', response_model=MapSheetResponse)
    def read_sheets(branch_id: UUID, response: Response,
                    q: str | None = Query(None, max_length=100),
                    shelf_id: UUID | None = Query(None),
                    page: int = Query(1, ge=1),
                    page_size: int = Query(5, ge=1, le=20),
                    user=Depends(current_user)):
        staff = is_staff(user) or is_admin(user)
        with get_connection() as connection:
            require_branch_actor(connection, branch_id, user,
                                 admin=True, staff=True, customer=True)
            links = connection.execute(LINKS_SQL, (branch_id,)).fetchall()
            shelf_ids = [row['shelf_id'] for row in links]
            products, roi_rows, lights = {}, [], []
            if shelf_ids:
                for row in connection.execute(
                        PRODUCTS_SQL, (branch_id, shelf_ids, shelf_ids,
                                       user.get('organization_id'),
                                       branch_id, shelf_ids, user.get('organization_id'))).fetchall():
                    key = (str(row['shelf_id']), str(row['product_id']))
                    products.setdefault(key, {'name': row['name'], 'sku': row.get('sku'),
                                              'sources': set()})['sources'].add(row['source'])
                roi_rows = connection.execute(ROI_SQL, (shelf_ids,)).fetchall()
                lights = connection.execute(LIGHTS_SQL, (branch_id, shelf_ids)).fetchall()

            now = datetime.now(timezone.utc)
            items = [_build_item(link, products, roi_rows, lights, staff, now) for link in links]

        if shelf_id is not None:
            items = [item for item in items if item.shelf_id == shelf_id]
        if q and q.strip():
            term = q.strip().lower()
            items = [item for item in items
                     if term in item.shelf_name.lower()
                     or (item.location and term in item.location.lower())
                     or any(term in product.name.lower() for product in item.products)]
        total = len(items)
        total_pages = (total + page_size - 1) // page_size if total else 1
        offset = (page - 1) * page_size
        response.headers['Cache-Control'] = 'no-store'
        return MapSheetResponse(branch_id=branch_id, items=items[offset:offset + page_size],
                                total=total, page=page, page_size=page_size,
                                total_pages=total_pages)

    return router

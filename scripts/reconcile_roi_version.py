#!/usr/bin/env python3
"""Prepara una versión ROI posterior a la observada en la cámara.

Simula por defecto. Requiere DATABASE_URL y --commit para escribir.
No envía MQTT, no borra datos y no marca la configuración como aplicada.
Ejecutar sin ediciones/calibraciones concurrentes y recargar la app después.
"""
import argparse
import json
import os
from uuid import UUID


MAX_VERSION = 2**31 - 1
OPEN_STATES = ('draft', 'empty_ready', 'pair_ready', 'committing', 'cancel_pending')


def next_version(current, applied, observed):
    for value in (current, applied, observed):
        if type(value) is not int or not 0 <= value < MAX_VERSION:
            raise ValueError('Versión fuera del rango seguro')
    return max(current, applied, observed) + 1


def reconcile(connection, branch_id, node_id, observed, expected, *, commit=False):
    """El llamador controla la transacción; cualquier excepción debe revertirla."""
    rows = connection.execute(
        '''SELECT s.id, s.roi_version, s.roi_applied_version
           FROM shelf s JOIN esp32_node n ON n.id=s.camera_node_id
           JOIN gateway g ON g.id=n.gateway_id
           WHERE s.branch_id=%s AND s.camera_node_id=%s AND s.is_active
             AND g.branch_id=%s AND g.is_active
             AND n.node_type IN ('camera', 'shelf_cam')
           FOR UPDATE OF s, n, g''', (branch_id, node_id, branch_id)).fetchall()
    if len(rows) != 1:
        raise ValueError('Se requiere exactamente un estante activo de esa cámara y sucursal')
    shelf = rows[0]
    if shelf['roi_version'] != expected:
        raise ValueError('La versión del backend cambió o no coincide; revisa antes de reintentar')
    pending = connection.execute(
        '''SELECT id FROM roi_calibration_session
           WHERE camera_node_id=%s AND state = ANY(%s) AND expires_at > NOW()
           LIMIT 1''', (node_id, list(OPEN_STATES))).fetchone()
    if pending:
        raise ValueError('Hay una calibración abierta; termínala o cancélala primero')
    version = next_version(shelf['roi_version'], shelf['roi_applied_version'], observed)
    report = {
        'shelf_id': str(shelf['id']), 'node_id': str(node_id),
        'previous_version': shelf['roi_version'],
        'applied_version': shelf['roi_applied_version'],
        'observed_camera_version': observed, 'next_version': version,
        'written': commit,
    }
    if commit:
        updated = connection.execute(
            '''UPDATE shelf SET roi_version=%s, updated_at=NOW()
               WHERE id=%s AND camera_node_id=%s AND roi_version=%s
               RETURNING roi_version''',
            (version, shelf['id'], node_id, expected)).fetchone()
        if not updated or updated['roi_version'] != version:
            raise ValueError('No se pudo confirmar la actualización; transacción cancelada')
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--branch-id', type=UUID, required=True)
    parser.add_argument('--node-id', type=UUID, required=True)
    parser.add_argument('--camera-version', type=int, required=True)
    parser.add_argument('--expected-backend-version', type=int, required=True)
    parser.add_argument('--commit', action='store_true')
    args = parser.parse_args()
    url = os.environ.get('DATABASE_URL')
    if not url:
        parser.error('Falta DATABASE_URL (no la pegues en logs ni en el chat)')
    import psycopg
    from psycopg.rows import dict_row

    try:
        with psycopg.connect(url, row_factory=dict_row) as connection:
            connection.execute("SET LOCAL lock_timeout = '5s'")
            report = reconcile(
                connection, args.branch_id, args.node_id, args.camera_version,
                args.expected_backend_version, commit=args.commit)
            if not args.commit:
                connection.rollback()
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    except psycopg.Error:
        raise SystemExit('Error de base de datos; no se confirmó la reconciliación') from None
    print(json.dumps(report, indent=2))
    print('Recarga las zonas y aplícalas desde la app; falta el ACK de la cámara.'
          if args.commit else 'SIMULACIÓN: no se modificaron datos. Usa --commit tras revisar.')


if __name__ == '__main__':
    main()

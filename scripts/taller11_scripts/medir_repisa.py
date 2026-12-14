#!/usr/bin/env python3
"""Medición semiautomatizada de latencia del estado de repisa (7.4).

El cambio de producto es físico y ninguna API lo puede ver, así que el script
usa a la persona como disparador: espera una lectura estable, tú haces el
cambio completo (retiras o repones todo) y pulsas Enter en ese instante. A
partir de ahí sondea `GET /branches/{branch_id}/rois/{roi_id}/occupancy/latest`
y solo acepta una muestra que:

  - sea posterior a la referencia y a t0 (con margen para desfase de reloj),
  - se mueva en la dirección esperada (baja al retirar, sube al reponer),
  - cambie al menos `--min-delta` puntos porcentuales.

Las muestras que no cumplen se descartan y se cuentan; así una fluctuación de
ruido no se confunde con la respuesta al estímulo. Después consulta
`GET .../rois/{roi_id}/state` para registrar la clasificación.

Reporta:
  - t0:  instante del cambio físico (Enter), relativo en la tabla.
  - t6:  instante en que la API ya devuelve la muestra nueva.
  - app: el sondeo de la app es cada 10 s, así que agrega entre 0 y 10 s
         (promedio 5 s) al valor medido.

Requisitos: Python 3.8+, solo biblioteca estándar; ROI calibrada, cámara
encendida y acceso a la sucursal. Relojes sincronizados por NTP.

Ejemplo:
  SELFI_API_URL=https://api.ejemplo.mx \\
  python3 medir_repisa.py --email a@b.mx --password '***' \\
      --branch-id UUID --roi-id UUID --runs 10 --csv repisa.csv
"""

import argparse
import csv
import http.client
import json
import os
import statistics
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit


class Api:
    """Cliente HTTP mínimo con conexión persistente (keep-alive)."""

    def __init__(self, base_url, timeout):
        parts = urlsplit(base_url)
        if parts.scheme not in ('http', 'https') or not parts.hostname:
            raise SystemExit('URL de API inválida (se espera http(s)://host[:puerto])')
        self.scheme = parts.scheme
        self.host = parts.hostname
        self.port = parts.port
        self.prefix = parts.path.rstrip('/')
        self.timeout = timeout
        self.conn = None

    def _connect(self):
        cls = (http.client.HTTPSConnection if self.scheme == 'https'
               else http.client.HTTPConnection)
        self.conn = cls(self.host, self.port, timeout=self.timeout)

    def close(self):
        if self.conn is not None:
            try:
                self.conn.close()
            finally:
                self.conn = None

    def request(self, method, path, body=None, headers=None):
        headers = dict(headers or {})
        data = None if body is None else json.dumps(body).encode()
        if data is not None:
            headers.setdefault('Content-Type', 'application/json')
        last_error = None
        for _ in range(2):
            if self.conn is None:
                self._connect()
            try:
                t0 = time.perf_counter()
                self.conn.request(method, self.prefix + path, body=data, headers=headers)
                response = self.conn.getresponse()
                raw = response.read()
                elapsed = time.perf_counter() - t0
                return response.status, dict(response.getheaders()), raw, elapsed
            except (http.client.HTTPException, OSError) as exc:
                last_error = exc
                self.close()  # reintenta una vez con conexión nueva
        raise last_error


def parse_json(raw):
    try:
        return json.loads(raw.decode() or 'null')
    except (ValueError, UnicodeDecodeError):
        return None


def parse_time(value):
    if not isinstance(value, str) or not value:
        return None
    text = value.replace('Z', '+00:00')
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment


def iso_now():
    return datetime.now(timezone.utc).isoformat(timespec='milliseconds')


def login(api, email, password):
    status, _, raw, _ = api.request('POST', '/auth/login',
                                    {'email': email, 'password': password})
    data = parse_json(raw)
    if status != 200 or not isinstance(data, dict) or not data.get('access_token'):
        detail = (data or {}).get('detail') if isinstance(data, dict) else None
        raise SystemExit(f'No se pudo iniciar sesión (HTTP {status}): {detail or raw[:200]!r}')
    return data['access_token']


def read_occupancy(api, branch_id, roi_id, token):
    status, _, raw, _ = api.request(
        'GET', f'/branches/{branch_id}/rois/{roi_id}/occupancy/latest',
        headers={'Authorization': f'Bearer {token}'})
    data = parse_json(raw)
    if status != 200 or not isinstance(data, dict):
        raise RuntimeError(f'occupancy/latest respondió HTTP {status}: {raw[:160]!r}')
    return data


def read_state(api, branch_id, roi_id, token):
    status, _, raw, _ = api.request(
        'GET', f'/branches/{branch_id}/rois/{roi_id}/state',
        headers={'Authorization': f'Bearer {token}'})
    data = parse_json(raw)
    if status != 200 or not isinstance(data, dict):
        return {'status': None, 'quality': None}
    return data


def read_stable(api, branch_id, roi_id, token, timeout=20.0, poll=1.0):
    """Espera a que dos lecturas consecutivas coincidan para fijar la referencia."""
    deadline = time.perf_counter() + timeout
    latest = read_occupancy(api, branch_id, roi_id, token)
    previous = None
    while time.perf_counter() < deadline:
        value = latest.get('occupancy_pct')
        if value is not None and value == previous and latest.get('status') == 'ok':
            return latest
        previous = value
        time.sleep(poll)
        latest = read_occupancy(api, branch_id, roi_id, token)
    return latest


def run_once(api, branch_id, roi_id, token, action, poll, deadline,
             skew_tolerance, min_delta):
    """Espera el cambio físico, sondea la nueva muestra y devuelve la medición."""
    baseline = read_stable(api, branch_id, roi_id, token)
    base_value = baseline.get('occupancy_pct')
    base_time = parse_time(baseline.get('received_at'))
    if baseline.get('status') != 'ok':
        print(f'  aviso: la última lectura está en estado {baseline.get("status")!r}; '
              'se continúa y se registra.')

    expected = 'down' if action == 'remove' else 'up'
    label = 'Retira TODO el producto' if action == 'remove' else 'Repón TODO el producto'
    input(f'  [{label}] y pulsa Enter justo al terminar... ')
    t0 = time.perf_counter()
    t0_iso = iso_now()
    t0_wall = datetime.now(timezone.utc)

    current = None
    discarded = {'previas_a_t0': 0, 'direccion': 0, 'delta': 0}
    while time.perf_counter() - t0 <= deadline:
        time.sleep(poll)
        latest = read_occupancy(api, branch_id, roi_id, token)
        value = latest.get('occupancy_pct')
        received = parse_time(latest.get('received_at'))
        if value is None or latest.get('status') != 'ok':
            continue
        if base_time is not None and (received is None or received <= base_time):
            continue
        if received is not None and (received - t0_wall).total_seconds() < -skew_tolerance:
            discarded['previas_a_t0'] += 1
            continue
        moved = ('down' if value < base_value else 'up'
                 if value > base_value else 'same')
        if moved != expected:
            discarded['direccion'] += 1
            continue
        if abs(value - base_value) < min_delta:
            discarded['delta'] += 1
            continue
        current = {'value': value, 'received_at': received,
                   'status': latest.get('status')}
        break
    total = time.perf_counter() - t0
    detail = ', '.join(f'{name}={count}' for name, count in discarded.items() if count)
    if current is None:
        return {'ok': False, 'action': action, 't0': t0_iso, 'total': total,
                'base': base_value, 'value': None, 'received_at': None,
                'state': None, 'quality': None,
                'detail': f'sin muestra válida antes del límite ({detail or "sin cambios"})'}

    state = read_state(api, branch_id, roi_id, token)
    moved = ('down' if current['value'] < base_value else 'up'
             if current['value'] > base_value else 'same')
    correct = moved == expected
    skew = None
    if current['received_at'] is not None:
        skew = (current['received_at'] - t0_wall).total_seconds()
    return {'ok': True, 'action': action, 't0': t0_iso, 'total': total,
            'base': base_value, 'value': current['value'],
            'received_at': current['received_at'].isoformat(timespec='milliseconds')
            if current['received_at'] else None,
            'state': state.get('status'), 'quality': state.get('quality'),
            'correct': correct, 'moved': moved, 'skew': skew, 'detail': detail}


def fmt(value, digits=3):
    return f'{value:.{digits}f}'


def main():
    parser = argparse.ArgumentParser(
        description='Mide la latencia del estado de repisa con un disparador manual.')
    parser.add_argument('--api', default=os.environ.get('SELFI_API_URL'),
                        help='URL base del backend (o SELFI_API_URL)')
    parser.add_argument('--token', default=os.environ.get('SELFI_TOKEN'),
                        help='JWT ya emitido (o SELFI_TOKEN); no se imprime')
    parser.add_argument('--email', default=os.environ.get('SELFI_EMAIL'))
    parser.add_argument('--password', default=os.environ.get('SELFI_PASSWORD'))
    parser.add_argument('--branch-id', required=True)
    parser.add_argument('--roi-id', required=True)
    parser.add_argument('--runs', type=int, default=10)
    parser.add_argument('--start', choices=('remove', 'restore'), default='remove',
                        help='acción de la primera corrida (luego alternan)')
    parser.add_argument('--poll', type=float, default=1.0,
                        help='intervalo de sondeo en segundos (por defecto 1)')
    parser.add_argument('--deadline', type=float, default=45.0,
                        help='límite de espera por corrida en segundos')
    parser.add_argument('--skew-tolerance', type=float, default=3.0,
                        help='margen para desfase de reloj al exigir muestra posterior a t0 (s)')
    parser.add_argument('--min-delta', type=int, default=5,
                        help='cambio mínimo de porcentaje para aceptar la muestra (por defecto 5)')
    parser.add_argument('--timeout', type=float, default=20.0,
                        help='timeout HTTP por petición en segundos')
    parser.add_argument('--csv', help='archivo CSV de salida')
    args = parser.parse_args()

    if not args.api:
        parser.error('falta --api (o SELFI_API_URL)')
    if not args.token and not (args.email and args.password):
        parser.error('use --token, o bien --email y --password')
    if args.runs < 1:
        parser.error('--runs debe ser al menos 1')

    api = Api(args.api, args.timeout)
    try:
        token = args.token or login(api, args.email, args.password)
        print('La cámara debe estar encendida, la ROI calibrada y los relojes '
              'sincronizados por NTP.')
        print(f'Plan: {args.runs} corridas alternando retiro y reposición. '
              'Cada Enter marca t0.\n')

        rows = []
        for index in range(1, args.runs + 1):
            action = args.start if index % 2 else (
                'restore' if args.start == 'remove' else 'remove')
            print(f'Corrida {index}/{args.runs}:')
            result = run_once(api, args.branch_id, args.roi_id, token,
                              action, args.poll, args.deadline,
                              args.skew_tolerance, args.min_delta)
            rows.append(result)
            if result['ok']:
                print(f'  OK  total {result["total"]:.2f} s  '
                      f'{result["base"]} % → {result["value"]} %  '
                      f'estado={result["state"]}/{result["quality"]}  '
                      f'received_at={result["received_at"]}')
                if result['skew'] is not None and result['skew'] < -2:
                    print(f'  aviso: received_at es {abs(result["skew"]):.1f} s anterior a t0; '
                          'posible desfase de reloj, revísalo en las observaciones.')
            else:
                print(f'  FALLO: {result["detail"]}')
    finally:
        api.close()

    success = [row for row in rows if row['ok']]
    failures = [row for row in rows if not row['ok']]

    print('\n## 7.4 Resultados del estado de repisa (medición con disparador manual)\n')
    print('| # | `t0` (s) | `t6` (s) | Total (s) | ¿Estado correcto? | Observaciones |')
    print('|---|---:|---:|---:|---|---|')
    for index, row in enumerate(rows, 1):
        if not row['ok']:
            print(f'| {index} | 0.000 | n/d | n/d | No | {row["detail"]} |')
            continue
        verdict = 'Sí' if row['correct'] and row['quality'] == 'ok' else (
            f'Sí (calidad {row["quality"]})' if row['correct'] else 'Revisar')
        note = (f'{row["base"]} % → {row["value"]} %; estado {row["state"]}; '
                f'app +0–10 s')
        if row['skew'] is not None and row['skew'] < -2:
            note += f'; posible desfase de reloj ({row["skew"]:.1f} s)'
        print(f'| {index} | 0.000 | {fmt(row["total"])} | {row["total"]:.2f} '
              f'| {verdict} | {note} |')

    if success:
        totals = [row['total'] for row in success]
        print(f'| **Promedio** | — | — | **{statistics.mean(totals):.2f}** | — | '
              f'app +0–10 s (promedio +5 s) |')
        print(f'| **Mínimo** | — | — | **{min(totals):.2f}** | — | — |')
        print(f'| **Máximo** | — | — | **{max(totals):.2f}** | — | — |')
        if len(totals) >= 2:
            print(f'\nMediana: {statistics.median(totals):.2f} s · '
                  f'desviación estándar: {statistics.pstdev(totals):.2f} s')
        coherent = sum(1 for row in success if row['correct'])
        print(f'Dirección coherente con el estímulo: {coherent}/{len(success)}.')
        if failures:
            print(f'Atención: {len(failures)} corrida(s) sin muestra nueva; se conservan.')
    else:
        print('\nNinguna corrida detectó muestra nueva: revisar cámara, ROI y calibración.')

    print('\nNota: `t6` es cuando la API ya devuelve la muestra; la app sondea cada '
          '10 s, por eso agrega entre 0 y 10 s. El estímulo físico ocurre justo antes '
          'del Enter, así que el error humano es de fracciones de segundo frente al '
          'ciclo de 5 s de la cámara.')

    if args.csv:
        with open(args.csv, 'w', newline='', encoding='utf-8') as handle:
            writer = csv.writer(handle)
            writer.writerow(['#', 'accion', 't0_iso', 'total_s', 'base_pct',
                             'nuevo_pct', 'received_at', 'estado', 'calidad',
                             'direccion', 'coherente', 'desfase_s', 'ok', 'detalle'])
            for index, row in enumerate(rows, 1):
                writer.writerow([
                    index, row['action'], row['t0'], f'{row["total"]:.2f}',
                    row['base'], row['value'], row['received_at'],
                    row['state'], row['quality'], row.get('moved'),
                    row.get('correct'), '' if row.get('skew') is None else f'{row["skew"]:.1f}',
                    row['ok'], row['detail']])
        print(f'\nCSV escrito en {args.csv}')

    return 0 if not failures else 1


if __name__ == '__main__':
    sys.exit(main())

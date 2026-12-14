#!/usr/bin/env python3
"""Medición automatizada de latencia de la fotografía bajo demanda (7.5).

Reproduce el flujo de la app sin la app:

  1. POST /branches/{branch_id}/devices/{device_id}/snapshot/request
     (el backend manda snapshot.request por WSS; la RPi publica MQTT/TLS,
     la cámara captura y sube el JPEG por HTTP local; el POST responde
     cuando la imagen llegó a la RPi, con espera máxima de 15 s)
  2. GET  /branches/{branch_id}/devices/{device_id}/snapshot
     devuelve el JPEG con la cabecera X-Captured-At.

El script toma una imagen de referencia, lanza la solicitud y sondea el GET
hasta que cambia la marca de captura o el contenido. Reporta:

  - t_req:   duración del POST (orden -> imagen en la RPi)
  - t_ready: orden -> imagen nueva disponible por la API
  - app_est: estimación del tiempo visible en la app, que sondea cada 2.5 s
             después de que regresa el POST.

Requisitos: Python 3.8+, solo biblioteca estándar. El usuario necesita acceso
a la sucursal y la cámara debe estar encendida y registrada.

Ejemplo:
  SELFI_API_URL=https://api.ejemplo.mx \\
  python3 medir_foto.py --email a@b.mx --password '***' \\
      --branch-id UUID --device-id UUID --runs 10 --csv foto.csv
"""

import argparse
import csv
import hashlib
import http.client
import json
import math
import os
import statistics
import sys
import time
from datetime import datetime, timezone
from urllib.parse import urlsplit

APP_POLL_SECONDS = 2.5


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


def snapshot_state(api, branch_id, device_id, token):
    """Devuelve (captured_at, hash, bytes) de la última imagen, o None si no hay."""
    status, headers, raw, _ = api.request(
        'GET', f'/branches/{branch_id}/devices/{device_id}/snapshot',
        headers={'Authorization': f'Bearer {token}'})
    if status == 404:
        return None
    if status != 200:
        raise RuntimeError(f'GET snapshot respondió HTTP {status}')
    captured = headers.get('X-Captured-At')
    digest = hashlib.sha256(raw).hexdigest()
    return {'captured_at': captured, 'hash': digest, 'bytes': len(raw)}


def run_once(api, branch_id, device_id, token, baseline, poll, deadline):
    t0 = time.perf_counter()
    t0_iso = iso_now()
    status, _, raw, t_req = api.request(
        'POST', f'/branches/{branch_id}/devices/{device_id}/snapshot/request',
        headers={'Authorization': f'Bearer {token}'})
    detail = None
    if status not in (200, 202):
        data = parse_json(raw)
        detail = (data or {}).get('detail') if isinstance(data, dict) else raw[:200]
        return {'t0': t0_iso, 'ok': False, 't_req': t_req, 't_ready': None,
                'http_req': status, 'http_get': None, 'captured_at': None,
                'new': False, 'detail': detail}

    current = None
    while time.perf_counter() - t0 <= deadline:
        time.sleep(poll)
        current = snapshot_state(api, branch_id, device_id, token)
        if current is None:
            continue
        changed = (baseline is None
                   or current['captured_at'] != baseline['captured_at']
                   or current['hash'] != baseline['hash'])
        if changed:
            break
        current = None
    t_ready = time.perf_counter() - t0
    if current is None:
        return {'t0': t0_iso, 'ok': False, 't_req': t_req, 't_ready': t_ready,
                'http_req': status, 'http_get': 200, 'captured_at': None,
                'new': False, 'detail': 'sin imagen nueva antes del límite'}

    wait_after_req = max(0.0, t_ready - t_req)
    polls = max(1, math.ceil(wait_after_req / APP_POLL_SECONDS))
    app_est = t_req + polls * APP_POLL_SECONDS
    return {'t0': t0_iso, 'ok': True, 't_req': t_req, 't_ready': t_ready,
            'http_req': status, 'http_get': 200,
            'captured_at': current['captured_at'], 'new': True,
            'app_est': app_est, 'detail': f'{current["bytes"]} bytes'}


def fmt(value, digits=3):
    return f'{value:.{digits}f}'


def main():
    parser = argparse.ArgumentParser(
        description='Mide la latencia de la fotografía bajo demanda llamando a la API real.')
    parser.add_argument('--api', default=os.environ.get('SELFI_API_URL'),
                        help='URL base del backend (o SELFI_API_URL)')
    parser.add_argument('--token', default=os.environ.get('SELFI_TOKEN'),
                        help='JWT ya emitido (o SELFI_TOKEN); no se imprime')
    parser.add_argument('--email', default=os.environ.get('SELFI_EMAIL'))
    parser.add_argument('--password', default=os.environ.get('SELFI_PASSWORD'))
    parser.add_argument('--branch-id', required=True)
    parser.add_argument('--device-id', required=True,
                        help='UUID del nodo de cámara')
    parser.add_argument('--runs', type=int, default=10)
    parser.add_argument('--poll', type=float, default=0.5,
                        help='intervalo de sondeo del GET en segundos (por defecto 0.5)')
    parser.add_argument('--deadline', type=float, default=40.0,
                        help='límite de espera por corrida en segundos')
    parser.add_argument('--pause', type=float, default=2.0,
                        help='espera entre corridas en segundos')
    parser.add_argument('--warmup', type=int, default=1,
                        help='corridas de calentamiento no contadas (por defecto 1)')
    parser.add_argument('--timeout', type=float, default=30.0,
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
        baseline = snapshot_state(api, args.branch_id, args.device_id, token)

        for index in range(args.warmup):
            result = run_once(api, args.branch_id, args.device_id, token,
                              baseline, args.poll, args.deadline)
            print(f'calentamiento {index + 1}/{args.warmup}: '
                  f'{(result["t_ready"] or 0):.2f} s '
                  f'(POST {result["t_req"]:.2f} s, ok={result["ok"]})')
            time.sleep(args.pause)
            baseline = snapshot_state(api, args.branch_id, args.device_id, token)

        rows = []
        for index in range(1, args.runs + 1):
            result = run_once(api, args.branch_id, args.device_id, token,
                              baseline, args.poll, args.deadline)
            rows.append(result)
            if result['ok']:
                baseline = snapshot_state(api, args.branch_id, args.device_id, token)
                print(f'OK  #{index:02d}  total {result["t_ready"] * 1000:8.1f} ms  '
                      f'POST {result["t_req"] * 1000:7.1f} ms  '
                      f'app≈{result["app_est"] * 1000:7.0f} ms  '
                      f'captured_at={result["captured_at"]}')
            else:
                print(f'FALLO #{index:02d}  {result["detail"]}')
            if index < args.runs:
                time.sleep(args.pause)
    finally:
        api.close()

    success = [row for row in rows if row['ok']]
    failures = [row for row in rows if not row['ok']]

    print('\n## 7.5 Resultados de la fotografía bajo demanda (medición por script)\n')
    print('| # | Toque (s) | Foto visible (s) | Total (ms) | ¿Imagen nueva? | Observaciones |')
    print('|---|---:|---:|---:|---|---|')
    for index, row in enumerate(rows, 1):
        if row['ok']:
            note = f'POST {row["t_req"] * 1000:.0f} ms; app≈{row["app_est"] * 1000:.0f} ms'
            print(f'| {index} | 0.000 | {fmt(row["t_ready"])} '
                  f'| {row["t_ready"] * 1000:.0f} | Sí | {note} |')
        else:
            note = str(row['detail']).replace('|', '/')
            print(f'| {index} | 0.000 | n/d | n/d | No | HTTP {row["http_req"]}: {note} |')

    if success:
        totals_ms = [row['t_ready'] * 1000 for row in success]
        app_ms = [row['app_est'] * 1000 for row in success]
        print(f'| **Promedio** | — | — | **{statistics.mean(totals_ms):.0f}** | — | app≈{statistics.mean(app_ms):.0f} ms |')
        print(f'| **Mínimo** | — | — | **{min(totals_ms):.0f}** | — | app≈{min(app_ms):.0f} ms |')
        print(f'| **Máximo** | — | — | **{max(totals_ms):.0f}** | — | app≈{max(app_ms):.0f} ms |')
        if len(totals_ms) >= 2:
            print(f'\nMediana: {statistics.median(totals_ms):.0f} ms · '
                  f'desviación estándar: {statistics.pstdev(totals_ms):.0f} ms')
        if failures:
            print(f'\nAtención: {len(failures)} corrida(s) fallida(s); se conservan en la tabla.')
    else:
        print('\nNinguna corrida obtuvo imagen nueva: revisar cámara, gateway y nodo.')

    print('\nNota: «Foto visible» es cuando la API ya devuelve la imagen nueva '
          '(sondeo del script). La app sondea cada 2.5 s, por eso se reporta '
          'también la estimación app≈.')

    if args.csv:
        with open(args.csv, 'w', newline='', encoding='utf-8') as handle:
            writer = csv.writer(handle)
            writer.writerow(['#', 't0_iso', 't_req_s', 't_ready_s', 'total_ms',
                             'app_est_ms', 'http_req', 'http_get', 'new',
                             'captured_at', 'detail'])
            for index, row in enumerate(rows, 1):
                writer.writerow([
                    index, row['t0'], f'{row["t_req"]:.3f}',
                    '' if row['t_ready'] is None else f'{row["t_ready"]:.3f}',
                    '' if row['t_ready'] is None else f'{row["t_ready"] * 1000:.1f}',
                    '' if not row['ok'] else f'{row["app_est"] * 1000:.0f}',
                    row['http_req'], row['http_get'], row['new'],
                    row['captured_at'], row['detail']])
        print(f'\nCSV escrito en {args.csv}')

    return 0 if not failures else 1


if __name__ == '__main__':
    sys.exit(main())

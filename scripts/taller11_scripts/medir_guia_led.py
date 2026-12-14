#!/usr/bin/env python3
"""Medición automatizada de latencia de la guía LED (sección 7.6 del reporte).

Mide, de extremo a extremo, el tiempo entre enviar la orden de encender un
canal de la guía y recibir la confirmación (ACK) del nodo:

    script -> FastAPI -> WSS/TLS -> Raspberry Pi -> MQTT/TLS -> ESP32-C3
           -> LED encendido -> resultado -> ... -> respuesta HTTP

Usa `POST /branches/{branch_id}/devices/{device_id}/lights/test`, que espera
el `guide.result` del nodo (no el PUBACK de MQTT), así que el tiempo medido es
una cota superior del instante en que el LED se enciende: el nodo confirma
después de aplicarlo.

Lo que SÍ mide: latencia de la orden y del ACK (columna «ACK visible»).
Lo que NO mide: el encendido físico del LED (requiere cámara/fotodiodo) ni el
renderizado de la app. Para la columna «LED encendido» se reporta «≤ ACK»,
que es válido porque el ACK se emite después de aplicar el canal.

Requisitos: Python 3.8+, solo biblioteca estándar. El usuario debe tener rol
admin o staff sobre la sucursal.

Ejemplos:
  # Con correo y contraseña (el script obtiene el token)
  SELFI_API_URL=https://api.ejemplo.mx \\
  python3 medir_guia_led.py --email a@b.mx --password '***' \\
      --branch-id UUID --device-id UUID --channel 0 --runs 10

  # Con un token ya emitido (nunca se imprime)
  python3 medir_guia_led.py --api https://api.ejemplo.mx --token "$TOKEN" \\
      --branch-id UUID --device-id UUID --channel 0 --runs 10 --csv guia.csv
"""

import argparse
import csv
import http.client
import json
import os
import statistics
import sys
import time
import uuid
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
                return response.status, raw, elapsed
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
    status, raw, _ = api.request('POST', '/auth/login',
                                 {'email': email, 'password': password})
    data = parse_json(raw)
    if status != 200 or not isinstance(data, dict) or not data.get('access_token'):
        detail = (data or {}).get('detail') if isinstance(data, dict) else None
        raise SystemExit(f'No se pudo iniciar sesión (HTTP {status}): {detail or raw[:200]!r}')
    return data['access_token']


def run_once(api, branch_id, device_id, channel, duration, token):
    headers = {'Authorization': f'Bearer {token}', 'Accept': 'application/json'}
    path = f'/branches/{branch_id}/devices/{device_id}/lights/test'
    t0_iso = iso_now()
    t0 = time.perf_counter()
    status, raw, elapsed = api.request('POST', path,
                                       {'channel': channel,
                                        'duration_seconds': duration},
                                       headers)
    t_ack_iso = iso_now()
    data = parse_json(raw)
    ok = (status == 200 and isinstance(data, dict)
          and data.get('status') == 'applied' and data.get('light') == 'on')
    return {
        't0': t0_iso,
        't_ack': t_ack_iso,
        'elapsed': elapsed,
        'http': status,
        'ok': ok,
        'status': (data or {}).get('status') if isinstance(data, dict) else None,
        'light': (data or {}).get('light') if isinstance(data, dict) else None,
        'detail': ((data or {}).get('detail') if isinstance(data, dict) else raw[:200]),
    }


def fmt(value, digits=3):
    return f'{value:.{digits}f}'


def main():
    parser = argparse.ArgumentParser(
        description='Mide la latencia de la guía LED llamando a la API real.')
    parser.add_argument('--api', default=os.environ.get('SELFI_API_URL'),
                        help='URL base del backend (o SELFI_API_URL)')
    parser.add_argument('--token', default=os.environ.get('SELFI_TOKEN'),
                        help='JWT ya emitido (o SELFI_TOKEN); no se imprime')
    parser.add_argument('--email', default=os.environ.get('SELFI_EMAIL'))
    parser.add_argument('--password', default=os.environ.get('SELFI_PASSWORD'))
    parser.add_argument('--branch-id', required=True)
    parser.add_argument('--device-id', required=True,
                        help='UUID del nodo de guía (no de la cámara)')
    parser.add_argument('--channel', type=int, default=0, help='canal LED (0-9)')
    parser.add_argument('--runs', type=int, default=10)
    parser.add_argument('--duration', type=int, default=2,
                        help='segundos que el LED permanece encendido (1-30)')
    parser.add_argument('--pause', type=float, default=None,
                        help='espera entre corridas (por defecto duration + 1 s)')
    parser.add_argument('--warmup', type=int, default=1,
                        help='corridas de calentamiento no contadas (por defecto 1)')
    parser.add_argument('--timeout', type=float, default=20.0,
                        help='timeout HTTP por corrida en segundos')
    parser.add_argument('--csv', help='archivo CSV de salida')
    args = parser.parse_args()

    if not args.api:
        parser.error('falta --api (o SELFI_API_URL)')
    if not args.token and not (args.email and args.password):
        parser.error('use --token, o bien --email y --password')
    if args.runs < 1:
        parser.error('--runs debe ser al menos 1')
    if not 1 <= args.duration <= 30:
        parser.error('--duration debe estar entre 1 y 30')
    pause = args.pause if args.pause is not None else args.duration + 1.0

    api = Api(args.api, args.timeout)
    try:
        token = args.token or login(api, args.email, args.password)

        for index in range(args.warmup):
            result = run_once(api, args.branch_id, args.device_id,
                              args.channel, args.duration, token)
            print(f'calentamiento {index + 1}/{args.warmup}: '
                  f'{result["elapsed"] * 1000:.0f} ms '
                  f'(HTTP {result["http"]}, status={result["status"]})')
            time.sleep(pause)

        rows = []
        for index in range(1, args.runs + 1):
            result = run_once(api, args.branch_id, args.device_id,
                              args.channel, args.duration, token)
            rows.append(result)
            mark = 'OK ' if result['ok'] else 'FALLO'
            print(f'{mark} #{index:02d}  {result["elapsed"] * 1000:8.1f} ms  '
                  f'HTTP {result["http"]}  status={result["status"]}  '
                  f'light={result["light"]}  t0={result["t0"]}')
            if index < args.runs:
                time.sleep(pause)
    finally:
        api.close()

    success = [row['elapsed'] for row in rows if row['ok']]
    failures = [row for row in rows if not row['ok']]

    print('\n## 7.6 Resultados de la guía LED (medición por script)\n')
    print('| # | Toque (s) | LED encendido (s) | ACK visible (s) | Total (ms) | ¿< 3 s? | Observaciones |')
    print('|---|---:|---:|---:|---:|---|---|')
    for index, row in enumerate(rows, 1):
        ok = row['ok']
        note = 'applied/on' if ok else f'HTTP {row["http"]}: {row["status"]}/{row["light"]}'
        print(f'| {index} | 0.000 | ≤ {fmt(row["elapsed"])} | {fmt(row["elapsed"])} '
              f'| {row["elapsed"] * 1000:.0f} | {"Sí" if ok and row["elapsed"] < 3 else "No"} '
              f'| {note} |')

    if success:
        values_ms = [value * 1000 for value in success]
        print(f'| **Promedio** | — | — | — | **{statistics.mean(values_ms):.0f}** | — | {len(success)}/{len(rows)} exitosas |')
        print(f'| **Mínimo** | — | — | — | **{min(values_ms):.0f}** | — | — |')
        print(f'| **Máximo** | — | — | — | **{max(values_ms):.0f}** | — | — |')
        if len(values_ms) >= 2:
            mediana = statistics.median(values_ms)
            ordenadas = sorted(values_ms)
            p95 = ordenadas[min(len(ordenadas) - 1, max(0, round(0.95 * (len(ordenadas) - 1))))]
            print(f'\nMediana: {mediana:.0f} ms · p95: {p95:.0f} ms · '
                  f'desviación estándar: {statistics.pstdev(values_ms):.0f} ms')
        if failures:
            print(f'\nAtención: {len(failures)} corrida(s) sin ACK aplicado; '
                  'no se eliminan del cálculo ni se presentan como exitosas.')
    else:
        print('\nNinguna corrida recibió ACK aplicado: revisar gateway, nodo y canal.')

    print('\nNota: «LED encendido» se reporta como cota superior (≤ ACK) porque '
          'el nodo confirma después de aplicar el canal. El encendido físico y el '
          'tiempo de la app solo se pueden medir con video; el tiempo del script '
          'no incluye el renderizado de la app.')

    if args.csv:
        with open(args.csv, 'w', newline='', encoding='utf-8') as handle:
            writer = csv.writer(handle)
            writer.writerow(['#', 't0_iso', 't_ack_iso', 'total_ms', 'http',
                             'status', 'light', 'ok', 'detail'])
            for index, row in enumerate(rows, 1):
                writer.writerow([index, row['t0'], row['t_ack'],
                                 f'{row["elapsed"] * 1000:.1f}', row['http'],
                                 row['status'], row['light'], row['ok'],
                                 row['detail']])
        print(f'\nCSV escrito en {args.csv}')

    return 0 if not failures else 1


if __name__ == '__main__':
    sys.exit(main())

#!/usr/bin/env python3
"""Rota el token propio de un gateway contra la API desplegada.

No guarda secretos: la contraseña se pide por consola y el access token solo
vive en memoria. El token nuevo lo genera el backend y viaja por WSS a la RPi.

Uso:
    SELFIQ_API_URL=https://selfiq.up.railway.app \
        python3 scripts/rotate_gateway_token.py \
        --gateway-id rpi-68f9cc12198f4ba3bfa29d6a925dca7f --email admin@tienda.mx

Requiere un usuario con acceso a la sucursal del gateway (owner, gerencia,
manager o rh) y que el backend tenga desplegado el token propio por gateway.
"""
import argparse
import getpass
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request


def request(base_url, path, payload, access_token=None, timeout=90):
    body = json.dumps(payload).encode() if payload is not None else None
    headers = {'Accept': 'application/json'}
    if body is not None:
        headers['Content-Type'] = 'application/json'
    if access_token:
        headers['Authorization'] = 'Bearer ' + access_token
    req = urllib.request.Request(base_url.rstrip('/') + path, data=body,
                                 headers=headers, method='POST')
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return json.loads(response.read() or b'{}')
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode(errors='replace')
        raise SystemExit(f'HTTP {exc.code}: {detail}') from None
    except urllib.error.URLError as exc:
        raise SystemExit(f'No se pudo conectar con {base_url}: {exc.reason}') from None


def main():
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument('--base-url', default=os.environ.get('SELFIQ_API_URL', ''),
                        help='URL del backend (o variable SELFIQ_API_URL)')
    parser.add_argument('--gateway-id', required=True,
                        help='rpi_identifier del gateway, tal como lo conoce el backend')
    parser.add_argument('--email', required=True, help='Usuario con acceso a la sucursal')
    parser.add_argument('--timeout', type=int, default=90,
                        help='Segundos de espera de la confirmación de la RPi')
    args = parser.parse_args()
    if not args.base_url:
        raise SystemExit('Falta --base-url o SELFIQ_API_URL')
    password = getpass.getpass('Contraseña: ')
    login = request(args.base_url, '/auth/login',
                    {'email': args.email, 'password': password})
    result = request(args.base_url,
                     '/gateways/' + urllib.parse.quote(args.gateway_id, safe='') + '/token',
                     None, login['access_token'], args.timeout)
    print(json.dumps(result, indent=2, ensure_ascii=False))
    if result.get('ok') is not True:
        sys.exit(1)
    print('Token rotado: la RPi lo guardó y debe reconectar con el nuevo.', file=sys.stderr)


if __name__ == '__main__':
    main()

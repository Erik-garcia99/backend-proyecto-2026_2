"""PostgreSQL enrollment and device identity; no per-device environment mapping."""
import base64
import hmac
import re
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import HTTPException
from psycopg.errors import UniqueViolation
from .security import generate_registration_token
from .security_tokens import token_hash


def verify_proof(identifier, nonce, public_key, signature):
    if not re.fullmatch(r'[A-Za-z0-9_-]{1,64}', identifier):
        raise ValueError('Identificador incorrecto')
    try:
        key = base64.b64decode(public_key, validate=True)
        proof = base64.b64decode(signature, validate=True)
        Ed25519PublicKey.from_public_bytes(key).verify(
            proof, ('selfiq-gateway-v1:' + identifier + ':' + nonce).encode())
    except (ValueError, TypeError, InvalidSignature):
        raise ValueError('Identidad de dispositivo inválida') from None


def active_token(connection, digest, branch_id=None):
    """Token de sucursal vigente; solo sirve para dar de alta o reparar un gateway."""
    return connection.execute('''SELECT t.id,t.branch_id,t.organization_id
        FROM organization_token t JOIN branch b ON b.id=t.branch_id AND b.organization_id=t.organization_id
        JOIN organization o ON o.id=b.organization_id
        WHERE t.token_hash=%s AND t.is_active AND t.revoked_at IS NULL
        AND b.is_active AND o.is_active AND 'register_gateway'=ANY(t.scopes)
        AND (t.expires_at IS NULL OR t.expires_at>NOW())
        AND (%s::uuid IS NULL OR t.branch_id=%s::uuid)''',
        (digest, branch_id, branch_id)).fetchone()


def validate_gateway_token(get_connection, gateway_id, digest):
    """Un token vale solo para su gateway, en una sucursal y empresa activas."""
    with get_connection() as connection:
        return connection.execute('''SELECT 1 FROM gateway g
            JOIN branch b ON b.id=g.branch_id JOIN organization o ON o.id=b.organization_id
            WHERE g.rpi_identifier=%s AND g.is_active AND b.is_active AND o.is_active
            AND g.token_hash=%s AND g.token_revoked_at IS NULL''',
            (gateway_id, digest)).fetchone() is not None


def enroll(get_connection, identifier, public_key, raw_token):
    """Alta con token de sucursal; reconexión solo con el token propio del gateway.

    La primera vez se emite un token propio y se devuelve en `issued_token` para
    que el canal WSS lo entregue al gateway. Después, el token de sucursal ya no
    autentica a ese gateway: solo su token (o una rotación desde la app).
    """
    digest = token_hash(raw_token)
    try:
        with get_connection() as connection:
            existing = connection.execute('SELECT * FROM gateway WHERE rpi_identifier=%s FOR UPDATE',
                                          (identifier,)).fetchone()
            if existing and existing['device_public_key'] not in (None, public_key):
                raise HTTPException(403, 'La identidad no coincide con la Raspberry registrada')
            if existing and not existing['is_active']:
                raise HTTPException(403, 'Gateway desactivado; contacte a soporte')
            own_hash = existing['token_hash'] if existing else None
            if own_hash and existing['token_revoked_at'] is None and hmac.compare_digest(own_hash, digest):
                connection.commit()
                return {**existing, 'token_valid': True, 'token_hash': digest, 'issued_token': None}
            token = active_token(connection, digest, existing['branch_id'] if existing else None)
            if token:
                # El token de sucursal no reemplaza un token propio vigente.
                if own_hash and existing['token_revoked_at'] is None:
                    raise HTTPException(403, 'El gateway ya tiene un token propio; '
                                             'use su token o rótelo desde la app')
                if not existing or existing['device_public_key'] is None:
                    # Lock the token row to serialize enrollment / rotation and usage limits.
                    limits = connection.execute('SELECT max_uses,use_count FROM organization_token WHERE id=%s FOR UPDATE',
                                                (token['id'],)).fetchone()
                    # Recheck after acquiring the row lock, including revocation.
                    if not active_token(connection, digest, token['branch_id']):
                        raise HTTPException(403, 'Token de sucursal revocado durante el registro')
                    if limits['max_uses'] is not None and limits['use_count'] >= limits['max_uses']:
                        raise HTTPException(403, 'Token de sucursal sin usos disponibles')
                    connection.execute('UPDATE organization_token SET use_count=use_count+1,last_used_at=NOW() WHERE id=%s',
                                       (token['id'],))
                issued = generate_registration_token()
                new_hash = token_hash(issued)
                if existing:
                    row = connection.execute('''UPDATE gateway SET device_public_key=%s,registered_with_token=%s,
                        token_hash=%s,token_issued_at=NOW(),token_revoked_at=NULL,
                        registered_at=COALESCE(registered_at,NOW()),updated_at=NOW() WHERE id=%s RETURNING *''',
                        (public_key,token['id'],new_hash,existing['id'])).fetchone()
                else:
                    row = connection.execute('''INSERT INTO gateway(branch_id,rpi_identifier,device_public_key,
                        registered_with_token,token_hash,token_issued_at,registered_at)
                        VALUES(%s,%s,%s,%s,%s,NOW(),NOW()) RETURNING *''',
                        (token['branch_id'],identifier,public_key,token['id'],new_hash)).fetchone()
                connection.commit()
                return {**row, 'token_valid': True, 'token_hash': new_hash, 'issued_token': issued}
            if not existing or existing['device_public_key'] is None:
                raise HTTPException(403, 'Token de sucursal inválido; configure un token vigente')
            branch = connection.execute('''SELECT b.id FROM branch b JOIN organization o ON o.id=b.organization_id
                WHERE b.id=%s AND b.is_active AND o.is_active''', (existing['branch_id'],)).fetchone()
            if not branch:
                raise HTTPException(403, 'Sucursal o empresa desactivada; contacte a soporte')
            # A previously enrolled private key may enter recovery even with a revoked token.
            # Never grant this path by knowing only a shared, old branch token.
            return {**existing, 'token_valid': False, 'token_hash': digest, 'issued_token': None}
    except UniqueViolation as exc:
        if getattr(exc.diag, 'constraint_name', None) == 'gateway_branch_id_key':
            raise HTTPException(409, 'La base aún limita a una Raspberry por sucursal; '
                                     'aplique scripts/migrate_multi_gateway.sql') from None
        raise HTTPException(409, 'Registro concurrente del mismo gateway; consulte su estado antes de repetir') from None

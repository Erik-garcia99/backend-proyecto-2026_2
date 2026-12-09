-- Token propio por gateway (una Raspberry = un token), no compartido por sucursal.
-- El token de sucursal queda solo para el alta inicial; al registrarse, el gateway
-- recibe su propio token por el canal WSS autenticado.
-- Idempotente: se puede aplicar más de una vez.
BEGIN;
ALTER TABLE public.gateway ADD COLUMN IF NOT EXISTS token_hash text;
ALTER TABLE public.gateway ADD COLUMN IF NOT EXISTS token_issued_at timestamptz;
ALTER TABLE public.gateway ADD COLUMN IF NOT EXISTS token_revoked_at timestamptz;
COMMENT ON COLUMN public.gateway.token_hash IS 'Hash del token propio del gateway; nunca el token en claro.';
COMMENT ON COLUMN public.gateway.token_issued_at IS 'Última emisión o rotación del token propio.';
COMMENT ON COLUMN public.gateway.token_revoked_at IS 'Revocación explícita; con valor, el gateway solo puede recuperarse por rotación.';
CREATE UNIQUE INDEX IF NOT EXISTS gateway_token_hash_key
    ON public.gateway (token_hash) WHERE token_hash IS NOT NULL;
COMMIT;

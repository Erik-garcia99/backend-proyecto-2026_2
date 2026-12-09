-- Varias Raspberry (gateway) por sucursal.
-- La unicidad por sucursal impedía registrar un segundo gateway; la identidad
-- real es gateway.rpi_identifier (y gateway.device_public_key), no la sucursal.
-- Idempotente: se puede aplicar más de una vez.
BEGIN;
ALTER TABLE public.gateway DROP CONSTRAINT IF EXISTS gateway_branch_id_key;
-- El índice que creaba el UNIQUE se pierde; las consultas filtran por sucursal.
CREATE INDEX IF NOT EXISTS gateway_branch_id_idx ON public.gateway (branch_id);
COMMIT;

-- R14 / B1: ejecutar antes de desplegar backend y después la app móvil.
-- Aditiva e idempotente. No crea preferencias ni avisos (B2/B3).
BEGIN;

CREATE TABLE IF NOT EXISTS public.customer_favorite (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES public."user"(id) ON DELETE CASCADE DEFERRABLE,
    product_id uuid NOT NULL REFERENCES public.product(id) ON DELETE CASCADE DEFERRABLE,
    created_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT customer_favorite_user_product_key UNIQUE (user_id, product_id)
);

CREATE INDEX IF NOT EXISTS customer_favorite_product_idx
    ON public.customer_favorite(product_id);

-- Tabla personal: no exponerla por la Data API de Supabase. Sin políticas
-- públicas; FastAPI accede con el rol propietario/BYPASSRLS del backend.
ALTER TABLE public.customer_favorite ENABLE ROW LEVEL SECURITY;

COMMENT ON TABLE public.customer_favorite IS
    'Productos guardados por su titular; no activa avisos. Se conserva hasta quitarlo o eliminar cuenta/producto. Sin acceso nominativo del personal.';

COMMIT;

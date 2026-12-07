-- R14 / B2: ejecutar en BD de prueba y luego antes de desplegar backend/móvil.
-- Aditiva e idempotente. No crea avisos, audiencia ni procesos de entrega (B3).
BEGIN;

CREATE TABLE IF NOT EXISTS public.customer_promotion_preference (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES public."user"(id) ON DELETE CASCADE DEFERRABLE,
    branch_id uuid NOT NULL REFERENCES public.branch(id) ON DELETE CASCADE DEFERRABLE,
    promotions_opt_in boolean NOT NULL DEFAULT false,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    CONSTRAINT customer_promotion_preference_user_branch_key UNIQUE (user_id, branch_id)
);

CREATE INDEX IF NOT EXISTS customer_promotion_preference_branch_idx
    ON public.customer_promotion_preference(branch_id);

-- Preferencias personales, no accesibles por la Data API pública de Supabase.
-- La conexión privada del backend requiere propietario/BYPASSRLS.
ALTER TABLE public.customer_promotion_preference ENABLE ROW LEVEL SECURITY;

COMMENT ON TABLE public.customer_promotion_preference IS
    'Consentimiento comercial del titular por sucursal, separado de favoritos y avisos operativos. Se conserva hasta eliminar cuenta/sucursal; desactivar conserva la revocación.';
COMMENT ON COLUMN public.customer_promotion_preference.promotions_opt_in IS
    'Sin fila equivale a false. Solo elección expresa del cliente; afecta entregas futuras, no borra favoritos ni avisos anteriores.';

COMMIT;

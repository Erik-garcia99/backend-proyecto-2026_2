-- R14 / Fase A (07/12/2026): promociones del personal.
-- Ejecutar ANTES de desplegar los endpoints de promociones. Idempotente y
-- aditiva: no crea tablas de cliente todavía (Fase B: favoritos, preferencias
-- y avisos) ni modifica datos existentes.
BEGIN;

CREATE TABLE IF NOT EXISTS public.promotion (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    branch_id uuid NOT NULL REFERENCES public.branch(id) ON DELETE CASCADE DEFERRABLE,
    organization_id uuid NOT NULL REFERENCES public.organization(id) ON DELETE CASCADE DEFERRABLE,
    product_id uuid NOT NULL REFERENCES public.product(id) ON DELETE RESTRICT DEFERRABLE,
    -- Catálogo cerrado acordado con el operador; la app muestra la etiqueta.
    kind text NOT NULL CHECK (kind IN (
        'descuento', 'dos_por_uno', 'complementario', 'lealtad',
        'regla_compra', 'del_dia', 'otro')),
    starts_at timestamptz NOT NULL,
    ends_at timestamptz NOT NULL,
    message text NOT NULL CHECK (length(trim(message)) > 0),
    -- Campos dependientes del tipo: promotion_price, related_product_id,
    -- min_quantity. El backend valida los permitidos por cada kind.
    conditions jsonb NOT NULL DEFAULT '{}'::jsonb,
    status text NOT NULL DEFAULT 'draft' CHECK (status IN ('draft', 'published', 'cancelled')),
    version integer NOT NULL DEFAULT 0 CHECK (version >= 0),
    created_by uuid REFERENCES public."user"(id) ON DELETE SET NULL DEFERRABLE,
    created_at timestamptz NOT NULL DEFAULT now(),
    updated_at timestamptz NOT NULL DEFAULT now(),
    published_at timestamptz,
    cancelled_at timestamptz,
    CONSTRAINT promotion_vigencia_valida CHECK (ends_at > starts_at)
);

CREATE INDEX IF NOT EXISTS promotion_branch_status_idx
    ON public.promotion(branch_id, status, starts_at DESC);
CREATE INDEX IF NOT EXISTS promotion_product_idx
    ON public.promotion(product_id);

COMMENT ON TABLE public.promotion IS
    'Promoción publicada por personal autorizado. Aviso comercial: no cancela ni descuenta ventas del POS.';
COMMENT ON COLUMN public.promotion.kind IS
    'Tipo cerrado de promoción; cada tipo admite solo algunos campos en conditions.';
COMMENT ON COLUMN public.promotion.starts_at IS
    'UTC RFC 3339. La app muestra y evalúa la vigencia en hora de la sucursal.';

COMMIT;

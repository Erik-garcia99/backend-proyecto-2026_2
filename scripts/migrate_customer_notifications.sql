-- R14 / B3. Aplicar después de las migraciones de promociones, B1 y B2.
-- Probar primero en BD de prueba. No instala procesos ni envía push.
BEGIN;

CREATE TABLE IF NOT EXISTS public.customer_notification (
    id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    user_id uuid NOT NULL REFERENCES public."user"(id) ON DELETE CASCADE DEFERRABLE,
    organization_id uuid NOT NULL REFERENCES public.organization(id) ON DELETE CASCADE DEFERRABLE,
    branch_id uuid NOT NULL REFERENCES public.branch(id) ON DELETE CASCADE DEFERRABLE,
    promotion_id uuid NOT NULL REFERENCES public.promotion(id) ON DELETE NO ACTION DEFERRABLE INITIALLY DEFERRED,
    snapshot jsonb NOT NULL CHECK (jsonb_typeof(snapshot)='object'),
    delivered_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    read_at timestamptz,
    CONSTRAINT customer_notification_user_promotion_key UNIQUE(user_id, promotion_id)
);

CREATE INDEX IF NOT EXISTS customer_notification_inbox_idx
    ON public.customer_notification(user_id, organization_id, delivered_at DESC, id DESC);
CREATE INDEX IF NOT EXISTS customer_notification_unread_idx
    ON public.customer_notification(user_id, organization_id) WHERE read_at IS NULL;

ALTER TABLE public.customer_notification ENABLE ROW LEVEL SECURITY;
COMMENT ON TABLE public.customer_notification IS
    'Bandeja privada del titular. Una entrega por cliente/promoción; conserva condiciones recibidas y lectura. Hasta eliminar cuenta/sucursal/organización; cancelar, vencer o quitar favorito no borra avisos.';
COMMENT ON COLUMN public.customer_notification.snapshot IS
    'Copia inmutable por API de producto, sucursal, tipo, mensaje, condiciones públicas, vigencia y versión. Sin costos, destinatarios ni configuración técnica.';

COMMIT;

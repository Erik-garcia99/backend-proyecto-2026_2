-- E4. Ejecutar después de migrate_map_draft.sql y antes del backend E4.
-- Aditiva, idempotente; no publica datos legacy ni altera shelf.map_*.
BEGIN;

ALTER TABLE public.store_map
    ADD COLUMN IF NOT EXISTS published_document jsonb,
    ADD COLUMN IF NOT EXISTS published_version integer NOT NULL DEFAULT 0 CHECK (published_version >= 0),
    ADD COLUMN IF NOT EXISTS published_draft_version integer,
    ADD COLUMN IF NOT EXISTS published_by uuid REFERENCES public."user"(id) ON DELETE SET NULL DEFERRABLE,
    ADD COLUMN IF NOT EXISTS published_at timestamptz;

CREATE TABLE IF NOT EXISTS public.store_map_link (
    branch_id uuid NOT NULL REFERENCES public.store_map(branch_id) ON DELETE CASCADE,
    stage text NOT NULL CHECK (stage IN ('draft', 'published')),
    element_id uuid NOT NULL,
    shelf_id uuid NOT NULL REFERENCES public.shelf(id) ON DELETE RESTRICT,
    PRIMARY KEY (branch_id, stage, element_id),
    UNIQUE (branch_id, stage, shelf_id)
);
CREATE INDEX IF NOT EXISTS store_map_link_shelf_idx ON public.store_map_link(shelf_id);

COMMIT;

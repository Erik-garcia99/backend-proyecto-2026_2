-- Migración: información editable de tienda y horarios de operación (branch)
-- Idempotente: segura para ejecutar múltiples veces en PostgreSQL / Supabase.

ALTER TABLE public.branch
    ADD COLUMN IF NOT EXISTS opening_time time without time zone;

ALTER TABLE public.branch
    ADD COLUMN IF NOT EXISTS closing_time time without time zone;

ALTER TABLE public.branch
    ADD COLUMN IF NOT EXISTS operating_days smallint[] NOT NULL DEFAULT ARRAY[1,2,3,4,5,6,7]::smallint[];

ALTER TABLE public.branch
    ADD COLUMN IF NOT EXISTS phone text;

ALTER TABLE public.branch
    ADD COLUMN IF NOT EXISTS description text;

ALTER TABLE public.branch
    ADD COLUMN IF NOT EXISTS is_temporarily_closed boolean NOT NULL DEFAULT false;

DO $$
BEGIN
    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'branch_operating_days_valid'
          AND conrelid = 'public.branch'::regclass
    ) THEN
        ALTER TABLE public.branch
            ADD CONSTRAINT branch_operating_days_valid
            CHECK (operating_days <@ ARRAY[1,2,3,4,5,6,7]::smallint[]);
    END IF;

    IF NOT EXISTS (
        SELECT 1
        FROM pg_constraint
        WHERE conname = 'branch_schedule_pair_valid'
          AND conrelid = 'public.branch'::regclass
    ) THEN
        ALTER TABLE public.branch
            ADD CONSTRAINT branch_schedule_pair_valid
            CHECK (
                (opening_time IS NULL AND closing_time IS NULL)
                OR (opening_time IS NOT NULL AND closing_time IS NOT NULL AND opening_time <> closing_time)
            );
    END IF;
END $$;

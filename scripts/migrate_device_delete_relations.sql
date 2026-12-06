-- SelfIQ — liberar relaciones al eliminar un equipo.
-- Ejecutar MANUALMENTE, completo, en Supabase > SQL Editor, como propietario.
-- Requiere las migraciones de guía de productos y Fase 4 de calibración.
-- Recomendado: respaldo y ventana sin altas/calibraciones/borrados concurrentes.
--
-- Instala reglas para borrados FUTUROS. No ejecuta DELETE de equipos ni de datos.
-- Conserva productos, estantes, shelf_product, ROI e historial de calibración.
-- El borrado de una guía sí borrará sus luces y asociaciones producto-luz.
-- Fotos y sesiones históricas se conservan con su FK al equipo en NULL.
-- No apaga hardware ni sustituye node.reset / confirmaciones del backend.
-- Idempotente y transaccional: ante diferencias de esquema, aborta sin aplicar.
-- No volver a ejecutar migraciones antiguas para revertir estas reglas.

BEGIN;
SET LOCAL lock_timeout = '5s';
SET LOCAL statement_timeout = '60s';

-- Resolver por tabla/columnas, no asumir nombres de constraints en Supabase.
-- Solo se modifican las seis relaciones enumeradas; nunca una FK de producto.
DO $migration$
DECLARE
    policy record;
    fk record;
    matches integer;
    column_name text;
    source_table regclass;
BEGIN
    FOR policy IN
        SELECT * FROM (VALUES
            ('led_guide_point', ARRAY['node_id', 'node_type'],
             'esp32_node', 'node_id, node_type', 'id, node_type', 'CASCADE', 'c'),
            ('guide_product_light', ARRAY['guide_point_id'],
             'led_guide_point', 'guide_point_id', 'id', 'CASCADE', 'c'),
            ('shelf', ARRAY['camera_node_id', 'camera_node_type'],
             'esp32_node', 'camera_node_id, camera_node_type', 'id, node_type', 'SET NULL', 'n'),
            ('roi_calibration_session', ARRAY['camera_node_id'],
             'esp32_node', 'camera_node_id', 'id', 'SET NULL', 'n'),
            ('snapshot', ARRAY['device_id'],
             'esp32_node', 'device_id', 'id', 'SET NULL', 'n'),
            ('occupancy_adjustment', ARRAY['node_id'],
             'esp32_node', 'node_id', 'id', 'SET NULL', 'n')
        ) AS rules(table_name, columns, target_table, source_sql, target_sql, action_sql, action_code)
    LOOP
        source_table := to_regclass(format('public.%I', policy.table_name));
        -- Ajustes de aforo es un módulo opcional.
        IF source_table IS NULL AND policy.table_name = 'occupancy_adjustment' THEN
            RAISE NOTICE 'occupancy_adjustment no existe: se omite su relación.';
            CONTINUE;
        END IF;
        IF source_table IS NULL THEN
            RAISE EXCEPTION 'Falta public.%; revisar migraciones previas.', policy.table_name;
        END IF;

        SELECT count(*) INTO matches
          FROM pg_constraint c
         WHERE c.contype = 'f' AND c.conrelid = source_table
           AND c.confrelid = to_regclass(format('public.%I', policy.target_table))
           AND ARRAY(
               SELECT a.attname::text
                 FROM unnest(c.conkey) WITH ORDINALITY AS k(attnum, position)
                 JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=k.attnum
                ORDER BY k.position
           ) = policy.columns;
        IF matches <> 1 THEN
            RAISE EXCEPTION 'Se esperaba una FK para %.%, encontradas %. No se aplica.',
                policy.table_name, policy.columns, matches;
        END IF;

        SELECT c.* INTO STRICT fk
          FROM pg_constraint c
         WHERE c.contype = 'f' AND c.conrelid = source_table
           AND c.confrelid = to_regclass(format('public.%I', policy.target_table))
           AND ARRAY(
               SELECT a.attname::text
                 FROM unnest(c.conkey) WITH ORDINALITY AS k(attnum, position)
                 JOIN pg_attribute a ON a.attrelid=c.conrelid AND a.attnum=k.attnum
                ORDER BY k.position
           ) = policy.columns;

        -- No normalizar silenciosamente una FK con destino o MATCH inesperado.
        IF array_to_string(ARRAY(
            SELECT a.attname::text
              FROM unnest(fk.confkey) WITH ORDINALITY AS k(attnum, position)
              JOIN pg_attribute a ON a.attrelid=fk.confrelid AND a.attnum=k.attnum
             ORDER BY k.position
        ), ', ') <> policy.target_sql OR fk.confmatchtype <> 's' THEN
            RAISE EXCEPTION 'FK % con definición inesperada; revisar esquema.', fk.conname;
        END IF;
        IF NOT fk.convalidated THEN
            RAISE EXCEPTION 'FK % no validada; revisar antes de continuar.', fk.conname;
        END IF;

        IF policy.action_sql = 'SET NULL' THEN
            FOREACH column_name IN ARRAY policy.columns LOOP
                EXECUTE format('ALTER TABLE public.%I ALTER COLUMN %I DROP NOT NULL',
                               policy.table_name, column_name);
            END LOOP;
        END IF;
        IF fk.confdeltype::text <> policy.action_code THEN
            EXECUTE format('ALTER TABLE public.%I DROP CONSTRAINT %I',
                           policy.table_name, fk.conname);
            EXECUTE format(
                'ALTER TABLE public.%I ADD CONSTRAINT %I FOREIGN KEY (%s) '
                'REFERENCES public.%I (%s) ON UPDATE %s ON DELETE %s %s',
                policy.table_name, fk.conname, policy.source_sql,
                policy.target_table, policy.target_sql,
                CASE fk.confupdtype
                    WHEN 'a' THEN 'NO ACTION' WHEN 'r' THEN 'RESTRICT'
                    WHEN 'c' THEN 'CASCADE' WHEN 'n' THEN 'SET NULL'
                    WHEN 'd' THEN 'SET DEFAULT'
                END,
                policy.action_sql,
                CASE WHEN fk.condeferrable
                     THEN 'DEFERRABLE INITIALLY ' ||
                          CASE WHEN fk.condeferred THEN 'DEFERRED' ELSE 'IMMEDIATE' END
                     ELSE 'NOT DEFERRABLE' END
            );
        END IF;
    END LOOP;

    -- Si Supabase contiene otra FK restrictiva no conocida, no adivinar su
    -- política ni dejar una migración parcial que prometa borrados seguros.
    FOR fk IN
        SELECT c.conrelid::regclass AS source, c.conname
          FROM pg_constraint c
         WHERE c.contype='f'
           AND c.confrelid IN ('public.esp32_node'::regclass,
                              'public.led_guide_point'::regclass)
           AND c.confdeltype IN ('a', 'r', 'd')
    LOOP
        RAISE EXCEPTION 'FK adicional por revisar: % (%). Transacción cancelada.',
            fk.source, fk.conname;
    END LOOP;
END;
$migration$;

-- Antes del borrado físico del registro:
-- * cerrar sesiones pendientes como fallo, NO como cancelación física confirmada;
-- * conservar referencias/imágenes y sesiones terminales;
-- * invalidar la calibración anterior y desvincular la cámara del estante.
-- No SECURITY DEFINER: no introduce privilegios ni evita las políticas RLS.
CREATE OR REPLACE FUNCTION public.selfiq_prepare_device_delete()
RETURNS trigger
LANGUAGE plpgsql
SET search_path = pg_catalog, public
AS $function$
BEGIN
    UPDATE public.calibration_operation AS operation
       SET status='failed', code='device_removed',
           detail='El equipo fue retirado; no se confirma el resultado físico pendiente.',
           updated_at=NOW()
      FROM public.roi_calibration_session AS session
     WHERE operation.session_id=session.id
       AND session.camera_node_id=OLD.id
       AND operation.status IN ('pending', 'sent', 'unknown');

    UPDATE public.roi_calibration_session
       SET state='failed', error_code='device_removed',
           closed_at=COALESCE(closed_at, NOW()), updated_at=NOW(),
           session_version=session_version + 1
     WHERE camera_node_id=OLD.id
       AND state IN ('draft', 'empty_ready', 'pair_ready', 'committing', 'cancel_pending');

    UPDATE public.roi AS zone
       SET calibration_status='needs_recalibration',
           calibration_invalidated_reason='camera_changed', updated_at=NOW()
      FROM public.shelf AS shelf
     WHERE zone.shelf_id=shelf.id AND shelf.camera_node_id=OLD.id
       AND zone.calibration_status='calibrated';

    UPDATE public.shelf
       SET camera_node_id=NULL, camera_node_type=NULL, updated_at=NOW()
     WHERE camera_node_id=OLD.id;

    RETURN OLD;
END;
$function$;

DROP TRIGGER IF EXISTS trg_prepare_device_delete ON public.esp32_node;
CREATE TRIGGER trg_prepare_device_delete
    BEFORE DELETE ON public.esp32_node
    FOR EACH ROW EXECUTE FUNCTION public.selfiq_prepare_device_delete();

-- Inspección de las reglas instaladas (solo lectura; no elimina un equipo).
SELECT c.conrelid::regclass AS tabla, c.conname AS restriccion,
       pg_get_constraintdef(c.oid) AS definicion
  FROM pg_constraint c
 WHERE c.contype='f'
   AND c.confrelid IN ('public.esp32_node'::regclass,
                      'public.led_guide_point'::regclass)
 ORDER BY c.conrelid::regclass::text, c.conname;

COMMIT;

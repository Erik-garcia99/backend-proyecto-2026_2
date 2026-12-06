# Liberar relaciones al eliminar equipos

## Aplicación manual en Supabase

1. Disponer de respaldo recuperable. Elegir una ventana sin altas, calibraciones
   ni eliminaciones concurrentes.
2. Abrir **SQL Editor** en el proyecto correcto de Supabase.
3. Copiar y ejecutar **todo** `migrate_device_delete_relations.sql` como
   propietario de las tablas. No requiere Docker, base local ni cambios de API.
4. Comprobar que termina sin errores. La consulta final muestra las FK.
   Si falla por una relación adicional o un esquema diferente, conservar el
   mensaje para revisión: no quitar la comprobación ni ejecutar fragmentos.
   Si el editor mantiene la transacción abortada, ejecutar `ROLLBACK;` antes de
   reintentar el script completo.

El script es repetible. Solo instala reglas: **no elimina equipos existentes**.
Requiere las tablas de guía de productos y calibración Fase 4. La tabla de
ajustes de aforo es opcional.

## Resultado al eliminar posteriormente desde la app

| Equipo | Qué se libera | Qué se conserva |
| --- | --- | --- |
| Guía LED | Luces del equipo y asociaciones producto–luz, por cascada | Productos, estantes, productos del estante y zonas de cámara |
| Cámara | Vínculo cámara–estante; sesiones abiertas quedan fallidas; calibraciones vigentes pasan a requerir preparación | Estante, productos, geometría de zonas, fotos, sesiones y referencias históricas |
| Aforo | Vínculo del historial de ajustes al equipo | Ajustes históricos y su sucursal |

“Libre” no significa quitar un producto de su estante: se elimina su dependencia
del equipo retirado. Para otra cámara se conserva la configuración del estante,
pero debe prepararse/calibrarse de nuevo. Las fotos y sesiones conservadas tienen
el vínculo al equipo en `NULL`; el contexto congelado de calibración no se altera.

No se borran fotos: evita perder referencias históricas de calibración.
Las solicitudes de guía dependientes de una luz siguen la cascada ya existente
en el esquema. La migración no confirma que un LED físico haya quedado apagado.

## Verificación manual posterior

Usar equipos de prueba prescindibles, no borrar uno necesario solo para validar:

- **Guía:** anotar producto/estante, eliminar desde la app y verificar que ambos
  permanecen y que el producto puede asociarse a una luz de otra guía.
- **Cámara con fotos y calibración:** eliminar desde la app, comprobar que el
  estante y sus productos permanecen sin esa cámara y que su antigua medición
  no se presenta como calibración vigente. Vincular otra cámara y prepararla.
- **Aforo con ajustes:** comprobar que eliminarlo no falla por su historial.
- Si falla `node.reset`, el comportamiento de la app no cambia: cancelar,
  reintentar o confirmar explícitamente retirar solo el registro. Esto último
  NO restablece identidad ni garantiza acciones físicas.

No se ha ejecutado este script contra Supabase ni validado su comportamiento
con una base PostgreSQL real al prepararlo. La consulta final verifica reglas,
no sustituye una prueba funcional. Otras restricciones/checks, triggers, RLS o
errores de red aún pueden impedir un borrado: el reset del hardware y la
transacción SQL siguen sin ser una operación atómica.

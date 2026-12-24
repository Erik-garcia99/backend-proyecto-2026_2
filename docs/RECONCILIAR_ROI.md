# Recuperación de versiones ROI

Si la cámara conserva `cfg=105` y el backend intenta `version=8`, el firmware
rechaza el retroceso. Firmware antiguo devuelve `nvs_error` con
`ESP_ERR_INVALID_STATE`; el actualizado devuelve `version_conflict`.
No confundir ese código genérico con falta de espacio.

## Preparar una nueva configuración sin borrar

Usar `scripts/reconcile_roi_version.py` desde el repositorio backend, con su
entorno virtual y `DATABASE_URL` configurada de forma privada. No ejecutar
ediciones, aplicación de zonas ni calibraciones durante el mantenimiento.
La versión de cámara debe proceder de registros recientes de la MAC/nodo
correctos, no del histórico ni de mensajes retenidos.

Ejemplo del incidente (comprobar que el backend aún esté en 8):

```bash
.venv/bin/python scripts/reconcile_roi_version.py \
  --branch-id b6d123d7-67da-4db8-b3cb-aa3882b5b916 \
  --node-id 2ea77e9a-41dc-498b-a3e6-6ae6d673c960 \
  --camera-version 105 \
  --expected-backend-version 8
```

1. Por defecto solo simula y revierte la transacción. Revisar estante y versiones.
2. Repetir el comando con `--commit` únicamente tras revisar la simulación.
   Bloquea estante/nodo/gateway y comprueba sucursal, versión esperada y ausencia
   de calibración abierta. Prepara `max(versión backend, aplicada, observada)+1`.
3. Recargar las zonas en la app móvil y aplicar la nueva versión. El script NO
   envía MQTT ni modifica `roi_applied_version`: solo el ACK de la cámara confirma
   la aplicación. No publicar manualmente otro `roi.set` al margen del backend.
4. Confirmar `ROI set confirmado`, versión aplicada coincidente y persistencia
   después de un reinicio normal de la cámara.
5. Si cambió la geometría/producto/identidad ROI, recalibrar las nuevas zonas.
   Una calibración antigua conservada no es automáticamente válida para ellas.

No borra ROI, calibraciones, referencias, credenciales ni identidad; no restaura
la geometría antigua de la cámara en el backend. Se aplicará el conjunto que
actualmente esté guardado en el backend. No alterar versiones antiguas del
histórico para hacerlas pasar por nuevas.

El script es una herramienta de mantenimiento manual, NO sincronización
automática a partir de telemetría. No se ejecuta al desplegar. Puede usarse con
el firmware anterior; la mejora del mensaje requiere desplegar backend y
flashear **solo ESP32-CAM**, sin `erase-flash` ni cambiar particiones.
La retención local existente conserva los conjuntos vigente y anterior y sus
referencias asociadas: no significa limitar el conjunto a dos zonas.
WEB y Raspberry no necesitan modificaciones para esta corrección.

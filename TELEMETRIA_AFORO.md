# Aforo: LD2450 → ESP32 → MQTT → RPI → InfluxDB → API

Esta integración publica el **aforo acumulado por cruces de entrada/salida**
y lo expone al backend y a la app móvil. No es el número de objetivos visibles
instantáneamente en la zona de la puerta.

## Flujo

```
HLK-LD2450 --UART--> ESP32 --MQTT--> Raspberry --SQLite--> InfluxDB
                                                              |
                                             FastAPI <--------+
                                                |
                                       GET /branches/{id}/telemetry/occupancy/latest
```

La Raspberry usa el mismo `influx_sync.event_to_line()` para cualquier evento
numérico `data.value`, con `event_type` como measurement. Antes de escribir en
InfluxDB autoriza el nodo contra el backend: solo las altas confirmadas (con
`node_code`) envían mediciones, y la API también filtra por esos `esp_id`.

## 1. ESP32

Cada `MQTT_RETRY_INTERVAL_MS` (30000 ms por defecto, en `mqtt_lib.h`) toma
los contadores actuales y publica el reporte aunque el valor no cambie. Así el
backend distingue "sigue en 0" de "el nodo dejó de reportar" usando `age_seconds`.
Esto no comprueba por sí solo la salud del UART del radar.

- Topic: `selfiq/<branch_id>/<esp_id>/capacity_atmosphere/telemetry`
- Payload:

```json
{
  "event_id": "esp-a1b2c3d4e5f6-0000000100000002-00000003",
  "event_type": "occupancy",
  "uptime_ms": 123456,
  "data": { "value": 2 }
}
```

`data.value` es `ld2450_occupancy()`: el aforo acumulado mediante el tracker de
cruce de línea, limitado a `0..255` al reportarlo. El radar detecta hasta tres
objetivos simultáneos, no un máximo de tres personas acumuladas. El conteo local
continúa en cada trama; no espera al reporte de 30 s.

La cadencia de 30 s fue elegida para este despliegue; no cumple la meta histórica
de visualización en <= 2 s de F-05. La app móvil consulta cada 30 s en primer
plano; los ciclos independientes pueden sumar alrededor de un minuto más red y
sincronización. Las muestras periódicas conservan el último valor pendiente;
los eventos de cruce tienen una cola RAM separada de 64 espacios hasta ACK.

## 2. RPI → InfluxDB

La RPI ya convierte el evento en line protocol:

```text
occupancy,branch_id=<uuid>,esp_id=<uuid>,module=capacity_atmosphere,event_id=<id> value=2.0 <ns>
```

- Measurement: `occupancy`
- Campo: `value`
- Tags: `branch_id`, `esp_id`, `module`, `event_id`

No hay que configurar nada nuevo en la RPI ni en el `.env` de InfluxDB.

## 3. Backend

### Variables opcionales

Se suman a las de temperatura (`INFLUXDB_VERSION`, `INFLUXDB_URL`,
`INFLUXDB_TOKEN`, `INFLUXDB_BRANCH_TAG`, etc.). Si no existen, se usan estos
valores, que coinciden con lo que escribe la RPI:

| Variable | Valor por defecto |
| --- | --- |
| `INFLUXDB_OCCUPANCY_MEASUREMENT` | `occupancy` |
| `INFLUXDB_OCCUPANCY_FIELD` | `value` |
| `INFLUXDB_OCCUPANCY_STALE_SECONDS` | `90` |

Una lectura de 90 s o más pasa a `stale`. Este margen permite el envío de 30 s y
la sincronización del gateway. Si Railway ya fija esta variable explícitamente
en `20`, cambiarla a `90`: el valor del entorno prevalece sobre el predeterminado.

### Endpoint

`GET /branches/{branch_id}/telemetry/occupancy/latest`  
Requiere `Authorization: Bearer <sesión de la app>` (mismos permisos que
temperatura).

```json
{
  "branch_id": "11111111-1111-4111-8111-111111111111",
  "occupancy": 2,
  "measured_at": "2026-10-28T20:15:04.250000Z",
  "age_seconds": 3,
  "stale_after_seconds": 90,
  "status": "ok"
}
```

- `status`: `ok`, `stale` o `no_data`.
- Sin muestras: `occupancy` y `measured_at` son `null`, `status = "no_data"`;
  no se inventa un cero.
- Valores no enteros, negativos o > 100 se rechazan con `502`.
- `Cache-Control: no-store`.

Mismos códigos de error que temperatura: `503` (configuración/token/cuota),
`502` (esquema o respuesta inválida), `504` (timeout), `403` (sucursal ajena).

## 4. Verificación

```bash
# Backend (sin credenciales reales)
python -m unittest tests.test_telemetry -v

# Contrato RPI -> line protocol
cd ../firmware_RPI_SelfIQ-26-2/SelfIQ_RPI
python3 -c "from selfiq.influx_sync import event_to_line; ..."
```

En el ESP32, el monitor serie debe mostrar `aforo estable=N`. En la RPI, el
`outbox` debe bajar de pendientes y en InfluxDB Data Explorer debe aparecer el
measurement `occupancy`.

## Alcance

- Se implementa solo la lectura del aforo actual para el backend.
- Entradas/salidas acumuladas, histórico y tarjeta de frontend quedan pendientes.
- El LD2450 no identifica personas; con varias personas cruzando a la vez el
  conteo instantáneo puede oscilar. El tracker con línea e histéresis corrige eso.

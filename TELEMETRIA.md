# Ambiente (temperatura y humedad): ESP32 → Raspberry → InfluxDB Cloud → API → app

> Aforo del radar LD2450: ver [`TELEMETRIA_AFORO.md`](TELEMETRIA_AFORO.md).
> Comparte el mismo flujo RPI → InfluxDB → API, con measurement `occupancy`.

La Raspberry sigue escribiendo como hasta ahora. La API **solo lee** InfluxDB y
la tarjeta de ambiente consulta la API cada 15 s mientras está activa. El monitor
de alertas abre un episodio `environment` cuando la temperatura supera 40 °C o
la humedad supera 80 % (F-05). No se modifican firmware, MQTT ni el esquema de
PostgreSQL.

> **Registro obligatorio:** la API solo consulta puntos cuyo tag `esp_id`
> pertenezca a un nodo confirmado (`node_code` no nulo y
> `registration_status='registered'`) del gateway de esa sucursal. Un nodo
> pendiente, eliminado o de otra sucursal nunca se muestra, aunque existan
> puntos antiguos en InfluxDB. Sin nodos confirmados, la consulta devuelve
> `no_data` y no llama a InfluxDB.

## 1. Identificar tu InfluxDB y los datos existentes

Antes de llenar variables, abre la consola de InfluxDB:

- **Cloud TSM / Storage Engine Version 2** y consultas Flux: `INFLUXDB_VERSION=2`.
- **Cloud Serverless / Storage Engine Version 3**: `INFLUXDB_VERSION=3`.
  Se usa su API HTTP compatible `/query` con InfluxQL, no `/api/v2/query`.
  Esta opción no está diseñada para Cloud Dedicated ni otros productos v3.
- Que la Raspberry escriba en `/api/v2/write` **no demuestra** que sea Cloud 2.

> **Importante en v3:** `/query` con InfluxQL exige un mapeo **DBRP**
> (database + retention policy → bucket). El editor **SQL** de InfluxDB no usa
> DBRP, así que una consulta SQL puede funcionar aunque `/query` falle con
> `database not found` (la API lo devuelve como 502 en el backend).
> `INFLUXDB_DATABASE` no es el nombre del bucket: es el `database` del mapeo DBRP.

En Data Explorer, o en el código de escritura de la Raspberry, identifica:

1. Bucket; organización para v2 o base de datos mapeada al bucket para v3.
2. Measurement (nombre de la serie/tabla).
3. Campo numérico de temperatura, en **grados Celsius**.
4. Measurement y campo de **humedad** (porcentaje). La API usa por defecto
   `humidity` y `value`; si tus datos usan otros nombres, configúralos sin
   renombrar el bucket.
5. Tag que identifica la sucursal. Su valor debe coincidir exactamente con el
   UUID de `branch.id` en PostgreSQL.

Ejemplo **ilustrativo**, no se presupone que tu Raspberry use estos nombres:

```text
environment,branch_id=11111111-1111-4111-8111-111111111111,esp_id=esp32-01 temperature_c=25.5
```

Con ese ejemplo: measurement=`environment`, campo=`temperature_c`, tag=`branch_id`.
Si tu campo se llama `temperature` o `temp`, configura ese nombre sin renombrar datos.
Si el tag se llama `sucursal_id`, usa `INFLUXDB_BRANCH_TAG=sucursal_id`.
**Si tus datos solo tienen MAC/esp_id/gateway_id y no un UUID de sucursal, esta
consulta no encontrará lecturas.** Hay que acordar el mapeo con los nodos de
PostgreSQL o agregar el tag de sucursal al envío; no se consultará todo el bucket
sin filtro, para evitar mezclar empresas. No uses un tag de nodo como si fuera sucursal.

Para v3, revisa el mapeo DBRP del API `/query`: `INFLUXDB_DATABASE` es la base
mapeada, y `INFLUXDB_RETENTION_POLICY` su política si hace falta especificarla.
No siempre basta con copiar el nombre del bucket.

## 2. Credenciales locales (no se suben)

Archivo privado: **`backend-proyecto-2026_2/.env`**, junto a `requirements.txt`.
Ya existe en este proyecto: **no lo sobrescribas**; conserva `DATABASE_URL` y
`JWT_SECRET`. Agrega las variables de [`.env.example`](.env.example), sustituyendo
los ejemplos. La plantilla no contiene secretos y sí puede subirse a GitHub.

El backend carga `.env` al arrancar. Las variables ya definidas en el proceso
tienen prioridad. `.gitignore` excluye `.env` y `.env.*` salvo `.env.example`;
`.dockerignore` impide copiarlos dentro de la imagen.

Crea un token **nuevo, exclusivo del backend y con permiso de lectura únicamente**
en ese bucket. No reutilices el token de escritura de la Raspberry, ni uses un
token administrativo. Aquí no se necesitan tu contraseña ni usuario de InfluxDB.
No pegues tokens en código, capturas, chats o archivos versionados. Si alguna vez
se publicó un secreto, ignorar el archivo no borra su historial: revoca el secreto.

```bash
pip install -r requirements.txt
uvicorn app.main:app --reload
```

Con Docker Compose, las variables de InfluxDB del `.env` también se pasan al contenedor.

## 3. Railway: nombres exactos

En **proyecto → servicio del backend → Variables**, añade:

| Variable | Valor |
| --- | --- |
| `INFLUXDB_VERSION` | `2` o `3`, según la consola |
| `INFLUXDB_URL` | URL base HTTPS de tu región, sin ruta `/api/...` ni parámetros |
| `INFLUXDB_TOKEN` | Token exclusivo de lectura |
| `INFLUXDB_MEASUREMENT` | Measurement/tabla exacta de temperatura |
| `INFLUXDB_TEMPERATURE_FIELD` | Nombre exacto del campo numérico en °C |
| `INFLUXDB_HUMIDITY_MEASUREMENT` | Opcional: `humidity`; measurement de humedad |
| `INFLUXDB_HUMIDITY_FIELD` | Opcional: `value`; campo numérico de humedad (%) |
| `INFLUXDB_BRANCH_TAG` | Tag cuyo valor es el UUID de sucursal |
| `INFLUXDB_ORG` | Solo v2: nombre o ID de organización |
| `INFLUXDB_BUCKET` | Solo v2: nombre del bucket |
| `INFLUXDB_DATABASE` | Solo v3: base de datos mapeada al bucket |
| `INFLUXDB_RETENTION_POLICY` | Solo v3: opcional, política del mapeo DBRP |
| `INFLUXDB_LOOKBACK_HOURS` | Opcional: `24` (entre 1 y 168 horas) |
| `INFLUXDB_STALE_SECONDS` | Opcional: `90` (entre 30 y 86400 segundos) |
| `INFLUXDB_TIMEOUT_SECONDS` | Opcional: `10` (entre 1 y 12 segundos) |
| `ENVIRONMENT_TEMP_MAX_C` | Opcional: `40`; umbral estricto de temperatura (F-05) |
| `ENVIRONMENT_HUMIDITY_MAX_PCT` | Opcional: `80`; umbral estricto de humedad (F-05) |

Conserva las variables actuales `DATABASE_URL` y `JWT_SECRET`.
Aplica los cambios y redespliega el backend para instalar dependencias y tomar
las variables. Railway las inyecta: **no subas el archivo `.env`**.

En el frontend, lo único necesario es su variable pública existente:

```dotenv
EXPO_PUBLIC_API_URL=https://tu-backend.up.railway.app
```

**Nunca uses `EXPO_PUBLIC_INFLUXDB_TOKEN`**: todo `EXPO_PUBLIC_*` es visible en la app.
Las variables de InfluxDB deben estar solamente en el servicio **backend**, no en
el frontend ni en el ESP32. Usa credenciales diferentes en desarrollo y producción.

## 4. Endpoints y verificación

Ambos exigen `Authorization: Bearer <sesión de la app>`:

- `GET /telemetry/branches`: sucursales activas que puede consultar el usuario.
- `GET /branches/{branch_id}/telemetry/temperature/latest`: lectura más reciente
  de temperatura en la ventana configurada. No promedia sensores; si hay varios
  en la sucursal devuelve el más reciente.
- `GET /branches/{branch_id}/telemetry/humidity/latest`: lectura más reciente de
  humedad relativa (0–100 %). Un valor fuera de ese rango se rechaza con `502`.

Empleado/usuario asignado: solo su sucursal; propietario: las de su organización;
SUDO: todas. Se comprueban permisos antes de consultar InfluxDB.
Puedes probarlos con **Authorize** en `/docs` del backend usando el JWT de la app,
no el token de InfluxDB.

La respuesta incluye `temperature_c`, `measured_at` en UTC, `age_seconds`,
`stale_after_seconds` y `status` (`ok`, `stale`, `no_data`). Sin lecturas en la
ventana devuelve `200`, valores `null` y `no_data`: no inventa un cero.
La app convierte la hora a la zona del dispositivo y marca lecturas antiguas.
Un error de actualización conserva la última lectura visible con advertencia;
al cambiar sucursal no muestra la lectura de la anterior.

- `503`: faltan variables, token/permisos incorrectos o cuota de InfluxDB agotada.
- `502`: revisar versión, measurement, campo, tag y, en v3, mapeo DBRP.
- `504`: tiempo de espera agotado.
- `403`: el usuario no pertenece a la sucursal autorizada.

### Si aparece 502 en v3 (`database not found`)

El backend escribe en el log el estado HTTP y el mensaje de InfluxDB, por ejemplo:

```text
InfluxDB respondió HTTP 200 (db='...' rp='' measurement='temperature' field='value'): database not found: ...
```

Lista los mapeos DBRP existentes (no pegues el token en el chat):

```bash
curl -s "https://TU-HOST.influxdata.com/api/v2/dbrps?orgID=TU_ORG_ID" \
  -H "Authorization: Token $INFLUX_TOKEN" | jq
```

Si no existe ninguno para el bucket, créalo (requiere un token con permiso para
administrar DBRP; el token de solo lectura del backend no sirve para crearlo):

```bash
curl -s -X POST "https://TU-HOST.influxdata.com/api/v2/dbrps" \
  -H "Authorization: Token $INFLUX_TOKEN" \
  -H "Content-Type: application/json" \
  -d '{"bucketID":"TU_BUCKET_ID","database":"selfiq","default":true,"orgID":"TU_ORG_ID","retention_policy":"autogen"}'
```

Después configura en Railway:

```dotenv
INFLUXDB_DATABASE=selfiq
INFLUXDB_RETENTION_POLICY=autogen
```

El `bucketID` se obtiene en la UI del bucket o con `influx bucket list`.
No cambies `INFLUXDB_MEASUREMENT=temperature`, `INFLUXDB_TEMPERATURE_FIELD=value`
ni `INFLUXDB_BRANCH_TAG=branch_id`: ya coinciden con los datos reales.

## Alcance y pruebas

Se implementa la visualización de **temperatura y humedad** del sensor instalado
(DHT11/DHT22) y la alerta de ambiente de F-05:

- Lectura cada 15 s (dentro del límite de ≤30 s) en el nodo de aforo y
  publicación MQTT de `temperature` y `humidity`.
- Almacenamiento en InfluxDB y consulta por API de ambas magnitudes.
- Monitor de alertas cada 60 s: abre un episodio `environment` con severidad
  `critical` si la temperatura supera 40 °C, o `warning` si solo la humedad
  supera 80 %. Cierra el episodio cuando ambas vuelven al rango.
- Sin lectura fresca no se abre ni se cierra nada: una lectura vieja no demuestra
  por sí sola que el nodo esté desconectado.
- Los umbrales se cambian con `ENVIRONMENT_TEMP_MAX_C` y
  `ENVIRONMENT_HUMIDITY_MAX_PCT` sin recompilar.

No se implementan alertas push del sistema operativo ni históricos de ambiente en
la app. La alerta se consulta en la bandeja de Alertas del personal. En la app el
rojo visual de temperatura se activa desde 35 °C (umbral de presentación); la
alerta formal usa 40 °C.
Se siguen los criterios de secretos fuera de Git y acceso autorizado (SEC-08,
SEC-12, SEC-14, SEC-15, SEC-16), sin auditar el resto del sistema.

```bash
python -m unittest discover -s tests -v
```

Las pruebas simulan InfluxDB y la base de datos; no usan credenciales reales.
`tests/test_environment_alerts.py` cubre umbrales, apertura, no duplicación,
cierre, lecturas viejas y fallos del lector; `tests/test_environment_reader.py`
comprueba que una magnitud vieja no se use aunque la otra esté fresca. Para
cerrar la verificación de punta a punta, configura tus variables, confirma los
tags de sucursal y compara una lectura de Data Explorer con la app.

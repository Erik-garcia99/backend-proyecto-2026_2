# SelfIQ — Backend API

Servicio central en la nube para el sistema **SelfIQ**, desarrollado en **Python** con **FastAPI**, **PostgreSQL (Supabase)** e **InfluxDB Cloud**.

---

## ⚙️ Qué hace

El backend concentra las reglas de negocio del sistema, agrupadas en estas áreas:

### 1. Autenticación y control de accesos (RBAC)
- **JWT** (HS256) con access token y refresh token rotativo; la sesión se puede revocar al cerrar sesión (`auth_session`).
- Contraseñas con **Argon2id** (compatibilidad con Bcrypt y rehash transparente al iniciar sesión).
- Roles existentes en la base de datos:`owner`, `gerencia`, `manager`, `rh`, `employee`/`staff` y `customer`, con alcance por sucursal.
- Altas de personal con **doble aprobación** (quien crea no necesariamente aprueba) y autorregistro de clientes.

### 2. Punto de venta (POS) e inventario
- **Transaccionalidad ACID:** descuento atómico de existencias con bloqueo de fila  en `branch_inventory` para evitar sobreventa en concurrencia.
- **Idempotencia:** clave única por sucursal; un reintento de red devuelve la venta original sin duplicar cobros ni movimientos.
- Bloqueo temporal de caja con el encabezado `X-POS-Unlock`.
- Devoluciones parciales/totales y anulación de tickets registradas en auditoría.

### 3. Hub WebSocket de gateways y guía lumínica
- Mantiene conexiones persistentes con los gateways de sucursal y su estado en memoria (`gateway_registry.py`).
- Traduce la búsqueda de un producto al mapeo físico del estante y despacha la orden a los LEDs del gateway correspondiente.
- Registro, confirmación y sincronización de nodos ESP32 autorizados.

### 4. Telemetría (InfluxDB, solo lectura)
- La API **únicamente lee** de InfluxDB; la escritura la hace el gateway.
- Soporta **InfluxDB v2** (Flux) y **v3 / Serverless** (InfluxQL vía `/query` con DBRP).
- Solo consulta métricas de nodos confirmados y registrados en la sucursal del usuario.
### 5. Estantes, mapas, calibración y visión (ROI)
- Administración de repisas (niveles, slots, dimensiones), asignación de productos y regiones de interés (ROI).
- Mapas del local y hojas de mapa, configuración física de estantes y sesiones de calibración de cámaras (ESP32-CAM).
- Clasificación de ocupación visual y perfil de ocupación.

### 6. Operación de sucursal y experiencia del cliente
- Horarios de atención, capacidad y estado de sucursal; catálogo, favoritos, promociones, notificaciones y preferencias del cliente.
- Alertas del sistema, alertas visuales y bitácora de auditoría con exportación CSV.

---

## 📁 Organización del código (`app/`)

```text
app/
├── main.py                  # Instancia FastAPI, lifespan, CORS, auth y rutas base
├── config.py                # Variables de entorno (.env) y constantes
├── db.py                    # Pool de conexiones PostgreSQL (psycopg 3)
├── security.py              # JWT, hashing de contraseñas y tokens
├── security_tokens.py       # Utilidades de hash de tokens
├── permissions.py           # Roles, actores y alcance por sucursal
├── schemas.py               # Esquemas Pydantic generales
├── schemas_pos.py           # Esquemas Pydantic del POS
│
├── gateways.py              # Router y WebSocket de gateways
├── gateway_registry.py      # Conexiones activas de gateways (en memoria)
├── registration_tokens.py   # Tokens de registro de sucursal/organización
├── node_registration.py     # Vinculación de hardware por token
├── devices.py               # Administración de nodos ESP32
├── device_moves.py          # Movimiento de nodos entre sucursales
├── guide.py                 # Guía lumínica de repisa
├── telemetry.py             # Lectura de InfluxDB (aforo, temperatura, humedad, batería)
├── rois.py                  # Regiones de interés de estantes
├── roi_classification.py    # Clasificación de ocupación visual
├── occupancy_profile.py     # Perfil de ocupación
├── calibrations.py          # Sesiones de calibración de cámaras
├── physical_config.py       # Especificaciones físicas de estantes
├── shelf_products.py        # Productos asignados a estantes
├── store_maps.py            # Mapas del local
├── map_sheets.py            # Hojas de mapa
├── pos.py                   # Ventas, cobros, devoluciones y caja
├── promotions.py            # Promociones
├── favorites.py             # Favoritos del cliente
├── customer_promotion_preferences.py
├── customer_notifications.py
├── branches.py              # Sucursales y horarios
├── people.py                # Usuarios, personal y vendedores POS
├── alerts.py                # Alertas del sistema
├── visual_alerts.py         # Episodios anómalos visuales
├── logs.py                  # Bitácora de auditoría
└── domain/
    └── inventory_rules.py   # Reglas puras de inventario
```

Los endpoints de autenticación base viven en `main.py`; el resto se monta como routers.

---

## 🛠 Requisitos y configuración local

### Prerrequisitos
- **Python 3.12+** (el Dockerfile usa Python 3.13).
- Una base **PostgreSQL** accesible (Supabase o instancia local).
- Opcional: **InfluxDB Cloud v2/v3** si se quiere probar la telemetría en vivo.

### Variables de entorno (`.env`)

Crea `.env` en la raíz de este directorio (está ignorado por git; **nunca lo subas**).
La plantilla [`.env.example`](.env.example) contiene todas las claves con valores
de ejemplo y sí se versiona porque no incluye secretos.

```bash
# Obligatorias
DATABASE_URL="postgresql://usuario:password@host:5432/nombre_db?sslmode=require"
JWT_SECRET="clave-secreta-de-al-menos-32-caracteres"

# Opcionales de sesión
ACCESS_TOKEN_EXPIRE_MINUTES=60
REFRESH_TOKEN_EXPIRE_DAYS=30
CUSTOMER_ORGANIZATION_SLUG=""

# Opcionales de InfluxDB (solo si se usa telemetría)
INFLUXDB_VERSION=2               # 2 o 3
INFLUXDB_URL="https://us-east-1-1.aws.cloud2.influxdata.com"
INFLUXDB_TOKEN="token_de_lectura"
INFLUXDB_MEASUREMENT="temperature"
INFLUXDB_TEMPERATURE_FIELD="value"
INFLUXDB_BRANCH_TAG="branch_id"
INFLUXDB_ORG="tu_organizacion"     # v2
INFLUXDB_BUCKET="tu_bucket"        # v2
INFLUXDB_DATABASE="selfiq"         # v3 (mapeo DBRP)
INFLUXDB_RETENTION_POLICY="autogen" # v3, opcional

# Humedad y alertas de ambiente (F-05)
INFLUXDB_HUMIDITY_MEASUREMENT="humidity"
INFLUXDB_HUMIDITY_FIELD="value"
ENVIRONMENT_TEMP_MAX_C=40
ENVIRONMENT_HUMIDITY_MAX_PCT=80
```

`DATABASE_URL` y `JWT_SECRET` son obligatorias al arrancar. Las variables de InfluxDB se validan cuando se consulta telemetría.

---

## 🚀 Instalación y ejecución

```bash
# 1. Crear y activar el entorno virtual
python3 -m venv .venv
source .venv/bin/activate

# 2. Instalar dependencias
pip install -r requirements.txt

# 3. Iniciar el servidor de desarrollo
uvicorn app.main:app --reload --port 8000
```

El servicio queda en `http://localhost:8000`. Para verificar que está vivo: `GET /health` responde `{"status": "ok"}`.

### Con Docker

`docker-compose.yml` levanta el backend en el puerto 8000 (configurable con `BACKEND_PORT`). No incluye PostgreSQL local: usa la base externa indicada en `DATABASE_URL`.

```bash
DATABASE_URL='postgresql://...' JWT_SECRET='...' docker compose up --build
```

---

## 🗄 Base de datos y migraciones

No hay ORM ni herramienta automática de migraciones: el acceso a datos es **SQL explícito con `psycopg 3`**, lo que da control total sobre bloqueos, índices y transacciones.

- **Esquema base:** el dump del esquema (`selfiq_esquema.sql`) que se distribuya con el proyecto. Puede estar en cualquier ubicación de tu entorno; usa la ruta donde lo tengas.
- **Evoluciones:** scripts SQL idempotentes en `scripts/` (`migrate_*.sql`), aplicados por funcionalidad y en el orden que indique su documentación.

```bash
# Ajusta la ruta al dump y el nombre de la base a tu entorno.
psql "$DATABASE_URL" -f /ruta/a/selfiq_esquema_actual.sql

# Los scripts de migración son relativos a la raíz de este repo.
psql "$DATABASE_URL" -f scripts/migrate_<funcionalidad>.sql
psql "$DATABASE_URL" -f scripts/verify_pos_schema.sql
```

El nombre de la base de datos y sus credenciales cambian según el entorno (local, pruebas o producción); lo único que debe mantenerse es el contenido del esquema. Algunas migraciones se aplican antes del despliegue y otras después; revisa el script y su nota antes de ejecutarlo contra producción.

---

## 🧪 Pruebas

La suite usa `unittest` (también puede correrse con `pytest`) y supera los **560 casos de prueba**. La mayoría usa mocks de PostgreSQL e InfluxDB, así que no necesitan servicios reales:

```bash
# Toda la suite
DATABASE_URL='postgresql://user:pass@host/db' JWT_SECRET='test-secret' \
  .venv/bin/python -m unittest discover -s tests -v

# Un archivo específico
DATABASE_URL='postgresql://user:pass@host/db' JWT_SECRET='test-secret' \
  .venv/bin/python -m unittest discover -s tests -p 'test_inventory_rules.py' -v
```
---

## ☁️ Despliegue en Railway

El backend está preparado para desplegarse en **Railway** usando el `Dockerfile` del repo (Railway lo detecta automáticamente al conectar el repositorio).

### 1. Preparación

- Sube el código a un repositorio de GitHub/GitLab (Railway despliega desde un repo, no desde tu máquina).
- Ten a mano los valores reales de `DATABASE_URL`, `JWT_SECRET` y, si aplica, las variables de InfluxDB.
- Asegúrate de que la base de datos de producción sea accesible desde Railway (si usas Supabase, permite conexiones externas y usa `sslmode=require`).

### 2. Conectar el repositorio

1. En Railway: **New Project → Deploy from GitHub repo**.
2. Autoriza el acceso si es la primera vez y elige el repositorio del backend.
3. Railway crea un servicio y detecta el `Dockerfile`. Si el backend vive en un subdirectorio del repo, configura ese subdirectorio como **Root Directory**.
4. Genera un dominio público en **Settings → Networking → Generate Domain**.

### 3. Variables de entorno

En el servicio: **Variables → New Variable** (o `railway variables --set CLAVE=valor` con la CLI). Como mínimo:

| Variable | Obligatoria | Descripción |
|---|---|---|
| `DATABASE_URL` | Sí | Cadena de conexión PostgreSQL de producción. |
| `JWT_SECRET` | Sí | Secreto de firma de JWT (mínimo 32 caracteres). |
| `ACCESS_TOKEN_EXPIRE_MINUTES` | No | Duración del access token (por defecto 60). |
| `REFRESH_TOKEN_EXPIRE_DAYS` | No | Duración del refresh token (por defecto 30). |
| `CUSTOMER_ORGANIZATION_SLUG` | No | Organización por defecto para autorregistro de clientes. |
| `INFLUXDB_*` | No | Solo si se usa telemetría (mismas variables de la sección local). |
| `ENVIRONMENT_TEMP_MAX_C` | No | Umbral estricto de temperatura para la alerta F-05 (por defecto 40 °C). |
| `ENVIRONMENT_HUMIDITY_MAX_PCT` | No | Umbral estricto de humedad para la alerta F-05 (por defecto 80 %). |

`PORT` la inyecta Railway automáticamente; no la definas.

### 4. Comando de arranque

Si usas el `Dockerfile` tal cual, arranca en el puerto 8000; para que Railway enrute correctamente, define un **Start Command** que escuche en `$PORT`:

```bash
uvicorn app.main:app --host 0.0.0.0 --port $PORT --workers 1
```

> 	⚠️ **Requisito crítico: un solo worker.** El hub WebSocket de gateways y el estado de búsqueda de hardware viven en memoria del proceso. Con varios workers las conexiones se fragmentan y los comandos (como la guía LED) no llegan al gateway correcto.

### 5. Verificación

- Healthcheck: `GET /health` debe responder `{"status": "ok"}`.
- Documentación: `https://<tu-dominio>/docs`.
- Cada push a la rama conectada dispara un nuevo despliegue; revisa los logs del servicio si falla.
- Aplica las migraciones pendientes contra la base de producción antes o después del despliegue según corresponda (con cuidado y respaldo previo).

---

## 📖 Documentación interactiva

FastAPI genera la documentación desde las rutas y modelos Pydantic:

- **Swagger UI:** `http://localhost:8000/docs`
- **ReDoc:** `http://localhost:8000/redoc`

La documentación detallada de endpoints se mantiene por separado.

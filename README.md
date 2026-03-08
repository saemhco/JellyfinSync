# Sincronización Jellyfin → Local

Script para **listar** las películas y episodios en tu servidor Jellyfin, **comparar** con las que tienes en una carpeta local y **descargar** las que falten. Usa la **API REST de Jellyfin** (no web scraping). Incluye interfaz web y se puede ejecutar por **línea de comandos** o en **Docker**.

## Requisitos

- Python 3.10+

## Instalación

### Opción A: Entorno virtual (recomendado para desarrollo)

En macOS suele no existir `pip` en el PATH, y Python puede estar en un entorno gestionado (PEP 668). Usa un **entorno virtual** en esta misma carpeta:

```bash
cd jellyfin_sync
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

(O si ya creaste el venv antes: `source .venv/bin/activate` y luego `pip install -r requirements.txt`.)

### Opción B: Instalación como paquete

Desde la carpeta `jellyfin_sync`:

```bash
pip install -e .
```

Quedará disponible el comando `jellyfin-sync` (y podrás usar `python -m jellyfin_sync` desde cualquier sitio si añades la carpeta al PATH).

## Configuración

**No hay datos sensibles en el código.** Toda la configuración se hace por:

1. **Archivo de config** (recomendado): copia `config.example.json` a `.jellyfin_sync_config.json` y edita. Ese archivo está en `.gitignore` y no se sube al repositorio.
2. **Variables de entorno**: para servidor, usuario, carpeta local, etc.
3. **Argumentos** en la línea de comandos (tienen prioridad sobre env y archivo).

| Origen | Clave / variable | Descripción |
|--------|-------------------|-------------|
| Config / env | `server` / `JELLYFIN_SERVER` | URL base del servidor Jellyfin (ej. `http://ip:8096`) |
| Config / env | `local_dir` / `JELLYFIN_LOCAL_DIR` | Carpeta local de películas/episodios (por defecto: `../Movies`) |
| Config / env | `default_library_id` / `JELLYFIN_LIBRARY_ID` | ID de biblioteca por defecto (topParentId) |
| Config / env | `default_username` / `JELLYFIN_USER` | Usuario por defecto (solo sugerencia en menú) |
| Env | `JELLYFIN_PASSWORD` | Contraseña; **no poner en el archivo de config** |
| Env | `JELLYFIN_SYNC_WEB_HOST` / `JELLYFIN_SYNC_WEB_PORT` | Host y puerto de la interfaz web (por defecto **127.0.0.1:7950**) |

Ejemplo de `.jellyfin_sync_config.json` (copiar desde `config.example.json`):

```json
{
  "server": "http://TU_SERVIDOR:8096",
  "local_dir": "/ruta/local/a/Movies",
  "default_library_id": "",
  "default_username": ""
}
```

La **contraseña** no se guarda en el archivo; se usa `--password`, `JELLYFIN_PASSWORD` o Conexión rápida.

---

## Cómo ejecutar

### 1. Línea de comandos (CLI)

Desde la carpeta `jellyfin_sync`, usando el Python del venv:

```bash
.venv/bin/python3 jellyfin_sync.py
```

O con el comando instalado por paquete:

```bash
jellyfin-sync
```

Se muestra un **menú interactivo** con opciones: Flujo completo, Actualizar BD, Escanear carpeta, Ver estado, Sincronizar, Listar bibliotecas/películas, Comparar, Organización, Limpiar BD, **Interfaz web**, Cerrar sesión, Salir.

#### Comandos directos (sin menú)

```bash
# Actualizar lista desde Jellyfin
.venv/bin/python3 jellyfin_sync.py --refresh

# Escanear carpeta local y marcar descargados
.venv/bin/python3 jellyfin_sync.py --scan-local

# Ver estado en BD
.venv/bin/python3 jellyfin_sync.py --status-db

# Descargar pendientes y reintentar fallidos
.venv/bin/python3 jellyfin_sync.py --download-from-db

# Con usuario y contraseña
.venv/bin/python3 jellyfin_sync.py --username TU_USUARIO --password TU_PASSWORD --list-only
```

Con Conexión rápida (sin contraseña):

```bash
.venv/bin/python3 jellyfin_sync.py --quick-connect --list-only
```

La sesión se guarda en `.jellyfin_session.json`. Para cerrar sesión: `--logout`. Para forzar nuevo login: `--reauth`.

---

### 2. Interfaz web

La interfaz web usa el **puerto 7950** por defecto (poco habitual, para evitar conflictos con otros servicios).

1. Asegúrate de tener **sesión guardada** (ejecuta el menú CLI una vez y haz login, o configura desde la propia web la primera vez).
2. Inicia el servidor web:

   ```bash
   .venv/bin/python3 jellyfin_sync.py --serve
   ```

   O desde el menú interactivo: opción **w. Interfaz web**.

   También puedes arrancar solo la web:

   ```bash
   .venv/bin/python3 web_app.py
   ```

3. Abre en el navegador: **http://127.0.0.1:7950**

En la interfaz puedes: ver resumen (pendientes/descargados/fallidos), actualizar BD, escanear carpeta, lanzar flujo completo, ver carpetas/bibliotecas, y descargar películas o episodios. El puerto se puede cambiar con la variable de entorno `JELLYFIN_SYNC_WEB_PORT` (por defecto **7950**).

---

### 3. Docker

La aplicación está **dockerizada**. El puerto expuesto es **7950**.

#### Build y ejecución con Docker

```bash
cd jellyfin_sync
docker build -t jellyfin-sync .
docker run -d -p 7950:7950 --name jellyfin-sync jellyfin-sync
```

Abre **http://localhost:7950**. Las descargas y la configuración se guardan dentro del contenedor; para persistir datos, usa volúmenes (ver más abajo).

#### Docker Compose (recomendado)

```bash
cd jellyfin_sync
docker compose up -d
```

- Interfaz web: **http://localhost:7950** (puerto por defecto).
- La configuración, sesión y base de datos se persisten en el volumen `jellyfin-sync-data`.
- Las descargas se guardan en la carpeta `./downloads` del host (se monta en `/data` dentro del contenedor; `JELLYFIN_LOCAL_DIR=/data`).

**Personalización:** copia `.env.example` a `.env` y edita las variables que quieras. Si no creas `.env` o dejas alguna sin definir, se usan los valores por defecto:

| Variable | Por defecto | Descripción |
|----------|-------------|-------------|
| `JELLYFIN_SYNC_HOST_PORT` | `7950` | Puerto en el host para la interfaz web |
| `JELLYFIN_SYNC_CONTAINER_NAME` | `jellyfin-sync` | Nombre del contenedor |
| `JELLYFIN_SYNC_VOLUME_NAME` | `jellyfin-sync-data` | Nombre del volumen de datos |
| `JELLYFIN_SYNC_DOWNLOADS_PATH` | `./downloads` | Ruta de la carpeta de descargas en el host |

El `.env` también se usa para credenciales y servidor Jellyfin (`JELLYFIN_SERVER`, `JELLYFIN_PASSWORD`, etc.); el compose lo carga con `env_file`.

#### Ejecutar el menú CLI dentro del contenedor

```bash
docker run -it --rm jellyfin-sync python jellyfin_sync.py
```

Para que el contenedor tenga acceso a tu config/sesión/BD ya persistidos, monta el volumen:

```bash
docker run -it --rm -v jellyfin-sync-data:/app jellyfin-sync python jellyfin_sync.py
```

---

## Base de datos SQLite (lista y estados)

El script guarda la lista de películas y episodios en una **base SQLite** (`jellyfin_sync.db`) para llevar el estado de cada ítem (pendiente, descargado, fallido) y poder reintentar fallos sin depender solo de la API.

### Flujo recomendado

1. **Actualizar la lista** desde Jellyfin (nuevos ítems quedan como `pending`): `--refresh`
2. **Marcar lo que ya tienes** en disco: `--scan-local`
3. **Ver estado** en la BD: `--status-db` (y `--list-failed` para fallidos)
4. **Descargar** pendientes y reintentar fallidos: `--download-from-db`

`--scan-local` y `--status-db` no requieren estar logado. `--refresh` y `--download-from-db` sí (usan sesión guardada o Conexión rápida).

## Cómo funciona

1. **Listar** → API de Jellyfin (`/Users/.../Items` con `ParentId`, `Recursive`, paginación).
2. **Comparar** → Escaneo de la carpeta local (`.mkv`, `.mp4`, etc.) y coincidencia por título + año.
3. **Descargar** → Para cada ítem faltante se usa `/Items/{id}/Download` y se guarda en la carpeta local (películas y episodios con estructura serie/temporada).
4. **BD** → SQLite guarda `jellyfin_id`, nombre, año, estado, ruta local, mensaje de error y reintentos.

## Notas

- La comparación es por **título + año**. Si el nombre del archivo local es muy distinto, puede verse como “faltante”. Revisa con `--compare-only` y `--dry-run` antes.
- La base de datos `jellyfin_sync.db` se crea en la carpeta de la aplicación y está en `.gitignore`.
- **Puerto web por defecto: 7950** (configurable con `JELLYFIN_SYNC_WEB_PORT`).

#!/usr/bin/env python3
"""
Sincronización Jellyfin → local: lista películas en el servidor, compara con
archivos locales y descarga los faltantes. Usa la API REST de Jellyfin (no web scraping).

Configuración: variables de entorno o archivo .jellyfin_sync_config.json (ver config.example.json).
"""

import argparse
import hashlib
import json
import os
import re
import secrets
import sqlite3
import sys
import time
from pathlib import Path
import requests

from config import (
    CONFIG_FILE,
    DB_PATH,
    SESSION_FILE,
    CLIENT,
    DEVICE_ID,
    VERSION,
    ORGANIZE_LIBRARY_AND_FOLDER,
    ORGANIZE_FLAT,
    STATUS_PENDING,
    STATUS_DOWNLOADED,
    STATUS_FAILED,
    STATUS_SKIPPED,
    get_server,
    get_local_dir,
    get_default_library_id,
    get_default_username,
    save_config,
    has_local_dir_in_config,
)


def _sanitize_folder(s: str) -> str:
    """Nombre seguro para carpeta (sin caracteres inválidos)."""
    s = (s or "").strip()
    s = re.sub(r'[<>:"/\\|?*]', "_", s)
    return s.strip(" .") or "Sin nombre"


def _get_organize_mode() -> str:
    """Devuelve el modo de organización: library_and_folder o flat."""
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            data = json.load(f)
        mode = (data.get("organize") or "").strip() or ORGANIZE_LIBRARY_AND_FOLDER
        return mode if mode in (ORGANIZE_LIBRARY_AND_FOLDER, ORGANIZE_FLAT) else ORGANIZE_LIBRARY_AND_FOLDER
    except (FileNotFoundError, json.JSONDecodeError, KeyError):
        return ORGANIZE_LIBRARY_AND_FOLDER


def _set_organize_mode(mode: str) -> None:
    """Guarda el modo de organización."""
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump({"organize": mode}, f, indent=2)


def _auth_headers(token: str) -> dict:
    """Headers con token para llamadas autenticadas."""
    return {
        "Authorization": (
            f'MediaBrowser Client="{CLIENT}", Device="script", DeviceId="{DEVICE_ID}", '
            f'Version="{VERSION}", Token="{token}"'
        ),
        "Content-Type": "application/json",
    }


def auth(server_url: str, username: str, password: str) -> tuple[str, dict]:
    """Autentica con Jellyfin (usuario + contraseña) y devuelve (user_id, headers)."""
    url = server_url.rstrip("/") + "/Users/AuthenticateByName"
    headers = {
        "Authorization": (
            f'MediaBrowser Client="{CLIENT}", Device="script", DeviceId="{DEVICE_ID}", Version="{VERSION}"'
        ),
        "Content-Type": "application/json",
    }
    payload = {"username": username, "Pw": password}
    r = requests.post(url, headers=headers, json=payload, timeout=30)
    r.raise_for_status()
    data = r.json()
    token = data.get("AccessToken")
    user = data.get("User") or {}
    user_id = user.get("Id")
    if not token or not user_id:
        raise RuntimeError("Respuesta de login sin AccessToken o User.Id")
    return user_id, _auth_headers(token), token


def auth_quick_connect(server_url: str, poll_interval: int = 5) -> tuple[str, dict, str]:
    """
    Autentica con Quick Connect (código en la web).
    Muestra el código, espera a que lo autorices en otro dispositivo y devuelve (user_id, headers).
    """
    base = server_url.rstrip("/")
    init_headers = {
        "Authorization": (
            f'MediaBrowser Client="{CLIENT}", Device="script", DeviceId="{DEVICE_ID}", Version="{VERSION}"'
        ),
        "Content-Type": "application/json",
    }

    # 1. Iniciar Quick Connect → obtener código y secret
    r = requests.post(f"{base}/QuickConnect/Initiate", headers=init_headers, timeout=30)
    if r.status_code == 401:
        raise RuntimeError("Quick Connect no está habilitado en el servidor.")
    r.raise_for_status()
    state = r.json()
    code = state.get("Code") or state.get("code") or ""
    secret = state.get("Secret") or state.get("secret") or ""
    if not code or not secret:
        raise RuntimeError("El servidor no devolvió código o secret de Quick Connect.")

    print()
    print("  ┌─────────────────────────────────────────┐")
    print("  │  CÓDIGO DE CONEXIÓN RÁPIDA              │")
    print(f"  │            {code}                        │")
    print("  │                                          │")
    print("  │  En Jellyfin: Ajustes → Conexión rápida  │")
    print("  │  e introduce este código.                │")
    print("  └─────────────────────────────────────────┘")
    print()
    print("Esperando autorización... (Ctrl+C para cancelar)")

    # 2. Poll hasta que el usuario autorice
    while True:
        time.sleep(poll_interval)
        r = requests.get(
            f"{base}/QuickConnect/Connect",
            params={"Secret": secret},
            headers=init_headers,
            timeout=30,
        )
        r.raise_for_status()
        state = r.json()
        authenticated = state.get("Authenticated") or state.get("authenticated") or False
        if authenticated:
            break
        print("  ... aún esperando (introduce el código en Jellyfin)")

    # 3. Obtener token con el secret
    r = requests.post(
        f"{base}/Users/AuthenticateWithQuickConnect",
        headers=init_headers,
        json={"Secret": secret},
        timeout=30,
    )
    if r.status_code in (404, 401):
        raise RuntimeError("Código no autorizado o expirado. Vuelve a intentar.")
    r.raise_for_status()
    data = r.json()
    token = data.get("AccessToken")
    user = data.get("User") or {}
    user_id = user.get("Id")
    if not token or not user_id:
        raise RuntimeError("Respuesta sin AccessToken o User.Id")
    print("Autorización correcta.")
    return user_id, _auth_headers(token), token


def quick_connect_initiate(server_url: str) -> dict:
    """
    Inicia Quick Connect y devuelve {"code": str, "secret": str}.
    Para uso desde la web: mostrar code al usuario y luego llamar quick_connect_poll + quick_connect_authenticate.
    """
    base = server_url.rstrip("/")
    init_headers = {
        "Authorization": (
            f'MediaBrowser Client="{CLIENT}", Device="script", DeviceId="{DEVICE_ID}", Version="{VERSION}"'
        ),
        "Content-Type": "application/json",
    }
    r = requests.post(f"{base}/QuickConnect/Initiate", headers=init_headers, timeout=30)
    if r.status_code == 401:
        raise RuntimeError("Quick Connect no está habilitado en el servidor.")
    r.raise_for_status()
    state = r.json()
    code = state.get("Code") or state.get("code") or ""
    secret = state.get("Secret") or state.get("secret") or ""
    if not code or not secret:
        raise RuntimeError("El servidor no devolvió código o secret de Quick Connect.")
    return {"code": code, "secret": secret}


def quick_connect_poll(server_url: str, secret: str) -> bool:
    """Comprueba si el usuario ya autorizó el código. Devuelve True si está autenticado."""
    base = server_url.rstrip("/")
    init_headers = {
        "Authorization": (
            f'MediaBrowser Client="{CLIENT}", Device="script", DeviceId="{DEVICE_ID}", Version="{VERSION}"'
        ),
        "Content-Type": "application/json",
    }
    r = requests.get(
        f"{base}/QuickConnect/Connect",
        params={"Secret": secret},
        headers=init_headers,
        timeout=30,
    )
    r.raise_for_status()
    state = r.json()
    return bool(state.get("Authenticated") or state.get("authenticated"))


def quick_connect_authenticate(server_url: str, secret: str) -> tuple[str, dict, str]:
    """Obtiene token tras autorización Quick Connect. Devuelve (user_id, headers, token)."""
    base = server_url.rstrip("/")
    init_headers = {
        "Authorization": (
            f'MediaBrowser Client="{CLIENT}", Device="script", DeviceId="{DEVICE_ID}", Version="{VERSION}"'
        ),
        "Content-Type": "application/json",
    }
    r = requests.post(
        f"{base}/Users/AuthenticateWithQuickConnect",
        headers=init_headers,
        json={"Secret": secret},
        timeout=30,
    )
    if r.status_code in (404, 401):
        raise RuntimeError("Código no autorizado o expirado. Vuelve a intentar.")
    r.raise_for_status()
    data = r.json()
    token = data.get("AccessToken")
    user = data.get("User") or {}
    user_id = user.get("Id")
    if not token or not user_id:
        raise RuntimeError("Respuesta sin AccessToken o User.Id")
    return user_id, _auth_headers(token), token


def load_session(server_url: str) -> dict | None:
    """Carga la sesión guardada si existe y corresponde al mismo servidor."""
    server_url = server_url.rstrip("/")
    try:
        with open(str(SESSION_FILE), "r", encoding="utf-8") as f:
            data = json.load(f)
        if (data.get("server") or "").rstrip("/") == server_url and data.get("token") and data.get("user_id"):
            return data
    except (FileNotFoundError, json.JSONDecodeError, KeyError):
        pass
    return None


def save_session(server_url: str, user_id: str, token: str) -> None:
    """Guarda token y user_id para reutilizar en la siguiente ejecución."""
    server_url = server_url.rstrip("/")
    path = Path(str(SESSION_FILE))
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump({"server": server_url, "user_id": user_id, "token": token}, f, indent=0)
    try:
        path.chmod(0o600)
    except OSError:
        pass


def clear_session() -> None:
    """Borra la sesión guardada."""
    try:
        Path(str(SESSION_FILE)).unlink()
    except FileNotFoundError:
        pass


def validate_session(server_url: str, user_id: str, headers: dict) -> bool:
    """Comprueba si la sesión (token) sigue siendo válida."""
    base = server_url.rstrip("/")
    r = requests.get(
        f"{base}/Users/{user_id}/Items",
        params={"Limit": 1},
        headers=headers,
        timeout=15,
    )
    return r.status_code == 200


def verify_jellyfin_server(server_url: str) -> tuple[bool, str]:
    """
    Comprueba si la URL es un servidor Jellyfin válido (endpoint público /System/Info/Public).
    Devuelve (True, "") si es válido, (False, mensaje_error) si no.
    """
    base = (server_url or "").strip().rstrip("/")
    if not base:
        return False, "URL vacía."
    try:
        r = requests.get(f"{base}/System/Info/Public", timeout=10)
        if r.status_code != 200:
            return False, f"El servidor respondió {r.status_code}."
        data = r.json() if r.text else {}
        if not data.get("Id") and not data.get("ServerName"):
            return False, "Respuesta no válida de Jellyfin."
        return True, ""
    except requests.exceptions.ConnectionError:
        return False, "No se pudo conectar. Comprueba la URL y que el servidor esté encendido."
    except requests.exceptions.Timeout:
        return False, "Tiempo de espera agotado."
    except Exception as e:
        return False, str(e) or "Error al verificar el servidor."


# -----------------------------------------------------------------------------
# SQLite: lista y estado de descargas
# -----------------------------------------------------------------------------


def _get_conn() -> sqlite3.Connection:
    return sqlite3.connect(str(DB_PATH))


def init_db() -> None:
    """Crea el directorio si no existe, el archivo de BD y las tablas libraries e items."""
    Path(DB_PATH).parent.mkdir(parents=True, exist_ok=True)
    conn = _get_conn()
    try:
        conn.execute("""
            CREATE TABLE IF NOT EXISTS libraries (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                updated_at TEXT
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS items (
                jellyfin_id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                year INTEGER,
                normalized_key TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                local_path TEXT,
                error_message TEXT,
                retry_count INTEGER NOT NULL DEFAULT 0,
                last_attempt_at TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                library_id TEXT,
                FOREIGN KEY (library_id) REFERENCES libraries(id)
            )
        """)
        conn.commit()
        cur = conn.execute("PRAGMA table_info(items)")
        cols = {row[1] for row in cur.fetchall()}
        if "library_id" not in cols:
            conn.execute("ALTER TABLE items ADD COLUMN library_id TEXT")
        if "item_type" not in cols:
            conn.execute("ALTER TABLE items ADD COLUMN item_type TEXT")
        if "series_name" not in cols:
            conn.execute("ALTER TABLE items ADD COLUMN series_name TEXT")
        if "season_name" not in cols:
            conn.execute("ALTER TABLE items ADD COLUMN season_name TEXT")
        conn.commit()
        if "library_name" in cols:
            conn.execute("""
                INSERT OR IGNORE INTO libraries (id, name, updated_at)
                SELECT DISTINCT library_id, library_name, updated_at
                FROM items WHERE library_id IS NOT NULL AND library_id != '' AND library_name IS NOT NULL AND library_name != ''
            """)
            conn.commit()
        conn.execute("CREATE INDEX IF NOT EXISTS idx_items_status ON items(status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_items_normalized ON items(normalized_key)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_items_library_id ON items(library_id)")
        conn.execute("""
            CREATE TABLE IF NOT EXISTS web_users (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                salt TEXT NOT NULL,
                created_at TEXT NOT NULL
            )
        """)
        conn.execute("""
            CREATE TABLE IF NOT EXISTS download_progress (
                jellyfin_id TEXT PRIMARY KEY,
                status TEXT NOT NULL,
                percent INTEGER NOT NULL DEFAULT 0,
                bytes_done INTEGER NOT NULL DEFAULT 0,
                bytes_total INTEGER NOT NULL DEFAULT 0,
                started_at REAL,
                updated_at REAL,
                item_name TEXT
            )
        """)
        conn.commit()
    except sqlite3.OperationalError:
        cur = conn.execute("PRAGMA table_info(items)")
        cols = {row[1] for row in cur.fetchall()}
        if "library_id" not in cols:
            conn.execute("ALTER TABLE items ADD COLUMN library_id TEXT")
        conn.commit()
    finally:
        conn.close()


def _hash_password(password: str, salt: str) -> str:
    """Hash de contraseña con salt (PBKDF2-HMAC-SHA256)."""
    return hashlib.pbkdf2_hmac(
        "sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000
    ).hex()


def web_user_exists() -> bool:
    """True si ya existe al menos un usuario de la web (solo se permite uno)."""
    init_db()
    conn = _get_conn()
    try:
        row = conn.execute("SELECT 1 FROM web_users LIMIT 1").fetchone()
        return row is not None
    finally:
        conn.close()


def web_user_create(username: str, password: str) -> bool:
    """Crea el único usuario web. Devuelve True si se creó, False si ya existía."""
    init_db()
    conn = _get_conn()
    try:
        if conn.execute("SELECT 1 FROM web_users LIMIT 1").fetchone():
            return False
        salt = secrets.token_hex(16)
        password_hash = _hash_password(password, salt)
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        conn.execute(
            "INSERT INTO web_users (id, username, password_hash, salt, created_at) VALUES (1, ?, ?, ?, ?)",
            (username.strip(), password_hash, salt, now),
        )
        conn.commit()
        return True
    finally:
        conn.close()


def web_user_verify(username: str, password: str) -> bool:
    """Verifica usuario y contraseña. Devuelve True si coinciden."""
    init_db()
    conn = _get_conn()
    try:
        row = conn.execute(
            "SELECT password_hash, salt FROM web_users WHERE username = ?",
            (username.strip(),),
        ).fetchone()
        if not row:
            return False
        stored_hash, salt = row[0], row[1]
        return secrets.compare_digest(stored_hash, _hash_password(password, salt))
    finally:
        conn.close()


def save_download_progress(
    jellyfin_id: str,
    status: str,
    percent: int = 0,
    bytes_done: int = 0,
    bytes_total: int = 0,
    started_at: float | None = None,
    item_name: str | None = None,
) -> None:
    """Persiste el estado de una descarga en la BD para consulta en el dashboard."""
    init_db()
    now_ts = time.time()
    updated = started_at if started_at is not None else now_ts
    conn = _get_conn()
    try:
        conn.execute(
            """
            INSERT OR REPLACE INTO download_progress
            (jellyfin_id, status, percent, bytes_done, bytes_total, started_at, updated_at, item_name)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (jellyfin_id, status, percent, bytes_done, bytes_total, started_at or now_ts, updated, item_name or ""),
        )
        conn.commit()
    finally:
        conn.close()


def get_download_progress_all() -> dict[str, dict]:
    """Devuelve todas las filas de download_progress como dict id -> { percent, bytes_done, bytes_total, started_at, status, name }."""
    init_db()
    conn = _get_conn()
    try:
        rows = conn.execute(
            """
            SELECT jellyfin_id, status, percent, bytes_done, bytes_total, started_at, item_name
            FROM download_progress
            """
        ).fetchall()
        out: dict[str, dict] = {}
        for r in rows:
            out[r[0]] = {
                "status": r[1],
                "percent": r[2],
                "bytes_done": r[3],
                "bytes_total": r[4],
                "started_at": r[5],
                "name": (r[6] or "").strip() or None,
            }
        return out
    finally:
        conn.close()


def delete_download_progress(jellyfin_id: str) -> None:
    """Elimina el registro de progreso (p. ej. al completar la descarga)."""
    init_db()
    conn = _get_conn()
    try:
        conn.execute("DELETE FROM download_progress WHERE jellyfin_id = ?", (jellyfin_id,))
        conn.commit()
    finally:
        conn.close()


def update_item_series_info(jellyfin_id: str, series_name: str | None, season_name: str | None) -> None:
    """Actualiza series_name y season_name de un ítem (p. ej. episodio) en la BD."""
    if not jellyfin_id:
        return
    init_db()
    conn = _get_conn()
    try:
        now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        conn.execute(
            "UPDATE items SET series_name = ?, season_name = ?, updated_at = ? WHERE jellyfin_id = ?",
            (series_name, season_name, now, jellyfin_id),
        )
        conn.commit()
    finally:
        conn.close()


# Tipos de ítem que se guardan en la tabla items (solo descargables: películas y episodios).
_REFRESH_ALLOWED_TYPES = frozenset(("Movie", "Episode"))


def refresh_db_from_jellyfin(remote_items: list[dict]) -> tuple[int, int]:
    """
    Actualiza la BD: primero upsert en libraries, luego solo ítems descargables
    (Movie, Episode). Series y Season no se registran como ítems.
    Devuelve (nuevos, total).
    """
    init_db()
    conn = _get_conn()
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    nuevos = 0
    try:
        # Upsert bibliotecas
        seen_libs: set[tuple[str, str]] = set()
        for item in remote_items:
            lib_id = item.get("_libraryId") or item.get("library_id")
            lib_name = item.get("_libraryName") or item.get("library_name")
            if lib_id and lib_name and (lib_id, lib_name) not in seen_libs:
                seen_libs.add((lib_id, lib_name))
                conn.execute(
                    "INSERT OR REPLACE INTO libraries (id, name, updated_at) VALUES (?, ?, ?)",
                    (lib_id, (lib_name if isinstance(lib_name, str) else str(lib_name)).strip(), now),
                )
        conn.commit()
        cur = conn.execute("SELECT jellyfin_id, status FROM items")
        existing = {row[0]: row[1] for row in cur.fetchall()}
        for item in remote_items:
            jf_id = item.get("Id")
            if not jf_id:
                continue
            item_type = (item.get("Type") or "").strip() or None
            if item_type not in _REFRESH_ALLOWED_TYPES:
                continue
            # Para episodios: preferir EpisodeTitle como nombre de episodio
            if item_type == "Episode":
                name = (item.get("EpisodeTitle") or item.get("Name") or "").strip()
            else:
                name = (item.get("Name") or "").strip()
            if not name:
                name = (item.get("Name") or "").strip()
            year = item.get("ProductionYear")
            if isinstance(year, (int, float)):
                year = int(year)
            else:
                year = None
            nkey = normalize_for_match(name) + "|" + (str(year) if year is not None else "")
            lib_id = item.get("_libraryId") or item.get("library_id")
            # Nombre de serie: _seriesName (lookup) o SeriesName de la API; evitar literal "Serie" cuando haya dato real
            series_name = (item.get("_seriesName") or item.get("SeriesName") or "").strip() or None
            if series_name == "Serie":
                series_name = (item.get("SeriesName") or "").strip() or None  # Preferir nombre real de la API
            season_name = (item.get("_seasonName") or "").strip() or None
            if jf_id in existing:
                conn.execute(
                    "UPDATE items SET name = ?, year = ?, normalized_key = ?, library_id = ?, updated_at = ?, item_type = ?, series_name = ?, season_name = ? WHERE jellyfin_id = ?",
                    (name, year, nkey, lib_id, now, item_type, series_name, season_name, jf_id),
                )
            else:
                nuevos += 1
                conn.execute(
                    """INSERT INTO items (jellyfin_id, name, year, normalized_key, status, library_id, created_at, updated_at, item_type, series_name, season_name)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (jf_id, name, year, nkey, STATUS_PENDING, lib_id, now, now, item_type, series_name, season_name),
                )
        conn.commit()
        total = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        return nuevos, total
    finally:
        conn.close()


def _parse_folder_name(folder_name: str) -> tuple[str, int | None]:
    """Extrae nombre y año de una carpeta tipo 'Nombre (2024)'."""
    name = folder_name.strip()
    year = None
    m = re.search(r"\((\d{4})\)\s*$", name)
    if m:
        year = int(m.group(1))
        name = name[: m.start()].strip()
    else:
        m2 = re.search(r"\b(19|20)\d{2}\b", name)
        if m2:
            year = int(m2.group(0))
    return name, year


def scan_local_into_db(local_dir: str) -> int:
    """
    Escanea la carpeta local (y subcarpetas si hay organización por biblioteca)
    y marca en la BD como 'downloaded' los ítems que coincidan por nombre + año + biblioteca.
    """
    init_db()
    path = Path(local_dir)
    video_ext = {".mkv", ".mp4", ".avi", ".mov", ".m4v", ".webm"}
    # key -> (path_str, series_name_from_path | None, season_name_from_path | None)
    local_by_key: dict[tuple[str, int | None, str], tuple[str, str | None, str | None]] = {}
    for f in path.rglob("*"):
        if not f.is_file() or f.suffix.lower() not in video_ext:
            continue
        try:
            rel = f.relative_to(path)
        except ValueError:
            continue
        parts = rel.parts
        lib_name = ""
        folder_name = f.stem
        if len(parts) >= 4:
            lib_name = parts[0]
            series_from_path = parts[1]
            season_from_path = parts[2]
            name, year = _parse_folder_name(f.stem)
            key = (normalize_for_match(name), year, lib_name)
            local_by_key[key] = (str(f), series_from_path, season_from_path)
            key_none_year = (normalize_for_match(name), None, lib_name)
            if key_none_year not in local_by_key:
                local_by_key[key_none_year] = (str(f), series_from_path, season_from_path)
            continue
        if len(parts) >= 3:
            lib_name = parts[0]
            folder_name = parts[1]
        elif len(parts) == 2:
            folder_name = parts[0]
        name, year = _parse_folder_name(folder_name)
        key = (normalize_for_match(name), year, lib_name)
        local_by_key[key] = (str(f), None, None)
    conn = _get_conn()
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    updated = 0
    try:
        cur = conn.execute(
            "SELECT i.jellyfin_id, i.name, i.year, l.name FROM items i LEFT JOIN libraries l ON i.library_id = l.id"
        )
        for row in cur.fetchall():
            jf_id, name, year = row[0], row[1], row[2]
            db_lib_raw = (row[3] or "") if len(row) > 3 else ""
            db_lib = _sanitize_folder(db_lib_raw) if db_lib_raw else ""
            key = (normalize_for_match(name or ""), year, db_lib)
            if key in local_by_key:
                path_str, series_from_path, season_from_path = local_by_key[key]
                if series_from_path and season_from_path:
                    conn.execute(
                        "UPDATE items SET status = ?, local_path = ?, series_name = ?, season_name = ?, updated_at = ? WHERE jellyfin_id = ?",
                        (STATUS_DOWNLOADED, path_str, series_from_path, season_from_path, now, jf_id),
                    )
                else:
                    conn.execute(
                        "UPDATE items SET status = ?, local_path = ?, updated_at = ? WHERE jellyfin_id = ?",
                        (STATUS_DOWNLOADED, path_str, now, jf_id),
                    )
                updated += 1
        conn.commit()
    finally:
        conn.close()
    return updated


_DOWNLOADABLE_WHERE = "AND (i.item_type IN ('Movie', 'Episode') OR i.item_type IS NULL)"
_DOWNLOADABLE_CONDITION = "(i.item_type IN ('Movie', 'Episode') OR i.item_type IS NULL)"


def _row_to_item(row: tuple) -> dict:
    """Convierte una fila de SELECT (con o sin series_name, season_name) en dict de ítem."""
    out = {
        "Id": row[0],
        "Name": row[1],
        "ProductionYear": row[2],
        "status": row[3],
        "retry_count": row[4],
        "error_message": row[5],
        "library_id": row[6],
        "library_name": row[7] if len(row) > 7 else None,
        "Type": (row[8] if len(row) > 8 else None) or None,
    }
    if len(row) > 10:
        out["series_name"] = row[9] if row[9] else None
        out["season_name"] = row[10] if row[10] else None
    else:
        out["series_name"] = None
        out["season_name"] = None
    return out


def get_db_items_by_status(*statuses: str) -> list[dict]:
    """Devuelve ítems descargables (Movie/Episode) con status en statuses."""
    init_db()
    conn = _get_conn()
    try:
        placeholders = ",".join("?" * len(statuses))
        cur = conn.execute(
            f"""SELECT i.jellyfin_id, i.name, i.year, i.status, i.retry_count, i.error_message, i.library_id, l.name, i.item_type, i.series_name, i.season_name
                FROM items i LEFT JOIN libraries l ON i.library_id = l.id
                WHERE i.status IN ({placeholders}) {_DOWNLOADABLE_WHERE} ORDER BY i.name""",
            statuses,
        )
        return [_row_to_item(row) for row in cur.fetchall()]
    finally:
        conn.close()


def get_db_items(
    library_id: str | None = None,
    statuses: list[str] | None = None,
    limit: int = 2000,
) -> list[dict]:
    """Devuelve ítems descargables (Movie/Episode) con filtro opcional por biblioteca y/o estado."""
    init_db()
    conn = _get_conn()
    try:
        conditions = [_DOWNLOADABLE_CONDITION]
        params: list = []
        if library_id:
            conditions.append("i.library_id = ?")
            params.append(library_id)
        if statuses:
            placeholders = ",".join("?" * len(statuses))
            conditions.append(f"i.status IN ({placeholders})")
            params.extend(statuses)
        where = "WHERE " + " AND ".join(conditions)
        params.append(limit)
        sql = (
            "SELECT i.jellyfin_id, i.name, i.year, i.status, i.retry_count, i.error_message, i.library_id, l.name, i.item_type, i.series_name, i.season_name "
            f"FROM items i LEFT JOIN libraries l ON i.library_id = l.id {where} ORDER BY i.name LIMIT ?"
        )
        cur = conn.execute(sql, params)
        return [_row_to_item(row) for row in cur.fetchall()]
    finally:
        conn.close()


def get_db_item_by_id(jellyfin_id: str) -> dict | None:
    """Devuelve un ítem por su jellyfin_id o None (incluye series_name, season_name si existen)."""
    init_db()
    conn = _get_conn()
    try:
        cur = conn.execute(
            """SELECT i.jellyfin_id, i.name, i.year, i.status, i.retry_count, i.error_message, i.library_id, l.name, i.item_type, i.series_name, i.season_name
               FROM items i LEFT JOIN libraries l ON i.library_id = l.id WHERE i.jellyfin_id = ?""",
            (jellyfin_id,),
        )
        row = cur.fetchone()
        if not row:
            return None
        return _row_to_item(row)
    finally:
        conn.close()


def set_item_downloaded(jellyfin_id: str, local_path: str) -> None:
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    conn = _get_conn()
    try:
        conn.execute(
            "UPDATE items SET status = ?, local_path = ?, error_message = NULL, updated_at = ?, last_attempt_at = ? WHERE jellyfin_id = ?",
            (STATUS_DOWNLOADED, local_path, now, now, jellyfin_id),
        )
        conn.commit()
    finally:
        conn.close()


def set_item_failed(jellyfin_id: str, error_message: str) -> None:
    now = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())
    conn = _get_conn()
    try:
        conn.execute(
            "UPDATE items SET status = ?, error_message = ?, retry_count = retry_count + 1, updated_at = ?, last_attempt_at = ? WHERE jellyfin_id = ?",
            (STATUS_FAILED, error_message[:500], now, now, jellyfin_id),
        )
        conn.commit()
    finally:
        conn.close()


def reset_db() -> int:
    """Borra ítems, bibliotecas y progreso de descargas. No toca web_users (cuenta de la interfaz web). Devuelve cuántos ítems había."""
    init_db()
    conn = _get_conn()
    try:
        n = conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
        # Vaciar todas las tablas excepto web_users (incluye download_progress)
        conn.execute("DELETE FROM download_progress")
        conn.execute("DELETE FROM items")
        conn.execute("DELETE FROM libraries")
        conn.commit()
        try:
            conn.execute("VACUUM")
            conn.commit()
        except Exception:
            conn.rollback()
        DOWNLOAD_PROGRESS.clear()
        return n
    finally:
        conn.close()


def get_db_stats() -> dict[str, int]:
    """Devuelve conteos por status solo para ítems descargables (Movie, Episode)."""
    init_db()
    conn = _get_conn()
    try:
        where = "WHERE (item_type IN ('Movie', 'Episode') OR item_type IS NULL)"
        cur = conn.execute(
            f"SELECT status, COUNT(*) FROM items {where} GROUP BY status"
        )
        counts = dict(cur.fetchall())
        total = conn.execute(f"SELECT COUNT(*) FROM items {where}").fetchone()[0]
        return {"total": total, **counts}
    finally:
        conn.close()


def get_libraries(server_url: str, user_id: str, headers: dict) -> list[dict]:
    """Obtiene las bibliotecas (vistas) del usuario."""
    url = server_url.rstrip("/") + f"/Users/{user_id}/Views"
    r = requests.get(url, headers=headers, timeout=30)
    r.raise_for_status()
    data = r.json()
    return data.get("Items") or []


def get_library_by_id(
    server_url: str, user_id: str, headers: dict, library_id: str
) -> dict | None:
    """Devuelve la biblioteca con el id dado si existe en las vistas del usuario."""
    libs = get_libraries(server_url, user_id, headers)
    return next((l for l in libs if (l.get("Id") or "").strip() == library_id.strip()), None)


def parse_jellyfin_library_url(jellyfin_url: str) -> dict | None:
    """
    Extrae library_id (topParentId) y opcionalmente collection_type de una URL de Jellyfin.
    Ej: http://host/web/#/movies.html?topParentId=xxx&collectionType=movies
    Devuelve {"library_id": "xxx", "collection_type": "movies"} o None si no se puede parsear.
    """
    if not jellyfin_url or not isinstance(jellyfin_url, str):
        return None
    jellyfin_url = jellyfin_url.strip()
    # topParentId puede estar como query en hash: #/movies.html?topParentId=xxx
    top = re.search(r"topParentId=([a-fA-F0-9]+)", jellyfin_url)
    library_id = top.group(1) if top else None
    if not library_id:
        return None
    col = re.search(r"collectionType=(\w+)", jellyfin_url)
    collection_type = (col.group(1).lower() if col else None) or "movies"
    return {"library_id": library_id, "collection_type": collection_type}


def fetch_items_for_library(
    server_url: str,
    user_id: str,
    headers: dict,
    library_id: str,
    collection_type: str | None = None,
) -> list[dict]:
    """
    Obtiene todos los ítems de una biblioteca desde Jellyfin.
    collection_type: "movies" -> Movie, "tvshows" -> Series; por defecto "movies".
    Añade _libraryId y _libraryName a cada ítem.
    """
    lib = get_library_by_id(server_url, user_id, headers, library_id)
    if not lib:
        return []
    ct = (collection_type or "movies").lower()
    item_type = "Series" if ct in ("tvshows", "series", "tv") else "Movie"
    lib_name = lib.get("Name") or library_id or "?"
    items = fetch_all_items(
        server_url, user_id, headers, library_id, item_type=item_type
    )
    for item in items:
        item["_libraryId"] = library_id
        item["_libraryName"] = _sanitize_folder(lib_name)
    return items


def fetch_seasons_for_series(
    server_url: str, user_id: str, headers: dict, series_id: str
) -> list[dict]:
    """
    Obtiene las temporadas (hijos directos) de una serie desde Jellyfin.
    """
    base = server_url.rstrip("/")
    url = (
        f"{base}/Users/{user_id}/Items"
        f"?ParentId={series_id}&IncludeItemTypes=Season&Recursive=false"
        f"&Fields=Path&StartIndex=0&Limit=100"
    )
    r = requests.get(url, headers=headers, timeout=30)
    if r.status_code == 404:
        raise ValueError("404")
    r.raise_for_status()
    return r.json().get("Items") or []


def fetch_episodes_for_series(
    server_url: str,
    user_id: str,
    headers: dict,
    series_id: str,
    library_id: str | None = None,
    library_name: str | None = None,
) -> list[dict]:
    """
    Obtiene todos los episodios de una serie desde Jellyfin (todas las temporadas).
    Añade _seriesName y _seasonName a cada episodio para contexto (serie > temporada > episodio).
    """
    items = fetch_all_items(
        server_url, user_id, headers, series_id, item_type="Episode", page_size=200
    )
    season_ids = set()
    for item in items:
        pid = (item.get("ParentId") or "").strip()
        if pid:
            season_ids.add(pid)
    season_to_names: dict[str, tuple[str, str]] = {}
    series_names: dict[str, str] = {}
    for sid in season_ids:
        season = get_item(server_url, user_id, headers, sid)
        season_name = (season.get("Name") or "").strip() if season else ""
        if not season_name and season and season.get("IndexNumber") is not None:
            season_name = f"Temporada {season.get('IndexNumber')}"
        if not season_name:
            season_name = "Temporada 1"
        series_id_here = (season.get("ParentId") or "").strip() if season else ""
        if series_id_here and series_id_here not in series_names:
            ser = get_item(server_url, user_id, headers, series_id_here)
            series_names[series_id_here] = _sanitize_folder((ser.get("Name") or "").strip() or "Serie")
        series_name = series_names.get(series_id_here, "Serie")
        season_to_names[sid] = (series_name, _sanitize_folder(season_name))
    for item in items:
        pid = (item.get("ParentId") or "").strip()
        if pid and pid in season_to_names:
            sn, ssn = season_to_names[pid]
            item["_seriesName"] = _sanitize_folder((item.get("SeriesName") or "").strip() or sn)
            item["_seasonName"] = ssn
        else:
            item["_seriesName"] = _sanitize_folder((item.get("SeriesName") or "").strip() or "Serie")
            item["_seasonName"] = "Temporada 1"
        if library_id:
            item["_libraryId"] = library_id
            item["_libraryName"] = _sanitize_folder(library_name or library_id)
    return items


def fetch_episodes_for_season(
    server_url: str,
    user_id: str,
    headers: dict,
    season_id: str,
    library_id: str | None = None,
    library_name: str | None = None,
) -> list[dict]:
    """
    Obtiene los episodios de una temporada desde Jellyfin.
    Añade _seriesName y _seasonName para contexto (serie > temporada > episodio).
    """
    season = get_item(server_url, user_id, headers, season_id)
    series_name = None
    season_name = (season.get("Name") or "").strip() if season else ""
    if not season_name and season and season.get("IndexNumber") is not None:
        season_name = f"Temporada {season.get('IndexNumber')}"
    if not season_name:
        season_name = "Temporada 1"
    series_id = (season.get("ParentId") or "").strip() if season else None
    if series_id:
        series = get_item(server_url, user_id, headers, series_id)
        if series:
            series_name = (series.get("Name") or "").strip() or "Serie"
    series_name = _sanitize_folder(series_name) if series_name else "Serie"
    season_name = _sanitize_folder(season_name)
    items = fetch_all_items(
        server_url, user_id, headers, season_id, item_type="Episode", page_size=200
    )
    for item in items:
        # Preferir SeriesName de la API cuando venga en el episodio
        item["_seriesName"] = _sanitize_folder((item.get("SeriesName") or "").strip() or series_name)
        item["_seasonName"] = season_name
        if library_id:
            item["_libraryId"] = library_id
            item["_libraryName"] = _sanitize_folder(library_name or library_id)
    return items


def fetch_all_items_from_all_movie_libraries(
    server_url: str, user_id: str, headers: dict
) -> list[dict]:
    """Recorre todas las bibliotecas de tipo 'movies' y devuelve la lista unida (sin duplicados por Id)."""
    libraries = get_libraries(server_url, user_id, headers)
    movie_libs = [
        v for v in libraries
        if (v.get("CollectionType") or "").lower() == "movies"
    ]
    seen_ids: set[str] = set()
    all_items: list[dict] = []
    for lib in movie_libs:
        lib_id = lib.get("Id")
        lib_name = lib.get("Name") or lib_id or "?"
        if not lib_id:
            continue
        items = fetch_all_items(server_url, user_id, headers, lib_id, item_type="Movie")
        for item in items:
            iid = item.get("Id")
            if iid and iid not in seen_ids:
                seen_ids.add(iid)
                item = dict(item)
                item["_libraryId"] = lib_id
                item["_libraryName"] = _sanitize_folder(lib_name)
                all_items.append(item)
    return all_items


def _fetch_all_items_impl(
    server_url: str,
    user_id: str,
    headers: dict,
    parent_id: str,
    page_size: int,
    item_type: str | None = "Movie",
) -> list[dict]:
    """Implementación: pide ítems con o sin IncludeItemTypes."""
    base = server_url.rstrip("/")
    all_items = []
    start = 0
    while True:
        types_part = f"&IncludeItemTypes={item_type}" if item_type else ""
        fields = "Path,MediaSources,MediaStreams"
        if item_type == "Episode":
            fields += ",SeriesName"
        url = (
            f"{base}/Users/{user_id}/Items"
            f"?ParentId={parent_id}&Recursive=true{types_part}"
            f"&Fields={fields}"
            f"&StartIndex={start}&Limit={page_size}"
        )
        r = requests.get(url, headers=headers, timeout=60)
        if r.status_code == 404:
            raise ValueError("404")
        r.raise_for_status()
        data = r.json()
        items = data.get("Items") or []
        total = data.get("TotalRecordCount") or 0
        all_items.extend(items)
        if len(all_items) >= total or len(items) == 0:
            break
        start += page_size
    return all_items


def fetch_all_items(
    server_url: str,
    user_id: str,
    headers: dict,
    parent_id: str,
    item_type: str = "Movie",
    page_size: int = 100,
) -> list[dict]:
    """Lista todos los ítems de una biblioteca con paginación. Si Jellyfin devuelve 404, reintenta sin filtrar por tipo."""
    try:
        return _fetch_all_items_impl(
            server_url, user_id, headers, parent_id, page_size, item_type=item_type
        )
    except ValueError as e:
        if str(e) == "404" and item_type:
            try:
                return _fetch_all_items_impl(
                    server_url, user_id, headers, parent_id, page_size, item_type=None
                )
            except ValueError:
                pass
        if str(e) == "404":
            raise ValueError(
                "La biblioteca no existe o Jellyfin no devolvió ítems (404). "
                "Prueba «Actualizar BD / carpetas» o comprueba que el ID sea correcto."
            ) from e
        raise
    except requests.HTTPError as e:
        if e.response is not None and e.response.status_code == 404:
            raise ValueError(
                "La biblioteca no existe o Jellyfin no devolvió ítems (404). "
                "Prueba «Actualizar BD / carpetas» o comprueba que el ID sea correcto."
            ) from e
        raise


def normalize_for_match(s: str) -> str:
    """Normaliza título para comparación (minúsculas, sin acentos, sin puntuación extra)."""
    if not s:
        return ""
    s = s.lower().strip()
    # Quitar año entre paréntesis al final
    s = re.sub(r"\s*\(\d{4}\)\s*$", "", s)
    # Solo alfanuméricos y espacios
    s = re.sub(r"[^\w\s]", " ", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip()


def parse_local_movies(local_dir: str) -> list[tuple[str, int | None]]:
    """Recorre el directorio local y devuelve [(nombre_normalizado, año), ...]."""
    path = Path(local_dir)
    if not path.is_dir():
        return []
    result = []
    for f in path.iterdir():
        if f.is_file() and f.suffix.lower() in (".mkv", ".mp4", ".avi", ".mov", ".m4v", ".webm"):
            name = f.stem
            # Intentar extraer año al final: "Título (2024)" o "Título 2024"
            year = None
            m = re.search(r"\((\d{4})\)\s*$", name)
            if m:
                year = int(m.group(1))
                name = name[: m.start()].strip()
            else:
                m2 = re.search(r"\b(19|20)\d{2}\b", name)
                if m2:
                    year = int(m2.group(0))
            result.append((normalize_for_match(name), year))
    return result


def build_remote_set(remote_items: list[dict]) -> set[tuple[str, int | None]]:
    """Convierte la lista remota en set (nombre_normalizado, año) para comparar."""
    out = set()
    for item in remote_items:
        name = (item.get("Name") or "").strip()
        year = item.get("ProductionYear")
        if isinstance(year, (int, float)):
            year = int(year)
        else:
            year = None
        out.add((normalize_for_match(name), year))
    return out


def _format_guid(item_id: str) -> str:
    """Formatea un ID como GUID con guiones (8-4-4-4-12) si no los tiene. Jellyfin puede devolver 400 si el formato es incorrecto."""
    s = (item_id or "").strip().replace("-", "")
    if len(s) != 32 or not all(c in "0123456789abcdefABCDEF" for c in s):
        return item_id
    return f"{s[0:8]}-{s[8:12]}-{s[12:16]}-{s[16:20]}-{s[20:32]}"


def get_download_url(server_url: str, item_id: str, headers: dict, user_id: str | None = None) -> str:
    """URL para descargar el ítem. Incluye userId en query si se proporciona (evita 400 en algunos servidores)."""
    base = server_url.rstrip("/")
    guid = _format_guid(item_id)
    url = f"{base}/Items/{guid}/Download"
    if user_id:
        from urllib.parse import quote
        url += "?userId=" + quote(user_id.strip(), safe="")
    return url


def get_item(
    server_url: str, user_id: str, headers: dict, item_id: str
) -> dict | None:
    """Obtiene un ítem por ID desde Jellyfin (GET /Users/{userId}/Items/{id})."""
    if not user_id or not item_id:
        return None
    base = server_url.rstrip("/")
    guid = _format_guid(item_id)
    url = f"{base}/Users/{user_id}/Items/{guid}"
    try:
        r = requests.get(url, headers=headers, timeout=15)
        if r.status_code != 200:
            return None
        return r.json()
    except Exception:
        return None


def get_episode_folder_path(
    server_url: str, user_id: str, headers: dict, item_id: str
) -> tuple[str | None, str | None]:
    """
    Para un ítem de tipo Episode, obtiene el nombre de la serie y de la temporada
    (revisando padres en Jellyfin). Devuelve (series_name, season_name) o (None, None).
    """
    episode = get_item(server_url, user_id, headers, item_id)
    if not episode or (episode.get("Type") or "").strip().lower() != "episode":
        return None, None
    season_id = episode.get("ParentId") or episode.get("SeriesId")
    if not season_id:
        return None, None
    season = get_item(server_url, user_id, headers, season_id)
    if not season:
        return None, None
    season_name = (season.get("Name") or "").strip()
    if not season_name and season.get("IndexNumber") is not None:
        season_name = f"Temporada {season.get('IndexNumber')}"
    if not season_name:
        season_name = "Temporada 1"
    series_id = season.get("ParentId") or episode.get("SeriesId")
    if not series_id:
        return "Serie", _sanitize_folder(season_name)
    series = get_item(server_url, user_id, headers, series_id)
    if not series:
        return "Serie", _sanitize_folder(season_name)
    series_name = (series.get("Name") or "").strip() or "Serie"
    return _sanitize_folder(series_name), _sanitize_folder(season_name)


# Progreso de descargas para la interfaz web: id -> { percent, bytes_done, bytes_total, started_at, status }
DOWNLOAD_PROGRESS: dict[str, dict] = {}


def download_file(
    server_url: str,
    item_id: str,
    item_name: str,
    year: int | None,
    headers: dict,
    out_dir: str,
    dry_run: bool = False,
    library_name: str | None = None,
    progress_key: str | None = None,
    user_id: str | None = None,
    item_type: str | None = None,
    progress_display_name: str | None = None,
) -> str | None:
    """
    Descarga un ítem. Si organize=library_and_folder y library_name está definido:
    - Película: out_dir / library_name / "Nombre (Año)" / archivo.
    - Episodio: out_dir / library_name / nombre_serie / temporada / archivo.
    Usa archivo .part para permitir reanudar si el servidor acepta Range.
    progress_display_name: si se indica, se usa en el progreso (ej. "Serie > Temporada 1 > Episodio 9").
    """
    base_dir = Path(out_dir)
    resolved_series_name: str | None = None
    resolved_season_name: str | None = None
    if _get_organize_mode() == ORGANIZE_LIBRARY_AND_FOLDER and library_name:
        itype = (item_type or "").strip().lower()
        if itype == "episode" and user_id:
            resolved_series_name, resolved_season_name = get_episode_folder_path(
                server_url, user_id, headers, item_id
            )
            if resolved_series_name and resolved_season_name:
                base_dir = base_dir / _sanitize_folder(library_name) / resolved_series_name / resolved_season_name
                # Guardar en BD para que la lista de descargas muestre el nombre real
                if resolved_series_name != "Serie":
                    update_item_series_info(item_id, resolved_series_name, resolved_season_name)
                progress_display_name = progress_display_name or (
                    f"{resolved_series_name} > {resolved_season_name} > {item_name}"
                )
            else:
                item_folder = f"{item_name} ({year})" if year else item_name
                item_folder = _sanitize_folder(item_folder)
                base_dir = base_dir / _sanitize_folder(library_name) / item_folder
        else:
            item_folder = f"{item_name} ({year})" if year else item_name
            item_folder = _sanitize_folder(item_folder)
            base_dir = base_dir / _sanitize_folder(library_name) / item_folder
    out_dir = str(base_dir)
    progress_name = (progress_display_name or item_name).strip() or "?"
    url = get_download_url(server_url, item_id, headers, user_id=user_id)
    # Primera petición solo para leer cabeceras (filename, Content-Length, Accept-Ranges)
    try:
        r = requests.get(url, headers=headers, stream=True, timeout=30)
        r.raise_for_status()
    except requests.HTTPError as e:
        if e.response is not None:
            if e.response.status_code == 404:
                raise ValueError(
                    "El servidor no permite descargar este ítem (404). "
                    "En Jellyfin, las series no tienen descarga directa; solo películas o episodios."
                ) from e
            if e.response.status_code == 400:
                raise ValueError(
                    "El servidor rechazó la petición (400 Bad Request). "
                    "Prueba con una película o episodio; algunas versiones de Jellyfin no permiten descargar ciertos ítems."
                ) from e
        raise
    cd = r.headers.get("Content-Disposition")
    filename = None
    if cd and "filename=" in cd:
        m = re.search(r'filename\*?=(?:UTF-8\'\')?["\']([^"\']+)["\']', cd, re.IGNORECASE)
        if m:
            filename = m.group(1).strip()
        if not filename:
            m = re.search(r'filename=([^;]+)', cd, re.IGNORECASE)
            if m:
                filename = m.group(1).strip().strip('"\'')
    if not filename:
        ext = ".mkv"
        for c in r.headers.get("Content-Type", "").split(";"):
            if "video/" in c:
                if "mp4" in c:
                    ext = ".mp4"
                elif "webm" in c:
                    ext = ".webm"
                break
        year_s = f" ({year})" if year else ""
        safe_name = re.sub(r'[<>:"/\\|?*]', "_", item_name)
        filename = f"{safe_name}{year_s}{ext}"
    total_size_h = r.headers.get("Content-Length")
    total_size = int(total_size_h) if total_size_h else None
    accept_ranges = (r.headers.get("Accept-Ranges") or "").strip().lower() == "bytes"
    r.close()
    out_path = os.path.join(out_dir, filename)
    part_path = out_path + ".part"
    if dry_run:
        print(f"  [DRY-RUN] Descargaría: {filename}")
        return None
    Path(out_dir).mkdir(parents=True, exist_ok=True)
    start_byte = 0
    if os.path.isfile(part_path):
        start_byte = os.path.getsize(part_path)
        if total_size is not None and start_byte >= total_size:
            os.rename(part_path, out_path)
            return out_path
    resume = (
        start_byte > 0
        and accept_ranges
        and (total_size is None or start_byte < total_size)
    )
    if resume:
        headers_resume = dict(headers)
        headers_resume["Range"] = f"bytes={start_byte}-"
        r = requests.get(url, headers=headers_resume, stream=True, timeout=30)
        if r.status_code == 206:
            total_remaining = r.headers.get("Content-Length")
            total_remaining = int(total_remaining) if total_remaining else None
            mode = "ab"
        else:
            r.close()
            resume = False
    if not resume:
        r = requests.get(url, headers=headers, stream=True, timeout=30)
        r.raise_for_status()
        total_remaining = r.headers.get("Content-Length")
        total_remaining = int(total_remaining) if total_remaining else None
        if start_byte > 0:
            try:
                os.remove(part_path)
            except OSError:
                pass
        mode = "wb"
        start_byte = 0
    chunk_size = 65536
    written = 0
    last_pct = -1
    total_file = total_size if total_size else (start_byte + total_remaining if total_remaining is not None else None)
    started_at = time.time()
    if progress_key:
        DOWNLOAD_PROGRESS[progress_key] = {
            "percent": 0,
            "bytes_done": start_byte,
            "bytes_total": total_file or 0,
            "started_at": started_at,
            "status": "downloading",
            "name": progress_name,
        }
        save_download_progress(
            progress_key, "downloading",
            percent=0, bytes_done=start_byte, bytes_total=total_file or 0,
            started_at=started_at, item_name=progress_name,
        )
    stopped = False
    try:
        with open(part_path, mode) as f:
            for chunk in r.iter_content(chunk_size=chunk_size):
                if progress_key:
                    st = DOWNLOAD_PROGRESS.get(progress_key, {}).get("status")
                    if st == "stopped":
                        stopped = True
                        break
                    while st == "paused":
                        time.sleep(0.5)
                        st = DOWNLOAD_PROGRESS.get(progress_key, {}).get("status")
                        if st == "stopped":
                            stopped = True
                            break
                    if stopped:
                        break
                if chunk:
                    f.write(chunk)
                    written += len(chunk)
                    current_total = start_byte + written
                    if total_file and total_file > 0:
                        pct = min(100, int(100 * current_total / total_file))
                        if pct != last_pct:
                            last_pct = pct
                            if progress_key:
                                DOWNLOAD_PROGRESS[progress_key] = {
                                    "percent": pct,
                                    "bytes_done": current_total,
                                    "bytes_total": total_file,
                                    "started_at": started_at,
                                    "status": "downloading",
                                    "name": progress_name,
                                }
                                save_download_progress(
                                    progress_key, "downloading",
                                    percent=pct, bytes_done=current_total, bytes_total=total_file,
                                    started_at=started_at, item_name=progress_name,
                                )
                            bar_len = 28
                            filled = int(bar_len * current_total / total_file)
                            bar = "=" * filled + (">" if filled < bar_len else "=") + " " * (bar_len - filled - 1)
                            mb = current_total / (1024 * 1024)
                            total_mb = total_file / (1024 * 1024)
                            resume_msg = " (reanudando)" if resume else ""
                            sys.stdout.write(f"\r  [{bar}] {pct}% ({mb:.1f} / {total_mb:.1f} MB){resume_msg} ")
                            sys.stdout.flush()
                    else:
                        if current_total % (10 * 1024 * 1024) < chunk_size and current_total > 0:
                            mb = current_total / (1024 * 1024)
                            sys.stdout.write(f"\r  Descargando... {mb:.1f} MB ")
                            sys.stdout.flush()
    finally:
        r.close()
    if total_file or written > 0:
        print()
    if progress_key:
        if stopped:
            DOWNLOAD_PROGRESS[progress_key]["status"] = "stopped"
            save_download_progress(
                progress_key, "stopped",
                percent=DOWNLOAD_PROGRESS[progress_key].get("percent", 0),
                bytes_done=DOWNLOAD_PROGRESS[progress_key].get("bytes_done", 0),
                bytes_total=DOWNLOAD_PROGRESS[progress_key].get("bytes_total", 0),
                started_at=started_at, item_name=progress_name,
            )
            return None
        save_download_progress(
            progress_key, "done",
            percent=100,
            bytes_done=total_file or (start_byte + written),
            bytes_total=total_file or 0,
            started_at=started_at, item_name=progress_name,
        )
        DOWNLOAD_PROGRESS[progress_key] = {
            "percent": 100,
            "bytes_done": total_file or (start_byte + written),
            "bytes_total": total_file or 0,
            "started_at": started_at,
            "status": "done",
            "name": progress_name,
        }
    if stopped:
        return None
    os.rename(part_path, out_path)
    return out_path


def _login_interactive(server: str, last_error: str | None = None) -> tuple[str, dict, str]:
    """
    Pide al usuario cómo iniciar sesión (usuario/contraseña o Conexión rápida)
    y devuelve (user_id, headers, token). Sale del programa si el usuario elige salir.
    """
    if last_error:
        print(f"\n  Error de autenticación: {last_error}\n")
    print("  Necesitas iniciar sesión en Jellyfin.")
    print("  ¿Cómo quieres hacerlo?")
    print("    1. Usuario y contraseña")
    print("    2. Conexión rápida (código en la web)")
    print("    q. Salir")
    print()
    eleccion = input("  Opción: ").strip().lower()
    if eleccion == "q":
        print("  Saliendo.")
        sys.exit(1)
    if eleccion == "2":
        try:
            user_id, headers, token = auth_quick_connect(server)
            return user_id, headers, token
        except Exception as e:
            return _login_interactive(server, str(e))
    if eleccion == "1":
        default_user = get_default_username()
        usuario = input(f"  Usuario [{default_user or 'usuario'}]: ").strip() or default_user or ""
        if not usuario:
            usuario = input("  Usuario (obligatorio): ").strip()
        if not usuario:
            print("  Cancelado.")
            return _login_interactive(server, None)
        import getpass
        contraseña = getpass.getpass("  Contraseña: ")
        try:
            user_id, headers, token = auth(server, usuario, contraseña)
            return user_id, headers, token
        except Exception as e:
            return _login_interactive(server, str(e))
    print("  Opción no válida.")
    return _login_interactive(server, None)


def _ensure_local_dir() -> None:
    """Pide la ruta de descargas si no está en config y la guarda. Si ya está, la muestra."""
    current = get_local_dir()
    if not has_local_dir_in_config():
        print("  Indica la ruta donde se guardarán las descargas (ej: /ruta/Movies o C:\\Videos\\Movies).")
        ruta = input(f"  Ruta de descargas: ").strip()
        if ruta:
            try:
                ruta_abs = os.path.abspath(ruta)
                save_config(local_dir=ruta_abs)
                print(f"  Ruta guardada: {ruta_abs}")
            except Exception as e:
                print(f"  No se pudo guardar: {e}")
        else:
            print(f"  Se usará la ruta por defecto: {current}")
    else:
        print(f"  Ruta de descargas: {current}")


def _run_menu_config() -> None:
    """Menú para actualizar configuración (servidor, ruta, biblioteca por defecto, usuario)."""
    print()
    print("  --- Configuración ---")
    s = get_server()
    ld = get_local_dir()
    lib_id = get_default_library_id()
    user = get_default_username()
    n = input(f"  URL del servidor Jellyfin [{s or '(vacío)'}]: ").strip()
    if n:
        save_config(server=n.rstrip("/"))
        print("  Servidor guardado.")
    r = input(f"  Ruta de descargas [{ld}]: ").strip()
    if r:
        try:
            save_config(local_dir=os.path.abspath(r))
            print("  Ruta guardada.")
        except Exception as e:
            print(f"  Error: {e}")
    l = input(f"  ID de biblioteca por defecto (topParentId) [{lib_id or '(vacío)'}]: ").strip()
    if l:
        save_config(default_library_id=l)
        print("  Biblioteca por defecto guardada.")
    u = input(f"  Usuario por defecto (sugerido en login) [{user or '(vacío)'}]: ").strip()
    if u:
        save_config(default_username=u)
        print("  Usuario por defecto guardado.")
    print("  (Enter sin texto = mantener valor actual)")
    print("  Listo.")
    print()


def _run_menu() -> None:
    """Muestra menú interactivo y reemplaza sys.argv con la opción elegida."""
    print()
    print("  ═══════════════════════════════════════════")
    print("    Jellyfin Sync — Menú")
    print("  ═══════════════════════════════════════════")
    print()
    print("  1. Flujo completo      — Actualizar BD (todas) + Escanear + Descargar")
    print("  2. Actualizar BD       — Una biblioteca (por defecto: PELICULAS 2024)")
    print("  3. Actualizar BD (todas)— Todas las bibliotecas de películas")
    print("  4. Escanear carpeta    — Marcar en la BD lo que ya tienes en disco")
    print("  5. Ver estado de la BD — Pendientes, descargados, fallidos")
    print("  6. Sincronizar         — Descargar pendientes y reintentar fallidos")
    print("  7. Probar descarga     — Descargar solo 1 ítem (para verificar)")
    print("  8. Listar bibliotecas  — Ver Id y nombre de cada biblioteca")
    print("  a. Agregar por URL     — Pegar URL de Jellyfin para añadir/actualizar una biblioteca")
    print("  b. Actualizar por ID   — Actualizar la BD con los ítems de una biblioteca (películas o series)")
    print("  d. Descargar por ID    — Descargar solo pendientes/fallidos de una biblioteca")
    print("  9. Listar películas    — Ver películas del servidor (una biblioteca)")
    print("  c. Comparar            — Ver qué falta respecto a la carpeta local")
    print("  s. Cerrar sesión       — Borrar sesión guardada")
    print("  f. Configuración      — Cambiar servidor, ruta de descargas, etc.")
    print("  o. Organización       — Carpeta por biblioteca y por película (on/off)")
    print("  r. Limpiar BD         — Borrar ítems, bibliotecas y progreso (conserva cuenta web)")
    print("  w. Interfaz web      — Abrir interfaz en el navegador")
    print("  0. Salir")
    print()
    opcion = input("  Opción: ").strip().lower()
    menu_cmd = {
        "1": ["--full-sync"],
        "2": ["--refresh"],
        "3": ["--refresh", "--all-libraries"],
        "4": ["--scan-local"],
        "5": ["--status-db"],
        "6": ["--download-from-db"],
        "7": ["--download-from-db", "--limit", "1"],
        "8": ["--list-libraries"],
        "9": ["--list-only"],
        "a": None,
        "b": None,
        "d": None,
        "c": ["--compare-only"],
        "s": ["--logout"],
        "o": ["--organize"],
        "r": ["--reset-db"],
        "w": ["--serve"],
    }
    if opcion == "a":
        url = input("  URL de la biblioteca (ej: ...?topParentId=xxx&collectionType=movies): ").strip()
        if url:
            sys.argv[1:] = ["--add-library-url", url]
        else:
            print("  No se indicó URL.")
            sys.argv = [sys.argv[0]]
    elif opcion == "b":
        lib_id = input("  ID de la biblioteca (topParentId): ").strip()
        if lib_id:
            ct = input("  Tipo (movies / tvshows) [movies]: ").strip().lower() or "movies"
            if ct not in ("movies", "tvshows"):
                ct = "movies"
            sys.argv[1:] = ["--refresh", "--library-id", lib_id, "--collection-type", ct]
        else:
            print("  No se indicó ID. Usa opción 8 para ver los Id.")
            sys.argv = [sys.argv[0]]
    elif opcion == "d":
        lib_id = input("  ID de la biblioteca (solo descargar pendientes/fallidos de esa biblioteca): ").strip()
        if lib_id:
            sys.argv[1:] = ["--download-from-db", "--download-library-id", lib_id]
        else:
            print("  No se indicó ID. Usa opción 8 para ver los Id.")
            sys.argv = [sys.argv[0]]
    elif opcion == "f":
        _run_menu_config()
        sys.argv = [sys.argv[0]]
        return
    elif opcion in menu_cmd and menu_cmd[opcion] is not None:
        sys.argv[1:] = menu_cmd[opcion]
    elif opcion != "0":
        print("  Opción no válida.")
        sys.exit(0)
    else:
        sys.exit(0)


def main():
    # Asegurar que la BD existe desde el inicio (instalación)
    init_db()
    from_menu = len(sys.argv) == 1
    while True:
        if from_menu:
            # Antes del menú: comprobar sesión y pedir login si hace falta
            server = get_server()
            if not server:
                server = input("  URL del servidor Jellyfin (ej: http://ip:8096): ").strip().rstrip("/")
                if not server:
                    print("  Se requiere URL del servidor. Configura JELLYFIN_SERVER o .jellyfin_sync_config.json")
                    sys.exit(1)
            session = load_session(server)
            need_login = True
            if session:
                headers = _auth_headers(session["token"])
                if validate_session(server, session["user_id"], headers):
                    need_login = False
                else:
                    clear_session()
            if need_login:
                msg = "Sesión expirada o no válida." if session else None
                print("\n  Inicia sesión en Jellyfin para continuar.\n")
                user_id, headers, token = _login_interactive(server, msg)
                save_session(server, user_id, token)
                print("  Sesión guardada.\n")
            # Pedir ruta de descargas si no está configurada (o confirmar la actual)
            _ensure_local_dir()
            _run_menu()
            if len(sys.argv) == 1:
                return  # eligieron 0. Salir
        parser = argparse.ArgumentParser(
            description="Sincroniza películas de Jellyfin: lista en servidor, compara con local, descarga faltantes."
        )
        parser.add_argument(
            "--server",
            default=get_server(),
            help="URL base del servidor Jellyfin (o JELLYFIN_SERVER / config)",
        )
        parser.add_argument(
            "--library-id",
            default=get_default_library_id(),
            help="ID de una biblioteca (topParentId). Con --refresh actualiza solo esta biblioteca; con --download-from-db descarga solo sus pendientes/fallidos.",
        )
        parser.add_argument(
            "--collection-type",
            choices=["movies", "tvshows"],
            default="movies",
            help="Tipo de biblioteca: movies o tvshows. Usar con --refresh y --library-id para actualizar bibliotecas de series.",
        )
        parser.add_argument(
            "--all-libraries",
            action="store_true",
            help="Usar todas las bibliotecas de películas del servidor (no solo una). Solo con --refresh.",
        )
        parser.add_argument(
            "--list-libraries",
            action="store_true",
            help="Listar las bibliotecas del servidor (Id y nombre) y salir.",
        )
        parser.add_argument(
            "--add-library-url",
            metavar="URL",
            help="Agregar/actualizar una biblioteca desde una URL de Jellyfin (ej: .../web/#/movies.html?topParentId=xxx&collectionType=movies). Verifica la ruta y actualiza la BD.",
        )
        parser.add_argument(
            "--local-dir",
            default=get_local_dir(),
            help="Carpeta local de películas (o JELLYFIN_LOCAL_DIR / config)",
        )
        parser.add_argument(
            "--quick-connect",
            action="store_true",
            help="Usar Conexión rápida: se muestra un código que debes introducir en Jellyfin (Ajustes → Conexión rápida). No hace falta usuario ni contraseña.",
        )
        parser.add_argument(
            "--reauth",
            action="store_true",
            help="Forzar nueva autenticación (ignorar sesión guardada). Útil si el token expiró.",
        )
        parser.add_argument(
            "--logout",
            action="store_true",
            help="Borrar la sesión guardada y salir. La próxima vez tendrás que autenticarte de nuevo.",
        )
        parser.add_argument(
            "--username",
            default=os.environ.get("JELLYFIN_USER", get_default_username()),
            help="Usuario Jellyfin (o JELLYFIN_USER). No necesario con --quick-connect.",
        )
        parser.add_argument(
            "--password",
            default=os.environ.get("JELLYFIN_PASSWORD", ""),
            help="Contraseña (o JELLYFIN_PASSWORD). No poner en config. No necesario con --quick-connect.",
        )
        parser.add_argument(
            "--list-only",
            action="store_true",
            help="Solo listar ítems en el servidor y salir",
        )
        parser.add_argument(
            "--compare-only",
            action="store_true",
            help="Solo listar ítems remotos y comparar con local (no descargar)",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="Mostrar qué se descargaría sin escribir archivos",
        )
        parser.add_argument(
            "--refresh",
            action="store_true",
            help="Actualizar la lista en la BD desde Jellyfin (nuevos ítems quedan como pendientes). Luego sale.",
        )
        parser.add_argument(
            "--scan-local",
            action="store_true",
            help="Escanear la carpeta local y marcar en la BD como descargados los que ya existan. Luego sale.",
        )
        parser.add_argument(
            "--status-db",
            action="store_true",
            help="Mostrar estadísticas de la BD (pendientes, descargados, fallidos) y salir.",
        )
        parser.add_argument(
            "--download-from-db",
            action="store_true",
            help="Descargar solo ítems pendientes o fallidos según la BD (reintenta los fallidos).",
        )
        parser.add_argument(
            "--download-library-id",
            metavar="ID",
            default=None,
            help="Con --download-from-db: descargar solo ítems de esta biblioteca (ID = topParentId). Sin esto se descargan todas las bibliotecas.",
        )
        parser.add_argument(
            "--list-failed",
            action="store_true",
            help="Junto con --status-db, listar los ítems con estado 'fallido'.",
        )
        parser.add_argument(
            "--limit",
            type=int,
            default=0,
            metavar="N",
            help="Máximo de ítems a descargar (0 = sin límite). Ej: --limit 1 para probar una sola descarga.",
        )
        parser.add_argument(
            "--organize",
            action="store_true",
            help="Gestionar organización: carpeta por biblioteca y por película, o todo en una carpeta.",
        )
        parser.add_argument(
            "--reset-db",
            action="store_true",
            help="Vaciar la BD (ítems, bibliotecas, progreso de descargas). No borra la cuenta web.",
        )
        parser.add_argument(
            "--full-sync",
            action="store_true",
            help="Flujo completo: actualizar BD (todas las bibliotecas), escanear carpeta local y descargar pendientes/fallidos.",
        )
        parser.add_argument(
            "--serve",
            action="store_true",
            help="Iniciar la interfaz web (por defecto http://127.0.0.1:7950).",
        )
        args = parser.parse_args()

        if args.serve:
            try:
                import web_app
                web_app.main()
            except ImportError as e:
                print("Para usar la interfaz web instala Flask: pip install flask", file=sys.stderr)
                if from_menu:
                    sys.argv = [sys.argv[0]]
                    continue
                return
            if from_menu:
                sys.argv = [sys.argv[0]]
                continue
            return

        if args.logout:
            clear_session()
            print("Sesión borrada. La próxima vez tendrás que autenticarte (Conexión rápida o usuario/contraseña).")
            if from_menu:
                sys.argv = [sys.argv[0]]
                continue
            return

        server = (args.server or "").strip().rstrip("/")
        needs_server = not (args.logout or args.status_db or args.scan_local)
        if needs_server and not server:
            parser.error("Indica --server o configura JELLYFIN_SERVER o .jellyfin_sync_config.json (copia config.example.json).")
        local_dir = os.path.abspath(args.local_dir)

        # Comandos que no requieren autenticación
        if args.status_db:
            stats = get_db_stats()
            total = stats.pop("total", 0)
            print(f"Total en BD: {total}")
            for s in (STATUS_PENDING, STATUS_DOWNLOADED, STATUS_FAILED, STATUS_SKIPPED):
                if s in stats:
                    print(f"  {s}: {stats[s]}")
            if args.list_failed:
                failed = get_db_items_by_status(STATUS_FAILED)
                if failed:
                    print("\nFallidos (para reintentar usa --download-from-db):")
                    for it in failed:
                        err = (it.get("error_message") or "")[:60]
                        print(f"  - {it['Name']} ({it.get('ProductionYear')}) - {err}")
                else:
                    print("\nNo hay ítems fallidos.")
            if from_menu:
                sys.argv = [sys.argv[0]]
                continue
            return

        if args.scan_local:
            updated = scan_local_into_db(local_dir)
            print(f"Marcados como descargados en la BD: {updated} ítems.")
            if from_menu:
                sys.argv = [sys.argv[0]]
                continue
            return

        if args.organize:
            mode = _get_organize_mode()
            print("\n  Organización actual:", "Por biblioteca + carpeta por película" if mode == ORGANIZE_LIBRARY_AND_FOLDER else "Todo en una carpeta (flat)")
            print("  1. Por biblioteca + carpeta por película  (recomendado: metadatos en cada carpeta)")
            print("  2. Todo en una carpeta")
            print("  Enter = no cambiar")
            opt = input("  Opción: ").strip()
            if opt == "1":
                _set_organize_mode(ORGANIZE_LIBRARY_AND_FOLDER)
                print("  Guardado: carpeta por biblioteca y por película.")
            elif opt == "2":
                _set_organize_mode(ORGANIZE_FLAT)
                print("  Guardado: todo en una carpeta.")
            print()
            if from_menu:
                sys.argv = [sys.argv[0]]
                continue
            return

        if args.reset_db:
            n = get_db_stats().get("total", 0)
            msg = "  ¿Borrar ítems, bibliotecas y progreso de descargas"
            if n > 0:
                msg += f" ({n} ítems)"
            msg += "? La cuenta web se conserva. (s/N): "
            confirm = input(msg).strip().lower()
            if confirm in ("s", "si", "y", "yes"):
                deleted = reset_db()
                print(f"  BD limpiada (ítems, bibliotecas, download_progress). Se borraron {deleted} ítems. La cuenta de la interfaz web se mantiene.")
            else:
                print("  No se hizo ningún cambio.")
            print()
            if from_menu:
                sys.argv = [sys.argv[0]]
                continue
            return

        # Intentar usar sesión guardada (salvo --reauth)
        if not args.reauth:
            session = load_session(server)
            if session:
                user_id = session["user_id"]
                token = session["token"]
                headers = _auth_headers(token)
                if validate_session(server, user_id, headers):
                    print("Conectando a Jellyfin... (sesión guardada)")
                else:
                    session = None
                    clear_session()
            else:
                session = None
        else:
            session = None

        if session is None:
            if not args.quick_connect and not args.username:
                parser.error("Indica --username y --password, o usa --quick-connect para Conexión rápida.")
            print("Conectando a Jellyfin...")
            try:
                if args.quick_connect:
                    user_id, headers, token = auth_quick_connect(server)
                else:
                    user_id, headers, token = auth(server, args.username, args.password)
            except Exception as e:
                user_id, headers, token = _login_interactive(server, str(e))
                save_session(server, user_id, token)
                print("Autenticado correctamente. Sesión guardada para la próxima vez.")
            else:
                save_session(server, user_id, token)
                print("Autenticado correctamente. Sesión guardada para la próxima vez.")
        else:
            print("Autenticado correctamente.")

        if args.list_libraries:
            libs = get_libraries(server, user_id, headers)
            print("\n  Bibliotecas en el servidor:")
            for v in libs:
                vid = v.get("Id") or ""
                name = v.get("Name") or "?"
                ctype = v.get("CollectionType") or "?"
                print(f"    {name}")
                print(f"      Id: {vid}  Tipo: {ctype}")
            print()
            if from_menu:
                sys.argv = [sys.argv[0]]
                continue
            return

        if getattr(args, "add_library_url", None):
            url = (args.add_library_url or "").strip()
            if not url:
                print("  Indica la URL: --add-library-url 'http://...'", file=sys.stderr)
                if from_menu:
                    sys.argv = [sys.argv[0]]
                    continue
                return
            parsed = parse_jellyfin_library_url(url)
            if not parsed:
                print("  URL no válida. Debe contener topParentId (ej: ...?topParentId=xxx&collectionType=movies).", file=sys.stderr)
                if from_menu:
                    sys.argv = [sys.argv[0]]
                    continue
                return
            library_id = parsed["library_id"]
            collection_type = parsed.get("collection_type") or "movies"
            lib = get_library_by_id(server, user_id, headers, library_id)
            if not lib:
                print("  Biblioteca no encontrada en el servidor (ID no válido o sin acceso).", file=sys.stderr)
                if from_menu:
                    sys.argv = [sys.argv[0]]
                    continue
                return
            lib_name = lib.get("Name") or library_id
            try:
                remote = fetch_items_for_library(
                    server, user_id, headers, library_id, collection_type=collection_type
                )
                refresh_db_from_jellyfin(remote)
                print(f"  Biblioteca \"{lib_name}\" agregada/actualizada. Ítems en BD: {len(remote)}.")
            except Exception as e:
                print(f"  Error: {e}", file=sys.stderr)
            print()
            if from_menu:
                sys.argv = [sys.argv[0]]
                continue
            return

        if args.full_sync:
            print("Flujo completo: actualizar BD (todas) → escanear carpeta → descargar pendientes/fallidos.")
            try:
                remote_items = fetch_all_items_from_all_movie_libraries(
                    server, user_id, headers
                )
            except Exception as e:
                print("Error al listar ítems:", e, file=sys.stderr)
                if from_menu:
                    sys.argv = [sys.argv[0]]
                    continue
                return
            print(f"Total en servidor: {len(remote_items)} películas.")
            nuevos, total = refresh_db_from_jellyfin(remote_items)
            print(f"BD actualizada. Nuevos: {nuevos}, total en BD: {total}")
            updated = scan_local_into_db(local_dir)
            print(f"Marcados como descargados en la BD: {updated} ítems.")
            to_download = get_db_items_by_status(STATUS_PENDING, STATUS_FAILED)
            if not to_download:
                print("No hay ítems pendientes ni fallidos para descargar.")
            else:
                print(f"Descargando {len(to_download)} ítems...")
                Path(local_dir).mkdir(parents=True, exist_ok=True)
                for i, it in enumerate(to_download, 1):
                    jf_id = it["Id"]
                    name = it["Name"] or "?"
                    year = it.get("ProductionYear")
                    print(f"[{i}/{len(to_download)}] {name} ({year})")
                    try:
                        path = download_file(
                            server, jf_id, name, year, headers, local_dir,
                            dry_run=False,
                            library_name=it.get("library_name"),
                            user_id=user_id,
                            item_type=it.get("Type"),
                        )
                        if path:
                            set_item_downloaded(jf_id, path)
                            print(f"  Guardado: {path}")
                    except Exception as e:
                        set_item_failed(jf_id, str(e))
                        print(f"  Error: {e}", file=sys.stderr)
            print("Flujo completo terminado.")
            if from_menu:
                sys.argv = [sys.argv[0]]
                continue
            return

        if args.refresh:
            if args.all_libraries:
                print("Obteniendo ítems de todas las bibliotecas de películas...")
                try:
                    remote_items = fetch_all_items_from_all_movie_libraries(
                        server, user_id, headers
                    )
                except Exception as e:
                    print("Error al listar ítems:", e, file=sys.stderr)
                    if from_menu:
                        sys.argv = [sys.argv[0]]
                        continue
                    return
            else:
                lib = get_library_by_id(server, user_id, headers, args.library_id)
                if not lib:
                    print(f"Biblioteca no encontrada: {args.library_id}. Usa --list-libraries para ver los Id.", file=sys.stderr)
                    if from_menu:
                        sys.argv = [sys.argv[0]]
                        continue
                    return
                lib_name = lib.get("Name") or args.library_id
                print(f"Obteniendo ítems de la biblioteca: {lib_name} ({args.collection_type})...")
                try:
                    remote_items = fetch_items_for_library(
                        server, user_id, headers,
                        args.library_id,
                        collection_type=args.collection_type,
                    )
                except Exception as e:
                    print("Error al listar ítems:", e, file=sys.stderr)
                    if from_menu:
                        sys.argv = [sys.argv[0]]
                        continue
                    return
            tipo = "series" if args.collection_type == "tvshows" else "películas"
            print(f"Total en servidor: {len(remote_items)} {tipo}.")
            nuevos, total = refresh_db_from_jellyfin(remote_items)
            print(f"BD actualizada. Nuevos: {nuevos}, total en BD: {total}")
            if from_menu:
                sys.argv = [sys.argv[0]]
                continue
            return

        if args.download_from_db:
            if getattr(args, "download_library_id", None):
                to_download = get_db_items(
                    library_id=args.download_library_id,
                    statuses=[STATUS_PENDING, STATUS_FAILED],
                    limit=args.limit or 999999,
                )
                if args.limit and args.limit > 0:
                    to_download = to_download[: args.limit]
            else:
                to_download = get_db_items_by_status(STATUS_PENDING, STATUS_FAILED)
                if args.limit and args.limit > 0:
                    to_download = to_download[: args.limit]
            if args.limit and args.limit > 0:
                print(f"(Límite: descargando solo {len(to_download)} ítem(s).)")
            if not to_download:
                print("No hay ítems pendientes ni fallidos en la BD. Usa --refresh y luego --scan-local si aplica.")
                if from_menu:
                    sys.argv = [sys.argv[0]]
                    continue
                return
            print(f"Descargando {len(to_download)} ítems (pendientes + fallidos)...")
            if args.dry_run:
                for it in to_download:
                    print(f"  [DRY-RUN] {it['Name']} ({it.get('ProductionYear')})")
                if from_menu:
                    sys.argv = [sys.argv[0]]
                    continue
                return
            Path(local_dir).mkdir(parents=True, exist_ok=True)
            for i, it in enumerate(to_download, 1):
                jf_id = it["Id"]
                name = it["Name"] or "?"
                year = it.get("ProductionYear")
                print(f"[{i}/{len(to_download)}] {name} ({year})")
                try:
                    path = download_file(
                        server, jf_id, name, year, headers, local_dir,
                        dry_run=False,
                        library_name=it.get("library_name"),
                        user_id=user_id,
                        item_type=it.get("Type"),
                    )
                    if path:
                        set_item_downloaded(jf_id, path)
                        print(f"  Guardado: {path}")
                except Exception as e:
                    set_item_failed(jf_id, str(e))
                    print(f"  Error: {e}", file=sys.stderr)
            print("Hecho.")
            if from_menu:
                sys.argv = [sys.argv[0]]
                continue
            return

        if args.list_only:
            for i, item in enumerate(remote_items, 1):
                name = item.get("Name", "?")
                year = item.get("ProductionYear", "?")
                print(f"  {i}. {name} ({year})")
            if from_menu:
                sys.argv = [sys.argv[0]]
                continue
            return

        local_pairs = parse_local_movies(local_dir)
        remote_set = build_remote_set(remote_items)
        local_set = set(local_pairs)
        missing_set = remote_set - local_set

        missing_items = []
        for item in remote_items:
            name = (item.get("Name") or "").strip()
            year = item.get("ProductionYear")
            if isinstance(year, (int, float)):
                year = int(year)
            else:
                year = None
            key = (normalize_for_match(name), year)
            if key in missing_set:
                missing_items.append(item)

        print(f"Locales (archivos encontrados): {len(local_set)}")
        print(f"Faltantes en local: {len(missing_items)}")

        if args.compare_only:
            for item in missing_items:
                print(f"  - {item.get('Name')} ({item.get('ProductionYear', '?')})")
            if from_menu:
                sys.argv = [sys.argv[0]]
                continue
            return

        if not missing_items:
            print("Nada que descargar.")
            if from_menu:
                sys.argv = [sys.argv[0]]
                continue
            return

        if args.dry_run:
            print("Modo dry-run: no se escriben archivos.")
        else:
            Path(local_dir).mkdir(parents=True, exist_ok=True)

        for i, item in enumerate(missing_items, 1):
            name = item.get("Name", "?")
            year = item.get("ProductionYear")
            item_id = item.get("Id")
            if not item_id:
                continue
            print(f"[{i}/{len(missing_items)}] {name} ({year})")
            try:
                path = download_file(
                    server,
                    item_id,
                    name,
                    year,
                    headers,
                    local_dir,
                    dry_run=args.dry_run,
                    library_name=item.get("_libraryName"),
                    user_id=user_id,
                    item_type=item.get("Type"),
                )
                if path and not args.dry_run:
                    print(f"  Guardado: {path}")
            except Exception as e:
                print(f"  Error: {e}", file=sys.stderr)

        print("Hecho.")
        if from_menu:
            sys.argv = [sys.argv[0]]
            continue
        return


if __name__ == "__main__":
    main()

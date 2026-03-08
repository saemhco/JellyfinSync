"""
Configuración centralizada. Sin datos sensibles en código.
Origen (prioridad): 1) Variables de entorno, 2) Archivo de config, 3) Valores por defecto no sensibles.
"""
import json
import os
from pathlib import Path

# Rutas derivadas del directorio del script (no sensibles)
_SCRIPT_DIR = Path(__file__).resolve().parent
CONFIG_FILE = _SCRIPT_DIR / ".jellyfin_sync_config.json"
SESSION_FILE = _SCRIPT_DIR / ".jellyfin_session.json"
DB_PATH = _SCRIPT_DIR / "jellyfin_sync.db"

# Constantes de aplicación (no sensibles)
DEVICE_ID = "jellyfin-sync-script"
CLIENT = "JellyfinSync"
VERSION = "1.0.0"

# Modos de organización y estados (no sensibles)
ORGANIZE_LIBRARY_AND_FOLDER = "library_and_folder"
ORGANIZE_FLAT = "flat"
STATUS_PENDING = "pending"
STATUS_DOWNLOADED = "downloaded"
STATUS_FAILED = "failed"
STATUS_SKIPPED = "skipped"

# Web (por defecto solo localhost; puerto 7950 para evitar conflictos)
DEFAULT_WEB_HOST = "127.0.0.1"
DEFAULT_WEB_PORT = 7950


def _load_config_file() -> dict:
    """Carga el archivo de configuración si existe. No debe contener contraseñas."""
    if not CONFIG_FILE.is_file():
        return {}
    try:
        with open(CONFIG_FILE, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}


def has_local_dir_in_config() -> bool:
    """True si en el archivo de config hay una ruta de descargas definida."""
    return bool(_load_config_file().get("local_dir"))


def _get(key: str, env_var: str | None, default: str = "") -> str:
    """Valor: primero env, luego config file, luego default."""
    if env_var and os.environ.get(env_var):
        return os.environ.get(env_var, "").strip()
    cfg = _load_config_file()
    val = cfg.get(key)
    if val is not None:
        return str(val).strip()
    return default


def get_server() -> str:
    """URL base del servidor Jellyfin. Configurar en archivo o JELLYFIN_SERVER."""
    return _get("server", "JELLYFIN_SERVER", "").rstrip("/")


def get_local_dir() -> str:
    """Carpeta local de películas. Por defecto: directorio padre / Movies."""
    if os.environ.get("JELLYFIN_LOCAL_DIR"):
        return os.path.abspath(os.environ.get("JELLYFIN_LOCAL_DIR", ""))
    cfg = _load_config_file()
    if cfg.get("local_dir"):
        return os.path.abspath(str(cfg["local_dir"]))
    return str(_SCRIPT_DIR.parent / "Movies")


def get_default_library_id() -> str:
    """ID de biblioteca por defecto (topParentId). Configurar en archivo o JELLYFIN_LIBRARY_ID."""
    return _get("default_library_id", "JELLYFIN_LIBRARY_ID", "")


def get_default_username() -> str:
    """Usuario Jellyfin por defecto (solo para sugerencia en menú). Configurar en archivo o JELLYFIN_USER."""
    return _get("default_username", "JELLYFIN_USER", "")


def get_web_host() -> str:
    """Host de la interfaz web."""
    return os.environ.get("JELLYFIN_SYNC_WEB_HOST", DEFAULT_WEB_HOST).strip()


def get_web_port() -> int:
    """Puerto de la interfaz web."""
    try:
        return int(os.environ.get("JELLYFIN_SYNC_WEB_PORT", str(DEFAULT_WEB_PORT)))
    except ValueError:
        return DEFAULT_WEB_PORT


def save_config(
    server: str | None = None,
    local_dir: str | None = None,
    default_library_id: str | None = None,
    default_username: str | None = None,
) -> None:
    """
    Guarda en el archivo de config los valores indicados (solo los no None).
    No guarda contraseñas. Las variables de entorno tienen prioridad al leer.
    """
    data = _load_config_file()
    if server is not None:
        data["server"] = str(server).strip().rstrip("/")
    if local_dir is not None:
        data["local_dir"] = os.path.abspath(str(local_dir))
    if default_library_id is not None:
        data["default_library_id"] = str(default_library_id).strip()
    if default_username is not None:
        data["default_username"] = str(default_username).strip()
    CONFIG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)

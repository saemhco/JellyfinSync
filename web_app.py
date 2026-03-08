"""
Interfaz web para Jellyfin Sync. Usa la sesión guardada por el script CLI.
Ejecutar: python web_app.py  o  python jellyfin_sync.py --serve
Configuración: variables de entorno o .jellyfin_sync_config.json (ver config.example.json).
"""
import sys
import threading
import time
from pathlib import Path

_SCRIPT_DIR = Path(__file__).resolve().parent
if str(_SCRIPT_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_DIR))

import jellyfin_sync as sync
from config import get_server, get_local_dir, get_web_host, get_web_port, save_config, has_local_dir_in_config

try:
    from flask import Flask, abort, jsonify, request, send_from_directory, session
except ImportError:
    print("Instala Flask: pip install flask", file=sys.stderr)
    sys.exit(1)

app = Flask(__name__, static_folder="web_static", static_url_path="/static")
app.config["JSON_AS_ASCII"] = False
# Clave para sesiones (estable por instalación)
import hashlib
_secret = hashlib.sha256(str(_SCRIPT_DIR).encode()).hexdigest()[:32]
app.config["SECRET_KEY"] = _secret

# Crear la BD al arrancar si no existe (instalación inicial)
try:
    sync.init_db()
except Exception:
    pass


def _require_web_login():
    """Devuelve True si hay sesión web, False si no (y el caller debe devolver 401)."""
    return bool(session.get("user_id"))

_ctx = {"server": None, "user_id": None, "headers": None, "local_dir": None}
# Quick Connect pendiente: server_url -> {"secret": str}
_pending_quick_connect = {}


def _ensure_session():
    """Carga y valida la sesión. Devuelve (data_dict, None) o (None, error_msg)."""
    server = get_server()
    local_dir = get_local_dir()
    session = sync.load_session(server)
    if not session:
        return None, "No hay sesión guardada."
    headers = sync._auth_headers(session["token"])
    if not sync.validate_session(server, session["user_id"], headers):
        return None, "Sesión expirada o no válida."
    return {
        "server": server,
        "user_id": session["user_id"],
        "headers": headers,
        "local_dir": local_dir,
    }, None


def _get_session():
    """Obtiene sesión válida; si no hay, devuelve (None, error_msg)."""
    if _ctx["headers"] is not None:
        return {"server": _ctx["server"], "user_id": _ctx["user_id"], "headers": _ctx["headers"], "local_dir": _ctx["local_dir"]}, None
    data, err = _ensure_session()
    if data is None:
        return None, err or "No hay sesión. Ejecuta el script por terminal y haz login (opción 1 o 2)."
    _ctx["server"] = data["server"]
    _ctx["user_id"] = data["user_id"]
    _ctx["headers"] = data["headers"]
    _ctx["local_dir"] = data["local_dir"]
    return data, None


def _send_index():
    """Sirve index.html desde web_static (ruta absoluta para que F5 funcione)."""
    static_dir = _SCRIPT_DIR / "web_static"
    return send_from_directory(str(static_dir), "index.html")


@app.route("/")
def index():
    return _send_index()


@app.route("/resumen")
@app.route("/descargas")
@app.route("/carpetas")
@app.route("/peliculas")
@app.route("/instalar")
def index_routes():
    """Vistas persistentes: todas sirven index.html para que F5 mantenga la pestaña."""
    return _send_index()


# ---------- Auth web (usuario único en BD) ----------

@app.route("/api/auth/status")
def api_auth_status():
    """Público. Devuelve si existe cuenta y si el usuario está logueado."""
    has_user = sync.web_user_exists()
    logged_in = bool(session.get("user_id"))
    return jsonify({"hasUser": has_user, "loggedIn": logged_in})


@app.route("/api/auth/register", methods=["POST"])
def api_auth_register():
    """Crea la única cuenta (solo si aún no hay ninguna)."""
    if sync.web_user_exists():
        return jsonify({"error": "Ya existe una cuenta. Usa Iniciar sesión."}), 400
    data = request.get_json() or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    if not username or not password:
        return jsonify({"error": "Usuario y contraseña obligatorios."}), 400
    if not sync.web_user_create(username, password):
        return jsonify({"error": "Ya existe una cuenta."}), 400
    session["user_id"] = username
    session.permanent = True
    return jsonify({"ok": True})


@app.route("/api/auth/login", methods=["POST"])
def api_auth_login():
    """Inicia sesión en la web."""
    data = request.get_json() or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    if not username or not password:
        return jsonify({"error": "Usuario y contraseña obligatorios."}), 400
    if not sync.web_user_verify(username, password):
        return jsonify({"error": "Usuario o contraseña incorrectos."}), 401
    session["user_id"] = username
    session.permanent = True
    return jsonify({"ok": True})


@app.route("/api/auth/logout", methods=["POST"])
def api_auth_logout():
    """Cierra la sesión web."""
    session.pop("user_id", None)
    return jsonify({"ok": True})


@app.before_request
def _require_web_login_for_api():
    """Exige sesión web en todas las rutas /api/ excepto /api/auth/."""
    if not request.path.startswith("/api/"):
        return
    if request.path.startswith("/api/auth/"):
        return
    if session.get("user_id"):
        return
    return jsonify({"error": "Inicia sesión."}), 401


@app.route("/api/session")
def api_session():
    sess, err = _get_session()
    if sess:
        return jsonify({"ok": True, "server": sess["server"]})
    return jsonify({"ok": False, "error": err}), 401


# ---------- Instalación / configuración inicial ----------

@app.route("/api/setup/status")
def api_setup_status():
    """Estado para el asistente: tiene servidor configurado, tiene sesión Jellyfin válida, tiene ruta."""
    server = get_server()
    local_dir = get_local_dir()
    has_server = bool(server)
    has_jellyfin_session = False
    if has_server:
        sess = sync.load_session(server)
        if sess:
            headers = sync._auth_headers(sess["token"])
            has_jellyfin_session = sync.validate_session(server, sess["user_id"], headers)
    has_local_dir = has_local_dir_in_config()
    return jsonify({
        "hasServer": has_server,
        "hasSession": has_jellyfin_session,
        "hasLocalDir": has_local_dir,
        "server": server or "",
        "localDir": local_dir,
    })


@app.route("/api/setup/config", methods=["POST"])
def api_setup_config():
    """Guarda servidor y/o ruta de descargas (sin contraseñas)."""
    data = request.get_json() or {}
    server = (data.get("server") or "").strip().rstrip("/")
    local_dir = (data.get("local_dir") or data.get("localDir") or "").strip()
    if not server and not local_dir:
        return jsonify({"error": "Indica al menos servidor o ruta de descargas."}), 400
    updates = {}
    if server:
        updates["server"] = server
    if local_dir:
        updates["local_dir"] = local_dir
    if not updates:
        return jsonify({"ok": True})
    try:
        save_config(**updates)
    except Exception as e:
        return jsonify({"error": str(e)}), 500
    return jsonify({"ok": True})


@app.route("/api/setup/verify-server")
def api_setup_verify_server():
    """Comprueba si la URL indicada es un servidor Jellyfin válido."""
    server = (request.args.get("server") or "").strip().rstrip("/")
    if not server:
        return jsonify({"ok": False, "error": "Indica la URL del servidor."}), 400
    ok, msg = sync.verify_jellyfin_server(server)
    if ok:
        return jsonify({"ok": True})
    return jsonify({"ok": False, "error": msg}), 400


@app.route("/api/setup/login", methods=["POST"])
def api_setup_login():
    """Login con usuario y contraseña. Requiere servidor ya configurado."""
    server = get_server()
    if not server:
        return jsonify({"error": "Configura primero el servidor (paso 1)."}), 400
    data = request.get_json() or {}
    username = (data.get("username") or "").strip()
    password = data.get("password") or ""
    if not username:
        return jsonify({"error": "Usuario obligatorio."}), 400
    try:
        user_id, headers, token = sync.auth(server, username, password)
        sync.save_session(server, user_id, token)
        return jsonify({"ok": True, "server": server})
    except Exception as e:
        return jsonify({"error": str(e)}), 401


@app.route("/api/setup/quick-connect/start", methods=["POST"])
def api_setup_quick_connect_start():
    """Inicia Quick Connect; devuelve el código para que el usuario lo introduzca en Jellyfin."""
    data = request.get_json() or {}
    server = (data.get("server") or get_server() or "").strip().rstrip("/")
    if not server:
        return jsonify({"error": "Configura primero el servidor (paso 1)."}), 400
    try:
        result = sync.quick_connect_initiate(server)
        _pending_quick_connect[server] = {"secret": result["secret"]}
        return jsonify({"code": result["code"]})
    except Exception as e:
        return jsonify({"error": str(e)}), 400


@app.route("/api/setup/quick-connect/poll")
def api_setup_quick_connect_poll():
    """Comprueba si el usuario ya autorizó el código. Si sí, guarda sesión y devuelve done: true."""
    server = (request.args.get("server") or get_server() or "").strip().rstrip("/")
    if not server:
        return jsonify({"error": "Falta servidor."}), 400
    pending = _pending_quick_connect.get(server)
    if not pending:
        return jsonify({"error": "Sesión Quick Connect no iniciada. Pulsa de nuevo 'Conexión rápida'."}), 400
    secret = pending.get("secret")
    if not secret:
        return jsonify({"error": "Secret no encontrado."}), 400
    try:
        if not sync.quick_connect_poll(server, secret):
            return jsonify({"done": False})
        user_id, headers, token = sync.quick_connect_authenticate(server, secret)
        sync.save_session(server, user_id, token)
        del _pending_quick_connect[server]
        return jsonify({"done": True, "server": server})
    except Exception as e:
        if server in _pending_quick_connect:
            del _pending_quick_connect[server]
        return jsonify({"error": str(e)}), 400


@app.route("/api/setup/clear-data", methods=["POST"])
def api_setup_clear_data():
    """Borra sesión y opcionalmente la BD (para pruebas o reinstalar)."""
    data = request.get_json() or {}
    clear_session = data.get("clearSession", True)
    clear_db = data.get("clearDb", False)
    if clear_session:
        sync.clear_session()
        _ctx["server"] = None
        _ctx["user_id"] = None
        _ctx["headers"] = None
        _ctx["local_dir"] = None
        _pending_quick_connect.clear()
    if clear_db:
        try:
            sync.reset_db()
        except Exception:
            pass
    return jsonify({"ok": True})


@app.route("/api/stats")
def api_stats():
    _, err = _get_session()
    if err:
        return jsonify({"error": err}), 401
    stats = sync.get_db_stats()
    return jsonify(stats)


@app.route("/api/libraries")
def api_libraries():
    sess, err = _get_session()
    if err:
        return jsonify({"error": err}), 401
    try:
        libs = sync.get_libraries(sess["server"], sess["user_id"], sess["headers"])
        out = [{"id": l.get("Id"), "name": l.get("Name"), "collectionType": l.get("CollectionType")} for l in libs]
        return jsonify(out)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/libraries/<library_id>/items-remote")
def api_library_items_remote(library_id):
    """Devuelve ítems de una biblioteca desde Jellyfin (no desde la BD)."""
    sess, err = _get_session()
    if err:
        return jsonify({"error": err}), 401
    if not (library_id and library_id.strip()):
        return jsonify({"error": "Falta el ID de la biblioteca."}), 400
    library_id = library_id.strip()
    collection_type = request.args.get("collectionType") or "movies"
    try:
        items = sync.fetch_items_for_library(
            sess["server"], sess["user_id"], sess["headers"],
            library_id, collection_type=collection_type,
        )
        # Actualizar la BD con estos ítems (sin iniciar descargas); así aparecen en Descargas y se puede descargar desde esta vista
        if items:
            sync.refresh_db_from_jellyfin(items)
        # Enriquecer con estado de la BD
        for it in items:
            row = sync.get_db_item_by_id(it.get("Id"))
            if row:
                it["status"] = row.get("status")
                it["library_name"] = row.get("library_name")
            else:
                it["status"] = sync.STATUS_PENDING
                it["library_name"] = it.get("_libraryName")
        return jsonify(items)
    except ValueError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/items/<item_id>/seasons")
def api_item_seasons(item_id):
    """
    Devuelve las temporadas de una serie (Jellyfin). No requiere library_id.
    """
    sess, err = _get_session()
    if err:
        return jsonify({"error": err}), 401
    if not (item_id and item_id.strip()):
        return jsonify({"error": "Falta el ID de la serie."}), 400
    item_id = item_id.strip()
    try:
        seasons = sync.fetch_seasons_for_series(
            sess["server"], sess["user_id"], sess["headers"], item_id
        )
        return jsonify(seasons)
    except ValueError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/items/<item_id>/episodes")
def api_item_episodes(item_id):
    """
    Devuelve episodios: si item_id es una serie, todos los episodios; si es una
    temporada, solo los de esa temporada. Requiere library_id para asociar a la
    biblioteca y poder descargarlos. Los episodios se sincronizan a la BD.
    Query: library_id (obligatorio), library_name (opcional), parent_type=series|season (opcional, por defecto series).
    """
    sess, err = _get_session()
    if err:
        return jsonify({"error": err}), 401
    if not (item_id and item_id.strip()):
        return jsonify({"error": "Falta el ID (serie o temporada)."}), 400
    item_id = item_id.strip()
    library_id = (request.args.get("library_id") or "").strip()
    library_name = (request.args.get("library_name") or "").strip()
    parent_type = (request.args.get("parent_type") or "series").strip().lower()
    if not library_id:
        return jsonify({"error": "Falta library_id (biblioteca actual)."}), 400
    try:
        lib = sync.get_library_by_id(
            sess["server"], sess["user_id"], sess["headers"], library_id
        )
        if lib:
            library_name = library_name or lib.get("Name") or library_id
        if parent_type == "season":
            episodes = sync.fetch_episodes_for_season(
                sess["server"], sess["user_id"], sess["headers"],
                item_id, library_id=library_id, library_name=library_name or None,
            )
        else:
            episodes = sync.fetch_episodes_for_series(
                sess["server"], sess["user_id"], sess["headers"],
                item_id, library_id=library_id, library_name=library_name or None,
            )
        if episodes:
            sync.refresh_db_from_jellyfin(episodes)
        for it in episodes:
            row = sync.get_db_item_by_id(it.get("Id"))
            if row:
                it["status"] = row.get("status")
                it["library_name"] = row.get("library_name")
            else:
                it["status"] = sync.STATUS_PENDING
                it["library_name"] = it.get("_libraryName")
        return jsonify(episodes)
    except ValueError as e:
        return jsonify({"error": str(e)}), 404
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _run_download_all_series(series_id: str, library_id: str, library_name: str):
    """En segundo plano: obtiene todos los episodios de la serie, los registra en BD y encola cada uno para descarga."""
    if not _ctx.get("headers"):
        return
    try:
        episodes = sync.fetch_episodes_for_series(
            _ctx["server"], _ctx["user_id"], _ctx["headers"],
            series_id, library_id=library_id, library_name=library_name or None,
        )
        if not episodes:
            print("[Descarga serie] No se encontraron episodios.", flush=True)
            return
        sync.refresh_db_from_jellyfin(episodes)
        for ep in episodes:
            _run_download(ep.get("Id"))
            time.sleep(0.4)
    except Exception as e:
        print(f"[Descarga serie] Error: {e}", flush=True)


@app.route("/api/items/<item_id>/download-all", methods=["POST"])
def api_item_download_all(item_id):
    """
    Descargar toda una serie: resuelve temporadas y episodios, registra cada episodio
    en la BD y los encola para descarga (uno por uno). Requiere library_id en el body.
    Solo acepta POST (el botón de la web debe enviar POST con JSON body).
    """
    if request.method != "POST":
        return jsonify({"error": "Usa POST con body JSON { library_id: '...' } para encolar la descarga."}), 405
    sess, err = _get_session()
    if err:
        return jsonify({"error": err}), 401
    item_id = (item_id or "").strip()
    if not item_id:
        return jsonify({"error": "Falta el ID de la serie."}), 400
    data = request.get_json() or {}
    library_id = (data.get("library_id") or "").strip()
    library_name = (data.get("library_name") or "").strip()
    if not library_id:
        return jsonify({"error": "Falta library_id en el cuerpo."}), 400
    try:
        lib = sync.get_library_by_id(
            sess["server"], sess["user_id"], sess["headers"], library_id
        )
        if lib:
            library_name = library_name or lib.get("Name") or library_id
        threading.Thread(
            target=_run_download_all_series,
            args=(item_id, library_id, library_name),
            daemon=True,
        ).start()
        return jsonify({"ok": True, "message": "Descarga de toda la serie encolada. Los episodios se descargan en segundo plano."})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/libraries/from-url", methods=["GET", "POST"])
def api_libraries_from_url():
    """
    POST: Añade/actualiza una biblioteca desde una URL de Jellyfin.
    Body: {"url": "http://.../web/#/movies.html?topParentId=xxx&collectionType=movies"}
    GET: no permitido (respuesta 405).
    """
    if request.method == "GET":
        return jsonify({"error": "Usa POST con el cuerpo {\"url\": \"...\"} para agregar una biblioteca por URL."}), 405
    sess, err = _get_session()
    if err:
        return jsonify({"error": err}), 401
    data = request.get_json() or {}
    url = (data.get("url") or "").strip()
    if not url:
        return jsonify({"error": "Falta 'url' en el cuerpo"}), 400
    parsed = sync.parse_jellyfin_library_url(url)
    if not parsed:
        return jsonify({"error": "URL no válida. Debe contener topParentId (ej: ...?topParentId=xxx&collectionType=movies)"}), 400
    library_id = parsed["library_id"]
    collection_type = parsed.get("collection_type") or "movies"
    lib = sync.get_library_by_id(sess["server"], sess["user_id"], sess["headers"], library_id)
    if not lib:
        return jsonify({"error": "Biblioteca no encontrada en el servidor (ID no válido o sin acceso)"}), 404
    lib_name = lib.get("Name") or library_id
    try:
        remote = sync.fetch_items_for_library(
            sess["server"], sess["user_id"], sess["headers"],
            library_id, collection_type=collection_type,
        )
        sync.refresh_db_from_jellyfin(remote)
        return jsonify({"ok": True, "library_id": library_id, "library_name": lib_name, "items_count": len(remote)})
    except Exception as e:
        return jsonify({"error": str(e)}), 500


@app.route("/api/items")
def api_items():
    _, err = _get_session()
    if err:
        return jsonify({"error": err}), 401
    library_id = request.args.get("library_id")
    status = request.args.getlist("status")
    statuses = status if status else None
    limit = request.args.get("limit", type=int) or 2000
    try:
        items = sync.get_db_items(library_id=library_id, statuses=statuses, limit=limit)
        return jsonify(items)
    except Exception as e:
        return jsonify({"error": str(e)}), 500


def _run_refresh():
    sess = _ctx.get("headers") and _ctx or None
    if not sess or not _ctx.get("headers"):
        return
    try:
        remote = sync.fetch_all_items_from_all_movie_libraries(
            _ctx["server"], _ctx["user_id"], _ctx["headers"]
        )
        sync.refresh_db_from_jellyfin(remote)
    except Exception:
        pass


def _run_scan():
    if not _ctx.get("local_dir"):
        return
    try:
        sync.scan_local_into_db(_ctx["local_dir"])
    except Exception:
        pass


def _run_download(jellyfin_id: str):
    if not _ctx.get("headers"):
        return
    item = sync.get_db_item_by_id(jellyfin_id)
    if not item:
        print(f"[Descarga] No se encontró ítem en BD: {jellyfin_id}", flush=True)
        return
    if (item.get("Type") or "").strip().lower() == "series":
        sync.set_item_failed(item["Id"], "Las series no se pueden descargar directamente. Abre la serie y descarga episodios.")
        print(f"[Descarga] Omitido (serie): {item.get('Name')}", flush=True)
        return
    display_name = item.get("Name") or "?"
    if (item.get("Type") or "").strip().lower() == "episode":
        sn, ssn = item.get("series_name"), item.get("season_name")
        if not sn or sn == "Serie":
            # Obtener nombre real de la serie desde Jellyfin y actualizar BD
            try:
                real_sn, real_ssn = sync.get_episode_folder_path(
                    _ctx["server"], _ctx.get("user_id") or "", _ctx["headers"], item["Id"]
                )
                if real_sn and real_sn != "Serie":
                    sync.update_item_series_info(item["Id"], real_sn, real_ssn)
                    sn, ssn = real_sn, real_ssn
            except Exception:
                pass
        if sn or ssn:
            display_name = f"{sn or '?'} > {ssn or '?'} > {display_name}"
    sync.save_download_progress(
        jellyfin_id, "downloading",
        percent=0, bytes_done=0, bytes_total=0,
        item_name=display_name,
    )
    try:
        path = sync.download_file(
            _ctx["server"],
            item["Id"],
            item["Name"] or "?",
            item.get("ProductionYear"),
            _ctx["headers"],
            _ctx["local_dir"],
            dry_run=False,
            library_name=item.get("library_name"),
            progress_key=jellyfin_id,
            user_id=_ctx.get("user_id"),
            item_type=item.get("Type"),
            progress_display_name=display_name,
        )
        if path:
            sync.set_item_downloaded(item["Id"], path)
            sync.delete_download_progress(jellyfin_id)
            if jellyfin_id in sync.DOWNLOAD_PROGRESS:
                del sync.DOWNLOAD_PROGRESS[jellyfin_id]
            print(f"[Descarga] OK: {item.get('Name')} -> {path}", flush=True)
    except Exception as e:
        err_msg = str(e)
        print(f"[Descarga] Error para {item.get('Name', jellyfin_id)}: {err_msg}", flush=True)
        if jellyfin_id in sync.DOWNLOAD_PROGRESS:
            sync.DOWNLOAD_PROGRESS[jellyfin_id]["status"] = "error"
        sync.save_download_progress(
            jellyfin_id, "error",
            item_name=display_name,
        )
        sync.set_item_failed(item["Id"], err_msg)


def _run_full_sync():
    sess = _ctx.get("headers") and _ctx or None
    if not sess or not _ctx.get("local_dir"):
        return
    try:
        remote = sync.fetch_all_items_from_all_movie_libraries(
            _ctx["server"], _ctx["user_id"], _ctx["headers"]
        )
        sync.refresh_db_from_jellyfin(remote)
        sync.scan_local_into_db(_ctx["local_dir"])
        to_dl = sync.get_db_items_by_status(sync.STATUS_PENDING, sync.STATUS_FAILED)
        for it in to_dl:
            try:
                path = sync.download_file(
                    _ctx["server"], it["Id"], it["Name"] or "?", it.get("ProductionYear"),
                    _ctx["headers"], _ctx["local_dir"], dry_run=False,
                    library_name=it.get("library_name"),
                    user_id=_ctx.get("user_id"),
                    item_type=it.get("Type"),
                )
                if path:
                    sync.set_item_downloaded(it["Id"], path)
            except Exception as e:
                sync.set_item_failed(it["Id"], str(e))
    except Exception:
        pass


@app.route("/api/refresh", methods=["POST"])
def api_refresh():
    _, err = _get_session()
    if err:
        return jsonify({"error": err}), 401
    threading.Thread(target=_run_refresh, daemon=True).start()
    return jsonify({"status": "started"})


@app.route("/api/scan", methods=["POST"])
def api_scan():
    _, err = _get_session()
    if err:
        return jsonify({"error": err}), 401
    threading.Thread(target=_run_scan, daemon=True).start()
    return jsonify({"status": "started"})


@app.route("/api/download/<jellyfin_id>", methods=["POST"])
def api_download(jellyfin_id):
    _, err = _get_session()
    if err:
        return jsonify({"error": err}), 401
    threading.Thread(target=_run_download, args=(jellyfin_id,), daemon=True).start()
    return jsonify({"status": "started", "id": jellyfin_id})


def _download_control(jellyfin_id: str, action: str):
    """Pausa, reanuda o detiene una descarga. action: 'pause' | 'resume' | 'stop'."""
    entry = sync.DOWNLOAD_PROGRESS.get(jellyfin_id)
    from_db = sync.get_download_progress_all().get(jellyfin_id)
    if not entry and not from_db:
        return jsonify({"error": "No hay descarga en curso para este ítem."}), 404
    src = entry or from_db or {}
    name = src.get("name") or "?"
    percent = src.get("percent", 0)
    bytes_done = src.get("bytes_done", 0)
    bytes_total = src.get("bytes_total", 0)
    started_at = src.get("started_at")
    if action == "pause":
        if entry:
            entry["status"] = "paused"
        sync.save_download_progress(
            jellyfin_id, "paused",
            percent=percent, bytes_done=bytes_done, bytes_total=bytes_total,
            started_at=started_at, item_name=name,
        )
        return jsonify({"status": "paused", "id": jellyfin_id})
    if action == "resume":
        if entry:
            entry["status"] = "downloading"
        sync.save_download_progress(
            jellyfin_id, "downloading",
            percent=percent, bytes_done=bytes_done, bytes_total=bytes_total,
            started_at=started_at, item_name=name,
        )
        if not entry:
            threading.Thread(target=_run_download, args=(jellyfin_id,), daemon=True).start()
        return jsonify({"status": "downloading", "id": jellyfin_id})
    if action == "stop":
        if entry:
            entry["status"] = "stopped"
        sync.save_download_progress(
            jellyfin_id, "stopped",
            percent=percent, bytes_done=bytes_done, bytes_total=bytes_total,
            started_at=started_at, item_name=name,
        )
        return jsonify({"status": "stopped", "id": jellyfin_id})
    return jsonify({"error": "Acción no válida."}), 400


@app.route("/api/download/<jellyfin_id>/pause", methods=["POST"])
def api_download_pause(jellyfin_id):
    _, err = _get_session()
    if err:
        return jsonify({"error": err}), 401
    return _download_control(jellyfin_id, "pause")


@app.route("/api/download/<jellyfin_id>/resume", methods=["POST"])
def api_download_resume(jellyfin_id):
    _, err = _get_session()
    if err:
        return jsonify({"error": err}), 401
    return _download_control(jellyfin_id, "resume")


@app.route("/api/download/<jellyfin_id>/stop", methods=["POST"])
def api_download_stop(jellyfin_id):
    _, err = _get_session()
    if err:
        return jsonify({"error": err}), 401
    return _download_control(jellyfin_id, "stop")


@app.route("/api/download-progress")
def api_download_progress():
    """Devuelve el progreso persistente desde BD, fusionado con el estado en memoria (vivo)."""
    _, err = _get_session()
    if err:
        return jsonify({"error": err}), 401
    result = dict(sync.get_download_progress_all())
    for kid, data in sync.DOWNLOAD_PROGRESS.items():
        result[kid] = dict(data)
    return jsonify(result)


@app.route("/api/full-sync", methods=["POST"])
def api_full_sync():
    _, err = _get_session()
    if err:
        return jsonify({"error": err}), 401
    threading.Thread(target=_run_full_sync, daemon=True).start()
    return jsonify({"status": "started"})


@app.route("/<path:path>")
def serve_spa(path):
    """Catch-all: cualquier ruta que no sea /api/* devuelve la SPA (para F5 en /descargas, etc.)."""
    if path.startswith("api/"):
        abort(404)
    return _send_index()


def main():
    host = get_web_host()
    port = get_web_port()
    static = _SCRIPT_DIR / "web_static"
    if not static.exists():
        static.mkdir(parents=True)
    print(f"Interfaz web: http://{host}:{port}")
    app.run(host=host, port=port, threaded=True)


if __name__ == "__main__":
    main()

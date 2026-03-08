#!/bin/sh
# Si /app está vacío (volumen nuevo), copiar la app desde la imagen
if [ ! -f /app/jellyfin_sync.py ]; then
  echo "[jellyfin-sync] Inicializando volumen: copiando aplicación..."
  cp -a /app_src/. /app/
fi
exec "$@"

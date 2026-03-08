# Jellyfin Sync: sincronización Jellyfin → local (web + CLI)
FROM python:3.12-slim

WORKDIR /app_src
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .

# Copia de la app a /app (por si no se monta volumen); entrypoint vuelve a copiar si /app está vacío
WORKDIR /app
RUN cp -a /app_src/. /app
COPY docker-entrypoint.sh /docker-entrypoint.sh
RUN chmod +x /docker-entrypoint.sh

# Puerto por defecto de la interfaz web (evitar conflictos)
ENV JELLYFIN_SYNC_WEB_PORT=7950
ENV JELLYFIN_SYNC_WEB_HOST=0.0.0.0

EXPOSE 7950

ENTRYPOINT ["/docker-entrypoint.sh"]
# Por defecto arranca la interfaz web; para menú CLI: docker run ... python jellyfin_sync.py
CMD ["python", "web_app.py"]

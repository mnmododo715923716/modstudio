# Mod Studio web control program. Never runs Claude, Gradle or Minecraft.
# Base: python 3.14 on Alpine 3.24. The python:3.12-slim-bookworm base it replaces carried 20 vulnerable
# packages (79 CVEs, 9 high) in docker scout on 2026-11-04, none with a fix in Debian 12 (VERIFICATION §14).
# On Alpine the only findings left were in musl and sqlite, whose fixed builds (musl 1.2.6-r6, sqlite-libs
# >= 3.54) were in Alpine edge only: they are taken from there (same upstream ABI). pip, which vendors
# msgpack/urllib3 with open CVEs, is removed after installing the dependencies; nothing installs at runtime.
FROM python:3.14.10-alpine3.24@sha256:eb2c62658b8d51bff0acc408504b76521d02030de56a8a3c1e830083e89b89d2
ARG APP_UID=1000
ARG APP_GID=1000
ARG ALPINE_EDGE=https://dl-cdn.alpinelinux.org/alpine/edge/main
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 MODSTUDIO_DATA_DIR=/data
RUN apk upgrade --no-cache \
    && apk upgrade --no-cache --repository "${ALPINE_EDGE}" musl musl-utils sqlite-libs \
    && addgroup -g ${APP_GID} modstudio \
    && adduser -D -H -u ${APP_UID} -G modstudio -h /app -s /sbin/nologin modstudio
WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN pip install --no-cache-dir --disable-pip-version-check -r /app/requirements.txt \
    && python -m pip uninstall -y --disable-pip-version-check pip \
    && rm -rf /usr/local/lib/python3.14/ensurepip/_bundled /root/.cache \
    && python -c "import sqlite3, sys; v = tuple(map(int, sqlite3.sqlite_version.split('.'))); sys.exit(0 if v >= (3, 54) else 'sqlite ' + sqlite3.sqlite_version)"
COPY app.py /app/app.py
COPY modstudio/ /app/modstudio/
COPY msshared/ /app/msshared/
COPY static/ /app/static/
COPY profiles/ /app/profiles/
COPY config/ /app/config/
RUN mkdir -p /data /backups /db && chown ${APP_UID}:${APP_GID} /data /backups /db
USER modstudio
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --retries=3 CMD ["python", "-c", "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4).status == 200 else 1)"]
# Migrate (moves the database if its location changed), then the uvicorn workers.
CMD ["python", "-m", "modstudio.serve"]

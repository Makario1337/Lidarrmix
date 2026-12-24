# syntax=docker/dockerfile:1
# Lidarrmix: linuxserver/lidarr + extended services, everything baked in
# (no package downloads at container start).
ARG BASE_IMAGE=lscr.io/linuxserver/lidarr:latest
FROM ${BASE_IMAGE}

LABEL org.opencontainers.image.source="https://github.com/Makario1337/Lidarrmix" \
      org.opencontainers.image.description="Lidarr with Deezer download automation (Python rewrite of arr-scripts)"

ENV LIDARRMIX_BIN=/opt/lidarrmix/bin \
    PATH=/opt/lidarrmix/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# System tools: python, sqlite cli, flac/metaflac, ffmpeg, opusenc, node for the freyr fallback client
RUN apk add --no-cache python3 sqlite flac ffmpeg opus-tools nodejs npm \
 && apk add --no-cache -X https://dl-cdn.alpinelinux.org/alpine/edge/testing atomicparsley \
 && apk add --no-cache --virtual .freyr-build git \
 && npm install -g --omit=dev miraclx/freyr-js \
 && npm cache clean --force \
 && apk del .freyr-build

# Python dependencies (own layer, only rebuilt when pyproject.toml changes)
COPY pyproject.toml /tmp/lidarrmix/pyproject.toml
RUN apk add --no-cache --virtual .py-build gcc musl-dev python3-dev \
 && python3 -m venv /opt/lidarrmix \
 && python3 -c "import tomllib; p = tomllib.load(open('/tmp/lidarrmix/pyproject.toml', 'rb'))['project']; \
print('\n'.join(p['dependencies'] + p['optional-dependencies']['tools']))" > /tmp/lidarrmix/requirements.txt \
 && /opt/lidarrmix/bin/pip install --no-cache-dir -r /tmp/lidarrmix/requirements.txt \
 && apk del .py-build

# The lidarrmix package itself
COPY lidarrmix /tmp/lidarrmix/lidarrmix
RUN /opt/lidarrmix/bin/pip install --no-cache-dir --no-deps /tmp/lidarrmix \
 && rm -rf /tmp/lidarrmix

# Default configs (copied to /config on first start) and s6 services
COPY extended.conf beets-config.yaml beets-config-lidarr.yaml beets-genre-whitelist.txt deemix_config.json /defaults/lidarrmix/
COPY root/ /

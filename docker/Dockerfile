# syntax=docker/dockerfile:1
#
# gamdl with an HTTP API. Build from the repository root:
#   docker build -f docker/Dockerfile -t gamdl-api .
#
# Everything Docker-related lives under docker/ (plus one workflow file), so
# syncing this fork with upstream gamdl never conflicts.

ARG PYTHON_VERSION=3.13

# --- Build the gamdl wheel (Python + the Rust native extension) ------------
# The full (non-slim) image already has the C toolchain and git the native extension needs.
FROM python:${PYTHON_VERSION}-bookworm AS build

RUN pip install --no-cache-dir "uv>=0.9,<1"

WORKDIR /src
COPY pyproject.toml uv.lock README.md LICENSE ./
COPY native ./native
COPY src ./src

# Pinned dependencies from upstream's lock file, then the wheel itself.
# maturin (the build backend) downloads a Rust toolchain on its own when cargo is missing.
RUN uv export --frozen --no-dev --no-emit-project --no-hashes --extra widevine -o /dist/requirements.txt \
 && uv build --wheel --out-dir /dist

# --- Runtime -----------------------------------------------------------------
FROM python:${PYTHON_VERSION}-slim-bookworm

ARG UID=1000
ARG GID=1000
RUN groupadd -g ${GID} gamdl \
 && useradd -u ${UID} -g ${GID} -d /config -M -s /usr/sbin/nologin gamdl \
 && mkdir -p /config /downloads \
 && chown gamdl:gamdl /config /downloads

COPY --from=build /dist /tmp/dist
RUN pip install --no-cache-dir -r /tmp/dist/requirements.txt \
 && pip install --no-cache-dir --no-deps /tmp/dist/*.whl \
 && rm -rf /tmp/dist

COPY docker/api/gamdl_api /app/gamdl_api

ENV HOME=/config \
    GAMDL_CONFIG=/config/config.yml \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

WORKDIR /app
USER gamdl
VOLUME ["/config", "/downloads"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s \
  CMD python -c "import os,urllib.request; urllib.request.urlopen('http://127.0.0.1:%s/health' % os.environ.get('GAMDL_API_PORT', '8000'), timeout=4)" || exit 1

CMD ["python", "-m", "gamdl_api"]

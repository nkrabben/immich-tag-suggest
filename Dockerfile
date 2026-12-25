# Immich Tag Suggester image. Built and run on the Immich Docker host
# (docker compose up -d --build); see README.md.

# --- 1. Build the SvelteKit UI to static files ---------------------------------
FROM node:22-slim AS web
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci
COPY web/ ./
RUN npm run build

# --- 2. Python app ---------------------------------------------------------------
FROM python:3.12-slim-trixie

# tzdata: the scheduler reads TZ, and slim images don't ship zone files.
RUN apt-get update \
    && apt-get install --yes --no-install-recommends tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY --from=ghcr.io/astral-sh/uv:0.13.7 /uv /usr/local/bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1

WORKDIR /app
# Dependencies first, so code changes don't re-download them.
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project
COPY src/ src/
# Editable install on purpose: app.py finds the UI at <repo>/web/build,
# i.e. /app/web/build, relative to its own source file.
RUN uv sync --locked --no-dev
COPY --from=web /web/build web/build

# Run unprivileged. /data holds the SQLite state and session secret; a named
# volume mounted there inherits this ownership.
RUN useradd --uid 1000 --user-group --no-create-home tagger \
    && mkdir /data && chown tagger:tagger /data
USER tagger

# Dry run is on until it's switched off in Settings; DRY_RUN=true would lock it on.
ENV DATA_DIR=/data
VOLUME /data
EXPOSE 8080

# /api/session is open without auth, so it works as a liveness check.
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s --retries=3 \
    CMD ["/app/.venv/bin/python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/session', timeout=4)"]

CMD ["/app/.venv/bin/tagger"]

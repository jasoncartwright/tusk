# syntax=docker/dockerfile:1

# ---- build: install locked dependencies and collect static files ----------
FROM python:3.13-slim AS build

RUN pip install --no-cache-dir --root-user-action=ignore uv==0.11.32

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0 \
    UV_PROJECT_ENVIRONMENT=/app/.venv

WORKDIR /app

COPY pyproject.toml uv.lock ./
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --locked --no-dev --no-install-project

COPY manage.py ./
COPY config ./config
COPY tusk ./tusk

# Throwaway values: collectstatic needs settings to import, nothing more.
RUN SECRET_KEY=build-only FIELD_ENCRYPTION_KEY=build-only \
    /app/.venv/bin/python manage.py collectstatic --noinput --verbosity 0

# ---- runtime ---------------------------------------------------------------
FROM python:3.13-slim AS runtime

LABEL org.opencontainers.image.title="Tusk" \
      org.opencontainers.image.description="A self-hosted, single-user web client for PostgreSQL" \
      org.opencontainers.image.source="https://github.com/jasoncartwright/tusk" \
      org.opencontainers.image.licenses="MIT"

RUN groupadd --system --gid 10001 tusk \
    && useradd --system --uid 10001 --gid tusk --home-dir /app --no-create-home tusk \
    && mkdir /data && chown tusk:tusk /data

COPY --from=build --chown=root:root /app /app
COPY --chmod=755 docker/entrypoint.sh /usr/local/bin/tusk-entrypoint

ENV PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DJANGO_SETTINGS_MODULE=config.settings \
    TUSK_DATA_DIR=/data \
    PORT=8000

WORKDIR /app
USER tusk
VOLUME ["/data"]
EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\", \"8000\")}/healthz', timeout=4)"]

ENTRYPOINT ["tusk-entrypoint"]
CMD ["serve"]

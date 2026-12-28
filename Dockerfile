# Stage 1: Build minified Tailwind CSS without adding Node.js to the final image.
FROM node:22-slim@sha256:bb1bfa8eeb0ecbb463fc52f1b689d147b73f53cc57ab6cf0d22eb27504e27070 AS css-builder

WORKDIR /build

COPY package.json package-lock.json ./
RUN npm ci

COPY tailwind.config.js ./
COPY scripts/minify_css.mjs ./scripts/minify_css.mjs
COPY app/static/deadhook.css ./app/static/deadhook.css
COPY app/templates ./app/templates
COPY app/static/js ./app/static/js
COPY app/static/tailwind.src.css ./app/static/tailwind.src.css
RUN npm run build

# Stage 2: Run the DeadHook Python application as a non-root user.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016 AS runtime

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PORT=8000

WORKDIR /app

RUN groupadd --gid 10001 appgroup \
    && useradd --uid 10001 --gid appgroup --shell /usr/sbin/nologin --create-home appuser

COPY requirements.txt requirements.lock ./
RUN pip install --no-cache-dir --require-hashes -r requirements.lock

COPY pyproject.toml README.md alembic.ini ./
COPY alembic ./alembic
COPY app ./app
COPY --from=css-builder /build/app/static/tailwind.css ./app/static/tailwind.css
COPY --from=css-builder /build/app/static/deadhook.min.css ./app/static/deadhook.min.css

# Editable install keeps app/ in /app so Alembic finds /app/alembic.ini.
# Keep /app owned by root (world-readable) and grant appuser ownership only on runtime-writable dirs.
RUN pip install --no-cache-dir --no-deps --no-build-isolation -e . \
    && mkdir -p /app/archives /app/logs \
    && chown -R appuser:appgroup /app/archives /app/logs

USER appuser

EXPOSE 8000

# Dispatch to worker mode when PROCESS_MODE=worker, else serve HTTP on $PORT.
CMD ["sh", "-c", "mode=$(printf '%s' \"${PROCESS_MODE:-server}\" | tr '[:upper:]' '[:lower:]'); if [ \"$mode\" = \"worker\" ]; then exec deadhook worker; else exec uvicorn app.main:app --host 0.0.0.0 --port \"${PORT:-8000}\" --workers \"${WEB_CONCURRENCY:-1}\" --no-proxy-headers --ws-max-size 65536; fi"]

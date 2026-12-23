FROM node:20-bookworm-slim AS frontend-build

WORKDIR /app/frontend
COPY frontend/package*.json ./
RUN npm ci --no-audit --no-fund
COPY frontend/ ./
RUN npm run build

FROM python:3.11-slim

ENV PYTHONDONTWRITEBYTECODE=1
ENV PYTHONUNBUFFERED=1
ENV APP_STATIC_DIR=/app/static

WORKDIR /app
COPY backend/requirements.lock /app/backend/requirements.lock
RUN pip install --no-cache-dir -r /app/backend/requirements.lock

COPY backend/app /app/app
COPY --from=frontend-build /app/frontend/dist /app/static

RUN mkdir -p /data/backups

# Run unprivileged: /data holds the SQLite DB, the API key file and the backups.
RUN adduser --system --group app \
  && chown -R app:app /data /app
USER app

EXPOSE 8080
# /api/health is public (exempt from basic auth); python:slim ships no wget/curl,
# so probe with a stdlib one-liner. Non-2xx (e.g. 503 = down) raises -> unhealthy.
HEALTHCHECK --interval=30s --timeout=3s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=2)" || exit 1

CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8080"]

# Stage 1: Build Next.js production frontend
FROM node:20-alpine AS web-builder

WORKDIR /build/web

COPY web/package.json web/package-lock.json ./
RUN npm ci

COPY web/ ./
ENV BACKEND_URL=http://127.0.0.1:8000 \
    NEXT_TELEMETRY_DISABLED=1
RUN npm run build && npm prune --omit=dev

# Stage 2: Unified Single-Container Runtime (Nginx :${PORT:-10000} -> Next.js :3000 & FastAPI :8000)
FROM python:3.12-slim

WORKDIR /app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    NEXT_TELEMETRY_DISABLED=1 \
    APP_ENV=production \
    DEBUG=false \
    COOKIE_SECURE=true \
    ALLOW_INSECURE_LOCAL_FALLBACK=false \
    EXECUTION_MODE=docker \
    BACKEND_URL=http://127.0.0.1:8000 \
    HOST=0.0.0.0 \
    PORT=10000

RUN apt-get update && apt-get install -y --no-install-recommends \
    nodejs \
    npm \
    nginx \
    git \
    curl \
    ca-certificates \
    && rm -rf /var/lib/apt/lists/*

# Create Hugging Face Spaces non-root user (UID 1000)
RUN groupadd -g 1000 user \
    && useradd -m -u 1000 -g 1000 -s /bin/bash user

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY --chown=1000:1000 backend ./backend
COPY --chown=1000:1000 frontend ./frontend
COPY --chown=1000:1000 docker ./docker
COPY --chown=1000:1000 run.py run_all.py ./
COPY --from=web-builder --chown=1000:1000 /build/web ./web

# Create writable directories for app storage and Nginx non-root temp/pid files
RUN mkdir -p /app/data/sandboxes /app/data/deployments \
    /tmp/nginx/client_body /tmp/nginx/proxy /tmp/nginx/fastcgi /tmp/nginx/uwsgi /tmp/nginx/scgi \
    && chown -R 1000:1000 /app /tmp/nginx \
    && chmod +x /app/docker/entrypoint.py

USER 1000

EXPOSE 10000

HEALTHCHECK --interval=30s --timeout=10s --start-period=45s --retries=3 \
    CMD sh -c 'curl -fsS "http://127.0.0.1:${PORT:-10000}/api/health" || exit 1'

CMD ["python", "/app/docker/entrypoint.py"]
